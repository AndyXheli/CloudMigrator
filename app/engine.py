"""Job engine: scan (pre-flight) and migrate (copy + delta + verify) per user mapping."""
import json
import posixpath
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import crypto, db
from .connectors import build
from .connectors.base import HashingReader
from .connectors.nextcloud import live_kind, name_pairs

MAX_EVENTS_PER_JOB = 20000


def settings_of(project):
    s = {"threads": 4, "parallel_users": 2, "conflict": "overwrite", "max_file_size_gb": 0}
    s.update(json.loads(project.get("settings") or "{}"))
    return s


class JobState:
    def __init__(self, job_id):
        self.id = job_id
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.events = 0
        self.stats = {"users_total": 0, "users_done": 0, "users_failed": 0,
                      "files_seen": 0, "bytes_seen": 0, "files_done": 0, "bytes_done": 0,
                      "files_skipped": 0, "files_unchanged": 0, "files_failed": 0,
                      "live_linked": 0, "live_already": 0, "live_failed": 0, "live_ambiguous": 0, "current": []}

    def add(self, **kw):
        with self.lock:
            for k, v in kw.items():
                self.stats[k] = self.stats.get(k, 0) + v

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.stats))


def target_path(dst_conn, root_parts, rel):
    """Map a source-relative path to the target path; returns (path, issues)."""
    issues = []
    parts = []
    for seg in rel.split("/"):
        s = dst_conn.sanitize(seg)
        if s != seg:
            issues.append(f"renamed segment '{seg}' -> '{s}'")
        parts.append(s)
    tp = posixpath.join(*root_parts, *parts) if (root_parts or parts) else ""
    if dst_conn.max_path and len("/" + tp) > dst_conn.max_path:
        issues.append(f"path length {len(tp) + 1} exceeds {dst_conn.max_path}")
    return tp, issues


class Runner:
    def __init__(self, max_jobs=2):
        self.pool = ThreadPoolExecutor(max_jobs, thread_name_prefix="job")
        self.live = {}

    # ---------- public
    def recover(self):
        db.x("UPDATE jobs SET status='interrupted', finished_at=? WHERE status IN ('queued','running')", (time.time(),))
        db.x("UPDATE mappings SET status='interrupted' WHERE status IN ('scanning','migrating','queued')")

    def submit(self, project_id, kind, mapping_ids):
        jid = db.x("INSERT INTO jobs(project_id,kind,mapping_ids,status,created_at) VALUES(?,?,?,?,?)",
                   (project_id, kind, json.dumps(mapping_ids), "queued", time.time()))
        st = JobState(jid)
        self.live[jid] = st
        db.x(f"UPDATE mappings SET status='queued' WHERE id IN ({','.join('?' * len(mapping_ids))})", mapping_ids)
        self.pool.submit(self._run, st, project_id, kind, mapping_ids)
        return jid

    def cancel(self, jid):
        st = self.live.get(jid)
        if not st:
            return False
        st.cancel.set()
        return True

    def stats(self, jid):
        st = self.live.get(jid)
        return st.snapshot() if st else None

    def log(self, st, level, msg):
        if st.events >= MAX_EVENTS_PER_JOB and level != "error":
            return
        st.events += 1
        db.x("INSERT INTO events(job_id,ts,level,msg) VALUES(?,?,?,?)", (st.id, time.time(), level, msg))

    # ---------- job
    def _run(self, st, project_id, kind, mids):
        status = "done"
        try:
            if st.cancel.is_set():
                raise _Cancelled()
            db.x("UPDATE jobs SET status='running', started_at=? WHERE id=?", (time.time(), st.id))
            p = db.one("SELECT * FROM projects WHERE id=?", (project_id,))
            settings = settings_of(p)
            src_conn = build(db.one("SELECT * FROM connections WHERE id=?", (p["source_id"],)))
            dst_conn = build(db.one("SELECT * FROM connections WHERE id=?", (p["target_id"],)))
            maps = [m for m in (db.one("SELECT * FROM mappings WHERE id=?", (i,)) for i in mids) if m]
            st.stats["users_total"] = len(maps)
            self.log(st, "info", f"{kind} started for {len(maps)} user(s)")
            with ThreadPoolExecutor(max(1, int(settings["parallel_users"]))) as up:
                for f in [up.submit(self._one, st, kind, p, settings, src_conn, dst_conn, m) for m in maps]:
                    f.result()
            if st.cancel.is_set():
                status = "cancelled"
            elif st.stats["files_failed"] or st.stats["users_failed"]:
                status = "done_with_errors"
        except _Cancelled:
            status = "cancelled"
        except Exception as e:
            status = "failed"
            self.log(st, "error", f"job failed: {e}\n{traceback.format_exc()[-1500:]}")
        finally:
            db.x("UPDATE mappings SET status='cancelled' WHERE status='queued' AND id IN "
                 f"({','.join('?' * len(mids))})", mids)
            db.x("UPDATE jobs SET status=?, finished_at=?, stats=? WHERE id=?",
                 (status, time.time(), json.dumps(st.snapshot()), st.id))
            self.log(st, "info", f"{kind} finished: {status}")
            self.live.pop(st.id, None)

    def _one(self, st, kind, p, settings, src_conn, dst_conn, m):
        if st.cancel.is_set():
            return
        name = m["source_user"]
        with st.lock:
            st.stats["current"].append(name)
        db.x("UPDATE mappings SET status=? WHERE id=?",
             ({"scan": "scanning", "link_live": "linking"}.get(kind, "migrating"), m["id"]))
        src = dst = None
        new_status = "failed"
        try:
            tsecret = crypto.dec(m["target_secret"]) if m.get("target_secret") else None
            if kind == "link_live":
                if not m["target_user"]:
                    raise RuntimeError("no target user mapped")
                dst = dst_conn.target_user(m["target_user"], tsecret)
                self._relink(st, p, dst, dst_conn, m)
                new_status = "linked" if not st.cancel.is_set() else "cancelled"
                self.log(st, "info", f"{name}: Live Photos {new_status}")
                return
            src = src_conn.source_user(name, crypto.dec(m["source_secret"]) if m["source_secret"] else None)
            if kind == "scan":
                self._scan(st, p, settings, src, dst_conn, m)
                new_status = "scanned"
            else:
                if not m["target_user"]:
                    raise RuntimeError("no target user mapped")
                dst = dst_conn.target_user(m["target_user"], tsecret)
                failed = self._migrate(st, p, settings, src, dst, dst_conn, m)
                new_status = "migrated" if not failed else "errors"
            if st.cancel.is_set():
                new_status = "cancelled"
            self.log(st, "info", f"{name}: {new_status}")
        except Exception as e:
            st.add(users_failed=1)
            self.log(st, "error", f"{name}: {e}")
        finally:
            for x in (src, dst):
                try:
                    x and x.close()
                except Exception:
                    pass
            db.x("UPDATE mappings SET status=?, last_run=? WHERE id=?", (new_status, time.time(), m["id"]))
            with st.lock:
                if name in st.stats["current"]:
                    st.stats["current"].remove(name)
            st.add(users_done=1)

    def _root_parts(self, p, dst_conn):
        return [dst_conn.sanitize(s) for s in (p.get("target_folder") or "").split("/") if s.strip()]

    def _ledger(self, mid):
        return {r["path"]: r for r in db.q("SELECT path,size,mtime,status FROM items WHERE mapping_id=?", (mid,))}

    @staticmethod
    def _unchanged(led, e):
        return led and led["status"] == "done" and led["size"] == e.size and abs((led["mtime"] or 0) - e.mtime) < 2

    def _scan(self, st, p, settings, src, dst_conn, m):
        ledger = self._ledger(m["id"])
        root = self._root_parts(p, dst_conn)
        maxsize = int(float(settings.get("max_file_size_gb") or 0) * 1024 ** 3) or dst_conn.max_file_size
        res = {"files": 0, "dirs": 0, "bytes": 0, "new": 0, "changed": 0, "unchanged": 0,
               "pending_bytes": 0, "issues": 0, "largest": 0}
        issues = []
        for e in src.walk():
            if st.cancel.is_set():
                break
            if e.is_dir:
                res["dirs"] += 1
                continue
            res["files"] += 1
            res["bytes"] += e.size
            res["largest"] = max(res["largest"], e.size)
            st.add(files_seen=1, bytes_seen=e.size)
            _, iss = target_path(dst_conn, root, e.path)
            if maxsize and e.size > maxsize:
                iss.append(f"size {e.size} exceeds limit {maxsize}")
            issues += [(m["id"], e.path, i) for i in iss]
            led = ledger.get(e.path)
            if not led or led["status"] != "done":
                res["new"] += 1
                res["pending_bytes"] += e.size
            elif self._unchanged(led, e):
                res["unchanged"] += 1
            else:
                res["changed"] += 1
                res["pending_bytes"] += e.size
        res["issues"] = len(issues)
        res["at"] = time.time()
        db.x("DELETE FROM issues WHERE mapping_id=?", (m["id"],))
        if issues:
            db.many("INSERT INTO issues(mapping_id,path,issue) VALUES(?,?,?)", issues)
        db.x("UPDATE mappings SET scan=? WHERE id=?", (json.dumps(res), m["id"]))

    def _migrate(self, st, p, settings, src, dst, dst_conn, m):
        mid = m["id"]
        ledger = self._ledger(mid)
        root = self._root_parts(p, dst_conn)
        threads = max(1, int(settings["threads"]))
        overwrite = settings.get("conflict", "overwrite") == "overwrite"
        maxsize = int(float(settings.get("max_file_size_gb") or 0) * 1024 ** 3) or dst_conn.max_file_size
        if root:
            dst.ensure_dir(posixpath.join(*root))
        sem = threading.BoundedSemaphore(threads * 4)
        pairs = {}
        with ThreadPoolExecutor(threads, thread_name_prefix=f"m{mid}") as pool:
            for e in src.walk():
                if st.cancel.is_set():
                    break
                tp, _ = target_path(dst_conn, root, e.path)
                if e.is_dir:
                    try:
                        dst.ensure_dir(tp)
                    except Exception as ex:
                        self.log(st, "warn", f"{m['source_user']}: folder {e.path}: {ex}")
                    continue
                st.add(files_seen=1, bytes_seen=e.size)
                if e.pair and live_kind(e.path) == "image":
                    pairs[e.path] = e.pair
                if self._unchanged(ledger.get(e.path), e):
                    st.add(files_unchanged=1)
                    continue
                if maxsize and e.size > maxsize:
                    st.add(files_failed=1)
                    self._item(mid, e, tp, None, None, "failed", None, f"exceeds max file size {maxsize}")
                    continue
                sem.acquire()
                fut = pool.submit(self._xfer, st, m, src, dst, e, tp, overwrite)
                fut.add_done_callback(lambda _f: sem.release())
        if hasattr(dst, "link_live") and not st.cancel.is_set():
            self._link_after_migrate(st, m, dst, pairs)
        row = db.one("SELECT COUNT(*) n FROM items WHERE mapping_id=? AND status='failed'", (mid,))
        return row["n"]

    # ---------- Live Photos
    def _link_pairs(self, st, m, dst, todo):
        """todo: [(image_target_path, video_target_path, image_fileid, video_fileid, on_success)]"""
        for ip, vp, iid, vid, done in todo:
            if st.cancel.is_set():
                return
            try:
                dst.link_live(ip, vp, iid, vid)
                st.add(live_linked=1)
                if done:
                    done()
            except Exception as ex:
                st.add(live_failed=1)
                self.log(st, "error", f"{m['source_user']}: Live Photo {ip}: {ex}")
                if "Nextcloud 28" in str(ex):
                    return

    def _link_after_migrate(self, st, m, dst, explicit):
        """Link pairs the source reported (Immich) plus same-name image/video pairs in one folder."""
        mid = m["id"]
        rows = {r["path"]: r for r in db.q(
            "SELECT path,target_path,target_id,status,live_pair FROM items WHERE mapping_id=? AND status='done'", (mid,))}
        by_target = {r["target_path"]: r["path"] for r in rows.values()}
        named, amb = name_pairs(by_target)
        st.add(live_ambiguous=amb)
        pairs = dict(explicit)
        for ti, tv in named:
            pairs.setdefault(by_target[ti], by_target[tv])
        todo = []
        for ip, vp in pairs.items():
            ri, rv = rows.get(ip), rows.get(vp)
            if not ri or not rv or not ri["target_id"] or not rv["target_id"]:
                continue
            if ri["live_pair"] == vp and rv["live_pair"] == ip:
                st.add(live_already=1)
                continue

            def done(ip=ip, vp=vp):
                db.x("UPDATE items SET live_pair=? WHERE mapping_id=? AND path=?", (vp, mid, ip))
                db.x("UPDATE items SET live_pair=? WHERE mapping_id=? AND path=?", (ip, mid, vp))
            todo.append((ri["target_path"], rv["target_path"], ri["target_id"], rv["target_id"], done))
        if todo:
            self.log(st, "info", f"{m['source_user']}: linking {len(todo)} Live Photo pair(s)")
        self._link_pairs(st, m, dst, todo)

    def _relink(self, st, p, dst, dst_conn, m):
        """Fix files already in Nextcloud: pair same-name HEIC/JPG + MOV/MP4 and tag them."""
        if not hasattr(dst, "walk_files"):
            raise RuntimeError("Live Photo linking is only available for Nextcloud destinations")
        root = posixpath.join(*self._root_parts(p, dst_conn)) if self._root_parts(p, dst_conn) else ""
        files = {}
        for path, fid, linked in dst.walk_files(root):
            if st.cancel.is_set():
                return
            if live_kind(path):
                files[path] = (fid, linked)
                st.add(files_seen=1)
        pairs, amb = name_pairs(files)
        st.add(live_ambiguous=amb)
        todo = []
        for ip, vp in pairs:
            (iid, il), (vid, vl) = files[ip], files[vp]
            if not iid or not vid:
                continue
            if str(il) == str(vid) and str(vl) == str(iid):
                st.add(live_already=1)
                continue
            todo.append((ip, vp, iid, vid, None))
        self.log(st, "info", f"{m['source_user']}: {len(pairs)} Live Photo pair(s) found, {len(todo)} to link"
                             + (f", {amb} ambiguous name group(s) skipped" if amb else ""))
        self._link_pairs(st, m, dst, todo)

    def _xfer(self, st, m, src, dst, e, tp, overwrite):
        err = None
        for attempt in range(3):
            if st.cancel.is_set():
                return
            try:
                with src.open(e.path) as raw:
                    rd = HashingReader(raw)
                    res = dst.put(tp, rd, e.size, e.mtime, overwrite)
                if res.skipped:
                    st.add(files_skipped=1)
                    self._item(m["id"], e, tp, None, res.id, "skipped", None, "exists in target (conflict=skip)")
                    return
                verified = self._verify(res, rd)
                if verified == "mismatch":
                    raise RuntimeError(f"verification failed (sha1 {rd.sha1.hexdigest()}, target {res.sha1 or res.md5 or res.size})")
                st.add(files_done=1, bytes_done=rd.n)
                self._item(m["id"], e, tp, rd.sha1.hexdigest(), res.id, "done", verified, None)
                return
            except Exception as ex:
                err = ex
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
        st.add(files_failed=1)
        self._item(m["id"], e, tp, None, None, "failed", None, str(err)[:500])
        self.log(st, "error", f"{m['source_user']}: {e.path}: {err}")

    @staticmethod
    def _verify(res, rd):
        if res.sha1:
            return "sha1" if res.sha1.lower() == rd.sha1.hexdigest() else "mismatch"
        if res.md5:
            return "md5" if res.md5.lower() == rd.md5.hexdigest() else "mismatch"
        if res.size is not None:
            return "size" if int(res.size) == rd.n else "mismatch"
        return "none"

    @staticmethod
    def _item(mid, e, tp, sha1, tid, status, verified, error):
        db.x("INSERT OR REPLACE INTO items(mapping_id,path,target_path,size,mtime,sha1,target_id,status,verified,"
             "error,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             (mid, e.path, tp, e.size, e.mtime, sha1, tid, status, verified, error, time.time()))


class _Cancelled(Exception):
    pass
