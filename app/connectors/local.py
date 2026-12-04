"""Local / mounted filesystem (source or target). Also backs Nextcloud 'local data dir' mode."""
import os
import stat

from .base import Connector, ConnectorError, Entry, PutResult, SourceUser, TargetUser, field, safe_user


class LocalSourceUser(SourceUser):
    def __init__(self, root: str):
        if not os.path.isdir(root):
            raise ConnectorError(f"source folder not found: {root}")
        self.root = root

    def walk(self):
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames.sort()
            rel_dir = os.path.relpath(dirpath, self.root)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            for d in dirnames:
                full = os.path.join(dirpath, d)
                if os.path.islink(full):
                    continue
                yield Entry(path=f"{rel_dir}/{d}" if rel_dir else d, is_dir=True)
            for f in sorted(filenames):
                full = os.path.join(dirpath, f)
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                yield Entry(path=f"{rel_dir}/{f}" if rel_dir else f, is_dir=False,
                            size=st.st_size, mtime=st.st_mtime)

    def open(self, path):
        return open(os.path.join(self.root, *path.split("/")), "rb")


class LocalTargetUser(TargetUser):
    def __init__(self, root: str):
        self.root = root

    def _full(self, path):
        return os.path.join(self.root, *[p for p in path.split("/") if p])

    def ensure_dir(self, path):
        os.makedirs(self._full(path), exist_ok=True)
        return path

    def put(self, path, reader, size, mtime, overwrite):
        full = self._full(path)
        if os.path.exists(full) and not overwrite:
            return PutResult(skipped=True)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".cmtmp"
        with open(tmp, "wb") as out:
            while True:
                b = reader.read(4 << 20)
                if not b:
                    break
                out.write(b)
        os.replace(tmp, full)
        if mtime:
            os.utime(full, (mtime, mtime))
        return PutResult(id=path, size=os.path.getsize(full))


class LocalConnector(Connector):
    kind = "local"
    label = "Local / mounted folder"
    roles = ("source", "target")
    FIELDS = [
        field("root", "Root path (inside the container)", required=True, default="/source",
              help="Mount the folder into the container, e.g. /srv/share:/source:ro"),
        field("user_path", "Per-user subpath", default="{user}",
              help="Where each user's data lives under the root, e.g. {user} or {user}/files"),
    ]

    def _user_root(self, user):
        tpl = self.cfg.get("user_path") or "{user}"
        return os.path.join(self.cfg.get("root") or "/source", tpl.format(user=safe_user(user)))

    def test(self):
        root = self.cfg.get("root") or "/source"
        if not os.path.isdir(root):
            raise ConnectorError(f"{root} does not exist inside the container")
        if not os.access(root, os.R_OK | os.X_OK):
            raise ConnectorError(f"{root} is not readable by the container user")
        return f"OK: {len(self.list_users())} user folders found under {root}"

    def list_users(self):
        root = self.cfg.get("root") or "/source"
        out = []
        try:
            names = sorted(os.listdir(root))
        except OSError as e:
            raise ConnectorError(str(e))
        for n in names:
            if n.startswith(".") or n in ("lost+found",):
                continue
            try:
                if os.path.isdir(self._user_root(n)):
                    out.append({"id": n, "email": n if "@" in n else None, "name": n})
            except ConnectorError:
                continue
        return out

    def source_user(self, user, secret=None):
        return LocalSourceUser(self._user_root(user))

    def target_user(self, user, secret=None):
        return LocalTargetUser(self._user_root(user))
