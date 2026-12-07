"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const view = $("#view");
let timers = [];
let KINDS = null;

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtBytes = (n) => { n = Number(n || 0); const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; } return `${n.toFixed(i ? 1 : 0)} ${u[i]}`; };
const fmtNum = (n) => Number(n || 0).toLocaleString();
const fmtTime = (t) => t ? new Date(t * 1000).toLocaleString() : "";
const dur = (a, b) => { if (!a) return ""; const s = Math.max(0, Math.round((b || Date.now() / 1000) - a)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return h ? `${h}h ${m}m` : m ? `${m}m ${s % 60}s` : `${s}s`; };

function toast(msg, bad = false) {
  const d = document.createElement("div"); d.textContent = msg; if (bad) d.className = "bad";
  $("#toast").appendChild(d); setTimeout(() => d.remove(), bad ? 8000 : 3500);
}

async function api(path, opts = {}) {
  const o = { headers: {}, ...opts };
  if (o.body && typeof o.body !== "string") { o.body = JSON.stringify(o.body); o.headers["Content-Type"] = "application/json"; }
  const r = await fetch("/api" + path, o);
  const ct = r.headers.get("content-type") || "";
  const data = ct.includes("json") ? await r.json() : await r.text();
  if (!r.ok) { const m = data && data.detail ? data.detail : data; throw new Error(typeof m === "string" ? m : JSON.stringify(m)); }
  return data;
}
const run = (fn) => async (...a) => { try { await fn(...a); } catch (e) { toast(e.message, true); } };

function statusPill(s) {
  const cls = { migrated: "ok", done: "ok", scanned: "ok", linked: "ok", linking: "run", errors: "warn", done_with_errors: "warn", interrupted: "warn",
    cancelled: "warn", failed: "bad", running: "run", migrating: "run", scanning: "run", queued: "run" }[s] || "";
  return `<span class="pill ${cls}">${esc((s || "new").replaceAll("_", " "))}</span>`;
}

// ---------- modal
function modal(html, onSubmit) {
  const dlg = $("#modal"), form = $("#modal-form");
  form.innerHTML = html;
  form.onsubmit = async (ev) => {
    if (ev.submitter && ev.submitter.value === "cancel") return;
    ev.preventDefault();
    try { await onSubmit(new FormData(form), form); dlg.close(); } catch (e) { toast(e.message, true); }
  };
  dlg.showModal();
  return form;
}

// ---------- router
const routes = {
  projects: viewProjects, project: viewProject, connections: viewConnections, jobs: viewJobs, job: viewJob,
};
async function route() {
  timers.forEach(clearInterval); timers = [];
  if ($("#modal").open) $("#modal").close();
  const [path, query = ""] = location.hash.split("?");
  const [, name = "projects", id] = path.split("/");
  const qp = new URLSearchParams(query);
  if (qp.get("oauth")) { toast(qp.get("msg") || (qp.get("oauth") === "ok" ? "Signed in" : "Sign-in failed"), qp.get("oauth") !== "ok"); history.replaceState(null, "", path); }
  $$("nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === name || (name === "project" && a.dataset.nav === "projects") || (name === "job" && a.dataset.nav === "jobs")));
  if (!KINDS) KINDS = await api("/kinds");
  try { await (routes[name] || viewProjects)(id); } catch (e) { view.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}
window.addEventListener("hashchange", route);
route();

// ---------- connections
function kindOf(k) { return KINDS.find((x) => x.kind === k); }

function fieldHtml(f, cfg, secretsSet) {
  const v = cfg[f.name] ?? f.default ?? "";
  const show = f.show_if ? `data-show-if='${esc(JSON.stringify(f.show_if))}'` : "";
  const help = f.help ? `<div class="help">${esc(f.help)}</div>` : "";
  const ph = f.secret && secretsSet.includes(f.name) ? "•••••• (saved — leave blank to keep)" : "";
  let input;
  if (f.type === "select") input = `<select name="${f.name}">${f.options.map(([val, lab]) => `<option value="${esc(val)}" ${val === v ? "selected" : ""}>${esc(lab)}</option>`).join("")}</select>`;
  else if (f.type === "textarea") input = `<textarea name="${f.name}" placeholder="${esc(ph)}">${f.secret ? "" : esc(v)}</textarea>`;
  else if (f.type === "checkbox") return `<div class="fld" ${show}><label><input type="checkbox" name="${f.name}" style="width:auto" ${v === true || v === "true" ? "checked" : ""}> ${esc(f.label)}</label>${help}</div>`;
  else input = `<input name="${f.name}" type="${f.type === "password" ? "password" : f.type === "number" ? "number" : "text"}" value="${f.secret ? "" : esc(v)}" placeholder="${esc(ph)}" autocomplete="off">`;
  return `<div class="fld" ${show}><label>${esc(f.label)}${f.required ? " *" : ""}</label>${input}${help}</div>`;
}

function applyShowIf(form) {
  $$("[data-show-if]", form).forEach((el) => {
    const cond = JSON.parse(el.dataset.showIf);
    const ok = Object.entries(cond).every(([k, v]) => { const i = form.elements[k]; return i && (Array.isArray(v) ? v.includes(i.value) : i.value === v); });
    el.style.display = ok ? "" : "none";
  });
}

function connectionForm(existing) {
  const kind = existing ? existing.kind : KINDS[0].kind;
  const render = (k) => {
    const def = kindOf(k), cfg = existing ? existing.config : {}, sec = existing ? existing.secrets_set : [];
    return def.fields.map((f) => fieldHtml(f, cfg, sec)).join("");
  };
  const form = modal(`
    <h3>${existing ? "Edit" : "New"} connection</h3>
    <label>Type</label>
    <select name="__kind" ${existing ? "disabled" : ""}>${KINDS.map((k) => `<option value="${k.kind}" ${k.kind === kind ? "selected" : ""}>${esc(k.label)} (${k.roles.join(" / ")})</option>`).join("")}</select>
    <label>Name *</label><input name="__name" required value="${esc(existing ? existing.name : "")}">
    <div id="oauth-hint"></div>
    <div id="kind-fields">${render(kind)}</div>
    <div class="actions"><button value="cancel" formnovalidate>Cancel</button><button class="primary" value="ok">Save</button></div>`,
    async (fd, f) => {
      const k = existing ? existing.kind : fd.get("__kind");
      const cfg = {};
      for (const fl of kindOf(k).fields) {
        if (fl.type === "checkbox") cfg[fl.name] = !!f.elements[fl.name]?.checked;
        else cfg[fl.name] = (fd.get(fl.name) ?? "").toString();
      }
      const body = { name: fd.get("__name"), kind: k, config: cfg };
      const saved = existing ? await api(`/connections/${existing.id}`, { method: "PUT", body }) : await api("/connections", { method: "POST", body });
      toast("Connection saved");
      if (saved.oauth && !saved.oauth.connected_as && k !== "gdrive") { await startSignIn(saved.id); return; }
      route();
    });
  const sel = form.elements["__kind"];
  const hint = async (k) => {
    const el = $("#oauth-hint", form);
    if (!OAUTH_KINDS[k]) { el.innerHTML = ""; return; }
    const info = await api("/oauth/info");
    const app = info.server_apps[OAUTH_KINDS[k].env];
    el.innerHTML = `<div class="help" style="background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px 10px;margin-top:10px">
      Browser sign-in redirect URI (register it on the ${esc(OAUTH_KINDS[k].app)}):<br><span class="mono">${esc(info.redirect_uri)}</span>
      ${app ? `<br>A server-wide ${esc(OAUTH_KINDS[k].app)} is configured, so client ID/secret can stay blank.` : ""}
      ${!info.public_url_set && k === "gdrive" ? "<br>Users open their sign-in links from their own machines: set CM_PUBLIC_URL to an address they can reach." : ""}</div>`;
  };
  hint(kind);
  sel.onchange = () => { $("#kind-fields", form).innerHTML = render(sel.value); applyShowIf(form); hint(sel.value); };
  form.addEventListener("change", () => applyShowIf(form));
  applyShowIf(form);
}

const OAUTH_KINDS = { box: { env: "BOX", app: "Box app" }, onedrive: { env: "MS", app: "Entra app registration (Web platform)" }, gdrive: { env: "GOOGLE", app: "Google OAuth client (Web application)" } };

async function startSignIn(cid) {
  const r = await api(`/connections/${cid}/oauth/start`, { method: "POST" });
  location.href = r.url;
}

async function viewConnections() {
  const conns = await api("/connections");
  view.innerHTML = `
    <div class="row"><div><h1>Connections</h1><div class="sub">Sources and destinations. Secrets are encrypted at rest.</div></div>
      <span class="spacer"></span><button class="primary" id="new">+ New connection</button></div>
    ${conns.length ? `<div class="grid">${conns.map((c) => `
      <div class="card">
        <div class="row"><b>${esc(c.name)}</b><span class="spacer"></span><span class="pill">${esc(c.roles.join(" / "))}</span></div>
        <div class="muted" style="margin:4px 0 12px">${esc(c.label)}${c.config.server_url ? " · " + esc(c.config.server_url) : ""}${c.config.mode ? " · " + esc(c.config.mode) : ""}</div>
        ${c.oauth ? `<div class="row" style="margin-bottom:10px">
          <button class="small ${c.oauth.connected_as ? "" : "primary"}" data-signin="${c.id}">${esc(c.oauth.label)}</button>
          <span class="${c.oauth.connected_as ? "" : "muted"}" style="font-size:12px">${c.oauth.connected_as ? `✓ ${esc(c.oauth.connected_as)}` : "not signed in"}</span>
          ${c.oauth.connected_as ? `<button class="small" data-signout="${c.id}">Sign out</button>` : ""}</div>` : ""}
        ${c.user_signin ? `<div class="help" style="margin-bottom:10px">Users sign in individually: send links from the project page.</div>` : ""}
        <div class="row"><button class="small" data-test="${c.id}">Test</button><button class="small" data-edit="${c.id}">Edit</button>
          <button class="small danger" data-del="${c.id}">Delete</button></div>
        <div class="help" id="test-${c.id}"></div>
      </div>`).join("")}</div>` : `<div class="card empty">No connections yet. Add your Nextcloud/ownCloud source and a destination.</div>`}`;
  $("#new").onclick = () => connectionForm(null);
  $$("[data-edit]").forEach((b) => b.onclick = () => connectionForm(conns.find((c) => c.id == b.dataset.edit)));
  $$("[data-signin]").forEach((b) => b.onclick = run(() => startSignIn(b.dataset.signin)));
  $$("[data-signout]").forEach((b) => b.onclick = run(async () => { if (!confirm("Remove the stored sign-in for this connection?")) return; await api(`/connections/${b.dataset.signout}/oauth/signout`, { method: "POST" }); route(); }));
  $$("[data-del]").forEach((b) => b.onclick = run(async () => { if (!confirm("Delete this connection?")) return; await api(`/connections/${b.dataset.del}`, { method: "DELETE" }); route(); }));
  $$("[data-test]").forEach((b) => b.onclick = run(async () => {
    const out = $(`#test-${b.dataset.test}`); out.textContent = "Testing…"; b.disabled = true;
    try { const r = await api(`/connections/${b.dataset.test}/test`, { method: "POST" }); out.innerHTML = `<span style="color:var(--${r.ok ? "ok" : "bad"})">${esc(r.message)}</span>`; }
    finally { b.disabled = false; }
  }));
}

// ---------- projects
async function viewProjects() {
  const [projects, conns] = await Promise.all([api("/projects"), api("/connections")]);
  view.innerHTML = `
    <div class="row"><div><h1>Projects</h1><div class="sub">A project moves users from one source to one destination.</div></div>
      <span class="spacer"></span><button class="primary" id="new">+ New project</button></div>
    ${projects.length ? `<div class="grid">${projects.map((p) => `
      <a class="card" href="#/project/${p.id}" style="text-decoration:none;color:inherit">
        <b>${esc(p.name)}</b>
        <div class="muted" style="margin:4px 0 10px">${esc(p.source_name)} → ${esc(p.target_name)}</div>
        <div class="row"><span class="pill">${fmtNum(p.users)} users</span><span class="pill ok">${fmtNum(p.migrated)} migrated</span></div>
      </a>`).join("")}</div>` : `<div class="card empty">No projects yet.</div>`}`;
  $("#new").onclick = () => {
    const srcs = conns.filter((c) => c.roles.includes("source")), dsts = conns.filter((c) => c.roles.includes("target"));
    if (!srcs.length || !dsts.length) { toast("Create a source and a destination connection first", true); location.hash = "#/connections"; return; }
    modal(`<h3>New project</h3>
      <label>Name *</label><input name="name" required placeholder="Contoso Nextcloud → Box">
      <label>Source</label><select name="source_id">${srcs.map((c) => `<option value="${c.id}">${esc(c.name)} (${esc(c.label)})</option>`).join("")}</select>
      <label>Destination</label><select name="target_id">${dsts.map((c) => `<option value="${c.id}">${esc(c.name)} (${esc(c.label)})</option>`).join("")}</select>
      <label>Destination folder</label><input name="target_folder" placeholder="e.g. Nextcloud Migration (blank = user's root)">
      <div class="actions"><button value="cancel" formnovalidate>Cancel</button><button class="primary">Create</button></div>`,
      async (fd) => {
        const p = await api("/projects", { method: "POST", body: { name: fd.get("name"), source_id: +fd.get("source_id"), target_id: +fd.get("target_id"), target_folder: fd.get("target_folder") } });
        location.hash = `#/project/${p.id}`;
      });
  };
}

async function viewProject(id) {
  const p = await api(`/projects/${id}`);
  const s = { threads: 4, parallel_users: 2, conflict: "overwrite", max_file_size_gb: 0, ...p.settings };
  let targetUsers = null;
  view.innerHTML = `
    <div class="row"><div><h1>${esc(p.name)}</h1>
      <div class="sub">${esc(p.source.name)} <span class="muted">(${esc(p.source.label)})</span> → ${esc(p.target.name)} <span class="muted">(${esc(p.target.label)})</span>${p.target_folder ? ` · into “${esc(p.target_folder)}”` : ""}</div></div>
      <span class="spacer"></span><button id="settings">Settings</button><a class="btn" href="/api/projects/${id}/report.csv">Report CSV</a></div>
    <div class="stats" id="summary"></div>
    <div class="row" style="margin-bottom:10px">
      <button id="load">Load source users</button><button id="automap">Auto-map</button>
      <button id="import">Import CSV</button><a class="btn" href="/api/projects/${id}/mappings.csv">Export CSV</a>
      ${p.target.user_signin ? `<a class="btn" href="/api/projects/${id}/invites.csv" title="One personal sign-in link per user, to email out">Sign-in links CSV</a>` : ""}
      <span class="spacer"></span>
      <span class="muted" id="selcount"></span>
      ${p.target.live_photos ? `<button id="livelink" title="Pair HEIC/JPG + MOV files already in Nextcloud and tag them as Live Photos, like the iOS app">Link Live Photos</button>` : ""}
      <button id="scan">Scan</button><button class="primary" id="migrate">Migrate</button>
    </div>
    <div class="tablewrap"><table><thead><tr>
      <th><input type="checkbox" id="all" style="width:auto"></th><th>Source user</th><th>Target user</th>
      ${p.source.needs_user_secret ? `<th>${esc(p.source.user_secret_label)}</th>` : ""}${p.target.needs_target_secret ? `<th>${esc(p.target.target_secret_label)}</th>` : ""}${p.target.user_signin ? "<th>Destination sign-in</th>" : ""}<th>Scan</th><th>Migrated</th><th>Status</th><th>Last run</th><th></th>
    </tr></thead><tbody id="rows"></tbody></table></div>
    <datalist id="tusers"></datalist>
    <h2>Recent jobs</h2><div id="jobs"></div>`;

  const selected = () => $$("input[data-sel]:checked").map((c) => +c.dataset.sel);
  const updSel = () => { const n = selected().length; $("#selcount").textContent = n ? `${n} selected` : "all enabled users"; };

  async function refresh() {
    const [maps, jobs] = await Promise.all([api(`/projects/${id}/mappings`), api(`/jobs?project_id=${id}&limit=8`)]);
    const keep = new Set(selected());
    const tot = maps.reduce((a, m) => { a.users++; if (m.target_user) a.mapped++; if (m.status === "migrated") a.migrated++;
      if (m.scan) { a.files += m.scan.files; a.bytes += m.scan.bytes; a.issues += m.scan.issues; }
      a.done += m.done_files; a.doneb += m.done_bytes; a.failed += m.failed_files; return a; },
      { users: 0, mapped: 0, migrated: 0, files: 0, bytes: 0, issues: 0, done: 0, doneb: 0, failed: 0 });
    $("#summary").innerHTML = [["Users", fmtNum(tot.users)], ["Mapped", fmtNum(tot.mapped)], ["Scanned data", fmtBytes(tot.bytes)],
      ["Scan issues", fmtNum(tot.issues)], ["Migrated", `${fmtBytes(tot.doneb)}`], ["Files migrated", fmtNum(tot.done)], ["Failed files", fmtNum(tot.failed)],
      ["Users complete", `${tot.migrated}/${tot.users}`]].map(([k, v]) => `<div class="stat"><span>${k}</span><b>${v}</b></div>`).join("");
    const active = document.activeElement && document.activeElement.closest("#rows") ? document.activeElement.dataset : null;
    if (active && (active.tu || active.sec || active.tsec)) return; // don't clobber typing
    const cols = 9 + (p.source.needs_user_secret ? 1 : 0) + (p.target.needs_target_secret ? 1 : 0) + (p.target.user_signin ? 1 : 0);
    $("#rows").innerHTML = maps.length ? maps.map((m) => `<tr>
      <td><input type="checkbox" data-sel="${m.id}" style="width:auto" ${keep.has(m.id) ? "checked" : ""}></td>
      <td><b>${esc(m.source_user)}</b><div class="muted">${esc(m.source_email || m.source_name || "")}</div></td>
      <td style="min-width:220px"><input list="tusers" data-tu="${m.id}" value="${esc(m.target_label || m.target_user || "")}" data-orig="${esc(m.target_label || m.target_user || "")}" placeholder="unmapped"></td>
      ${p.source.needs_user_secret ? `<td><input type="password" data-sec="${m.id}" placeholder="${m.has_secret ? "•••• saved" : "not set"}" style="min-width:120px"></td>` : ""}
      ${p.target.needs_target_secret ? `<td><input type="password" data-tsec="${m.id}" placeholder="${m.target_connected ? "•••• saved" : "not set"}" style="min-width:120px"></td>` : ""}
      ${p.target.user_signin ? `<td style="white-space:nowrap">${m.target_connected ? `<span class="pill ok">connected</span> <button class="small" data-disc="${m.id}">✕</button>` : `<span class="pill">waiting</span>`}
        ${m.target_user ? `<button class="small" data-invite="${m.id}">Copy link</button>` : ""}</td>` : ""}
      <td>${m.scan ? `${fmtNum(m.scan.files)} files · ${fmtBytes(m.scan.bytes)}<div class="muted">${m.scan.new + m.scan.changed} to copy at scan${m.scan.issues ? ` · <a href="/api/mappings/${m.id}/issues.csv">${m.scan.issues} issues</a>` : ""}</div>` : '<span class="muted">—</span>'}</td>
      <td>${m.done_files ? `${fmtNum(m.done_files)} · ${fmtBytes(m.done_bytes)}` : '<span class="muted">—</span>'}${m.failed_files ? `<div><a href="/api/mappings/${m.id}/items.csv?status=failed" style="color:var(--bad)">${m.failed_files} failed</a></div>` : ""}</td>
      <td>${statusPill(m.status)}</td>
      <td class="muted">${fmtTime(m.last_run)}</td>
      <td><a class="btn small" href="/api/mappings/${m.id}/items.csv">Items</a> <button class="small" data-reset="${m.id}" title="Forget history; next run re-copies everything">Reset</button></td>
    </tr>`).join("") : `<tr><td colspan="${cols}" class="empty">No users yet — click “Load source users” or import a CSV.</td></tr>`;
    $("#jobs").innerHTML = jobsTable(jobs);
    bindRows(); updSel();
  }

  function bindRows() {
    $$("input[data-sel]").forEach((c) => c.onchange = updSel);
    $$("input[data-tu]").forEach((inp) => inp.onchange = run(async () => {
      const v = inp.value.trim();
      let tid = v, label = v;
      const t = targetUsers && targetUsers.find((u) => (u.email || "").toLowerCase() === v.toLowerCase() || String(u.id) === v);
      if (t) { tid = String(t.id); label = t.email || String(t.id); }
      else if (targetUsers && targetUsers.length && v && p.target.kind === "box") { toast(`No Box user matches “${v}”`, true); inp.value = inp.dataset.orig; return; }
      await api(`/mappings/${inp.dataset.tu}`, { method: "PUT", body: { target_user: tid, target_label: label } });
      inp.dataset.orig = label; toast("Mapping saved");
    }));
    $$("input[data-tsec]").forEach((inp) => inp.onchange = run(async () => {
      await api(`/mappings/${inp.dataset.tsec}`, { method: "PUT", body: { target_secret: inp.value } });
      inp.value = ""; inp.placeholder = "•••• saved"; toast("Saved");
    }));
    $$("input[data-sec]").forEach((inp) => inp.onchange = run(async () => {
      await api(`/mappings/${inp.dataset.sec}`, { method: "PUT", body: { source_secret: inp.value } });
      inp.value = ""; inp.placeholder = "•••• saved"; toast("Password saved");
    }));
    $$("[data-invite]").forEach((b) => b.onclick = run(async () => {
      const r = await api(`/mappings/${b.dataset.invite}/invite`, { method: "POST" });
      try { await navigator.clipboard.writeText(r.url); toast(`Sign-in link for ${r.target_user} copied`); }
      catch { prompt(`Sign-in link for ${r.target_user}:`, r.url); }
    }));
    $$("[data-disc]").forEach((b) => b.onclick = run(async () => {
      if (!confirm("Forget this user's destination sign-in?")) return;
      await api(`/mappings/${b.dataset.disc}/disconnect`, { method: "POST" }); refresh();
    }));
    $$("[data-reset]").forEach((b) => b.onclick = run(async () => {
      if (!confirm("Forget migration history for this user? The next run will re-upload everything (as new versions).")) return;
      await api(`/mappings/${b.dataset.reset}/reset`, { method: "POST" }); refresh();
    }));
  }

  $("#all").onchange = (e) => { $$("input[data-sel]").forEach((c) => c.checked = e.target.checked); updSel(); };
  $("#load").onclick = run(async () => { const r = await api(`/projects/${id}/mappings/load`, { method: "POST" }); toast(`Found ${r.found} users, added ${r.added}`); refresh(); });
  $("#automap").onclick = run(async () => {
    const r = await api(`/projects/${id}/mappings/automap`, { method: "POST", body: {} });
    toast(`Matched ${r.matched}, unmatched ${r.unmatched}${r.target_users ? ` (${r.target_users} target users)` : ""}`); refresh();
  });
  $("#import").onclick = () => modal(`<h3>Import mappings</h3>
      <div class="help">CSV columns: <span class="mono">source_user,target_user[,source_password[,target_password]]</span> (source_password = app password / Immich API key; target_password = destination app password, e.g. Nextcloud). Header optional. For Box, target_user is the Box user ID; for Google/OneDrive, the email/UPN.</div>
      <label>CSV file</label><input type="file" name="file" accept=".csv,text/csv">
      <label>…or paste</label><textarea name="csv" placeholder="jdoe,12345678\nasmith,87654321"></textarea>
      <div class="actions"><button value="cancel" formnovalidate>Cancel</button><button class="primary">Import</button></div>`,
    async (fd) => {
      const f = fd.get("file"); const text = f && f.size ? await f.text() : fd.get("csv");
      const r = await api(`/projects/${id}/mappings/import`, { method: "POST", body: { csv: text } }); toast(`Imported ${r.imported} rows`); refresh();
    });
  $("#settings").onclick = () => modal(`<h3>Project settings</h3>
      <label>Name</label><input name="name" value="${esc(p.name)}">
      <label>Destination folder</label><input name="target_folder" value="${esc(p.target_folder)}"><div class="help">Created inside each user's root. Blank = copy straight into the root.</div>
      <label>Transfer threads per user</label><input name="threads" type="number" min="1" max="32" value="${s.threads}">
      <label>Users in parallel</label><input name="parallel_users" type="number" min="1" max="32" value="${s.parallel_users}">
      <div class="help">Total concurrency = threads × users. Box/Google throttle per user and per app; 4×2–4 is a safe start.</div>
      <label>If file already exists in destination</label><select name="conflict">
        <option value="overwrite" ${s.conflict === "overwrite" ? "selected" : ""}>Overwrite (upload as new version)</option>
        <option value="skip" ${s.conflict === "skip" ? "selected" : ""}>Skip</option></select>
      <label>Max file size (GB, 0 = no limit)</label><input name="max_file_size_gb" type="number" min="0" step="0.1" value="${s.max_file_size_gb}">
      <div class="help">Set to your Box plan's upload limit so oversized files are flagged in scans instead of failing.</div>
      <div class="actions"><button value="cancel" formnovalidate>Cancel</button><button class="primary">Save</button></div>`,
    async (fd) => {
      await api(`/projects/${id}`, { method: "PUT", body: { name: fd.get("name"), target_folder: fd.get("target_folder"),
        settings: { threads: +fd.get("threads"), parallel_users: +fd.get("parallel_users"), conflict: fd.get("conflict"), max_file_size_gb: +fd.get("max_file_size_gb") } } });
      toast("Settings saved"); route();
    });
  const start = (kind) => run(async () => {
    const ids = selected();
    if (kind === "migrate" && !confirm(`Start migration for ${ids.length || "all enabled"} user(s)?`)) return;
    const r = await api(`/projects/${id}/jobs`, { method: "POST", body: { kind, mapping_ids: ids } });
    toast(`${{ scan: "Scan", migrate: "Migration", link_live: "Live Photo linking" }[kind]} job #${r.job_id} started`); refresh();
  });
  $("#scan").onclick = start("scan");
  if ($("#livelink")) $("#livelink").onclick = start("link_live");
  $("#migrate").onclick = start("migrate");

  await refresh();
  timers.push(setInterval(() => refresh().catch(() => {}), 4000));
  api(`/connections/${p.target_id}/users`).then((u) => {
    targetUsers = u;
    $("#tusers").innerHTML = u.map((x) => `<option value="${esc(x.email || x.id)}">${esc(x.name || "")}</option>`).join("");
  }).catch(() => { targetUsers = []; });
}

// ---------- jobs
function progress(st) {
  const pct = st.bytes_seen ? Math.min(100, 100 * ((st.bytes_done || 0) + 0) / st.bytes_seen) : 0;
  return { pct, users: `${st.users_done || 0}/${st.users_total || 0}` };
}
function jobsTable(jobs) {
  if (!jobs.length) return `<div class="card empty">No jobs yet.</div>`;
  return `<table><thead><tr><th>#</th><th>Project</th><th>Type</th><th>Status</th><th>Users</th><th>Files</th><th>Data</th><th>Duration</th><th>Started</th></tr></thead><tbody>
  ${jobs.map((j) => { const st = j.stats || {}; return `<tr>
    <td><a href="#/job/${j.id}">#${j.id}</a></td><td>${esc(j.project_name)}</td><td>${esc(j.kind)}</td><td>${statusPill(j.status)}</td>
    <td>${progress(st).users}</td>
    <td>${j.kind === "link_live" ? `${fmtNum(st.live_linked)} linked · ${fmtNum(st.live_already)} already${st.live_failed ? ` · <span style="color:var(--bad)">${fmtNum(st.live_failed)} failed</span>` : ""}` : j.kind === "scan" ? fmtNum(st.files_seen) + " scanned" : `${fmtNum(st.files_done)} copied · ${fmtNum(st.files_unchanged)} unchanged${st.files_failed ? ` · <span style="color:var(--bad)">${fmtNum(st.files_failed)} failed</span>` : ""}`}</td>
    <td>${j.kind === "link_live" ? "—" : j.kind === "scan" ? fmtBytes(st.bytes_seen) : fmtBytes(st.bytes_done)}</td>
    <td>${dur(j.started_at, j.finished_at)}</td><td class="muted">${fmtTime(j.created_at)}</td></tr>`; }).join("")}</tbody></table>`;
}

async function viewJobs() {
  const draw = async () => { const jobs = await api("/jobs"); $("#jt").innerHTML = jobsTable(jobs); };
  view.innerHTML = `<h1>Jobs</h1><div class="sub">Scans and migrations across all projects.</div><div id="jt"></div>`;
  await draw();
  timers.push(setInterval(() => draw().catch(() => {}), 3000));
}

async function viewJob(id) {
  let after = 0, lastBytes = null, lastT = null;
  view.innerHTML = `<div class="row"><div><h1>Job #${esc(id)}</h1><div class="sub" id="jsub"></div></div><span class="spacer"></span>
    <button class="danger" id="cancel">Cancel job</button></div>
    <div class="bar" style="height:12px"><i id="jbar" style="width:0"></i></div>
    <div class="stats" id="jstats"></div><h2>Log</h2><div class="log" id="jlog"></div>`;
  $("#cancel").onclick = run(async () => { if (!confirm("Cancel this job? In-flight files finish or stop; rerun later to resume.")) return; await api(`/jobs/${id}/cancel`, { method: "POST" }); toast("Cancelling…"); });
  const draw = async () => {
    const j = await api(`/jobs/${id}?after=${after}`); const st = j.stats || {};
    $("#jsub").innerHTML = `${esc(j.project_name)} · ${esc(j.kind)} · ${statusPill(j.status)} · ${dur(j.started_at, j.finished_at)} <a href="#/project/${j.project_id}">open project</a>`;
    const live = ["queued", "running"].includes(j.status);
    $("#cancel").style.display = live ? "" : "none";
    const now = Date.now() / 1000;
    let rate = "";
    if (live && lastBytes !== null && now > lastT) rate = fmtBytes(((st.bytes_done || 0) - lastBytes) / (now - lastT)) + "/s";
    lastBytes = st.bytes_done || 0; lastT = now;
    $("#jbar").style.width = (!live ? 100 : j.kind === "scan" ? 50 : progress(st).pct) + "%";
    const lp = [["Live Photos linked", fmtNum(st.live_linked)], ["Already linked", fmtNum(st.live_already)],
      ["Ambiguous names", fmtNum(st.live_ambiguous)], ["Link failures", fmtNum(st.live_failed)]];
    const cells = j.kind === "link_live"
      ? [["Users", progress(st).users], ["Photo/video files", fmtNum(st.files_seen)], ...lp, ["Working on", esc((st.current || []).join(", ") || "—")]]
      : j.kind === "scan"
      ? [["Users", progress(st).users], ["Files found", fmtNum(st.files_seen)], ["Data found", fmtBytes(st.bytes_seen)], ["Working on", esc((st.current || []).join(", ") || "—")]]
      : [["Users", progress(st).users], ["Copied", `${fmtNum(st.files_done)} · ${fmtBytes(st.bytes_done)}`], ["Unchanged (delta)", fmtNum(st.files_unchanged)],
         ["Skipped", fmtNum(st.files_skipped)], ["Failed", fmtNum(st.files_failed)], ["Seen so far", `${fmtNum(st.files_seen)} · ${fmtBytes(st.bytes_seen)}`],
         ["Throughput", rate || "—"], ...((st.live_linked || st.live_already || st.live_failed) ? lp.slice(0, 2).concat([lp[3]]) : []),
         ["Working on", esc((st.current || []).join(", ") || "—")]];
    $("#jstats").innerHTML = cells.map(([k, v]) => `<div class="stat"><span>${k}</span><b style="font-size:16px">${v}</b></div>`).join("");
    const log = $("#jlog");
    for (const e of j.events) { const d = document.createElement("div"); d.className = e.level; d.textContent = `${new Date(e.ts * 1000).toLocaleTimeString()}  ${e.level.toUpperCase().padEnd(5)} ${e.msg}`; log.appendChild(d); after = e.id; }
    if (j.events.length) log.scrollTop = log.scrollHeight;
  };
  await draw();
  timers.push(setInterval(() => draw().catch(() => {}), 2000));
}
