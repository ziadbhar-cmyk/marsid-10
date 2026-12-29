"""Small in-memory cache for reports and exports.

A report is computed once and served again until new data arrives (ingest bumps
DATA_VERSION on every change) or the day changes. PDFs are built in a background
thread, one at a time, so a heavy export never blocks the site or hits a timeout.
"""
import gc
import threading
import time
import traceback
from collections import OrderedDict

from .ingest import DATA_VERSION
from .metrics import today

# Keep in-memory cache modest so free 512MB containers (e.g. Render) never OOM during PDF builds
MAX_BYTES = 25 * 1024 * 1024
_store = OrderedDict()          # key -> (bytes, media_type, headers)
_size = {"n": 0}
_lock = threading.Lock()
_pdf_lock = threading.Lock()
JOBS = {}                       # key -> {"state": running|error, "t": started, "err": str}


def free_memory(keep_bytes=5 * 1024 * 1024):
    """Trim oldest cached responses and release unused memo entries before heavy PDF generation."""
    with _lock:
        while _size["n"] > keep_bytes and _store:
            _, (b, _, _) = _store.popitem(last=False)
            _size["n"] -= len(b)
        if len(_memo) > 80:
            while len(_memo) > 80:
                _memo.popitem(last=False)
    gc.collect()


def sig_for(request, kind):
    """The request itself, without the data version: identifies a background export job."""
    items = sorted((k, v) for k, v in request.query_params.multi_items() if k not in ("_", "warm", "auto"))
    return (kind, request.url.path, tuple(items), str(today()))


def key_for(request, kind):
    return sig_for(request, kind) + (DATA_VERSION["v"],)


DONE = {}                       # job signature -> (finished at, body, media_type, headers)
FRESH_SECONDS = 600


def get(key):
    with _lock:
        v = _store.get(key)
        if v is not None:
            _store.move_to_end(key)
        return v


def put(key, body, media_type, headers=None):
    if isinstance(body, str):
        body = body.encode("utf-8")
    with _lock:
        old = _store.pop(key, None)
        if old:
            _size["n"] -= len(old[0])
        _store[key] = (body, media_type, headers or {})
        _size["n"] += len(body)
        while _size["n"] > MAX_BYTES and _store:
            _, (b, _, _) = _store.popitem(last=False)
            _size["n"] -= len(b)


def finished(sig):
    """A finished export for this request, if built in the last few minutes (new syncs don't restart it)."""
    d = DONE.get(sig)
    if d and time.time() - d[0] < FRESH_SECONDS:
        return d[1:]
    return None


def run_job(sig, key, fn):
    """Start fn() in the background unless already running. fn returns (bytes, media_type, headers)."""
    with _lock:
        j = JOBS.get(sig)
        if j and j["state"] == "running":
            return
        JOBS[sig] = {"state": "running", "t": time.time(), "err": ""}

    def work():
        try:
            with _pdf_lock:
                free_memory()
                body, mt, hdr = fn()
            put(key, body, mt, hdr)
            for old in [k for k, v in DONE.items() if time.time() - v[0] > FRESH_SECONDS]:
                DONE.pop(old, None)
            DONE[sig] = (time.time(), body, mt, hdr)
            JOBS.pop(sig, None)
        except Exception as e:
            traceback.print_exc()
            JOBS[sig] = {"state": "error", "t": time.time(), "err": str(e)[:300]}
        finally:
            gc.collect()

    threading.Thread(target=work, daemon=True).start()


# ------------------------------------------------------------------ python objects (dashboards)
_memo = OrderedDict()
MEMO_MAX = 120


def memo(key, fn):
    """Return fn() computed once per key (keys carry the data version and the day)."""
    with _lock:
        if key in _memo:
            _memo.move_to_end(key)
            return _memo[key]
    v = fn()
    with _lock:
        _memo[key] = v
        while len(_memo) > MEMO_MAX:
            _memo.popitem(last=False)
    return v
