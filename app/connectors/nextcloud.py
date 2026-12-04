"""Nextcloud / ownCloud source.

Two modes:
  local  - read the server's data directory directly (fast, no per-user credentials).
           Mount it read-only into the container. Not usable with server-side encryption
           or ownCloud Infinite Scale.
  webdav - read each user's files over WebDAV with that user's app password.

The OCS provisioning API (admin credentials) is used to enumerate users and emails.
"""
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urlparse

from .. import net
from .base import Connector, ConnectorError, Entry, SourceUser, field, safe_user
from .local import LocalSourceUser

PROPFIND_BODY = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                 b"<d:getlastmodified/><d:getcontentlength/><d:resourcetype/>"
                 b"</d:prop></d:propfind>")
D = "{DAV:}"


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


class NextcloudConnector(Connector):
    kind = "nextcloud"
    label = "Nextcloud / ownCloud"
    roles = ("source",)
    FIELDS = [
        field("mode", "Read files via", type="select", default="local",
              options=[["local", "Server data directory (mounted)"], ["webdav", "WebDAV (per-user app password)"]]),
        field("data_dir", "Data directory (inside the container)", default="/source", show_if={"mode": "local"},
              help="Nextcloud/ownCloud 'datadirectory' mounted read-only, e.g. /var/www/nextcloud/data:/source:ro"),
        field("server_url", "Server URL", help="https://cloud.example.com - used for the user list (OCS) and WebDAV"),
        field("dav_path", "WebDAV path", default="/remote.php/dav/files/{user}/", show_if={"mode": "webdav"}),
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
        if self.cfg.get("mode", "local") == "local":
            from .local import LocalConnector
            msgs.append(LocalConnector({"root": self.cfg.get("data_dir") or "/source",
                                        "user_path": "{user}/files"}).test())
        if self._admin_auth():
            n = len(self._ocs_users_ids())
            msgs.append(f"OCS OK: {n} users")
        elif self.cfg.get("mode") == "webdav":
            raise ConnectorError("WebDAV mode needs admin credentials to list users")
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
