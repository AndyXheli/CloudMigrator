"""Immich source (REST API, per-user API key).

Every photo/video is read as an original file and laid out as {year}/{month}/<original name>.
A Live Photo's hidden motion part (livePhotoVideoId) is written next to its still with the
same base name (IMG_1234.HEIC + IMG_1234.MOV), and the pair is passed to the destination
so it can be linked (Nextcloud: nc:metadata-files-live-photo, like the iOS client).
"""
import posixpath
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .. import net
from .base import Connector, ConnectorError, Entry, SourceUser, field
from .nextcloud import _Stream

PAGE = 1000


def _ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _clean(name):
    name = (name or "").replace("/", "_").replace("\\", "_").strip() or "unnamed"
    return "_" + name if name in (".", "..") else name


class ImmichSourceUser(SourceUser):
    def __init__(self, base, api_key, layout, include_archived, verify=True):
        self.base = base
        self.layout = layout
        self.include_archived = include_archived
        self.c = net.client(verify=verify, headers={"x-api-key": api_key, "Accept": "application/json"})
        self.files = {}      # path -> asset id

    # ---------- API
    def _search(self, body):
        page = 1
        while page:
            r = net.call(self.c, "POST", f"{self.base}/api/search/metadata",
                         json={**body, "page": page, "size": PAGE, "withExif": True})
            if r.status_code == 400:
                raise ValueError(r.text[:200])
            j = net.need(r, 200, ctx="Immich search").json()["assets"]
            yield from j.get("items", [])
            nxt = j.get("nextPage")
            page = int(nxt) if nxt else None

    def _search_any(self, variants):
        """Immich renamed its filters over time (isArchived/isVisible -> visibility). Use the first that works."""
        last = None
        for body in variants:
            try:
                return list(self._search(body))
            except ValueError as e:
                last = e
        raise ConnectorError(f"Immich search failed: {last}")

    def _asset(self, aid):
        return net.need(net.call(self.c, "GET", f"{self.base}/api/assets/{aid}"), 200, ctx=f"asset {aid}").json()

    def _assets(self):
        main = self._search_any([{"visibility": "timeline"}, {"isArchived": False}])
        if self.include_archived:
            main += self._search_any([{"visibility": "archive"}, {"isArchived": True}])
        try:
            hidden = {a["id"]: a for a in self._search_any([{"visibility": "hidden"}, {"isVisible": False}])}
        except ConnectorError:
            hidden = {}
        seen, out = set(), []
        for a in main:
            if a["id"] in seen or a.get("isTrashed"):
                continue
            seen.add(a["id"])
            out.append(a)
        def nosize(x):
            return x is None or (x.get("exifInfo") or {}).get("fileSizeInByte") is None
        # fetch individually: motion parts the hidden search didn't return, and anything without a size
        missing = {a["livePhotoVideoId"] for a in out if a.get("livePhotoVideoId") and nosize(hidden.get(a["livePhotoVideoId"]))}
        missing |= {a["id"] for a in out if nosize(a)}
        fetched = {}
        if missing:
            with ThreadPoolExecutor(8) as pool:
                fetched = {a["id"]: a for a in pool.map(self._asset, sorted(missing))}
        for a in out:
            if a["id"] in fetched:
                a["exifInfo"] = fetched[a["id"]].get("exifInfo")
        hidden.update({k: v for k, v in fetched.items() if k not in {a["id"] for a in out}})
        return out, hidden

    # ---------- layout
    def _folder(self, a):
        dt = _ts(a.get("localDateTime")) or _ts(a.get("fileCreatedAt")) or datetime(1970, 1, 1)
        if not self.layout:
            return ""
        return self.layout.format(year=f"{dt.year:04d}", month=f"{dt.month:02d}", day=f"{dt.day:02d}")

    @staticmethod
    def _size(a):
        s = (a.get("exifInfo") or {}).get("fileSizeInByte")
        if s is None:
            raise ConnectorError(f"Immich did not report a size for {a.get('originalFileName')}")
        return int(s)

    @staticmethod
    def _mtime(a):
        dt = _ts(a.get("fileCreatedAt")) or _ts(a.get("fileModifiedAt"))
        return dt.timestamp() if dt else 0.0

    def walk(self):
        assets, by_id = self._assets()
        assets.sort(key=lambda a: (a.get("fileCreatedAt") or "", a["id"]))
        used = {}
        files, dirs = [], set()
        for a in assets:
            folder = self._folder(a)
            name = _clean(a.get("originalFileName"))
            stem, ext = posixpath.splitext(name)
            motion = by_id.get(a.get("livePhotoVideoId")) if a.get("type") == "IMAGE" else None
            mext = posixpath.splitext(_clean(motion.get("originalFileName")))[1] if motion else ""
            mext = mext or ".MOV"
            taken = used.setdefault(folder, set())

            def names(s):
                return [s + ext] + ([s + mext] if motion else [])
            if any(n.lower() in taken for n in names(stem)):
                stem = f"{stem} ({a['id'][:8]})"
            for n in names(stem):
                taken.add(n.lower())
            path = posixpath.join(folder, stem + ext) if folder else stem + ext
            mpath = (posixpath.join(folder, stem + mext) if folder else stem + mext) if motion else None
            files.append(Entry(path=path, is_dir=False, size=self._size(a), mtime=self._mtime(a), pair=mpath))
            self.files[path] = a["id"]
            if motion:
                files.append(Entry(path=mpath, is_dir=False, size=self._size(motion), mtime=self._mtime(a), pair=path))
                self.files[mpath] = motion["id"]
            while folder:
                dirs.add(folder)
                folder = posixpath.dirname(folder)
        for d in sorted(dirs):
            yield Entry(path=d, is_dir=True)
        yield from files

    def open(self, path):
        aid = self.files.get(path)
        if not aid:
            raise ConnectorError(f"unknown Immich path {path}")
        return _Stream(self.c, f"{self.base}/api/assets/{aid}/original")

    def close(self):
        self.c.close()


class ImmichConnector(Connector):
    kind = "immich"
    label = "Immich"
    roles = ("source",)
    user_secret_label = "Immich API key"
    FIELDS = [
        field("server_url", "Server URL", required=True, help="e.g. https://photos.contoso.com"),
        field("admin_api_key", "Admin API key", type="password", secret=True,
              help="Only used to list users. Each user's own API key (asset.read + asset.download) reads their library"),
        field("layout", "Folder layout", type="select", default="{year}/{month}",
              options=[["{year}/{month}", "Year / Month"], ["{year}", "Year"], ["{year}/{month}/{day}", "Year / Month / Day"],
                       ["", "Single folder"]]),
        field("include_archived", "Include archived photos", type="checkbox", default=True),
        field("verify_tls", "Verify TLS certificate", type="checkbox", default=True),
    ]

    def _base(self):
        s = (self.cfg.get("server_url") or "").rstrip("/")
        if not s:
            raise ConnectorError("Immich server URL is required")
        return s[:-4] if s.endswith("/api") else s

    def _verify(self):
        return bool(self.cfg.get("verify_tls", True))

    def needs_user_secret(self):
        return True

    def test(self):
        with net.client(verify=self._verify()) as c:
            v = net.need(net.call(c, "GET", f"{self._base()}/api/server/version"), 200, ctx="Immich").json()
        msg = f"OK: Immich {v.get('major')}.{v.get('minor')}.{v.get('patch')}"
        if self.cfg.get("admin_api_key"):
            msg += f"; {len(self.list_users())} users"
        return msg

    def list_users(self):
        key = self.cfg.get("admin_api_key")
        if not key:
            raise ConnectorError("set an admin API key to list users (or import a CSV)")
        with net.client(verify=self._verify(), headers={"x-api-key": key}) as c:
            r = net.need(net.call(c, "GET", f"{self._base()}/api/admin/users"), 200, ctx="Immich users")
        return [{"id": u["email"], "email": u["email"], "name": u.get("name")} for u in r.json()
                if not u.get("deletedAt")]

    def source_user(self, user, secret=None):
        if not secret:
            raise ConnectorError(f"no Immich API key set for {user}")
        return ImmichSourceUser(self._base(), secret, self.cfg.get("layout", "{year}/{month}"),
                                bool(self.cfg.get("include_archived", True)), self._verify())
