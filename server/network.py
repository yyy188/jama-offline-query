"""Pre-flight network check before ANY Jama online access.

Jama instances often need a VPN/proxy, and even when reachable the link can be
painfully slow (making any fetch pointless). So every operation that touches Jama
first calls ensure_reachable(): a lightweight probe to {base}/ that measures
connectivity + response time. If it can't connect, or is too slow, it raises
NetworkError immediately — no point burning time on a doomed fetch or its retries.

The probe result is cached per base for PROBE_TTL seconds so a burst of api_get
calls (a paged sync) only probes once. The query surface never calls this (it
reads the local cache); only Jama-touching operations do (login, projects,
init/rebuild/update, the auto-scheduler, auth-verify).

Jama itself is only ever read (GET) — this module adds no Jama call site; the
probe hits the base root (no auth, no data), purely a liveness/speed check.
"""

import os
import socket
import threading
import time
import urllib.error
import urllib.request

PROBE_TTL = 60  # seconds; reuse a successful probe for this long


class NetworkError(RuntimeError):
    """Raised when the Jama instance is unreachable or too slow to be useful."""


_probe_cache = {}  # base -> (ok, info, timestamp)  (guarded by _probe_lock)
_probe_lock = threading.Lock()


def _timeout():
    """Probe timeout (s). Override with $JAMA_NET_TIMEOUT. Default 8s."""
    try:
        return float(os.environ.get("JAMA_NET_TIMEOUT", "8"))
    except ValueError:
        return 8.0


def _slow_threshold():
    """Response time (ms) above which the link is deemed 'too slow to be useful'.
    Defaults to the probe timeout in ms; override with $JAMA_NET_SLOW_MS."""
    try:
        return float(os.environ.get("JAMA_NET_SLOW_MS", str(_timeout() * 1000)))
    except ValueError:
        return _timeout() * 1000


def probe(base, timeout=None):
    """Probe {base}/ with a lightweight GET. Returns (ok, info).
    ok=True if ANY HTTP response arrived within timeout (status code irrelevant —
    200/302/401/404 all prove the host is reachable). info: {elapsed_ms, ...}.
    ok=False on connection failure / timeout / DNS error."""
    timeout = timeout or _timeout()
    base = base.rstrip("/")
    url = base + "/"
    t0 = time.time()
    try:
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "jama-query/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(1024)  # read a little to confirm the response is real
            elapsed = (time.time() - t0) * 1000
            return True, {"elapsed_ms": round(elapsed), "status": r.status, "base": base}
    except urllib.error.HTTPError as e:
        # an HTTP error response (401/404/...) still means the host is reachable
        elapsed = (time.time() - t0) * 1000
        try:
            e.read(1024)
        except Exception:
            pass
        return True, {"elapsed_ms": round(elapsed), "status": e.code, "base": base}
    except (urllib.error.URLError, socket.timeout, OSError, ConnectionError) as e:
        elapsed = (time.time() - t0) * 1000
        return False, {"elapsed_ms": round(elapsed), "error": f"{type(e).__name__}: {e}",
                       "base": base}


def ensure_reachable(base=None, *, force=False, timeout=None):
    """Probe (cached) and raise NetworkError if unreachable OR too slow.
    base=None -> read JAMA_BASE from stored credentials (raises if not logged in).
    Uses the PROBE_TTL cache unless force=True. Returns the probe info on success."""
    if base is None:
        from . import credentials
        c = credentials.load_credentials()
        base = c.get("JAMA_BASE")
        if not base:
            raise NetworkError("no Jama base URL configured — run `admin login` first")
    now = time.time()
    with _probe_lock:
        cached = _probe_cache.get(base)
    if cached and not force and (now - cached[2]) < PROBE_TTL:
        ok, info = cached[0], cached[1]
        if not ok:
            raise NetworkError(
                f"network error (cached): cannot reach Jama at {base} — {info.get('error')}. "
                f"网络异常：无法访问 Jama，请检查网络/VPN/翻墙。")
        if info.get("elapsed_ms", 0) > _slow_threshold():
            raise NetworkError(
                f"network too slow (cached): Jama at {base} responded in "
                f"{info['elapsed_ms']:.0f}ms. 网速过慢，操作无意义，请检查网络。")
        return info
    ok, info = probe(base, timeout=timeout)
    with _probe_lock:
        _probe_cache[base] = (ok, info, now)
    if not ok:
        raise NetworkError(
            f"network error: cannot reach Jama at {base} within {_timeout():.0f}s — "
            f"{info.get('error')}. 网络异常：无法访问 Jama，请检查网络/VPN/翻墙。")
    if info.get("elapsed_ms", 0) > _slow_threshold():
        raise NetworkError(
            f"network too slow: Jama at {base} responded in {info['elapsed_ms']:.0f}ms "
            f"(>{_slow_threshold():.0f}ms). 网速过慢，操作无意义，请检查网络。")
    return info


def invalidate(base=None):
    """Drop cached probe result(s) (e.g. after login changes the base)."""
    with _probe_lock:
        if base is None:
            _probe_cache.clear()
        else:
            _probe_cache.pop(base, None)
