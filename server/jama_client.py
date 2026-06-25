"""Jama Connect REST client — READ-ONLY.

Per the global rule this client is read-only by construction: it only performs GET
against Jama data endpoints. The single non-GET (POST /rest/oauth/token for the
client_credentials grant) lives in credentials.py and is authentication, not data.

Provides:
  * a thread-local keep-alive HTTPS connection pool
  * api_get(path) with backoff for 429/5xx and 401 token refresh
  * iter_pages(path) — streaming wave-by-wave pager (bounded memory)
  * get_pages(path)  — accumulating wrapper for small result sets
  * reference data: projects / itemtypes / relationshiptypes (short-lived cache)

Jama REST caps pages at 50 and has no bulk-get, so any live search re-pages the
whole project. This client is used by the ADMIN surface to BUILD/UPDATE caches;
the QUERY surface never calls it (it reads the local SQLite cache instead).
"""

import hashlib
import http.client
import json
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import config, credentials

# Lazily-populated config for the current request: BASE / CID / CSEC.
_cfg = {}
_cfg_lock = threading.RLock()


def _ensure_cfg():
    """Populate _cfg from env/credentials store on first network use."""
    with _cfg_lock:
        if _cfg:
            return
        c = credentials.load_credentials()
        if not all(c.values()):
            missing = ", ".join(k for k in config.CRED_KEYS if not c[k])
            raise RuntimeError(
                f"Missing Jama credentials: {missing}. Run:  python -m server admin login "
                f"--base <url> --client-id <id> --client-secret <secret>")
        _cfg["BASE"] = c["JAMA_BASE"].rstrip("/")
        _cfg["CID"] = c["JAMA_CLIENT_ID"]
        _cfg["CSEC"] = c["JAMA_CLIENT_SECRET"]


def reset_cfg():
    """Clear cached creds (used after login/logout so the next call re-reads the store).

    Also drops the per-thread keep-alive connection: if the base URL changed (e.g.
    re-login to a different Jama instance), a stale connection would keep hitting the
    old host until it timed out. We can't enumerate thread-locals, so we mark a
    generation counter; each _conn() checks it and rebuilds if stale."""
    with _cfg_lock:
        _cfg.clear()
        _conn_generation[0] += 1


_conn_generation = [0]  # bumped on reset_cfg so worker threads rebuild their conn


def _cfg_snapshot():
    """Return (BASE, CID, CSEC) under the lock so callers read a consistent snapshot
    even if reset_cfg() runs concurrently."""
    with _cfg_lock:
        return _cfg.get("BASE"), _cfg.get("CID"), _cfg.get("CSEC")


# ---- token cache (per base+cid) --------------------------------------------
def _token_file():
    _ensure_cfg()
    base, cid, _ = _cfg_snapshot()
    key = hashlib.md5(f"{base}|{cid}".encode()).hexdigest()
    return config.tmp_root() / f"jama_token_{key}.json"


def get_token():
    """Return a cached token if still valid, else fetch a new one."""
    f = _token_file()
    if f.exists():
        try:
            c = json.loads(f.read_text(encoding="utf-8"))
            if time.time() - c["fetched"] < config.TOKEN_TTL:
                return c["token"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            pass
    base, cid, csec = _cfg_snapshot()
    token = credentials.fetch_token(base, cid, csec)
    try:
        f.write_text(json.dumps({"token": token, "fetched": time.time()}))
    except OSError:
        pass
    return token


# ---- thread-local keep-alive connection pool --------------------------------
_local = threading.local()


def _conn():
    """One persistent HTTPS connection per worker thread (avoids per-GET TLS handshakes).

    Rebuilds the connection if the base URL changed OR reset_cfg() bumped the
    generation counter (e.g. after re-login to a different host), so a stale
    keep-alive connection never keeps hitting an old Jama instance."""
    base, _, _ = _cfg_snapshot()
    host = urllib.parse.urlparse(base).netloc
    gen = _conn_generation[0]
    cached = getattr(_local, "conn", None)
    cached_gen = getattr(_local, "conn_gen", -1)
    cached_host = getattr(_local, "conn_host", None)
    if cached is not None and cached_gen == gen and cached_host == host:
        return cached
    if cached is not None:
        try:
            cached.close()
        except OSError:
            pass
    c = http.client.HTTPSConnection(host, timeout=120)
    _local.conn = c
    _local.conn_gen = gen
    _local.conn_host = host
    return c


def _drop_conn():
    c = getattr(_local, "conn", None)
    if c is not None:
        try:
            c.close()
        except OSError:
            pass
        _local.conn = None


def api_get(path, _depth=0):
    """READ-ONLY GET against a Jama REST path. Returns the parsed JSON body.

    Retries transient 429/5xx and connection errors with backoff; on 401 it
    invalidates the token cache and retries once. Raises RuntimeError on hard failure.
    Pre-flights the network (cached) — NetworkError if Jama is unreachable/slow."""
    _ensure_cfg()
    from . import network
    base, _, _ = _cfg_snapshot()
    network.ensure_reachable(base)  # cached probe; abort fast if Jama is down/slow
    tok = get_token()
    try:
        c = _conn()
        c.request("GET", path, headers={"Authorization": "Bearer " + tok})
        resp = c.getresponse()
        body = resp.read()  # must fully read to reuse the keep-alive connection
    except (http.client.HTTPException, OSError) as e:
        _drop_conn()
        if _depth < 6:
            time.sleep(min(20, 1 + _depth * 2))
            return api_get(path, _depth + 1)
        raise RuntimeError(f"GET {path} failed (network): {e}")
    if resp.status == 200:
        return json.loads(body)
    if resp.status == 429 and _depth < 6:
        time.sleep(min(30, 3 + _depth * 5))
        return api_get(path, _depth + 1)
    if resp.status == 401 and _depth < 2:
        _token_file().unlink(missing_ok=True)
        _drop_conn()
        return api_get(path, _depth + 1)
    raise RuntimeError(f"GET {path} failed: {resp.status} {body.decode(errors='ignore')[:200]}")


# ---- streaming pager --------------------------------------------------------
def iter_pages(path, limit=10**9, concurrency=config.CONCURRENCY_DEFAULT, on_total=None):
    """STREAMING pager: yield items WAVE by WAVE (each wave = up to `concurrency`
    pages fetched concurrently), so peak memory stays ~concurrency*PAGE items
    regardless of project size. Page 1 is fetched first to learn the total, then
    the rest in waves. Yields a (possibly empty) list of items per wave.

    `on_total(total)` (if given) is called once with the server-reported
    totalResults as soon as it's known (after page 1), so callers can report a
    real progress percentage instead of an indeterminate bar."""
    sep = "&" if "?" in path else "?"
    first = api_get(f"{path}{sep}startAt=0&maxResults={config.PAGE}")
    total = int(first["meta"]["pageInfo"]["totalResults"])
    if on_total is not None:
        try:
            on_total(total)
        except Exception:
            pass  # progress reporting must never break the sync
    want = min(total, limit)
    page1 = list(first.get("data") or [])
    first = None
    done = len(page1)
    yield page1
    page1 = None
    if want > config.PAGE:
        starts = list(range(config.PAGE, want, config.PAGE))
        fetch = lambda s: api_get(f"{path}{sep}startAt={s}&maxResults={config.PAGE}").get("data") or []
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            for i in range(0, len(starts), concurrency):
                wave = []
                for d in ex.map(fetch, starts[i:i + concurrency]):
                    wave.extend(d)
                done += len(wave)
                yield wave
                wave = None


def get_pages(path, limit=10**9, concurrency=config.CONCURRENCY_DEFAULT):
    """Accumulating wrapper over iter_pages: returns ALL items as one list.
    Use for small result sets (reference data, incremental deltas)."""
    acc = []
    for wave in iter_pages(path, limit, concurrency):
        acc.extend(wave)
    return acc


# ---- reference data (projects / itemtypes / reltypes) ----------------------
def _ref_file(name):
    _ensure_cfg()
    base, cid, _ = _cfg_snapshot()
    key = hashlib.md5(f"{base}|{cid}".encode()).hexdigest()
    return config.tmp_root() / f"jama_ref_{name}_{key}.json"


def get_ref(name, endpoint, ttl=config.REF_TTL):
    """Fetch + cache reference data (projects/itemtypes) with a short TTL."""
    _ensure_cfg()
    f = _ref_file(name)
    if f.exists():
        try:
            c = json.loads(f.read_text(encoding="utf-8"))
            if time.time() - c["fetched"] < ttl:
                return c["data"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            pass
    data = get_pages(endpoint)
    try:
        f.write_text(json.dumps({"fetched": time.time(), "data": data}))
    except OSError:
        pass
    return data


def invalidate_ref(name=None):
    """Drop the reference cache (e.g. after login changes). name=None -> all."""
    import glob
    pat = "jama_ref_*_*.json" if name is None else f"jama_ref_{name}_*.json"
    for f in config.tmp_root().glob(pat):
        try:
            f.unlink()
        except OSError:
            pass


_memo = {}
_memo_lock = threading.RLock()  # RLock: type_maps() calls all_types() under the same lock


def all_projects():
    with _memo_lock:
        if "projects" not in _memo:
            _memo["projects"] = get_ref("projects", "/rest/v1/projects")
        return _memo["projects"]


def all_types():
    with _memo_lock:
        if "types" not in _memo:
            _memo["types"] = get_ref("itemtypes", "/rest/v1/itemtypes")
        return _memo["types"]


def type_maps():
    """Return (key_by_typeid, name_by_typeid) dicts."""
    with _memo_lock:
        if "tmaps" not in _memo:
            key, name = {}, {}
            for t in all_types():
                key[str(t["id"])] = t.get("typeKey")
                name[str(t["id"])] = t.get("display")
            _memo["tmaps"] = (key, name)
        return _memo["tmaps"]


def reltype_map():
    with _memo_lock:
        if "rtmap" not in _memo:
            _memo["rtmap"] = {str(x["id"]): x.get("name")
                              for x in get_pages("/rest/v1/relationshiptypes")}
        return _memo["rtmap"]


def reset_memo():
    """Clear in-process reference memo (after login/logout)."""
    with _memo_lock:
        _memo.clear()


# ---- project resolution (id <-> name) --------------------------------------
def resolve_project_id(token):
    """Resolve a single id-or-name token to {id, name}. Raises RuntimeError on
    0 or >MAX_PROJECTS matches, or when a name matches nothing."""
    tok = str(token).strip()
    if not tok:
        raise RuntimeError("--project is required (id or name).")
    if tok.isdigit():
        # Offline-first: prefer a cached project name so a fresh cache needs no API call.
        from .cache import read_meta
        meta = read_meta(tok)
        if meta and meta.get("project_name"):
            return {"id": int(tok), "name": meta["project_name"]}
        pr = next((p for p in all_projects() if str(p["id"]) == tok), None)
        return {"id": int(tok), "name": pr["fields"]["name"] if pr else f"(id {tok})"}
    tok_low = tok.lower()
    hits = [p for p in all_projects() if tok_low in p["fields"]["name"].lower()]
    if not hits:
        raise RuntimeError(f"No project name matches '{tok}'. Re-express or pass a numeric id.")
    if len(hits) > config.MAX_PROJECTS:
        listing = "\n".join(f"  {p['id']}  {p['fields']['name']}" for p in hits[:20])
        raise RuntimeError(f"Your request resolves to {len(hits)} projects (max "
                           f"{config.MAX_PROJECTS}). Narrow / re-express. Candidates:\n{listing}")
    if len(hits) != 1:
        listing = "\n".join(f"  {p['id']}  {p['fields']['name']}" for p in hits)
        raise RuntimeError(f"Ambiguous project name /{tok}/, matched {len(hits)}:\n{listing}")
    h = hits[0]
    return {"id": int(h["id"]), "name": h["fields"]["name"]}
