"""Browser sign-in plumbing: one-time state values and redirect URI handling."""
import html
import os
import secrets
import threading
import time

STATE_TTL = 15 * 60
_states = {}
_lock = threading.Lock()


def public_base(request) -> str:
    """External base URL. Set CM_PUBLIC_URL when running behind a reverse proxy or when
    end users open per-user sign-in links from other machines."""
    return (os.environ.get("CM_PUBLIC_URL") or str(request.base_url)).rstrip("/")


def redirect_uri(request) -> str:
    return public_base(request) + "/oauth/callback"


def new_state(**data) -> str:
    s = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        for k in [k for k, v in _states.items() if v["t"] < now - STATE_TTL]:
            del _states[k]
        _states[s] = {**data, "t": now}
    return s


def pop_state(s: str):
    with _lock:
        d = _states.pop(s or "", None)
    if d and d["t"] >= time.time() - STATE_TTL:
        return d
    return None


def page(title: str, body: str, ok: bool = True) -> str:
    color = "#1f8a4c" if ok else "#c0392b"
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f6f7f9;
color:#1b1f24;display:grid;place-items:center;min-height:100vh;margin:0}}.c{{background:#fff;border:1px solid #e3e6ea;border-radius:10px;
padding:32px 36px;max-width:460px;text-align:center}}h1{{font-size:20px;color:{color};margin:0 0 10px}}p{{color:#4a525c;line-height:1.5}}</style>
</head><body><div class="c"><h1>{html.escape(title)}</h1><p>{html.escape(body)}</p></div></body></html>"""
