"""Connector contracts shared by all sources and targets."""
import hashlib
import posixpath
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Optional


@dataclass
class Entry:
    path: str          # relative POSIX path inside the user's space, no leading slash
    is_dir: bool
    size: int = 0
    mtime: float = 0.0


@dataclass
class PutResult:
    id: Optional[str] = None
    sha1: Optional[str] = None
    md5: Optional[str] = None
    size: Optional[int] = None
    skipped: bool = False


class ConnectorError(Exception):
    pass


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts or 0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def split(path: str):
    path = path.strip("/")
    return posixpath.dirname(path), posixpath.basename(path)


def safe_user(user: str) -> str:
    if not user or "/" in user or "\\" in user or user in (".", "..") or "\x00" in user:
        raise ConnectorError(f"invalid user name: {user!r}")
    return user


def truncate_name(name: str, limit: int) -> str:
    if len(name.encode()) <= limit:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 16:
        stem, ext = name, ""
    ext = ("." + ext) if ext else ""
    while stem and len((stem + ext).encode()) > limit:
        stem = stem[:-1]
    return (stem + ext) or name[:limit]


_CTRL = re.compile(r"[\x00-\x1f\x7f]")


class HashingReader:
    """Wraps a readable stream; read(n) always returns n bytes unless EOF; hashes as it goes."""

    def __init__(self, raw):
        self.raw = raw
        self.sha1 = hashlib.sha1()
        self.md5 = hashlib.md5()
        self.n = 0

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            chunks = []
            while True:
                b = self.raw.read(1 << 20)
                if not b:
                    break
                chunks.append(b)
            out = b"".join(chunks)
        else:
            buf = bytearray()
            while len(buf) < n:
                b = self.raw.read(n - len(buf))
                if not b:
                    break
                buf += b
            out = bytes(buf)
        if out:
            self.sha1.update(out)
            self.md5.update(out)
            self.n += len(out)
        return out


def field(name, label, type="text", required=False, secret=False, default=None, help=None, options=None, show_if=None):
    return {k: v for k, v in dict(name=name, label=label, type=type, required=required, secret=secret,
                                    default=default, help=help, options=options, show_if=show_if).items()
            if v is not None}


class SourceUser:
    def walk(self) -> Iterator[Entry]:
        raise NotImplementedError

    def open(self, path: str):
        """Context manager yielding an object with read(n)."""
        raise NotImplementedError

    def close(self):
        pass


class TargetUser:
    def ensure_dir(self, path: str) -> Optional[str]:
        raise NotImplementedError

    def put(self, path: str, reader: HashingReader, size: int, mtime: float, overwrite: bool) -> PutResult:
        raise NotImplementedError

    def close(self):
        pass


class Connector:
    kind = ""
    label = ""
    roles = ()            # ("source",) / ("target",) / both
    FIELDS: list = []
    max_path: Optional[int] = None
    max_name = 255
    max_file_size: Optional[int] = None

    def __init__(self, cfg: dict):
        self.cfg = cfg or {}

    # --- common
    def test(self) -> str:
        raise NotImplementedError

    def list_users(self) -> list:
        """[{id, email, name}]; empty list means the platform can't enumerate (map manually / by email)."""
        return []

    def needs_user_secret(self) -> bool:
        return False

    # --- roles
    def source_user(self, user: str, secret: Optional[str] = None) -> SourceUser:
        raise ConnectorError(f"{self.label} cannot be used as a source")

    def target_user(self, user: str) -> TargetUser:
        raise ConnectorError(f"{self.label} cannot be used as a target")

    def sanitize(self, name: str) -> str:
        """Make one path segment valid for this target."""
        name = _CTRL.sub("_", name).replace("/", "_")
        if name in (".", ".."):
            name = "_" + name
        return truncate_name(name, self.max_name)
