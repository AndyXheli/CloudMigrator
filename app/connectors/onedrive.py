"""OneDrive for Business target via Microsoft Graph, app-only (client credentials).
Entra app needs application permissions Files.ReadWrite.All + User.Read.All with admin consent."""
import re
import threading
from urllib.parse import quote, urlencode

from .. import net
from .base import Connector, ConnectorError, PutResult, TargetUser, field, iso, oauth_error, split

G = "https://graph.microsoft.com/v1.0"
SIMPLE_MAX = 4 * 1024 * 1024
CHUNK = 320 * 1024 * 32           # 10 MiB, multiple of 320 KiB as Graph requires
RESERVED = {".lock", "con", "prn", "aux", "nul", "desktop.ini",
            *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}
BAD = re.compile(r'["*:<>?/\\|]')


class OneDriveTargetUser(TargetUser):
    def __init__(self, conn: "OneDriveConnector", upn: str):
        self.conn = conn
        self.base = f"{G}/users/{quote(upn)}/drive"
        self.c = net.client()
        self._dirs = {}
        self._lock = threading.Lock()

    def _call(self, method, url, **kw):
        extra = kw.pop("headers", None) or {}
        r = net.call(self.c, method, url, headers={"Authorization": f"Bearer {self.conn.tokens.get()}", **extra}, **kw)
        if r.status_code == 401:
            self.conn.tokens.invalidate()
            r = net.call(self.c, method, url, headers={"Authorization": f"Bearer {self.conn.tokens.get()}", **extra}, **kw)
        return r

    def ensure_dir(self, path):
        path = path.strip("/")
        with self._lock:
            if path in self._dirs:
                return self._dirs[path]
        if not path:
            r = self._call("GET", f"{self.base}/root", params={"$select": "id"})
            if r.status_code == 404:
                raise ConnectorError("user's OneDrive is not provisioned (have the user sign in once, "
                                     "or pre-provision with Request-SPOPersonalSite)")
            fid = net.need(r, 200, ctx="OneDrive root").json()["id"]
        else:
            parent, name = split(path)
            pid = self.ensure_dir(parent)
            r = self._call("POST", f"{self.base}/items/{pid}/children", params={"$select": "id"},
                           json={"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"})
            if r.status_code == 409:
                r = self._call("GET", f"{self.base}/items/{pid}:/{quote(name)}", params={"$select": "id"})
                fid = net.need(r, 200, ctx=f"lookup folder {path}").json()["id"]
            else:
                fid = net.need(r, 200, 201, ctx=f"create folder {path}").json()["id"]
        with self._lock:
            self._dirs[path] = fid
        return fid

    def put(self, path, reader, size, mtime, overwrite):
        parent, name = split(path)
        pid = self.ensure_dir(parent)
        item = f"{self.base}/items/{pid}:/{quote(name)}:"
        behavior = "replace" if overwrite else "fail"
        if size <= SIMPLE_MAX:
            data = reader.read(size + 1) if size else reader.read(1)
            r = self._call("PUT", f"{item}/content", params={"@microsoft.graph.conflictBehavior": behavior},
                           content=data, headers={"Content-Type": "application/octet-stream"})
            if r.status_code == 409:
                return PutResult(skipped=True)
            j = net.need(r, 200, 201, ctx=f"upload {path}").json()
            if mtime:
                self._call("PATCH", f"{self.base}/items/{j['id']}",
                           json={"fileSystemInfo": {"lastModifiedDateTime": iso(mtime)}})
            return PutResult(id=j["id"], size=j.get("size"))
        r = self._call("POST", f"{item}/createUploadSession", json={"item": {
            "@microsoft.graph.conflictBehavior": behavior,
            "fileSystemInfo": {"lastModifiedDateTime": iso(mtime)}}})
        if r.status_code == 409:
            return PutResult(skipped=True)
        url = net.need(r, 200, ctx=f"upload session {path}").json()["uploadUrl"]
        up = net.client()   # pre-authenticated URL: must NOT send the Authorization header
        try:
            off = 0
            while off < size:
                chunk = reader.read(min(CHUNK, size - off))
                if not chunk:
                    raise ConnectorError(f"source ended early at {off}/{size} bytes")
                end = off + len(chunk) - 1
                r = net.call(up, "PUT", url, content=chunk, headers={"Content-Range": f"bytes {off}-{end}/{size}"})
                if r.status_code == 409:
                    return PutResult(skipped=True)
                net.need(r, 200, 201, 202, ctx=f"upload chunk {path}")
                off += len(chunk)
            j = r.json()
            return PutResult(id=j.get("id"), size=j.get("size"))
        except Exception:
            try:
                net.call(up, "DELETE", url, retries=1)
            except Exception:
                pass
            raise
        finally:
            up.close()

    def close(self):
        self.c.close()


class OneDriveConnector(Connector):
    kind = "onedrive"
    label = "OneDrive for Business"
    roles = ("target",)
    max_path = 400
    ENV_APP = "MS"
    FIELDS = [
        field("tenant_id", "Tenant ID or domain",
              help="Filled in automatically by 'Grant admin consent'. Required up front only for single-tenant apps."),
        field("client_id", "Application (client) ID",
              help="Leave blank to use the server-wide app (CM_MS_CLIENT_ID)"),
        field("client_secret", "Client secret", type="password", secret=True,
              help="App permissions: Files.ReadWrite.All, User.Read.All (application)"),
    ]

    def __init__(self, cfg, conn_id=None):
        super().__init__(cfg, conn_id)
        self.tokens = net.TokenCache(self._fetch_token)
        self._c = net.client()

    # ---------- browser admin consent
    def oauth_label(self):
        return "Grant admin consent"

    def oauth_start(self, redirect_uri, state, mapping=None):
        cid, _ = self.app_creds()
        tenant = self.cfg.get("tenant_id") or "organizations"
        return f"https://login.microsoftonline.com/{quote(tenant)}/v2.0/adminconsent?" + urlencode({
            "client_id": cid, "scope": "https://graph.microsoft.com/.default",
            "redirect_uri": redirect_uri, "state": state})

    def oauth_finish(self, params, redirect_uri, mapping=None):
        oauth_error(params)
        if str(params.get("admin_consent", "")).lower() != "true" or not params.get("tenant"):
            raise ConnectorError("admin consent was not granted")
        tenant = params["tenant"]
        self.cfg["tenant_id"] = tenant
        self.mark_connected(f"tenant {tenant}", tenant_id=tenant)
        try:
            n = len(self.list_users())
            return f"Admin consent granted for tenant {tenant}; {n} users visible"
        except Exception:
            return (f"Admin consent granted for tenant {tenant}. Permissions can take a few minutes "
                    "to apply: click Test shortly")

    def _fetch_token(self, _key):
        cid, sec = self.app_creds()
        tenant = self.cfg.get("tenant_id")
        if not tenant:
            raise ConnectorError("no tenant yet: click 'Grant admin consent' on the connection")
        r = net.need(net.call(self._c, "POST",
                              f"https://login.microsoftonline.com/{quote(tenant)}/oauth2/v2.0/token",
                              data={"grant_type": "client_credentials", "client_id": cid, "client_secret": sec,
                                    "scope": "https://graph.microsoft.com/.default"}), 200, ctx="Entra token")
        j = r.json()
        return j["access_token"], j.get("expires_in", 3600)

    def test(self):
        return f"OK: {len(self.list_users())} users visible"

    def list_users(self):
        out = []
        url = f"{G}/users"
        params = {"$select": "id,displayName,userPrincipalName,mail", "$top": 999}
        while url:
            r = net.need(net.call(self._c, "GET", url, params=params,
                                  headers={"Authorization": f"Bearer {self.tokens.get()}"}), 200, ctx="Graph users")
            j = r.json()
            for u in j.get("value", []):
                out.append({"id": u["userPrincipalName"], "email": u.get("mail") or u["userPrincipalName"],
                            "name": u.get("displayName")})
            url, params = j.get("@odata.nextLink"), None
        return out

    def target_user(self, user, secret=None):
        return OneDriveTargetUser(self, user)

    def sanitize(self, name):
        name = BAD.sub("_", super().sanitize(name)).strip(" ")
        if name.lower() in RESERVED or name.lower().startswith("_vti_"):
            name = "_" + name
        if name.endswith("."):
            name = name[:-1] + "_"
        return name or "_"
