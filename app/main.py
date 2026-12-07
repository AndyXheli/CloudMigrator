"""CloudMigrator web API + UI."""
import csv
import io
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

from . import crypto, db, net, oauth
from .connectors import REGISTRY, build, kinds
from .connectors.base import ConnectorError
from .engine import Runner

STATIC = Path(__file__).parent / "static"
runner = Runner(int(os.environ.get("CM_MAX_JOBS", "2")))
security = HTTPBasic()


def auth(creds: HTTPBasicCredentials = Depends(security)):
    user = os.environ.get("ADMIN_USER", "admin")
    pw = os.environ.get("ADMIN_PASSWORD")
    if not pw:
        raise HTTPException(500, "ADMIN_PASSWORD is not set")
    if not (secrets.compare_digest(creds.username.encode(), user.encode())
            and secrets.compare_digest(creds.password.encode(), pw.encode())):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": 'Basic realm="CloudMigrator"'})


app = FastAPI(title="CloudMigrator", docs_url=None, redoc_url=None)
api = APIRouter(prefix="/api", dependencies=[Depends(auth)])


@app.on_event("startup")
def _startup():
    crypto.enc({})   # fail fast if SECRET_KEY missing
    db.init()
    runner.recover()


def _err(e: Exception):
    raise HTTPException(400, str(e)[:1000])


# ---------------- helpers
def _conn_row(cid):
    r = db.one("SELECT * FROM connections WHERE id=?", (cid,))
    if not r:
        raise HTTPException(404, "connection not found")
    return r


def _public_conn(r):
    cls = REGISTRY.get(r["kind"])
    cfg = crypto.dec(r["config"]) or {}
    fields = cls.FIELDS if cls else []
    secret_names = {f["name"] for f in fields if f.get("secret")}
    plain_names = {f["name"] for f in fields if not f.get("secret")}
    inst = cls(cfg) if cls else None
    return {"id": r["id"], "name": r["name"], "kind": r["kind"],
            "label": cls.label if cls else r["kind"], "roles": list(cls.roles) if cls else [],
            "needs_user_secret": bool(inst and inst.needs_user_secret()),
            "needs_target_secret": bool(inst and inst.needs_target_secret()),
            "user_secret_label": cls.user_secret_label if cls else "",
            "target_secret_label": cls.target_secret_label if cls else "",
            "live_photos": r["kind"] == "nextcloud",
            "user_signin": bool(inst and inst.user_signin()),
            "oauth": inst.oauth_info() if inst else None,
            "config": {k: v for k, v in cfg.items() if k in plain_names},
            "secrets_set": sorted(k for k in secret_names if cfg.get(k))}


def _project(pid):
    p = db.one("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        raise HTTPException(404, "project not found")
    return p


def _csv(rows, header, filename):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ---------------- connectors
@api.get("/kinds")
def get_kinds():
    return kinds()


@api.get("/connections")
def list_connections():
    return [_public_conn(r) for r in db.q("SELECT * FROM connections ORDER BY name")]


@api.post("/connections")
def create_connection(body: dict = Body(...)):
    if body.get("kind") not in REGISTRY:
        raise HTTPException(400, "unknown kind")
    cid = db.x("INSERT INTO connections(name,kind,config,created_at) VALUES(?,?,?,?)",
               (body.get("name") or body["kind"], body["kind"], crypto.enc(body.get("config") or {}), time.time()))
    return _public_conn(_conn_row(cid))


@api.put("/connections/{cid}")
def update_connection(cid: int, body: dict = Body(...)):
    r = _conn_row(cid)
    cls = REGISTRY[r["kind"]]
    old = crypto.dec(r["config"]) or {}
    new = dict(body.get("config") or {})
    for f in cls.FIELDS:
        if f.get("secret") and not new.get(f["name"]) and old.get(f["name"]):
            new[f["name"]] = old[f["name"]]
    field_names = {f["name"] for f in cls.FIELDS}
    for k, v in old.items():           # keep sign-in state (refresh tokens etc.)
        if k not in field_names and k not in new:
            new[k] = v
    db.x("UPDATE connections SET name=?, config=? WHERE id=?", (body.get("name") or r["name"], crypto.enc(new), cid))
    net.drop_shared(("conn", cid))
    return _public_conn(_conn_row(cid))


@api.delete("/connections/{cid}")
def delete_connection(cid: int):
    if db.one("SELECT id FROM projects WHERE source_id=? OR target_id=?", (cid, cid)):
        raise HTTPException(400, "connection is used by a project")
    db.x("DELETE FROM connections WHERE id=?", (cid,))
    return {"ok": True}


@api.post("/connections/{cid}/test")
def test_connection(cid: int):
    try:
        return {"ok": True, "message": build(_conn_row(cid)).test()}
    except Exception as e:
        return {"ok": False, "message": str(e)[:1000]}


@api.get("/oauth/info")
def oauth_info(request: Request):
    return {"redirect_uri": oauth.redirect_uri(request), "public_url_set": bool(os.environ.get("CM_PUBLIC_URL")),
            "server_apps": {k: bool(os.environ.get(f"CM_{k}_CLIENT_ID") and os.environ.get(f"CM_{k}_CLIENT_SECRET"))
                            for k in ("BOX", "MS", "GOOGLE")}}


@api.post("/connections/{cid}/oauth/start")
def oauth_start(cid: int, request: Request):
    row = _conn_row(cid)
    c = build(row)
    if not c.oauth_label():
        raise HTTPException(400, "this connection has no browser sign-in in its current mode")
    rd = oauth.redirect_uri(request)
    try:
        return {"url": c.oauth_start(rd, oauth.new_state(kind="conn", conn_id=cid, redirect_uri=rd))}
    except Exception as e:
        _err(e)


@api.post("/connections/{cid}/oauth/signout")
def oauth_signout(cid: int):
    row = _conn_row(cid)
    cfg = crypto.dec(row["config"]) or {}
    for k in REGISTRY[row["kind"]].STATE_KEYS:
        cfg.pop(k, None)
    db.x("UPDATE connections SET config=? WHERE id=?", (crypto.enc(cfg), cid))
    net.drop_shared(("conn", cid))
    return {"ok": True}


@api.get("/connections/{cid}/users")
def connection_users(cid: int):
    try:
        return build(_conn_row(cid)).list_users()
    except Exception as e:
        _err(e)


# ---------------- projects
@api.get("/projects")
def list_projects():
    rows = db.q("""SELECT p.*, s.name source_name, s.kind source_kind, t.name target_name, t.kind target_kind,
                   (SELECT COUNT(*) FROM mappings m WHERE m.project_id=p.id) users,
                   (SELECT COUNT(*) FROM mappings m WHERE m.project_id=p.id AND m.status='migrated') migrated
                   FROM projects p JOIN connections s ON s.id=p.source_id JOIN connections t ON t.id=p.target_id
                   ORDER BY p.id DESC""")
    for r in rows:
        r["settings"] = json.loads(r["settings"] or "{}")
    return rows


@api.post("/projects")
def create_project(body: dict = Body(...)):
    src, dst = _conn_row(body["source_id"]), _conn_row(body["target_id"])
    if "source" not in REGISTRY[src["kind"]].roles or "target" not in REGISTRY[dst["kind"]].roles:
        raise HTTPException(400, "invalid source/target combination")
    pid = db.x("INSERT INTO projects(name,source_id,target_id,target_folder,settings,created_at) VALUES(?,?,?,?,?,?)",
               (body.get("name") or "Migration", src["id"], dst["id"], body.get("target_folder", ""),
                json.dumps(body.get("settings") or {}), time.time()))
    return get_project(pid)


@api.get("/projects/{pid}")
def get_project(pid: int):
    p = _project(pid)
    p["settings"] = json.loads(p["settings"] or "{}")
    p["source"] = _public_conn(_conn_row(p["source_id"]))
    p["target"] = _public_conn(_conn_row(p["target_id"]))
    return p


@api.put("/projects/{pid}")
def update_project(pid: int, body: dict = Body(...)):
    p = _project(pid)
    settings = json.loads(p["settings"] or "{}")
    settings.update(body.get("settings") or {})
    db.x("UPDATE projects SET name=?, target_folder=?, settings=? WHERE id=?",
         (body.get("name", p["name"]), body.get("target_folder", p["target_folder"]), json.dumps(settings), pid))
    return get_project(pid)


@api.delete("/projects/{pid}")
def delete_project(pid: int):
    if any(runner.live.get(j["id"]) for j in db.q("SELECT id FROM jobs WHERE project_id=?", (pid,))):
        raise HTTPException(400, "project has running jobs")
    db.x("DELETE FROM projects WHERE id=?", (pid,))
    return {"ok": True}


# ---------------- mappings
def _public_mapping(m):
    m = dict(m)
    m["has_secret"] = bool(m.pop("source_secret", None))
    m["target_connected"] = bool(m.pop("target_secret", None))
    m.pop("invite_token", None)
    m["scan"] = json.loads(m["scan"]) if m.get("scan") else None
    return m


@api.get("/projects/{pid}/mappings")
def list_mappings(pid: int):
    rows = db.q("""SELECT m.*,
        (SELECT COUNT(*) FROM items i WHERE i.mapping_id=m.id AND i.status='done') done_files,
        (SELECT COALESCE(SUM(size),0) FROM items i WHERE i.mapping_id=m.id AND i.status='done') done_bytes,
        (SELECT COUNT(*) FROM items i WHERE i.mapping_id=m.id AND i.status='failed') failed_files
        FROM mappings m WHERE project_id=? ORDER BY source_user""", (pid,))
    return [_public_mapping(r) for r in rows]


@api.post("/projects/{pid}/mappings/load")
def load_users(pid: int):
    p = _project(pid)
    try:
        users = build(_conn_row(p["source_id"])).list_users()
    except Exception as e:
        _err(e)
    added = 0
    for u in users:
        if not db.one("SELECT id FROM mappings WHERE project_id=? AND source_user=?", (pid, u["id"])):
            db.x("INSERT INTO mappings(project_id,source_user,source_email,source_name) VALUES(?,?,?,?)",
                 (pid, u["id"], u.get("email"), u.get("name")))
            added += 1
        else:
            db.x("UPDATE mappings SET source_email=COALESCE(?,source_email), source_name=COALESCE(?,source_name) "
                 "WHERE project_id=? AND source_user=?", (u.get("email"), u.get("name"), pid, u["id"]))
    return {"found": len(users), "added": added}


@api.post("/projects/{pid}/mappings/automap")
def automap(pid: int, body: dict = Body(default={})):
    p = _project(pid)
    src_cfg = crypto.dec(_conn_row(p["source_id"])["config"]) or {}
    domain = (body.get("email_domain") or src_cfg.get("email_domain") or "").lstrip("@")
    dst_row = _conn_row(p["target_id"])
    try:
        targets = build(dst_row).list_users()
    except Exception as e:
        _err(e)
    by_email = {}
    for t in targets:
        for k in (t.get("email"), t.get("id")):
            if k:
                by_email[str(k).lower()] = t
    matched = unmatched = 0
    for m in db.q("SELECT * FROM mappings WHERE project_id=?", (pid,)):
        if m["target_user"] and not body.get("overwrite"):
            continue
        email = m["source_email"] or (m["source_user"] if "@" in m["source_user"] else
                                      (f"{m['source_user']}@{domain}" if domain else None))
        if dst_row["kind"] == "local":
            tid, label = m["source_user"], m["source_user"]
        elif targets:
            t = by_email.get((email or "").lower())
            tid, label = (t["id"], t.get("email")) if t else (None, None)
        else:
            tid, label = email, email
        if tid:
            db.x("UPDATE mappings SET target_user=?, target_label=? WHERE id=?", (tid, label, m["id"]))
            matched += 1
        else:
            unmatched += 1
    return {"matched": matched, "unmatched": unmatched, "target_users": len(targets)}


@api.put("/mappings/{mid}")
def update_mapping(mid: int, body: dict = Body(...)):
    m = db.one("SELECT * FROM mappings WHERE id=?", (mid,))
    if not m:
        raise HTTPException(404)
    if "target_user" in body:
        db.x("UPDATE mappings SET target_user=?, target_label=? WHERE id=?",
             (body["target_user"] or None, body.get("target_label") or body["target_user"] or None, mid))
    if "enabled" in body:
        db.x("UPDATE mappings SET enabled=? WHERE id=?", (1 if body["enabled"] else 0, mid))
    if "source_secret" in body:
        db.x("UPDATE mappings SET source_secret=? WHERE id=?",
             (crypto.enc(body["source_secret"]) if body["source_secret"] else None, mid))
    if "target_secret" in body:
        db.x("UPDATE mappings SET target_secret=? WHERE id=?",
             (crypto.enc(body["target_secret"]) if body["target_secret"] else None, mid))
    return _public_mapping(db.one("SELECT * FROM mappings WHERE id=?", (mid,)))


@api.delete("/mappings/{mid}")
def delete_mapping(mid: int):
    db.x("DELETE FROM mappings WHERE id=?", (mid,))
    return {"ok": True}


@api.post("/mappings/{mid}/reset")
def reset_mapping(mid: int):
    """Forget migration history so the next run re-copies everything."""
    db.x("DELETE FROM items WHERE mapping_id=?", (mid,))
    db.x("UPDATE mappings SET status='new' WHERE id=?", (mid,))
    return {"ok": True}


@api.post("/projects/{pid}/mappings/import")
def import_csv(pid: int, body: dict = Body(...)):
    """CSV columns: source_user,target_user[,source_password[,target_password]]  (header row optional)."""
    _project(pid)
    rows = list(csv.reader(io.StringIO(body.get("csv") or "")))
    if rows and rows[0] and rows[0][0].strip().lower() == "source_user":
        rows = rows[1:]
    n = 0
    for r in rows:
        if not r or not r[0].strip():
            continue
        su = r[0].strip()
        tu = r[1].strip() if len(r) > 1 and r[1].strip() else None
        sec = r[2] if len(r) > 2 and r[2] else None
        tsec = r[3] if len(r) > 3 and r[3] else None
        existing = db.one("SELECT id FROM mappings WHERE project_id=? AND source_user=?", (pid, su))
        if existing:
            db.x("UPDATE mappings SET target_user=COALESCE(?,target_user), target_label=COALESCE(?,target_label) "
                 "WHERE id=?", (tu, tu, existing["id"]))
            mid = existing["id"]
        else:
            mid = db.x("INSERT INTO mappings(project_id,source_user,target_user,target_label) VALUES(?,?,?,?)",
                       (pid, su, tu, tu))
        if sec:
            db.x("UPDATE mappings SET source_secret=? WHERE id=?", (crypto.enc(sec), mid))
        if tsec:
            db.x("UPDATE mappings SET target_secret=? WHERE id=?", (crypto.enc(tsec), mid))
        n += 1
    return {"imported": n}


@api.get("/projects/{pid}/mappings.csv")
def export_csv(pid: int):
    rows = db.q("SELECT source_user, target_user, source_email, target_label FROM mappings WHERE project_id=? "
                "ORDER BY source_user", (pid,))
    return _csv([[r["source_user"], r["target_user"] or "", "", "", r["source_email"] or "", r["target_label"] or ""]
                 for r in rows], ["source_user", "target_user", "source_password", "target_password", "source_email",
                                  "target_label"],
                f"mappings-{pid}.csv")


def _invite_url(request, m):
    tok = m.get("invite_token")
    if not tok:
        tok = secrets.token_urlsafe(24)
        db.x("UPDATE mappings SET invite_token=? WHERE id=?", (tok, m["id"]))
    return f"{oauth.public_base(request)}/oauth/invite/{tok}"


@api.post("/mappings/{mid}/invite")
def mapping_invite(mid: int, request: Request):
    m = db.one("SELECT * FROM mappings WHERE id=?", (mid,))
    if not m:
        raise HTTPException(404)
    if not m["target_user"]:
        raise HTTPException(400, "map a target user first")
    return {"url": _invite_url(request, m), "target_user": m["target_user"]}


@api.post("/mappings/{mid}/disconnect")
def mapping_disconnect(mid: int):
    db.x("UPDATE mappings SET target_secret=NULL WHERE id=?", (mid,))
    return {"ok": True}


@api.get("/projects/{pid}/invites.csv")
def invites_csv(pid: int, request: Request):
    rows = []
    for m in db.q("SELECT * FROM mappings WHERE project_id=? AND target_user IS NOT NULL ORDER BY source_user", (pid,)):
        rows.append([m["source_user"], m["target_user"], "yes" if m["target_secret"] else "no", _invite_url(request, m)])
    return _csv(rows, ["source_user", "target_user", "connected", "sign_in_link"], f"sign-in-links-{pid}.csv")


# ---------------- jobs
@api.post("/projects/{pid}/jobs")
def start_job(pid: int, body: dict = Body(...)):
    _project(pid)
    kind = body.get("kind")
    if kind not in ("scan", "migrate", "link_live"):
        raise HTTPException(400, "kind must be scan, migrate or link_live")
    ids = body.get("mapping_ids") or [m["id"] for m in db.q(
        "SELECT id FROM mappings WHERE project_id=? AND enabled=1", (pid,))]
    rows = [db.one("SELECT * FROM mappings WHERE id=? AND project_id=?", (i, pid)) for i in ids]
    rows = [r for r in rows if r]
    busy = [r["source_user"] for r in rows if r["status"] in ("queued", "scanning", "migrating", "linking")]
    if busy:
        raise HTTPException(400, f"already queued/running: {', '.join(busy[:10])}")
    if kind in ("migrate", "link_live"):
        missing = [r["source_user"] for r in rows if not r["target_user"]]
        if missing:
            raise HTTPException(400, f"no target user mapped for: {', '.join(missing[:10])}")
        p = _project(pid)
        tconn = build(_conn_row(p["target_id"]))
        if kind == "link_live" and _conn_row(p["target_id"])["kind"] != "nextcloud":
            raise HTTPException(400, "Live Photo linking needs a Nextcloud destination")
        if tconn.needs_target_secret():
            nopw = [r["target_user"] for r in rows if not r.get("target_secret")]
            if nopw:
                raise HTTPException(400, f"{tconn.target_secret_label} not set for: {', '.join(nopw[:10])}"
                                         f"{' …' if len(nopw) > 10 else ''}")
        if tconn.user_signin():
            pending = [r["target_user"] for r in rows if not r.get("target_secret")]
            if pending:
                raise HTTPException(400, f"not signed in to the destination yet: {', '.join(pending[:10])}"
                                         f"{' …' if len(pending) > 10 else ''}. Send them their sign-in links.")
    if not rows:
        raise HTTPException(400, "no users selected")
    return {"job_id": runner.submit(pid, kind, [r["id"] for r in rows])}


def _job_out(j):
    j = dict(j)
    live = runner.stats(j["id"])
    j["stats"] = live if live is not None else json.loads(j["stats"] or "{}")
    j["mapping_ids"] = json.loads(j["mapping_ids"] or "[]")
    return j


@api.get("/jobs")
def list_jobs(project_id: int = None, limit: int = 100):
    sql = "SELECT j.*, p.name project_name FROM jobs j JOIN projects p ON p.id=j.project_id"
    args = ()
    if project_id:
        sql += " WHERE j.project_id=?"
        args = (project_id,)
    return [_job_out(j) for j in db.q(sql + " ORDER BY j.id DESC LIMIT ?", args + (limit,))]


@api.get("/jobs/{jid}")
def get_job(jid: int, after: int = 0):
    j = db.one("SELECT j.*, p.name project_name FROM jobs j JOIN projects p ON p.id=j.project_id WHERE j.id=?", (jid,))
    if not j:
        raise HTTPException(404)
    out = _job_out(j)
    out["events"] = db.q("SELECT id,ts,level,msg FROM events WHERE job_id=? AND id>? ORDER BY id LIMIT 500",
                         (jid, after))
    return out


@api.post("/jobs/{jid}/cancel")
def cancel_job(jid: int):
    return {"ok": runner.cancel(jid)}


# ---------------- reports
@api.get("/mappings/{mid}/items.csv")
def items_csv(mid: int, status: str = None):
    sql = "SELECT path,target_path,size,mtime,sha1,target_id,status,verified,error,updated_at FROM items WHERE mapping_id=?"
    args = [mid]
    if status:
        sql += " AND status=?"
        args.append(status)
    rows = db.q(sql + " ORDER BY path", args)
    return _csv([list(r.values()) for r in rows],
                ["path", "target_path", "size", "mtime", "sha1", "target_id", "status", "verified", "error",
                 "updated_at"], f"items-{mid}.csv")


@api.get("/mappings/{mid}/issues.csv")
def issues_csv(mid: int):
    rows = db.q("SELECT path, issue FROM issues WHERE mapping_id=? ORDER BY path", (mid,))
    return _csv([[r["path"], r["issue"]] for r in rows], ["path", "issue"], f"issues-{mid}.csv")


@api.get("/projects/{pid}/report.csv")
def project_report(pid: int):
    out = []
    for m in list_mappings(pid):
        s = m["scan"] or {}
        out.append([m["source_user"], m["source_email"] or "", m["target_label"] or m["target_user"] or "",
                    m["status"], s.get("files", ""), s.get("bytes", ""), s.get("issues", ""),
                    m["done_files"], m["done_bytes"], m["failed_files"],
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(m["last_run"])) if m["last_run"] else ""])
    return _csv(out, ["source_user", "source_email", "target", "status", "scan_files", "scan_bytes", "scan_issues",
                      "migrated_files", "migrated_bytes", "failed_files", "last_run"], f"report-{pid}.csv")


app.include_router(api)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", dependencies=[Depends(auth)])
def index():
    return FileResponse(STATIC / "index.html")


# ---------------- public sign-in routes (protected by one-time state / unguessable invite token)
@app.get("/oauth/callback")
def oauth_callback(request: Request):
    params = dict(request.query_params)
    st = oauth.pop_state(params.get("state"))
    if not st:
        return HTMLResponse(oauth.page("Sign-in link expired", "Start the sign-in again.", ok=False), 400)
    rd = st["redirect_uri"]
    if st["kind"] == "conn":
        try:
            msg = build(_conn_row(st["conn_id"])).oauth_finish(params, rd)
            res = "ok"
        except Exception as e:
            msg, res = str(e)[:500], "error"
        return RedirectResponse(f"/#/connections?oauth={res}&msg={quote(msg)}", 303)
    m = db.one("SELECT * FROM mappings WHERE id=?", (st["mapping_id"],))
    if not m:
        return HTMLResponse(oauth.page("Link no longer valid", "Ask your administrator for a new link.", False), 400)
    p = _project(m["project_id"])
    try:
        msg, secret = build(_conn_row(p["target_id"])).oauth_finish(params, rd, mapping=m)
    except Exception as e:
        return HTMLResponse(oauth.page("Couldn't connect your account", str(e)[:500], False), 400)
    db.x("UPDATE mappings SET target_secret=? WHERE id=?", (crypto.enc(secret), m["id"]))
    return HTMLResponse(oauth.page("You're all set",
                                   f"{msg}. Your files will be copied into your account. You can close this tab."))


@app.get("/oauth/invite/{token}")
def oauth_invite(token: str, request: Request):
    m = db.one("SELECT * FROM mappings WHERE invite_token=?", (token,)) if len(token) >= 20 else None
    if not m or not m["target_user"]:
        return HTMLResponse(oauth.page("Link not valid", "Ask your administrator for a new link.", False), 404)
    p = _project(m["project_id"])
    c = build(_conn_row(p["target_id"]))
    if not c.user_signin():
        return HTMLResponse(oauth.page("Nothing to do", "This migration doesn't need you to sign in.", True))
    rd = oauth.redirect_uri(request)
    try:
        url = c.oauth_start(rd, oauth.new_state(kind="mapping", mapping_id=m["id"], redirect_uri=rd), mapping=m)
    except ConnectorError as e:
        return HTMLResponse(oauth.page("Sign-in unavailable", str(e), False), 500)
    return RedirectResponse(url, 303)


@app.get("/healthz")
def health():
    return {"ok": True}
