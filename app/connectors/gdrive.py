"""Google Drive target. Service account with domain-wide delegation impersonates each user."""
import json
import threading
import time
from urllib.parse import urlencode

import jwt

from .. import net
from .base import Connector, ConnectorError, PutResult, TargetUser, field, iso, oauth_error, split

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
SCOPE_DRIVE = "https://www.googleapis.com/auth/drive"
SCOPE_DIR = "https://www.googleapis.com/auth/admin.directory.user.readonly"
FOLDER = "application/vnd.google-apps.folder"
CHUNK = 16 * 1024 * 1024          # multiple of 256 KiB


def _esc(s):
    return s.replace("\\", "\\\\").replace("'", "\\'")


class GDriveTargetUser(TargetUser):
    def __init__(self, conn: "GDriveConnector", email: str):
        self.conn = conn
        self.email = email
        self.c = net.client()
        self._dirs = {"": conn.cfg.get("parent_folder_id") or "root"}
        self._lock = threading.Lock()

    def _call(self, method, url, **kw):
        key = self.conn.user_key(self.email)
        extra = kw.pop("headers", None) or {}
        r = net.call(self.c, method, url, headers={"Authorization": f"Bearer {self.conn.tokens.get(key)}", **extra}, **kw)
        if r.status_code == 401:
            self.conn.tokens.invalidate(key)
            r = net.call(self.c, method, url, headers={"Authorization": f"Bearer {self.conn.tokens.get(key)}", **extra}, **kw)
        return r

    def _find(self, parent_id, name, folder):
        q = f"'{parent_id}' in parents and name = '{_esc(name)}' and trashed = false and "
        q += f"mimeType {'=' if folder else '!='} '{FOLDER}'"
        r = net.need(self._call("GET", f"{DRIVE}/files", params={
            "q": q, "fields": "files(id)", "pageSize": 1, "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true"}), 200, ctx="Drive search")
        f = r.json().get("files") or []
        return f[0]["id"] if f else None

    def ensure_dir(self, path):
        path = path.strip("/")
        with self._lock:
            if path in self._dirs:
                return self._dirs[path]
        parent, name = split(path)
        pid = self.ensure_dir(parent)
        with self._lock:   # serialize create to avoid duplicate same-name folders (Drive allows them)
            if path in self._dirs:
                return self._dirs[path]
            fid = self._find(pid, name, True)
            if not fid:
                r = self._call("POST", f"{DRIVE}/files", params={"fields": "id", "supportsAllDrives": "true"},
                               json={"name": name, "mimeType": FOLDER, "parents": [pid]})
                fid = net.need(r, 200, ctx=f"create folder {path}").json()["id"]
            self._dirs[path] = fid
            return fid

    def put(self, path, reader, size, mtime, overwrite):
        parent, name = split(path)
        pid = self.ensure_dir(parent)
        existing = self._find(pid, name, False)
        if existing and not overwrite:
            return PutResult(id=existing, skipped=True)
        params = {"uploadType": "resumable", "fields": "id,md5Checksum,size", "supportsAllDrives": "true"}
        meta = {"modifiedTime": iso(mtime)}
        hdr = {"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "application/octet-stream"}
        if existing:
            r = self._call("PATCH", f"{UPLOAD}/files/{existing}", params=params, json=meta, headers=hdr)
        else:
            meta.update({"name": name, "parents": [pid]})
            r = self._call("POST", f"{UPLOAD}/files", params=params, json=meta, headers=hdr)
        loc = net.need(r, 200, ctx=f"start upload {path}").headers["Location"]
        up = net.client(follow_redirects=False)   # Drive uses 308 for "resume incomplete"
        try:
            if size == 0:
                r = net.call(up, "PUT", loc, content=b"", headers={"Content-Length": "0"})
            off = 0
            while off < size:
                chunk = reader.read(min(CHUNK, size - off))
                if not chunk:
                    raise ConnectorError(f"source ended early at {off}/{size} bytes")
                end = off + len(chunk) - 1
                r = net.call(up, "PUT", loc, content=chunk, headers={"Content-Range": f"bytes {off}-{end}/{size}"})
                if r.status_code == 308:
                    rng = r.headers.get("Range")
                    got = int(rng.split("-")[1]) + 1 if rng else 0
                    if got != end + 1:
                        raise ConnectorError(f"Drive acknowledged {got} bytes, expected {end + 1}")
                elif r.status_code not in (200, 201):
                    raise net.HTTPFail(r, f"upload {path}")
                off += len(chunk)
            j = net.need(r, 200, 201, ctx=f"upload {path}").json()
            return PutResult(id=j.get("id"), md5=j.get("md5Checksum"),
                             size=int(j["size"]) if j.get("size") else None)
        finally:
            up.close()

    def close(self):
        self.c.close()


class GDriveConnector(Connector):
    kind = "gdrive"
    label = "Google Drive"
    roles = ("target",)
    ENV_APP = "GOOGLE"
    FIELDS = [
        field("auth_mode", "Authentication", type="select", default="service_account",
              options=[["service_account", "Service account + domain-wide delegation (admin, no user action)"],
                       ["oauth", "Each user signs in via a link (OAuth)"]]),
        field("service_account_json", "Service account key JSON", type="textarea", secret=True,
              show_if={"auth_mode": "service_account"},
              help="Domain-wide delegation scopes: https://www.googleapis.com/auth/drive, "
                   "https://www.googleapis.com/auth/admin.directory.user.readonly"),
        field("admin_email", "Workspace admin email", show_if={"auth_mode": "service_account"},
              help="Impersonated to list users via the Admin SDK and to test the connection"),
        field("client_id", "OAuth client ID", show_if={"auth_mode": "oauth"},
              help="Web application client. Leave blank to use the server-wide app (CM_GOOGLE_CLIENT_ID)"),
        field("client_secret", "OAuth client secret", type="password", secret=True, show_if={"auth_mode": "oauth"}),
        field("parent_folder_id", "Destination parent folder ID", default="root",
              help="root = each user's My Drive"),
    ]

    def __init__(self, cfg, conn_id=None):
        super().__init__(cfg, conn_id)
        self.tokens = net.TokenCache(self._fetch_token)
        self._c = net.client()
        self._user_rt = {}

    def _mode(self):
        return self.cfg.get("auth_mode") or "service_account"

    def user_signin(self):
        return self._mode() == "oauth"

    def user_key(self, email):
        return ("rt", email) if self._mode() == "oauth" else (email, SCOPE_DRIVE)

    # ---------- browser sign-in (admin: directory listing; mapping: that user's Drive)
    def oauth_label(self):
        return "Sign in as Workspace admin" if self._mode() == "oauth" else None

    def oauth_start(self, redirect_uri, state, mapping=None):
        cid, _ = self.app_creds()
        q = {"client_id": cid, "redirect_uri": redirect_uri, "response_type": "code", "state": state,
             "access_type": "offline", "prompt": "consent"}
        if mapping:
            q["scope"] = f"openid email {SCOPE_DRIVE}"
            q["login_hint"] = mapping["target_user"] or ""
        else:
            q["scope"] = f"openid email {SCOPE_DIR}"
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(q)

    def oauth_finish(self, params, redirect_uri, mapping=None):
        oauth_error(params)
        cid, sec = self.app_creds()
        r = net.call(self._c, "POST", TOKEN_URL, data={
            "grant_type": "authorization_code", "code": params["code"], "client_id": cid,
            "client_secret": sec, "redirect_uri": redirect_uri})
        j = net.need(r, 200, ctx="Google sign-in").json()
        email = (jwt.decode(j["id_token"], options={"verify_signature": False}).get("email") or "") \
            if j.get("id_token") else ""
        scopes = set((j.get("scope") or "").split())
        if not j.get("refresh_token"):
            raise ConnectorError("Google returned no refresh token: remove the app's access at "
                                 "myaccount.google.com/permissions and try again")
        if mapping:
            want = (mapping["target_user"] or "").lower()
            if email.lower() != want:
                raise ConnectorError(f"signed in as {email or 'unknown'}, but this link is for {want}. "
                                     "Sign out of Google or use a private window, then open the link again")
            if SCOPE_DRIVE not in scopes:
                raise ConnectorError("Google Drive access was not granted: open the link again and allow Drive access")
            return f"{email} connected", j["refresh_token"]
        if SCOPE_DIR not in scopes:
            raise ConnectorError("directory access was not granted (needs a Workspace admin account)")
        self.mark_connected(email, admin_refresh_token=j["refresh_token"])
        self.tokens.put(j["access_token"], j.get("expires_in", 3600), key=("admin",))
        return f"Signed in to Google as {email}"

    # ---------- tokens
    def _sa(self):
        try:
            return json.loads(self.cfg.get("service_account_json") or "")
        except ValueError as e:
            raise ConnectorError(f"invalid service account JSON: {e}")

    def _refresh(self, rt, what):
        cid, sec = self.app_creds()
        r = net.call(self._c, "POST", TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": rt,
                                                       "client_id": cid, "client_secret": sec})
        if r.status_code in (400, 401):
            raise ConnectorError(f"Google sign-in for {what} expired or was revoked: sign in again")
        j = net.need(r, 200, ctx=f"Google token for {what}").json()
        return j["access_token"], j.get("expires_in", 3600)

    def _fetch_token(self, key):
        if key == ("admin",):
            rt = self.fresh_cfg("admin_refresh_token")
            if not rt:
                raise ConnectorError("admin not signed in")
            return self._refresh(rt, "admin")
        if key[0] == "rt":
            rt = self._user_rt.get(key[1])
            if not rt:
                raise ConnectorError(f"{key[1]} has not signed in to Google yet: send them their sign-in link")
            return self._refresh(rt, key[1])
        sub, scope = key
        sa = self._sa()
        now = int(time.time())
        claims = {"iss": sa["client_email"], "scope": scope, "aud": TOKEN_URL, "iat": now, "exp": now + 3600,
                  "sub": sub}
        assertion = jwt.encode(claims, sa["private_key"], algorithm="RS256",
                               headers={"kid": sa.get("private_key_id")})
        r = net.need(net.call(self._c, "POST", TOKEN_URL, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}),
            200, ctx=f"Google token for {sub}")
        j = r.json()
        return j["access_token"], j.get("expires_in", 3600)

    def test(self):
        if self._mode() == "oauth":
            self.app_creds()
            if not self.cfg.get("admin_refresh_token"):
                return "OK: OAuth client set. Users connect via their sign-in links (admin sign-in is optional, for the user list)"
            return f"OK: admin signed in; {len(self.list_users())} users visible"
        admin = self.cfg.get("admin_email")
        if not admin:
            raise ConnectorError("Set the admin email to test impersonation")
        tok = self.tokens.get((admin, SCOPE_DRIVE))
        r = net.need(net.call(self._c, "GET", f"{DRIVE}/about", params={"fields": "user"},
                              headers={"Authorization": f"Bearer {tok}"}), 200, ctx="Drive about")
        msg = f"OK: impersonated {r.json()['user'].get('emailAddress')}"
        try:
            msg += f"; {len(self.list_users())} users visible"
        except Exception as e:
            msg += f"; user listing unavailable ({str(e)[:120]})"
        return msg

    def list_users(self):
        if self._mode() == "oauth":
            if not self.cfg.get("admin_refresh_token"):
                return []
            tok = self.tokens.get(("admin",))
        else:
            admin = self.cfg.get("admin_email")
            if not admin:
                return []
            tok = self.tokens.get((admin, SCOPE_DIR))
        out, page = [], None
        while True:
            params = {"customer": "my_customer", "maxResults": 500, "fields": "users(primaryEmail,name),nextPageToken"}
            if page:
                params["pageToken"] = page
            r = net.need(net.call(self._c, "GET", "https://admin.googleapis.com/admin/directory/v1/users",
                                  params=params, headers={"Authorization": f"Bearer {tok}"}), 200, ctx="Directory")
            j = r.json()
            out += [{"id": u["primaryEmail"], "email": u["primaryEmail"],
                     "name": (u.get("name") or {}).get("fullName")} for u in j.get("users", [])]
            page = j.get("nextPageToken")
            if not page:
                return out

    def target_user(self, user, secret=None):
        if self._mode() == "oauth":
            if not secret:
                raise ConnectorError(f"{user} has not signed in to Google yet: send them their sign-in link")
            self._user_rt[user] = secret
        return GDriveTargetUser(self, user)
