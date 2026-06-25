"""Scheduled auto-sync: a resident background thread that keeps caches fresh.

The scheduler runs as a daemon thread started by serve(). Every SYNC_TICK seconds it
scans the cached projects; for each whose auto-sync is enabled and whose interval has
elapsed (and which isn't already syncing / has no running job), it submits an
`auto-sync` job. The job reuses cache.sync_project (the same path as a manual update)
and the jobs per-project lock, so a project is never synced concurrently with itself.

Resilience by design (per the confirmed decisions):
  * not logged in  -> skip this round for all projects, warn, retry next tick;
  * a sync fails   -> record last_error, retry next interval (no auto-pause);
  * cache missing/corrupt for a project -> skip it.

A per-project "syncing" flag is exposed via is_syncing(proj_id) so the query surface
can return 503 for just that project while its sync is in flight (other projects stay
queryable). The flag is set when the job starts and cleared when it ends (success,
failure, or cancel).

Jama writes are still forbidden — sync_project only ever reads Jama (incremental_sync
-> api_get, which is GET-only). This module adds no new Jama call sites.
"""

import sys
import threading
import time

from . import cache, config, credentials, jobs, sync_config


_syncing = set()            # proj_ids currently being synced (guarded by _sync_lock)
_sync_lock = threading.Lock()
_stop = threading.Event()
_thread = None


def is_syncing(proj_id):
    """True iff an auto-sync (or manual update) is currently in flight for proj_id."""
    with _sync_lock:
        return proj_id in _syncing


def _mark_syncing(proj_id, on):
    with _sync_lock:
        if on:
            _syncing.add(proj_id)
        else:
            _syncing.discard(proj_id)


def _running_job_for(proj_id):
    """True if there's any queued/running job for proj_id (auto-sync OR manual)."""
    for j in jobs.list_jobs(limit=200):
        if j.get("project") == proj_id and j.get("state") in ("queued", "running"):
            return True
    return False


def submit_now(proj_id, *, no_vectors=None, prune=None):
    """Trigger an immediate sync for proj_id (used by the `sync-run` endpoint).
    Honours the project's configured no_vectors/prune unless overridden. Returns job_id.
    Skips (returns None) if already syncing or a job is running for the project."""
    if is_syncing(proj_id) or _running_job_for(proj_id):
        return None
    cfg = sync_config.get(proj_id)
    nv = cfg["no_vectors"] if no_vectors is None else no_vectors
    pr = cfg["prune"] if prune is None else prune
    name = (cache.read_meta(proj_id) or {}).get("project_name") or f"(id {proj_id})"
    return _submit_sync(proj_id, name, no_vectors=nv, prune=pr)


def _submit_sync(proj_id, name, *, no_vectors, prune):
    """Build the auto-sync runner and submit it as a job. The runner toggles the
    syncing flag and records the outcome in schedule.json."""

    def runner(progress, is_cancelled):
        _mark_syncing(proj_id, True)
        try:
            if is_cancelled():
                raise jobs.Cancelled()
            res = cache.sync_project(proj_id, name, progress=progress,
                                     no_vectors=no_vectors, prune=prune)
            ups = res.get("upserted", res.get("items", "?"))
            summary = f"upserted={ups}"
            if res.get("pruned_deleted"):
                summary += f", pruned={res['pruned_deleted']}"
            sync_config.record_result(proj_id, ok=True, summary=summary)
            return res
        except jobs.Cancelled:
            sync_config.record_result(proj_id, ok=False, error="cancelled")
            raise
        except Exception as e:
            sync_config.record_result(proj_id, ok=False, error=f"{type(e).__name__}: {e}"[:200])
            raise
        finally:
            _mark_syncing(proj_id, False)

    return jobs.submit("auto-sync", proj_id, runner)


def _tick():
    """One scheduler scan: for each due project, submit a sync job."""
    if not credentials.is_logged_in():
        return  # not logged in -> skip this whole round; retry next tick
    # Pre-flight: if Jama is unreachable/slow, skip this whole round (don't submit
    # doomed jobs); retry next tick. One cached probe covers all projects this tick.
    from . import network
    cr = credentials.load_credentials()
    try:
        network.ensure_reachable(cr.get("JAMA_BASE"))
    except network.NetworkError as e:
        sys.stderr.write(f"[scheduler] network check failed, skipping this round: {e}\n")
        sys.stderr.flush()
        return
    now = time.time()
    for proj_id in cache.cached_project_ids():
        try:
            cfg = sync_config.get(proj_id)
        except Exception:
            continue
        if not cfg.get("enabled", True):
            continue
        # skip if a sync or any build job is already in flight for this project
        if is_syncing(proj_id) or _running_job_for(proj_id):
            continue
        # skip if the cache isn't usable (missing/corrupt)
        if cache.cache_state(proj_id)["state"] != "present":
            continue
        interval = sync_config.effective_interval(proj_id)
        last = cfg.get("last_sync")
        if last is not None and (now - last) < interval:
            continue  # not due yet
        name = (cache.read_meta(proj_id) or {}).get("project_name") or f"(id {proj_id})"
        try:
            _submit_sync(proj_id, name,
                         no_vectors=cfg.get("no_vectors", False),
                         prune=cfg.get("prune", False))
        except Exception as e:
            sys.stderr.write(f"[scheduler] failed to submit sync for {proj_id}: {e}\n")
            sys.stderr.flush()


def _loop():
    """The scheduler thread body: tick every SYNC_TICK seconds until stopped."""
    while not _stop.is_set():
        try:
            _tick()
        except Exception as e:
            sys.stderr.write(f"[scheduler] tick error: {e}\n")
            sys.stderr.flush()
        _stop.wait(config.SYNC_TICK)


def start():
    """Start the scheduler daemon thread (idempotent)."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="jama-scheduler", daemon=True)
    _thread.start()


def stop():
    """Signal the scheduler to stop and wait for it to exit."""
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=config.SYNC_TICK + 5)
    # best-effort: cancel any in-flight auto-sync jobs so they don't outlive the service
    for j in jobs.list_jobs(limit=200):
        if j.get("kind") == "auto-sync" and j.get("state") in ("queued", "running"):
            jobs.cancel(j["id"])


def get_status():
    """Per-project scheduler status for the /api/admin/sync overview."""
    out = []
    for proj_id in cache.cached_project_ids():
        cfg = sync_config.get(proj_id)
        meta = cache.read_meta(proj_id) or {}
        last = cfg.get("last_sync")
        interval = sync_config.effective_interval(proj_id)
        next_sync = (last + interval) if last else None
        out.append({
            "project": proj_id,
            "name": meta.get("project_name"),
            "enabled": cfg.get("enabled", True),
            "interval": interval,
            "no_vectors": cfg.get("no_vectors", False),
            "prune": cfg.get("prune", False),
            "last_sync": last,
            "next_sync": next_sync,
            "last_result": cfg.get("last_result"),
            "last_error": cfg.get("last_error"),
            "syncing": is_syncing(proj_id),
        })
    return out
