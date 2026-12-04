"""HTTP helpers: retrying requests (429/5xx/Retry-After/transport errors) and token caching."""
import random
import threading
import time

import httpx

RETRY_STATUS = {429, 500, 502, 503, 504}


class HTTPFail(Exception):
    def __init__(self, r: httpx.Response, ctx: str = ""):
        self.status = r.status_code
        self.response = r
        body = r.text[:400] if r.content else ""
        super().__init__(f"{ctx + ': ' if ctx else ''}HTTP {r.status_code} {body}".strip())


def client(**kw) -> httpx.Client:
    kw.setdefault("timeout", httpx.Timeout(120, connect=30))
    kw.setdefault("follow_redirects", True)
    return httpx.Client(**kw)


def _rate_limited_403(r: httpx.Response) -> bool:
    return r.status_code == 403 and (b"ateLimitExceeded" in r.content or b"activityRateLimit" in r.content)


def call(c: httpx.Client, method: str, url: str, retries: int = 7, **kw) -> httpx.Response:
    """Send a request, retrying throttling, server errors and network failures.

    Request bodies must be bytes/str/json/data (re-sendable), never a stream.
    Returns the final response; callers check the status with need().
    """
    delay = 1.0
    r = None
    for i in range(retries + 1):
        try:
            r = c.request(method, url, **kw)
        except httpx.TransportError:
            if i == retries:
                raise
            time.sleep(delay + random.random())
            delay = min(delay * 2, 60)
            continue
        if (r.status_code in RETRY_STATUS or _rate_limited_403(r)) and i < retries:
            ra = r.headers.get("Retry-After")
            try:
                wait = float(ra)
            except (TypeError, ValueError):
                wait = delay + random.random()
            time.sleep(min(max(wait, 0.5), 300))
            delay = min(delay * 2, 60)
            continue
        return r
    return r


def need(r: httpx.Response, *ok: int, ctx: str = "") -> httpx.Response:
    if r.status_code not in (ok or (200, 201, 202, 204)):
        raise HTTPFail(r, ctx)
    return r


class TokenCache:
    """Caches bearer tokens per key (e.g. impersonated user); fetch(key) -> (token, ttl_seconds)."""

    def __init__(self, fetch):
        self._fetch = fetch
        self._lock = threading.Lock()
        self._cache = {}

    def get(self, key=None) -> str:
        with self._lock:
            t = self._cache.get(key)
            if t and t[1] > time.time() + 120:
                return t[0]
            tok, ttl = self._fetch(key)
            self._cache[key] = (tok, time.time() + int(ttl or 3600))
            return tok

    def invalidate(self, key=None):
        with self._lock:
            self._cache.pop(key, None)

    def put(self, tok, ttl, key=None):
        with self._lock:
            self._cache[key] = (tok, time.time() + int(ttl or 3600))


_shared = {}
_shared_lock = threading.Lock()


def shared_cache(name, fetch) -> TokenCache:
    """Process-wide cache, so every connector instance for one connection refreshes through
    one lock (required for providers whose refresh tokens are single-use, e.g. Box)."""
    with _shared_lock:
        c = _shared.get(name)
        if c is None:
            c = _shared[name] = TokenCache(fetch)
        c._fetch = fetch
        return c


def drop_shared(prefix):
    with _shared_lock:
        for k in [k for k in _shared if k[: len(prefix)] == prefix]:
            del _shared[k]
