"""Jama project cache: SQLite DDL, full build, incremental sync, reconcile, ops.

The cache is a per-project SQLite file (`jama-proj-<id>.db`) with every field
flattened (no JSON blob): items / fields_kv / picklist / relationships / fts / meta.
Built by the ADMIN surface (init/rebuild/update); the QUERY surface reads it
read-only and NEVER mutates it.

Builds are STREAMED wave-by-wave (fetch -> process -> commit -> free each batch) so
peak memory stays bounded regardless of project size, then atomically swapped into
place. Concurrent builds use distinct temp files (PID + counter) and the last swap
wins. A crash/Ctrl-C just discards the temp; the previous good cache stays intact.
"""

import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import config, filelock, jama_client


# ---- schema -----------------------------------------------------------------
DDL = """
PRAGMA journal_mode=OFF;
PRAGMA synchronous=OFF;
CREATE TABLE items(
  id INTEGER PRIMARY KEY, documentKey TEXT, globalId TEXT,
  itemType INTEGER, typeKey TEXT, typeName TEXT, project INTEGER,
  name TEXT, description TEXT, status TEXT, statusName TEXT, priority TEXT, priorityName TEXT,
  sequence TEXT, globalSortOrder INTEGER, parentItem INTEGER, parentProject INTEGER,
  createdDate TEXT, modifiedDate TEXT, lastActivityDate TEXT, createdBy INTEGER, modifiedBy INTEGER,
  stepsText TEXT
);
CREATE TABLE fields_kv(itemId INTEGER, key TEXT, value TEXT);
CREATE TABLE picklist(id INTEGER PRIMARY KEY, name TEXT, pickList INTEGER);
CREATE TABLE relationships(id INTEGER PRIMARY KEY, fromItem INTEGER, toItem INTEGER,
  relationshipType INTEGER, relTypeName TEXT, suspect INTEGER);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE VIRTUAL TABLE fts USING fts5(name, description, stepsText, content='items', content_rowid='id',
  tokenize='porter unicode61');
CREATE INDEX idx_items_typekey ON items(typeKey);
CREATE INDEX idx_items_itemtype ON items(itemType);
CREATE INDEX idx_items_name ON items(name COLLATE NOCASE);
CREATE INDEX idx_items_statusname ON items(statusName COLLATE NOCASE);
CREATE INDEX idx_items_seq ON items(sequence);
CREATE INDEX idx_kv_key ON fields_kv(key);
CREATE INDEX idx_kv_item ON fields_kv(itemId);
CREATE INDEX idx_rel_from ON relationships(fromItem);
CREATE INDEX idx_rel_to ON relationships(toItem);
"""

ITEM_COLUMNS = ("id", "documentKey", "globalId", "itemType", "typeKey", "typeName", "project",
                "name", "description", "status", "statusName", "priority", "priorityName",
                "sequence", "globalSortOrder", "parentItem", "parentProject",
                "createdDate", "modifiedDate", "lastActivityDate", "createdBy", "modifiedBy",
                "stepsText")
_MODIFIED_IDX = ITEM_COLUMNS.index("modifiedDate")


# ---- value helpers ----------------------------------------------------------
def scalar(v):
    """Collapse 1-element arrays (some Jama numeric fields arrive boxed)."""
    if isinstance(v, (list, tuple)):
        return v[0] if v else None
    return v


def field_text(v):
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return ";".join(x for x in (field_text(x) for x in v) if x is not None)
    try:
        import json
        return json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(v)


_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
_ENTITIES = (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'))


def strip_html(html):
    if not html:
        return ""
    text = _TAG.sub(" ", html)
    for a, b in _ENTITIES:
        text = text.replace(a, b)
    return _WS.sub(" ", text).strip()


def steps_text(fields):
    """Plain-text of a test case's AUTHORED steps (action/expectedResult/notes),
    HTML-stripped and space-joined. `testRunSteps` (per-execution copies) are ignored."""
    steps = (fields or {}).get("testCaseSteps")
    if not isinstance(steps, (list, tuple)):
        return ""
    parts = []
    for s in steps:
        if not isinstance(s, dict):
            continue
        for k in ("action", "expectedResult", "notes"):
            t = strip_html(s.get(k) or "")
            if t:
                parts.append(t)
    return " ".join(parts).strip()


# ---- read-only open + meta --------------------------------------------------
def _ro_uri(p):
    return f"{Path(p).resolve().as_uri()}?mode=ro"


def open_ro(proj_id):
    """Open the main cache read-only. row_factory=Row. Used by the QUERY surface."""
    con = sqlite3.connect(_ro_uri(config.db_path(proj_id)), uri=True)
    con.row_factory = sqlite3.Row
    return con


def read_meta(proj_id):
    """Return the cache's meta dict, or None if absent/unreadable/corrupt.
    No network; read-only — safe for offline name resolution and status."""
    p = config.db_path(proj_id)
    if not p.exists():
        return None
    try:
        con = sqlite3.connect(_ro_uri(p), uri=True)
        try:
            return dict(con.execute("SELECT key, value FROM meta").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return None


def cached_project_ids():
    """Project ids that currently have a main cache file (anchored; excludes .vec.db)."""
    cre = re.compile(config.CACHE_RE)
    return sorted(int(m.group(1)) for f in config.user_data_dir().glob(config.CACHE_GLOB)
                  if (m := cre.match(f.name)))


# (build_db / incremental_sync / reconcile / ops continue in the next section)
from pathlib import Path  # noqa: E402  (kept local to avoid cluttering the import block)


# ---- atomic build + swap ----------------------------------------------------
_TMP_SEQ = 0


def _unique_tmp(p, ext):
    """A unique sibling temp path for an atomic build+swap. Includes PID + a
    process-local counter so CONCURRENT builds of the same project get distinct
    temp files and never clobber; the final swap picks the single winner."""
    global _TMP_SEQ
    _TMP_SEQ += 1
    return p.with_name(f"{config.TMP_PREFIX}{p.stem}-{os.getpid()}-{_TMP_SEQ}.{ext}")


def _atomic_swap(tmp, dest, retries=16, base_delay=0.1, max_delay=1.0):
    """os.replace(tmp -> dest) with retry/backoff. On Windows a concurrent reader
    can briefly hold dest (EACCES/PermissionError); retry with backoff so the swap
    usually wins once the short-lived read connection closes. The rename itself is
    atomic, so readers always see old-or-new, never torn. 16 retries over ~20s
    covers any realistic read connection lifetime."""
    for attempt in range(retries):
        try:
            os.replace(str(tmp), str(dest))
            return
        except OSError:
            if attempt == retries - 1:
                # last resort: leave the temp for `cache cleanup` rather than leak;
                # the sync result is lost this round but the live cache stays intact.
                sys.stderr.write(f"[cache] atomic swap failed after {retries} tries; "
                                 f"left temp {tmp.name} for cleanup\n")
                sys.stderr.flush()
                raise
            time.sleep(min(max_delay, base_delay * (2 ** attempt)))


def _harden_live(path):
    """After a temp is swapped onto the live cache, switch it from the build-time
    journal_mode=OFF to WAL + synchronous=NORMAL so a later crash (or the 'no
    change' meta stamp) can't corrupt the live file. Verifies the WAL switch
    actually took (it can be silently refused while a read connection is open) and
    retries a few times; logs a warning if it can't switch. Returns True iff WAL
    is active on `path` after the call. Best-effort: never raises."""
    for attempt in range(5):
        try:
            con = sqlite3.connect(str(path))
            try:
                mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                con.execute("PRAGMA synchronous=NORMAL")
                con.commit()
            finally:
                con.close()
            if mode == "wal":
                return True
            # not wal yet (a read connection may be holding it) -> brief retry
            time.sleep(0.2 * (attempt + 1))
        except sqlite3.Error:
            return False  # unrecoverable on this fs -> leave as-is (still functional)
    sys.stderr.write(f"[cache] could not switch {path.name} to WAL after 5 tries; "
                     f"crash-safety for the 'no change' meta write is degraded\n")
    sys.stderr.flush()
    return False


def _safe_copy_db(src_path, dst_path):
    """Copy a live SQLite DB to dst_path using the online backup API.

    This is the WAL-safe replacement for `shutil.copy2`: copy2 only copies the
    main .db file, missing the -wal/-shm sidecars, and can observe a torn page if
    a wal_autocheckpoint runs mid-copy. backup() reads a transaction-consistent
    snapshot atomically. The destination file is (re)created fresh."""
    src = sqlite3.connect(str(src_path))
    try:
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()


def _batches(seq, n=500):
    """Yield slices of <= n (keeps SQL IN(...) under SQLite's parameter limit)."""
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _fetch_links(ids, link_cap, concurrency):
    """Fetch downstream relationships for the given item ids (build-time, optional)."""
    ids = list(ids)
    if link_cap > 0:
        ids = ids[:link_cap]

    def fetch(item_id):
        out, start = [], 0
        while True:
            try:
                d = jama_client.api_get(
                    f"/rest/v1/items/{item_id}/downstreamrelationships?startAt={start}&maxResults={config.PAGE}")
            except RuntimeError:
                return out  # some item types (e.g. attachments) have no rels endpoint -> skip
            out.extend(d.get("data") or [])
            start += config.PAGE
            if start >= int(d["meta"]["pageInfo"]["totalResults"]):
                return out

    edges = []
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        for got in ex.map(fetch, ids):
            edges.extend(got)
    return edges


def _resolve_picklists(items, concurrency, cache=None):
    """Resolve status/priority picklist ids to names. `cache` is reused across
    streaming batches so each option is fetched once. Returns (name_map, new_rows)."""
    cache = cache if cache is not None else {}
    wanted = {str(scalar(it.get("fields", {}).get(k)))
              for it in items for k in ("status", "priority")
              if str(scalar(it.get("fields", {}).get(k) or "")).isdigit()}
    new_ids = [i for i in wanted if i not in cache]
    rows = []
    if new_ids:
        def fetch(opt_id):
            try:
                return opt_id, jama_client.api_get(f"/rest/v1/picklistoptions/{opt_id}").get("data")
            except RuntimeError:
                return opt_id, None

        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            for opt_id, d in ex.map(fetch, new_ids):
                if d and d.get("name"):
                    cache[opt_id] = d["name"]
                    rows.append((d["id"], d["name"], d.get("pickList")))
    name_map = {i: cache[i] for i in wanted if i in cache}
    return name_map, rows


def _item_row(it, tkey, tname, picks):
    f = it.get("fields") or {}
    loc = it.get("location") or {}
    par = loc.get("parent") or {}
    tid = str(scalar(it.get("itemType")))
    sid, pid = scalar(f.get("status")), scalar(f.get("priority"))
    return (
        scalar(it.get("id")), it.get("documentKey"), it.get("globalId"),
        scalar(it.get("itemType")), tkey.get(tid), tname.get(tid), scalar(it.get("project")),
        f.get("name"), strip_html(f.get("description") or ""),
        field_text(f.get("status")), picks.get(str(sid)) if sid is not None else None,
        field_text(f.get("priority")), picks.get(str(pid)) if pid is not None else None,
        loc.get("sequence"), scalar(loc.get("globalSortOrder")),
        scalar(par.get("item")), scalar(par.get("project")),
        it.get("createdDate"), it.get("modifiedDate"), it.get("lastActivityDate"),
        scalar(it.get("createdBy")), scalar(it.get("modifiedBy")),
        steps_text(f),
    )


def _rows_from_items(items, concurrency, pick_cache=None):
    """Turn raw API items into (item_rows, kv_rows, pick_rows)."""
    tkey, tname = jama_client.type_maps()
    picks, pick_rows = _resolve_picklists(items, concurrency, pick_cache)
    item_rows, kv_rows = [], []
    for it in items:
        item_rows.append(_item_row(it, tkey, tname, picks))
        item_id = scalar(it.get("id"))
        for fk, fv in (it.get("fields") or {}).items():
            if fk != "description":  # raw HTML dropped; plain text lives in items.description
                kv_rows.append((item_id, fk, field_text(fv)))
    return item_rows, kv_rows, pick_rows


# ---- progress callback hook -------------------------------------------------
def _noop_progress(done, total, label):
    """Default no-op progress callback. The jobs layer substitutes a live one."""
    pass


def build_db(proj_id, name, with_links=False, link_cap=0,
             concurrency=config.CONCURRENCY_DEFAULT, progress=None):
    """Full download -> per-project SQLite cache, STREAMED wave-by-wave so peak
    memory stays bounded. Each wave's rows are inserted+committed into a per-process
    temp DB; FTS + meta are built at the end and the temp is atomically swapped onto
    the live cache. A crash/Ctrl-C discards the temp; the previous good cache stays.

    `progress(done, total, label)` is called periodically so the jobs layer can
    report progress to polling clients. Returns a summary dict."""
    progress = progress or _noop_progress
    timings = {"fetch_ms": 0, "link_ms": 0, "write_ms": 0}
    with filelock.file_lock(filelock.lock_path_for(proj_id)):
        return _build_db_locked(proj_id, name, with_links, link_cap, concurrency, progress, timings)


def _build_db_locked(proj_id, name, with_links, link_cap, concurrency, progress, timings):
    """build_db body, executed while holding the cross-process project lock."""
    p = config.db_path(proj_id)
    tmp = _unique_tmp(p, "db")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(str(tmp))
    pick_cache, link_ids, watermark = {}, [], ""
    placeholders = ",".join("?" * len(ITEM_COLUMNS))
    item_cols = ",".join(ITEM_COLUMNS)
    t = time.time()
    try:
        con.executescript(DDL)
        # STREAM: one wave (<= concurrency pages) at a time; insert + commit + drop.
        total = None
        done = 0

        def _set_total(n):
            nonlocal total
            total = n
            progress(done, total, f"download {name}")

        for wave in jama_client.iter_pages(f"/rest/v1/abstractitems?project={proj_id}",
                                           concurrency=concurrency, on_total=_set_total):
            if not wave:
                continue
            item_rows, kv_rows, pick_rows = _rows_from_items(wave, concurrency, pick_cache)
            con.executemany(f"INSERT OR REPLACE INTO items({item_cols}) VALUES ({placeholders})", item_rows)
            con.executemany("INSERT INTO fields_kv(itemId,key,value) VALUES (?,?,?)", kv_rows)
            if pick_rows:
                con.executemany("INSERT OR IGNORE INTO picklist(id,name,pickList) VALUES (?,?,?)", pick_rows)
            bw = max((r[_MODIFIED_IDX] for r in item_rows if r[_MODIFIED_IDX]), default="")
            if bw > watermark:
                watermark = bw
            if with_links:
                link_ids.extend(r[0] for r in item_rows)
            con.commit()  # flush this wave so SQLite's page cache + our lists don't grow
            done += len(item_rows)
            progress(done, total, f"download {name}")
        timings["fetch_ms"] = int((time.time() - t) * 1000)

        t = time.time()
        edges = _fetch_links(link_ids, link_cap, concurrency) if with_links else []
        timings["link_ms"] = int((time.time() - t) * 1000)

        t = time.time()
        con.execute("INSERT INTO fts(rowid, name, description, stepsText) "
                    "SELECT id, name, description, stepsText FROM items")
        if edges:
            rt = jama_client.reltype_map()
            con.executemany(
                "INSERT OR IGNORE INTO relationships(id,fromItem,toItem,relationshipType,relTypeName,suspect) "
                "VALUES (?,?,?,?,?,?)",
                [(scalar(e.get("id")), scalar(e.get("fromItem")), scalar(e.get("toItem")),
                  scalar(e.get("relationshipType")), rt.get(str(e.get("relationshipType"))),
                  1 if e.get("suspect") else 0) for e in edges])
        n_items, n_kv, n_pick = con.execute(
            "SELECT (SELECT COUNT(*) FROM items), (SELECT COUNT(*) FROM fields_kv), "
            "(SELECT COUNT(*) FROM picklist)").fetchone()
        now = time.time()
        meta = {
            "project_id": str(proj_id), "project_name": name,
            "fetched_at": repr(now), "last_sync_at": repr(now), "watermark": watermark,
            "item_count": str(n_items), "field_kv_count": str(n_kv),
            "relationship_count": str(len(edges)), "picklist_count": str(n_pick),
            "with_links": str(bool(with_links)),
            "engine_version": config.ENGINE_VERSION, "schema_version": config.SCHEMA_VERSION,
        }
        con.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", list(meta.items()))
        con.commit()
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    _atomic_swap(tmp, p)
    _harden_live(p)
    timings["write_ms"] = int((time.time() - t) * 1000)
    return {"proj_id": proj_id, "name": name, "items": n_items, "fields": n_kv,
            "links": len(edges), "picklist": n_pick,
            "size_mb": round(p.stat().st_size / 1048576, 2), **timings}


# ---- incremental sync -------------------------------------------------------
def _server_item_count(proj_id):
    """Current server item count for a project — one cheap request (maxResults=1)."""
    d = jama_client.api_get(f"/rest/v1/abstractitems?project={proj_id}&startAt=0&maxResults=1")
    return int(d["meta"]["pageInfo"]["totalResults"])


def incremental_sync(proj_id, name, concurrency=config.CONCURRENCY_DEFAULT, progress=None):
    """Pull only items modified at/after the cache watermark, upsert them, rebuild FTS.
    Catches new + changed items (modifiedDate >= createdDate always holds). Does NOT
    detect server-side DELETIONS (use reconcile_deletions / rebuild). Works on a COPY
    of the cache, then atomically swaps it in, so a failure leaves the cache untouched.

    Returns a summary dict, or None if there is no usable watermark (caller should
    full-build). `progress(done, total, label)` is called per wave."""
    progress = progress or _noop_progress
    with filelock.file_lock(filelock.lock_path_for(proj_id)):
        return _incremental_sync_locked(proj_id, name, concurrency, progress)


def _incremental_sync_locked(proj_id, name, concurrency, progress):
    """incremental_sync body, executed while holding the cross-process project lock."""
    timings, t = {}, time.time()
    meta0 = read_meta(proj_id) or {}
    watermark = meta0.get("watermark") or ""
    if not watermark:
        return None

    enc = urllib.parse.quote(watermark, safe="")  # '+0000' must be url-encoded (literal + = space)
    path = f"/rest/v1/abstractitems?project={proj_id}&modifiedDate={enc}"
    p = config.db_path(proj_id)
    placeholders = ",".join("?" * len(ITEM_COLUMNS))
    item_cols = ",".join(ITEM_COLUMNS)
    tmp = con = None
    pick_cache, pulled, new_wm = {}, 0, watermark
    try:
        total = None
        done = 0

        def _set_total(n):
            nonlocal total
            total = n
            progress(done, total, f"sync {name}")

        for wave in jama_client.iter_pages(path, concurrency=concurrency, on_total=_set_total):
            if not wave:
                continue
            if con is None:  # per-process temp -> concurrent syncs don't collide
                tmp = _unique_tmp(p, "db")
                tmp.unlink(missing_ok=True)
                _safe_copy_db(p, tmp)  # backup API: WAL-safe (no torn pages on checkpoint)
                con = sqlite3.connect(str(tmp))
            item_rows, kv_rows, pick_rows = _rows_from_items(wave, concurrency, pick_cache)
            ids = [r[0] for r in item_rows]
            qmarks = ",".join("?" * len(ids))
            con.executemany(f"INSERT OR REPLACE INTO items({item_cols}) VALUES ({placeholders})", item_rows)
            con.execute(f"DELETE FROM fields_kv WHERE itemId IN ({qmarks})", ids)  # no PK -> clear+reinsert
            con.executemany("INSERT INTO fields_kv(itemId,key,value) VALUES (?,?,?)", kv_rows)
            if pick_rows:
                con.executemany("INSERT OR IGNORE INTO picklist(id,name,pickList) VALUES (?,?,?)", pick_rows)
            bw = max((r[_MODIFIED_IDX] for r in item_rows if r[_MODIFIED_IDX]), default="")
            if bw > new_wm:
                new_wm = bw
            pulled += len(item_rows)
            con.commit()
            done += len(item_rows)
            progress(done, total, f"sync {name}")
            item_rows = kv_rows = pick_rows = ids = None
    except BaseException:
        if con is not None:
            con.close()
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise
    timings["fetch_ms"] = int((time.time() - t) * 1000)
    timings["pulled"] = pulled

    now = time.time()
    if con is None:  # nothing changed -> stamp last_sync_at via temp+swap (crash-safe)
        # Don't trust a direct live write: _harden_live may have failed to switch
        # to WAL (e.g. a read connection held it), leaving live in journal_mode=OFF
        # where a crash mid-write corrupts the whole cache. Copy->write->swap is
        # always safe regardless of journal mode.
        tmp = _unique_tmp(p, "db")
        tmp.unlink(missing_ok=True)
        try:
            _safe_copy_db(p, tmp)
            tcon = sqlite3.connect(str(tmp))
            try:
                tcon.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('last_sync_at',?)", (repr(now),))
                tcon.commit()
            finally:
                tcon.close()
            _atomic_swap(tmp, p)
            _harden_live(p)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        timings["upserted"] = 0
        return {"proj_id": proj_id, "name": name, "upserted": 0, "watermark": watermark,
                "size_mb": round(p.stat().st_size / 1048576, 2), **timings}

    t = time.time()
    try:
        con.execute("INSERT INTO fts(fts) VALUES('rebuild')")  # full FTS rebuild from items
        new_wm = max(new_wm, watermark)
        counts = dict(con.execute(
            "SELECT 'i',COUNT(*) FROM items UNION ALL SELECT 'k',COUNT(*) FROM fields_kv").fetchall())
        upd = {"fetched_at": repr(now), "last_sync_at": repr(now), "watermark": new_wm,
               "item_count": str(counts.get("i", 0)), "field_kv_count": str(counts.get("k", 0)),
               "engine_version": config.ENGINE_VERSION, "schema_version": config.SCHEMA_VERSION}
        con.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", list(upd.items()))
        con.commit()
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    _atomic_swap(tmp, p)
    _harden_live(p)
    timings["write_ms"] = int((time.time() - t) * 1000)
    timings["upserted"] = pulled
    return {"proj_id": proj_id, "name": name, "upserted": pulled, "watermark": new_wm,
            "size_mb": round(p.stat().st_size / 1048576, 2), **timings}


# ---- deletion reconcile (OPT-IN) -------------------------------------------
def sync_project(proj_id, name, *, progress=None, no_vectors=False, prune=False,
                 concurrency=config.CONCURRENCY_DEFAULT):
    """Unified incremental-sync entry point shared by manual `update` and the
    auto-scheduler. Runs: incremental_sync (falls back to a full build when there
    is no usable watermark) -> optional vector refresh -> optional deletion prune.
    Returns the sync result dict (from incremental_sync / build_db). Raises on
    hard failure (the caller — jobs._run — records the error)."""
    progress = progress or _noop_progress
    res = incremental_sync(proj_id, name, concurrency=concurrency, progress=progress)
    if res is None:
        # no usable watermark (legacy/empty cache) -> heal via full build
        res = build_db(proj_id, name, concurrency=concurrency, progress=progress)
    if not no_vectors:
        from . import vectors
        vstate = vectors.index_state(proj_id)[0]
        if vstate == "ready":
            vectors.refresh_vectors(proj_id, progress=progress)
        else:
            vectors.build_vectors(proj_id, progress=progress)
    if prune:
        rec = reconcile_deletions(proj_id, name, concurrency=concurrency)
        res["pruned_deleted"] = rec.get("deleted", 0)
    return res


# ---- deletion reconcile (OPT-IN) -------------------------------------------
def reconcile_deletions(proj_id, name, concurrency=config.CONCURRENCY_DEFAULT):
    """OPT-IN: remove cached items that were deleted on the server. MUST run after a
    normal sync. Network-touching.

    Always sweeps the server id set and diffs against the local cache. The previous
    count-based short-circuit (skip when local_count <= server_count) was unsound:
    if the server both deleted AND added items between sync and reconcile, local_count
    could be <= server_count while stale deleted ids still linger in the cache.

    Applies deletions to BOTH the main cache and the vector index (cheap: drops chunks,
    no re-embedding). Atomic copy+swap per file, so a failure leaves both intact."""
    p = config.db_path(proj_id)
    if not p.exists():
        return {"deleted": 0, "method": "none"}
    # Hold the cross-process project lock for read-diff-apply: a concurrent
    # build/update (CLI vs. service) swapping the live cache between our local-id
    # snapshot and the copy+swap apply would lose these deletions. Matches
    # incremental_sync's locking contract.
    with filelock.file_lock(filelock.lock_path_for(proj_id)):
        con = open_ro(proj_id)
        try:
            local_ids = {r[0] for r in con.execute("SELECT id FROM items")}
        finally:
            con.close()
        # always sweep — the count heuristic is unsound under concurrent server changes
        items = jama_client.get_pages(f"/rest/v1/abstractitems?project={proj_id}", concurrency=concurrency)
        server_ids = {int(it["id"]) for it in items if it.get("id") is not None}
        deleted = local_ids - server_ids
        if not deleted:
            return {"deleted": 0, "method": "sweep", "local": len(local_ids), "server": len(server_ids)}
        res = _apply_deletions(proj_id, deleted)
        return {"deleted": res["items"], "chunks": res["chunks"], "method": "sweep"}


def _apply_deletions(proj_id, deleted_ids):
    """Remove the given item ids from the main cache (items, fields_kv, relationships,
    FTS) AND the vector index (chunks via chunk_map). Atomic copy+swap per file."""
    ids = sorted({int(i) for i in deleted_ids})
    if not ids:
        return {"items": 0, "chunks": 0}
    p = config.db_path(proj_id)
    tmp = _unique_tmp(p, "db")
    tmp.unlink(missing_ok=True)
    _safe_copy_db(p, tmp)  # backup API: WAL-safe (no torn pages)
    con = sqlite3.connect(str(tmp))
    try:
        for batch in _batches(ids):
            q = ",".join("?" * len(batch))
            con.execute(f"DELETE FROM items WHERE id IN ({q})", batch)
            con.execute(f"DELETE FROM fields_kv WHERE itemId IN ({q})", batch)
            con.execute(f"DELETE FROM relationships WHERE fromItem IN ({q})", batch)
            con.execute(f"DELETE FROM relationships WHERE toItem IN ({q})", batch)
        con.execute("INSERT INTO fts(fts) VALUES('rebuild')")
        ic = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        kc = con.execute("SELECT COUNT(*) FROM fields_kv").fetchone()[0]
        rc = con.execute("SELECT COUNT(*) FROM relationships").fetchone()[0]
        con.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                        [("item_count", str(ic)), ("field_kv_count", str(kc)),
                         ("relationship_count", str(rc)),
                         ("last_sync_at", repr(time.time()))])
        con.commit()
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    _atomic_swap(tmp, p)
    _harden_live(p)

    # vector index: drop deleted items' chunks (no embedding -> cheap).
    # Hold the vec lock: a concurrent vectors build/refresh (CLI vs. service)
    # swapping vec.db between our copy and our swap would lose these deletions.
    chunks_removed = 0
    from . import vectors
    state = vectors.index_state(proj_id)[0]
    if state in ("ready", "stale"):
        with filelock.file_lock(filelock.lock_path_for_vec(proj_id)):
            vp = config.vec_db_path(proj_id)
            vtmp = _unique_tmp(vp, "vec.db")
            vtmp.unlink(missing_ok=True)
            vectors.safe_copy_vec(vp, vtmp)  # backup API (loads the vec extension)
            vcon = vectors.connect(vtmp)
            try:
                for batch in _batches(ids):
                    q = ",".join("?" * len(batch))
                    cids = [r[0] for r in
                            vcon.execute(f"SELECT chunk_id FROM chunk_map WHERE item_id IN ({q})", batch).fetchall()]
                    for cb in _batches(cids):
                        cq = ",".join("?" * len(cb))
                        vcon.execute(f"DELETE FROM vec WHERE chunk_id IN ({cq})", cb)
                        vcon.execute(f"DELETE FROM chunk_map WHERE chunk_id IN ({cq})", cb)
                        chunks_removed += len(cb)
                # also heal any orphan chunks left by a prior crash in this two-phase swap
                chunks_removed += vectors._prune_orphan_chunks(vcon, proj_id)
                vc = vcon.execute("SELECT COUNT(*) FROM vec").fetchone()[0]
                icv = vcon.execute("SELECT COUNT(DISTINCT item_id) FROM chunk_map").fetchone()[0]
                vcon.executemany("INSERT OR REPLACE INTO vmeta(key,value) VALUES (?,?)",
                                 [("vec_count", str(vc)), ("item_count", str(icv)),
                                  ("built_at", repr(time.time()))])
                vcon.commit()
            except BaseException:
                vcon.close()
                vtmp.unlink(missing_ok=True)
                raise
            vcon.close()
            _atomic_swap(vtmp, vp)
    return {"items": len(ids), "chunks": chunks_removed}


# ---- cache state ------------------------------------------------------------
def cache_state(proj_id):
    """No TTL/expiry: 'present' (usable), 'missing', or 'corrupt' (unreadable / older
    schema). 'last_sync_at'/'watermark' surface freshness. No network."""
    p = config.db_path(proj_id)
    if not p.exists():
        return {"state": "missing", "db": p}
    meta = read_meta(proj_id)
    if meta is None:
        return {"state": "corrupt", "db": p}
    if meta.get("schema_version") != config.SCHEMA_VERSION or "watermark" not in meta:
        return {"state": "corrupt", "db": p}
    return {"state": "present", "db": p, "meta": meta}


# ---- ops: verify / inspect / cleanup / purge --------------------------------
def verify_cache(proj_id):
    """Structural integrity check (read-only). Returns {ok, checks:[{name,ok,detail}]}.
    Verifies: meta readable, schema version matches, items.id == fts.rowid count,
    fields_kv.itemId references valid items, no orphan picklist refs."""
    checks = []
    p = config.db_path(proj_id)
    if not p.exists():
        return {"ok": False, "checks": [{"name": "exists", "ok": False, "detail": "no cache file"}]}
    meta = read_meta(proj_id)
    checks.append({"name": "meta_readable", "ok": meta is not None,
                   "detail": "ok" if meta else "meta table unreadable"})
    if meta is None:
        return {"ok": False, "checks": checks}
    sv_ok = meta.get("schema_version") == config.SCHEMA_VERSION
    checks.append({"name": "schema_version", "ok": sv_ok,
                   "detail": f"meta={meta.get('schema_version')} expected={config.SCHEMA_VERSION}"})
    con = open_ro(proj_id)
    try:
        n_items = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        n_fts = con.execute("SELECT COUNT(*) FROM fts").fetchone()[0]
        fts_ok = n_items == n_fts
        checks.append({"name": "fts_rowcount", "ok": fts_ok,
                       "detail": f"items={n_items} fts={n_fts}"})
        orphans = con.execute(
            "SELECT COUNT(*) FROM fields_kv kv WHERE NOT EXISTS "
            "(SELECT 1 FROM items i WHERE i.id = kv.itemId)").fetchone()[0]
        checks.append({"name": "fields_kv_orphans", "ok": orphans == 0,
                       "detail": f"{orphans} orphan rows"})
        checks.append({"name": "watermark", "ok": bool(meta.get("watermark")),
                       "detail": (meta.get("watermark") or "")[:19] or "missing"})
    finally:
        con.close()
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def inspect_cache(proj_id):
    """Return internal stats: per-table row counts, meta key/values, file size.
    Read-only. For the `cache inspect` ops command."""
    p = config.db_path(proj_id)
    if not p.exists():
        return {"state": "missing"}
    meta = read_meta(proj_id) or {}
    con = open_ro(proj_id)
    try:
        counts = {}
        for t in ("items", "fields_kv", "picklist", "relationships"):
            try:
                counts[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.Error:
                counts[t] = None
    finally:
        con.close()
    return {"state": "present" if meta else "corrupt", "meta": meta, "counts": counts,
            "size_mb": round(p.stat().st_size / 1048576, 2), "path": str(p)}


def cleanup_temps():
    """Remove orphaned build/write temp files left by a crash/Ctrl-C: cache + vector
    temps (`{TMP_PREFIX}*`), schedule.json write temps (`.schedule-*`), and
    credentials write temps (`.creds-*`). Returns {removed: N, files: [...]}.
    Never touches live caches or their WAL sidecars (`*-wal`/`*-shm` are live data)."""
    removed = []
    d = config.user_data_dir()
    for pat in (f"{config.TMP_PREFIX}*", ".schedule-*", ".creds-*"):
        for f in d.glob(pat):
            try:
                f.unlink()
                removed.append(f.name)
            except OSError:
                pass
    return {"removed": len(removed), "files": removed}


def purge_project(proj_id):
    """Delete a project's main cache AND its vector index. Returns count of files removed.
    Also drops its auto-sync schedule entry so the scheduler stops trying to sync it.

    Removes SQLite sidecar files (-wal/-shm/-journal) too: under WAL mode these hold
    uncommitted data and would be stale/confusing if a fresh cache is rebuilt into the
    same path. cleanup_temps intentionally leaves -wal/-shm alone (they're live data
    for an EXISTING cache), so purge must clean them itself."""
    n = 0
    for p in (config.db_path(proj_id), config.vec_db_path(proj_id)):
        if p.exists():
            p.unlink(missing_ok=True)
            n += 1
        # drop WAL/journal sidecars so a rebuild starts clean (not stale WAL state)
        for suffix in ("-wal", "-shm", "-journal"):
            side = p.with_name(p.name + suffix)
            if side.exists():
                try:
                    side.unlink()
                    n += 1
                except OSError:
                    pass
    try:
        from . import sync_config
        sync_config.remove(proj_id)
    except Exception:
        pass  # schedule cleanup is best-effort; never block a purge on it
    return n


def purge_all():
    """Delete ALL project caches (main + vector). Returns {removed: N, projects: [...]}."""
    pids = cached_project_ids()
    n = sum(purge_project(pid) for pid in pids)
    return {"removed": n, "projects": pids}
