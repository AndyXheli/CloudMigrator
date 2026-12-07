"""Connector contracts shared by all sources and targets."""
import hashlib
import os
import posixpath
import time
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
    pair: Optional[str] = None   # Live Photo partner (relative path), when the source knows it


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


def oauth_error(params: dict):
    if params.get("error"):
        raise ConnectorError(f"sign-in was not completed: {params.get('error_description') or params['error']}")
    if not params.get("code") and not params.get("admin_consent"):
        raise ConnectorError("sign-in response had no authorization code")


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

    # config keys written by sign-in flows, never shown in or overwritten by the form
    STATE_KEYS = ("refresh_token", "admin_refresh_token", "oauth_connected_as", "oauth_connected_at")
    ENV_APP = None          # e.g. "BOX" -> CM_BOX_CLIENT_ID / CM_BOX_CLIENT_SECRET defaults

    def __init__(self, cfg: dict, conn_id: Optional[int] = None):
        self.cfg = cfg or {}
        self.conn_id = conn_id

    # --- stored config / app credentials
    def save_cfg(self, **upd):
        """Persist values (e.g. rotated refresh tokens) into this connection's encrypted config."""
        from .. import crypto, db
        self.cfg.update(upd)
        if not self.conn_id:
            return
        with db._write_lock:
            row = db.one("SELECT config FROM connections WHERE id=?", (self.conn_id,))
            cfg = crypto.dec(row["config"]) or {}
            cfg.update(upd)
            db.x("UPDATE connections SET config=? WHERE id=?", (crypto.enc(cfg), self.conn_id))

    def fresh_cfg(self, key):
        """Read one value from the stored config (another instance may have rotated it)."""
        from .. import crypto, db
        if not self.conn_id:
            return self.cfg.get(key)
        row = db.one("SELECT config FROM connections WHERE id=?", (self.conn_id,))
        return (crypto.dec(row["config"]) or {}).get(key) if row else None

    def app_creds(self):
        cid = self.cfg.get("client_id") or (os.environ.get(f"CM_{self.ENV_APP}_CLIENT_ID") if self.ENV_APP else None)
        sec = self.cfg.get("client_secret") or (os.environ.get(f"CM_{self.ENV_APP}_CLIENT_SECRET") if self.ENV_APP else None)
        if not cid or not sec:
            raise ConnectorError(f"{self.label}: client ID / secret not set (on the connection or via "
                                 f"CM_{self.ENV_APP}_CLIENT_ID / CM_{self.ENV_APP}_CLIENT_SECRET)")
        return cid, sec

    # --- browser sign-in (OAuth). Connection-level flow is optional per connector.
    def oauth_label(self) -> Optional[str]:
        """Button text if this connection supports a browser sign-in in its current mode."""
        return None

    def oauth_start(self, redirect_uri: str, state: str, mapping: Optional[dict] = None) -> str:
        raise ConnectorError("browser sign-in is not supported for this connection")

    def oauth_finish(self, params: dict, redirect_uri: str, mapping: Optional[dict] = None):
        """Connection-level: store tokens, return a message. Mapping-level: return (message, secret)."""
        raise ConnectorError("browser sign-in is not supported for this connection")

    def user_signin(self) -> bool:
        """True if each target user must sign in themselves (per-user consent links)."""
        return False

    def mark_connected(self, who: str, **extra):
        self.save_cfg(oauth_connected_as=who, oauth_connected_at=time.time(), **extra)

    def oauth_info(self):
        lab = self.oauth_label()
        return {"label": lab, "connected_as": self.cfg.get("oauth_connected_as"),
                "connected_at": self.cfg.get("oauth_connected_at")} if lab else None

    # --- common
    def test(self) -> str:
        raise NotImplementedError

    def list_users(self) -> list:
        """[{id, email, name}]; empty list means the platform can't enumerate (map manually / by email)."""
        return []

    user_secret_label = "App password"
    target_secret_label = "App password"

    def needs_user_secret(self) -> bool:
        return False

    def needs_target_secret(self) -> bool:
        """True if each mapped destination user needs their own password/key (set per mapping)."""
        return False

    # --- roles
    def source_user(self, user: str, secret: Optional[str] = None) -> SourceUser:
        raise ConnectorError(f"{self.label} cannot be used as a source")

    def target_user(self, user: str, secret: Optional[str] = None) -> TargetUser:
        raise ConnectorError(f"{self.label} cannot be used as a target")

    def sanitize(self, name: str) -> str:
        """Make one path segment valid for this target."""
        name = _CTRL.sub("_", name).replace("/", "_")
        if name in (".", ".."):
            name = "_" + name
        return truncate_name(name, self.max_name)
