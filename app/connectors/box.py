"""Box target. Auth: Client Credentials Grant (CCG) or JWT (server auth) as the enterprise
service account; writes into each user's account with the `As-User` header."""
import base64
import hashlib
import json
import secrets
import threading
import time
from urllib.parse import urlencode

import jwt
from cryptography.hazmat.primitives import serialization

from .. import net
from .base import Connector, ConnectorError, PutResult, TargetUser, field, iso, oauth_error, split

API = "https://api.box.com/2.0"
UPLOAD = "https://upload.box.com/api/2.0"
TOKEN_URL = "https://api.box.com/oauth2/token"
CHUNKED_MIN = 20 * 1024 * 1024   # Box minimum for upload sessions


def _b64sha1(b: bytes) -> str:
    return base64.b64encode(hashlib.sha1(b).digest()).decode()


def _conflict_id(r):
    try:
        ci = r.json().get("context_info", {}).get("conflicts")
    except ValueError:
        return None
    if isinstance(ci, list):
        ci = ci[0] if ci else None
    return ci.get("id") if isinstance(ci, dict) else None


class BoxTargetUser(TargetUser):
    def __init__(self, conn: "BoxConnector", user_id: str):
        self.conn = conn
        self.user_id = str(user_id)
        self.c = net.client()
        root = str(conn.cfg.get("parent_folder_id") or "0")
        self._dirs = {"": root}
        self._lock = threading.Lock()

    def _h(self, extra=None):
        h = {"Authorization": f"Bearer {self.conn.tokens.get()}", "As-User": self.user_id}
        if extra:
            h.update(extra)
        return h

    def _call(self, method, url, **kw):
        extra = kw.pop("headers", None)
        r = net.call(self.c, method, url, headers=self._h(extra), **kw)
        if r.status_code == 401:
            self.conn.tokens.invalidate()
            r = net.call(self.c, method, url, headers=self._h(extra), **kw)
        return r

    def ensure_dir(self, path):
        path = path.strip("/")
        with self._lock:
            if path in self._dirs:
                return self._dirs[path]
        parent, name = split(path)
        pid = self.ensure_dir(parent)
        r = self._call("POST", f"{API}/folders", params={"fields": "id"},
                       json={"name": name, "parent": {"id": pid}})
        if r.status_code == 409:
            fid = _conflict_id(r)
            if not fid:
                raise net.HTTPFail(r, f"create folder {path}")
        else:
            fid = net.need(r, 201, ctx=f"create folder {path}").json()["id"]
        with self._lock:
            self._dirs[path] = fid
        return fid

    def put(self, path, reader, size, mtime, overwrite):
        parent, name = split(path)
        pid = self.ensure_dir(parent)
        if size < CHUNKED_MIN:
            return self._simple(pid, name, path, reader, size, mtime, overwrite)
        return self._chunked(pid, name, path, reader, size, mtime, overwrite)

    def _entry(self, r):
        e = r.json()["entries"][0]
        return PutResult(id=e["id"], sha1=e.get("sha1"), size=e.get("size"))

    def _simple(self, pid, name, path, reader, size, mtime, overwrite):
        data = reader.read(size + 1) if size else reader.read(1)
        attrs = {"name": name, "parent": {"id": pid}, "content_modified_at": iso(mtime)}
        files = {"attributes": (None, json.dumps(attrs), "application/json"), "file": (name, data)}
        r = self._call("POST", f"{UPLOAD}/files/content", files=files,
                       headers={"Content-MD5": hashlib.sha1(data).hexdigest()})
        if r.status_code == 409:
            fid = _conflict_id(r)
            if not overwrite:
                return PutResult(id=fid, skipped=True)
            files = {"attributes": (None, json.dumps({"content_modified_at": iso(mtime)}), "application/json"),
                     "file": (name, data)}
            r = self._call("POST", f"{UPLOAD}/files/{fid}/content", files=files,
                           headers={"Content-MD5": hashlib.sha1(data).hexdigest()})
        return self._entry(net.need(r, 200, 201, ctx=f"upload {path}"))

    def _chunked(self, pid, name, path, reader, size, mtime, overwrite):
        r = self._call("POST", f"{UPLOAD}/files/upload_sessions",
                       json={"folder_id": pid, "file_size": size, "file_name": name})
        if r.status_code == 409:
            fid = _conflict_id(r)
            if not overwrite:
                return PutResult(id=fid, skipped=True)
            r = self._call("POST", f"{UPLOAD}/files/{fid}/upload_sessions", json={"file_size": size})
        sess = net.need(r, 201, ctx=f"upload session {path}").json()
        sid, part_size = sess["id"], int(sess["part_size"])
        try:
            parts, off = [], 0
            while off < size:
                chunk = reader.read(min(part_size, size - off))
                if not chunk:
                    raise ConnectorError(f"source ended early at {off}/{size} bytes")
                end = off + len(chunk) - 1
                r = self._call("PUT", f"{UPLOAD}/files/upload_sessions/{sid}", content=chunk, headers={
                    "Content-Type": "application/octet-stream",
                    "Digest": f"sha={_b64sha1(chunk)}",
                    "Content-Range": f"bytes {off}-{end}/{size}"})
                parts.append(net.need(r, 200, 201, ctx=f"upload part {path}").json()["part"])
                off += len(chunk)
            if reader.read(1):
                raise ConnectorError("source file grew during upload")
            digest = base64.b64encode(reader.sha1.digest()).decode()
            body = {"parts": parts, "attributes": {"content_modified_at": iso(mtime)}}
            for _ in range(60):
                r = self._call("POST", f"{UPLOAD}/files/upload_sessions/{sid}/commit", json=body,
                               headers={"Digest": f"sha={digest}"})
                if r.status_code == 202:
                    time.sleep(float(r.headers.get("Retry-After", 2)))
                    continue
                break
            if r.status_code == 409 and not overwrite:
                return PutResult(id=_conflict_id(r), skipped=True)
            return self._entry(net.need(r, 200, 201, ctx=f"commit {path}"))
        except Exception:
            try:
                self._call("DELETE", f"{UPLOAD}/files/upload_sessions/{sid}", retries=1)
            except Exception:
                pass
            raise

    def close(self):
        self.c.close()


class BoxConnector(Connector):
    kind = "box"
    label = "Box"
    roles = ("target",)
    max_name = 255
    ENV_APP = "BOX"
    FIELDS = [
        field("auth_mode", "Authentication", type="select", default="oauth",
              options=[["oauth", "Sign in with Box in the browser (OAuth 2.0, admin account)"],
                       ["ccg", "Client Credentials Grant (CCG)"], ["jwt", "JWT (server authentication)"]]),
        field("client_id", "Client ID", show_if={"auth_mode": ["oauth", "ccg"]},
              help="OAuth: leave blank to use the server-wide app (CM_BOX_CLIENT_ID)"),
        field("client_secret", "Client secret", type="password", secret=True, show_if={"auth_mode": ["oauth", "ccg"]}),
        field("enterprise_id", "Enterprise ID", show_if={"auth_mode": "ccg"}),
        field("jwt_config", "JWT config JSON", type="textarea", secret=True, show_if={"auth_mode": "jwt"},
              help="Paste the *_config.json downloaded from the Box Developer Console"),
        field("parent_folder_id", "Destination parent folder ID", default="0",
              help="0 = each user's root. Folder IDs are per-user, so leave at 0 unless you know why."),
    ]

    def __init__(self, cfg, conn_id=None):
        super().__init__(cfg, conn_id)
        self._c = net.client()
        if self._mode() == "oauth" and conn_id:
            self.tokens = net.shared_cache(("conn", conn_id, "box"), self._fetch_token)
        else:
            self.tokens = net.TokenCache(self._fetch_token)

    def _mode(self):
        return self.cfg.get("auth_mode") or "ccg"

    # ---------- browser sign-in
    def oauth_label(self):
        return "Sign in with Box" if self._mode() == "oauth" else None

    def oauth_start(self, redirect_uri, state, mapping=None):
        cid, _ = self.app_creds()
        return "https://account.box.com/api/oauth2/authorize?" + urlencode(
            {"response_type": "code", "client_id": cid, "redirect_uri": redirect_uri, "state": state})

    def oauth_finish(self, params, redirect_uri, mapping=None):
        oauth_error(params)
        cid, sec = self.app_creds()
        r = net.call(self._c, "POST", TOKEN_URL, data={"grant_type": "authorization_code", "code": params["code"],
                                                       "client_id": cid, "client_secret": sec})
        j = net.need(r, 200, ctx="Box sign-in").json()
        me = net.need(net.call(self._c, "GET", f"{API}/users/me", params={"fields": "name,login,role"},
                               headers={"Authorization": f"Bearer {j['access_token']}"}), 200, ctx="Box").json()
        self.mark_connected(f"{me.get('name')} <{me.get('login')}>", refresh_token=j["refresh_token"])
        self.tokens.put(j["access_token"], j.get("expires_in", 3600))
        msg = f"Signed in to Box as {me.get('login')} ({me.get('role')})"
        if me.get("role") not in ("admin", "coadmin"):
            msg += ". Warning: writing into other users' accounts (As-User) needs an Admin or Co-Admin"
        return msg

    # ---------- tokens
    def _fetch_token(self, _key):
        c = self.cfg
        mode = self._mode()
        if mode == "oauth":
            rt = self.fresh_cfg("refresh_token")
            if not rt:
                raise ConnectorError("Box is not signed in: click 'Sign in with Box' on the connection")
            cid, sec = self.app_creds()
            r = net.call(self._c, "POST", TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": rt,
                                                           "client_id": cid, "client_secret": sec})
            if r.status_code in (400, 401):
                raise ConnectorError("Box sign-in expired or was revoked (refresh tokens last 60 days "
                                     "unused): sign in again on the connection")
            j = net.need(r, 200, ctx="Box token refresh").json()
            self.save_cfg(refresh_token=j["refresh_token"])   # Box refresh tokens are single-use
            return j["access_token"], j.get("expires_in", 3600)
        if mode == "jwt":
            try:
                j = json.loads(c.get("jwt_config") or "")
                s, a = j["boxAppSettings"], j["boxAppSettings"]["appAuth"]
            except (ValueError, KeyError) as e:
                raise ConnectorError(f"invalid JWT config JSON: {e}")
            pw = a.get("passphrase")
            key = serialization.load_pem_private_key(a["privateKey"].encode(), password=pw.encode() if pw else None)
            claims = {"iss": s["clientID"], "sub": str(j["enterpriseID"]), "box_sub_type": "enterprise",
                      "aud": TOKEN_URL, "jti": secrets.token_hex(32), "exp": int(time.time()) + 45}
            assertion = jwt.encode(claims, key, algorithm="RS512", headers={"kid": a["publicKeyID"]})
            data = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion,
                    "client_id": s["clientID"], "client_secret": s["clientSecret"]}
        else:
            cid, sec = self.app_creds()
            if not c.get("enterprise_id"):
                raise ConnectorError("Box enterprise_id is required")
            data = {"grant_type": "client_credentials", "client_id": cid, "client_secret": sec,
                    "box_subject_type": "enterprise", "box_subject_id": str(c["enterprise_id"])}
        r = net.need(net.call(self._c, "POST", TOKEN_URL, data=data), 200, ctx="Box token")
        j = r.json()
        return j["access_token"], j.get("expires_in", 3600)

    def _get(self, url, **params):
        r = net.call(self._c, "GET", url, params=params,
                     headers={"Authorization": f"Bearer {self.tokens.get()}"})
        return net.need(r, 200, ctx="Box").json()

    def test(self):
        me = self._get(f"{API}/users/me", fields="name,login,role")
        n = len(self.list_users())
        return f"OK: authenticated as {me.get('name')} ({me.get('login')}, {me.get('role')}); {n} managed users visible"

    def list_users(self):
        out, marker = [], None
        while True:
            params = {"user_type": "managed", "limit": 1000, "usemarker": "true", "fields": "id,name,login"}
            if marker:
                params["marker"] = marker
            j = self._get(f"{API}/users", **params)
            out += [{"id": u["id"], "email": u.get("login"), "name": u.get("name")} for u in j.get("entries", [])]
            marker = j.get("next_marker")
            if not marker:
                return out

    def target_user(self, user, secret=None):
        return BoxTargetUser(self, user)

    def sanitize(self, name):
        name = super().sanitize(name).replace("\\", "_").strip(" ")
        return name or "_"
