"""SQLite persistence: connections, projects, user mappings, jobs, per-file ledger."""
import os
import sqlite3
import threading

DB_PATH = os.environ.get("CM_DB", "/data/cloudmigrator.db")

_local = threading.local()
_write_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS connections(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
  config TEXT NOT NULL, created_at REAL);
CREATE TABLE IF NOT EXISTS projects(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  source_id INTEGER NOT NULL REFERENCES connections(id),
  target_id INTEGER NOT NULL REFERENCES connections(id),
  target_folder TEXT DEFAULT '', settings TEXT DEFAULT '{}', created_at REAL);
CREATE TABLE IF NOT EXISTS mappings(
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  source_user TEXT NOT NULL, source_email TEXT, source_name TEXT,
  target_user TEXT, target_label TEXT, source_secret TEXT,
  enabled INTEGER DEFAULT 1, status TEXT DEFAULT 'new', scan TEXT, last_run REAL,
  UNIQUE(project_id, source_user));
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  kind TEXT, mapping_ids TEXT, status TEXT, stats TEXT DEFAULT '{}',
  created_at REAL, started_at REAL, finished_at REAL);
CREATE TABLE IF NOT EXISTS items(
  mapping_id INTEGER NOT NULL REFERENCES mappings(id) ON DELETE CASCADE,
  path TEXT NOT NULL, target_path TEXT, size INTEGER, mtime REAL, sha1 TEXT,
  target_id TEXT, status TEXT, verified TEXT, error TEXT, updated_at REAL,
  PRIMARY KEY(mapping_id, path));
CREATE TABLE IF NOT EXISTS issues(
  mapping_id INTEGER NOT NULL REFERENCES mappings(id) ON DELETE CASCADE,
  path TEXT, issue TEXT);
CREATE INDEX IF NOT EXISTS issues_m ON issues(mapping_id);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES jobs(id) ON DELETE CASCADE,
  ts REAL, level TEXT, msg TEXT);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id);
"""


def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        d = os.path.dirname(DB_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=60, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA synchronous=NORMAL")
        _local.c = c
    return c


MIGRATIONS = [
    ("mappings", "target_secret", "TEXT"),   # per-user OAuth refresh token (e.g. Google user sign-in)
    ("mappings", "invite_token", "TEXT"),    # random token for the user's public sign-in link
    ("items", "live_pair", "TEXT"),          # source path of the Live Photo partner it is linked to
]


def init():
    with _write_lock:
        c = conn()
        c.executescript(SCHEMA)
        for table, col, typ in MIGRATIONS:
            cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        c.commit()


def q(sql, args=()):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def x(sql, args=()):
    with _write_lock:
        c = conn()
        cur = c.execute(sql, args)
        c.commit()
        return cur.lastrowid


def many(sql, rows):
    with _write_lock:
        c = conn()
        c.executemany(sql, rows)
        c.commit()
