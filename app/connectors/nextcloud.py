"""Nextcloud / ownCloud source.

Two modes:
  local  - read the server's data directory directly (fast, no per-user credentials).
           Mount it read-only into the container. Not usable with server-side encryption
           or ownCloud Infinite Scale.
  webdav - read each user's files over WebDAV with that user's app password.

The OCS provisioning API (admin credentials) is used to enumerate users and emails.
"""
import posixpath
import threading
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urlparse

from .. import net
from .base import Connector, ConnectorError, Entry, PutResult, SourceUser, TargetUser, field, safe_user
from .local import LocalSourceUser

PROPFIND_BODY = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                 b"<d:getlastmodified/><d:getcontentlength/><d:resourcetype/>"
                 b"</d:prop></d:propfind>")
D = "{DAV:}"
OC = "{http://owncloud.org/ns}"
NC = "{http://nextcloud.org/ns}"
LIVE_PROP = "metadata-files-live-photo"
TARGET_PROPFIND = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" '
                   b'xmlns:nc="http://nextcloud.org/ns"><d:prop><d:resourcetype/><d:getcontentlength/>'
                   b'<oc:fileid/><nc:metadata-files-live-photo/></d:prop></d:propfind>')
SIMPLE_MAX = 64 * 1024 * 1024
CHUNK = 64 * 1024 * 1024
IMAGE_EXT = {".heic", ".heif", ".jpg", ".jpeg"}
VIDEO_EXT = {".mov", ".mp4"}


def live_kind(path):
    ext = posixpath.splitext(path)[1].lower()
    return "image" if ext in IMAGE_EXT else "video" if ext in VIDEO_EXT else None


def name_pairs(paths):
    """Pair image + video files sharing a folder and base name (IMG_1234.HEIC + IMG_1234.MOV),
    the way iPhone exports and the Nextcloud iOS client name them. Ambiguous groups are skipped.
    Returns (pairs [(image, video)], ambiguous_count)."""
    groups = {}
    for p in paths:
        k = live_kind(p)
        if k:
            d, n = posixpath.split(p)
            g = groups.setdefault((d, posixpath.splitext(n)[0].lower()), {"image": [], "video": []})
            g[k].append(p)
    pairs, ambiguous = [], 0
    for g in groups.values():
        if g["image"] and g["video"]:
            if len(g["image"]) == 1 and len(g["video"]) == 1:
                pairs.append((g["image"][0], g["video"][0]))
            else:
                ambiguous += 1
    return pairs, ambiguous


class _Stream:
    def __init__(self, c, url):
        self._cm = c.stream("GET", url)
        self._buf = b""

    def __enter__(self):
        self.r = self._cm.__enter__()
        if self.r.status_code != 200:
            self.r.read()
            self._cm.__exit__(None, None, None)
            raise net.HTTPFail(self.r, "WebDAV GET")
        self._it = self.r.iter_bytes(1 << 20)
        return self

    def read(self, n=-1):
        while n < 0 or len(self._buf) < n:
            try:
                self._buf += next(self._it)
            except StopIteration:
                break
        if n < 0:
            out, self._buf = self._buf, b""
        else:
            out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)


class WebDavSourceUser(SourceUser):
    def __init__(self, base_url, auth, verify=True):
        self.base = base_url if base_url.endswith("/") else base_url + "/"
        self.prefix = unquote(urlparse(self.base).path)
        self.c = net.client(auth=auth, verify=verify)

    def _url(self, rel):
        return self.base + quote(rel)

    def _propfind(self, rel_dir):
        r = net.call(self.c, "PROPFIND", self._url(rel_dir),
                     headers={"Depth": "1", "Content-Type": "application/xml"}, content=PROPFIND_BODY)
        net.need(r, 207, ctx=f"PROPFIND /{rel_dir}")
        root = ET.fromstring(r.content)
        here = rel_dir.strip("/")
        for resp in root.findall(f"{D}response"):
            href = resp.findtext(f"{D}href") or ""
            hpath = unquote(urlparse(href).path)
            if not hpath.startswith(self.prefix):
                continue
            rel = hpath[len(self.prefix):].strip("/")
            if rel == here:
                continue
            prop = None
            for ps in resp.findall(f"{D}propstat"):
                if " 200 " in (ps.findtext(f"{D}status") or ""):
                    prop = ps.find(f"{D}prop")
            if prop is None:
                continue
            is_dir = prop.find(f"{D}resourcetype/{D}collection") is not None
            size = int(prop.findtext(f"{D}getcontentlength") or 0) if not is_dir else 0
            lm = prop.findtext(f"{D}getlastmodified")
            try:
                mtime = parsedate_to_datetime(lm).timestamp() if lm else 0.0
            except (TypeError, ValueError):
                mtime = 0.0
            yield Entry(path=rel, is_dir=is_dir, size=size, mtime=mtime)

    def walk(self):
        stack = [""]
        while stack:
            d = stack.pop()
            entries = sorted(self._propfind(d + "/" if d else ""), key=lambda e: e.path, reverse=True)
            for e in reversed(entries):
                yield e
            stack.extend(e.path for e in entries if e.is_dir)

    def open(self, path):
        return _Stream(self.c, self._url(path))

    def close(self):
        self.c.close()


class NextcloudTargetUser(TargetUser):
    """Writes into one Nextcloud user's files over WebDAV (chunked upload v2 for big files) and
    links Live Photo pairs the way the iOS client does (nc:metadata-files-live-photo, NC 28+)."""

    def __init__(self, server, user, dav_path, auth, verify=True):
        self.server = server
        self.user = user
        self.base = server + dav_path.format(user=quote(user))
        if not self.base.endswith("/"):
            self.base += "/"
        self.prefix = unquote(urlparse(self.base).path)
        self.c = net.client(auth=auth, verify=verify)
        self._dirs = {""}
        self._lock = threading.Lock()

    def _url(self, path):
        return self.base + quote(path.strip("/"))

    def ensure_dir(self, path):
        path = path.strip("/")
        with self._lock:
            if path in self._dirs:
                return path
        parent = posixpath.dirname(path)
        self.ensure_dir(parent)
        r = net.call(self.c, "MKCOL", self._url(path) + "/")
        if r.status_code not in (201, 405):     # 405 = already exists
            raise net.HTTPFail(r, f"MKCOL {path}")
        with self._lock:
            self._dirs.add(path)
        return path

    def _stat(self, path):
        r = net.call(self.c, "PROPFIND", self._url(path), headers={"Depth": "0", "Content-Type": "application/xml"},
                     content=TARGET_PROPFIND)
        if r.status_code == 404:
            return None
        net.need(r, 207, ctx=f"PROPFIND {path}")
        for _, fid, size, linked, _ in self._parse(r.content):
            return {"fileid": fid, "size": size, "linked": linked}
        return None

    def _parse(self, content):
        root = ET.fromstring(content)
        for resp in root.findall(f"{D}response"):
            hpath = unquote(urlparse(resp.findtext(f"{D}href") or "").path)
            if not hpath.startswith(self.prefix):
                continue
            rel = hpath[len(self.prefix):].strip("/")
            prop = None
            for ps in resp.findall(f"{D}propstat"):
                if " 200 " in (ps.findtext(f"{D}status") or ""):
                    prop = ps.find(f"{D}prop")
            if prop is None:
                continue
            is_dir = prop.find(f"{D}resourcetype/{D}collection") is not None
            size = prop.findtext(f"{D}getcontentlength")
            yield rel, prop.findtext(f"{OC}fileid"), int(size) if size else None, \
                (prop.findtext(f"{NC}{LIVE_PROP}") or None), is_dir

    def put(self, path, reader, size, mtime, overwrite):
        path = path.strip("/")
        self.ensure_dir(posixpath.dirname(path))
        dest = self._url(path)
        hdr = {"X-OC-Mtime": str(int(mtime or 0)), "OC-Total-Length": str(size)}
        if size <= SIMPLE_MAX:
            data = reader.read(size + 1) if size else reader.read(1)
            h = dict(hdr, **{"Content-Type": "application/octet-stream"})
            if not overwrite:
                h["If-None-Match"] = "*"
            r = net.call(self.c, "PUT", dest, content=data, headers=h)
            if r.status_code == 412:
                return PutResult(skipped=True)
            net.need(r, 200, 201, 204, ctx=f"PUT {path}")
        else:
            if not overwrite and self._stat(path):
                return PutResult(skipped=True)
            up = f"{self.server}/remote.php/dav/uploads/{quote(self.user)}/cm-{uuid.uuid4().hex}"
            dh = {"Destination": dest}
            net.need(net.call(self.c, "MKCOL", up, headers=dh), 201, ctx="start chunked upload")
            try:
                off, n = 0, 0
                while off < size:
                    chunk = reader.read(min(CHUNK, size - off))
                    if not chunk:
                        raise ConnectorError(f"source ended early at {off}/{size} bytes")
                    n += 1
                    net.need(net.call(self.c, "PUT", f"{up}/{n:05d}", content=chunk,
                                      headers=dict(dh, **{"OC-Total-Length": str(size)})), 201, 204,
                             ctx=f"upload chunk {n} of {path}")
                    off += len(chunk)
                r = net.call(self.c, "MOVE", f"{up}/.file",
                             headers=dict(hdr, Destination=dest, Overwrite="T" if overwrite else "F"))
                if r.status_code == 412:
                    return PutResult(skipped=True)
                net.need(r, 201, 204, ctx=f"assemble {path}")
            except Exception:
                try:
                    net.call(self.c, "DELETE", up, retries=1)
                except Exception:
                    pass
                raise
        st = self._stat(path) or {}
        return PutResult(id=st.get("fileid"), size=st.get("size"))

    # ---------- Live Photos
    def link_live(self, image_path, video_path, image_id, video_id):
        """Point each file at the other's fileid, exactly like the Nextcloud iOS client."""
        for path, other in ((image_path, video_id), (video_path, image_id)):
            body = ('<?xml version="1.0"?><d:propertyupdate xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">'
                    f'<d:set><d:prop><nc:{LIVE_PROP}>{int(other)}</nc:{LIVE_PROP}></d:prop></d:set>'
                    '</d:propertyupdate>').encode()
            r = net.need(net.call(self.c, "PROPPATCH", self._url(path), content=body,
                                  headers={"Content-Type": "application/xml"}), 207, ctx=f"PROPPATCH {path}")
            ok = any(" 200 " in (ps.findtext(f"{D}status") or "")
                     for ps in ET.fromstring(r.content).iter(f"{D}propstat")
                     if ps.find(f"{D}prop/{NC}{LIVE_PROP}") is not None)
            if not ok:
                raise ConnectorError("server refused the Live Photo property (needs Nextcloud 28 or newer)")

    def walk_files(self, root=""):
        """Yield (path, fileid, linked_fileid) for every file under root."""
        stack = [root.strip("/")]
        while stack:
            d = stack.pop()
            r = net.call(self.c, "PROPFIND", self._url(d) + ("/" if d else ""),
                         headers={"Depth": "1", "Content-Type": "application/xml"}, content=TARGET_PROPFIND)
            if r.status_code == 404:
                continue
            net.need(r, 207, ctx=f"PROPFIND /{d}")
            for rel, fid, _, linked, is_dir in self._parse(r.content):
                if rel == d:
                    continue
                if is_dir:
                    stack.append(rel)
                else:
                    yield rel, fid, linked

    def close(self):
        self.c.close()


class NextcloudConnector(Connector):
    kind = "nextcloud"
    label = "Nextcloud / ownCloud"
    roles = ("source", "target")
    target_secret_label = "Nextcloud app password"
    FIELDS = [
        field("mode", "Read files via (when used as a source)", type="select", default="local",
              options=[["local", "Server data directory (mounted)"], ["webdav", "WebDAV (per-user app password)"]]),
        field("data_dir", "Data directory (inside the container)", default="/source", show_if={"mode": "local"},
              help="Nextcloud/ownCloud 'datadirectory' mounted read-only, e.g. /var/www/nextcloud/data:/source:ro"),
        field("server_url", "Server URL", help="https://cloud.example.com - used for the user list (OCS) and WebDAV"),
        field("dav_path", "WebDAV path", default="/remote.php/dav/files/{user}/",
              help="As a destination, files are always written over WebDAV with each user's app password"),
        field("admin_user", "Admin user", help="Used to list users and emails via the OCS provisioning API"),
        field("admin_password", "Admin password / app password", type="password", secret=True),
        field("email_domain", "Default email domain",
              help="Used for auto-mapping users that have no email set, e.g. contoso.com"),
        field("verify_tls", "Verify TLS certificate", type="checkbox", default=True),
    ]

    def _verify(self):
        return bool(self.cfg.get("verify_tls", True))

    def _server(self):
        s = (self.cfg.get("server_url") or "").rstrip("/")
        if not s:
            raise ConnectorError("Server URL is required for this operation")
        return s

    def _admin_auth(self):
        if self.cfg.get("admin_user") and self.cfg.get("admin_password"):
            return (self.cfg["admin_user"], self.cfg["admin_password"])
        return None

    def needs_user_secret(self):
        return self.cfg.get("mode") == "webdav"

    def needs_target_secret(self):
        return True

    def server_version(self):
        with net.client(verify=self._verify()) as c:
            r = net.call(c, "GET", f"{self._server()}/status.php", retries=2)
            return net.need(r, 200, ctx="status.php").json().get("version", "")

    def target_user(self, user, secret=None):
        safe_user(user)
        if not secret:
            raise ConnectorError(f"no Nextcloud app password set for {user}")
        return NextcloudTargetUser(self._server(), user, self.cfg.get("dav_path") or "/remote.php/dav/files/{user}/",
                                   (user, secret), self._verify())

    def _ocs(self, c, path, **params):
        params["format"] = "json"
        r = net.call(c, "GET", f"{self._server()}/ocs/v1.php/cloud/{path}", params=params,
                     headers={"OCS-APIRequest": "true", "Accept": "application/json"})
        net.need(r, 200, ctx="OCS")
        j = r.json()["ocs"]
        if j["meta"].get("statuscode") not in (100, 200):
            raise ConnectorError(f"OCS error: {j['meta'].get('message')}")
        return j["data"]

    def test(self):
        msgs = []
        if self.cfg.get("server_url"):
            v = self.server_version()
            major = int((v or "0").split(".")[0] or 0)
            msgs.append(f"Server {v}" + ("" if major >= 28 else " (Live Photo linking needs 28+)"))
        if self.cfg.get("mode", "local") == "local":
            from .local import LocalConnector
            try:
                msgs.append("data dir " + LocalConnector({"root": self.cfg.get("data_dir") or "/source",
                                                          "user_path": "{user}/files"}).test())
            except ConnectorError as e:
                if not self.cfg.get("server_url"):
                    raise
                msgs.append(f"data dir not mounted (fine if this is only a destination): {e}")
        if self._admin_auth():
            msgs.append(f"OCS OK: {len(self._ocs_users_ids())} users")
        if not msgs:
            raise ConnectorError("set the server URL (and admin credentials to list users)")
        return " | ".join(msgs)

    def _ocs_users_ids(self):
        with net.client(auth=self._admin_auth(), verify=self._verify()) as c:
            ids, offset = [], 0
            while True:
                batch = self._ocs(c, "users", limit=500, offset=offset).get("users", [])
                ids.extend(batch)
                if len(batch) < 500:
                    return ids
                offset += 500

    def list_users(self):
        if self._admin_auth() and self.cfg.get("server_url"):
            ids = self._ocs_users_ids()
            with net.client(auth=self._admin_auth(), verify=self._verify()) as c:
                def detail(u):
                    try:
                        d = self._ocs(c, f"users/{quote(u)}")
                        return {"id": u, "email": d.get("email") or None,
                                "name": d.get("displayname") or d.get("display-name") or u}
                    except Exception:
                        return {"id": u, "email": None, "name": u}
                with ThreadPoolExecutor(8) as pool:
                    return list(pool.map(detail, ids))
        if self.cfg.get("mode", "local") == "local":
            from .local import LocalConnector
            return LocalConnector({"root": self.cfg.get("data_dir") or "/source",
                                   "user_path": "{user}/files"}).list_users()
        raise ConnectorError("Configure admin credentials to list users")

    def source_user(self, user, secret=None):
        safe_user(user)
        if self.cfg.get("mode", "local") == "local":
            import os
            return LocalSourceUser(os.path.join(self.cfg.get("data_dir") or "/source", user, "files"))
        if secret:
            auth = (user, secret)
        elif self._admin_auth() and self.cfg.get("admin_user") == user:
            auth = self._admin_auth()
        else:
            raise ConnectorError(f"no app password set for {user} (WebDAV mode)")
        path = (self.cfg.get("dav_path") or "/remote.php/dav/files/{user}/").format(user=quote(user))
        return WebDavSourceUser(self._server() + path, auth, self._verify())
