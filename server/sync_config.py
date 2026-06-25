"""Per-project sync schedule config, persisted to a single schedule.json.

The resident service's scheduler reads this to decide which projects to auto-sync
and how often. Each project entry:
    {
      "enabled": bool,            # is auto-sync on for this project?
      "interval": int | null,     # seconds; null -> use SYNC_DEFAULT_INTERVAL
      "no_vectors": bool,         # skip vector refresh during auto-sync
      "prune": bool,              # also prune server-side deletions
      "last_sync": float | null,  # epoch of the last successful sync
      "last_result": str | null,  # short summary of the last sync (e.g. "upserted=3")
      "last_error": str | null,   # short error string if the last sync failed
    }

The file is read fresh on each access (cheap) so edits via HTTP/CLI are seen
immediately by the scheduler thread. Writes are atomic (temp + os.replace).
"""

import json
import os
import tempfile
import threading
import time

from . import config

_lock = threading.Lock()  # serialize writes (reads are lock-free; JSON parse is atomic)


def _path():
    return config.user_data_dir() / "schedule.json"


def load():
    """Return the full schedule dict {proj_id(str): {...}}. Empty dict if absent/corrupt."""
    p = _path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save(cfg):
    """Atomically write the full schedule dict (lock-protected for external callers;
    internal callers that already hold _lock use _write_unlocked)."""
    with _lock:
        _write_unlocked(cfg)


def _write_unlocked(cfg):
    p = _path()
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".schedule-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(p))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _default_entry():
    return {"enabled": True, "interval": None, "no_vectors": False, "prune": False,
            "last_sync": None, "last_result": None, "last_error": None}


def get(proj_id):
    """Return the entry for proj_id (with defaults filled), or a fresh default entry
    if none exists yet. Never returns None — callers can rely on the keys being present."""
    cfg = load()
    e = dict(_default_entry())
    e.update(cfg.get(str(proj_id), {}))
    return e


def set_fields(proj_id, **overrides):
    """Update one or more fields for proj_id and persist. Only known fields are kept;
    unknown overrides are ignored. Returns the updated entry."""
    valid = {"enabled", "interval", "no_vectors", "prune"}
    with _lock:
        cfg = load()
        e = dict(_default_entry())
        e.update(cfg.get(str(proj_id), {}))
        for k, v in overrides.items():
            if k in valid and v is not None:
                e[k] = v
        # clamp interval to the floor (None means "use default")
        if e["interval"] is not None:
            try:
                e["interval"] = max(int(e["interval"]), config.SYNC_MIN_INTERVAL)
            except (TypeError, ValueError):
                e["interval"] = None
        cfg[str(proj_id)] = e
        _write_unlocked(cfg)
    return e


def record_result(proj_id, *, ok, summary=None, error=None):
    """Stamp the last sync outcome (success or failure). Called by the scheduler
    after each auto-sync attempt."""
    with _lock:
        cfg = load()
        e = dict(_default_entry())
        e.update(cfg.get(str(proj_id), {}))
        if ok:
            e["last_sync"] = time.time()
            e["last_result"] = summary
            e["last_error"] = None
        else:
            e["last_error"] = error
        cfg[str(proj_id)] = e
        _write_unlocked(cfg)


def remove(proj_id):
    """Delete a project's schedule entry (e.g. when its cache is purged)."""
    with _lock:
        cfg = load()
        if str(proj_id) in cfg:
            del cfg[str(proj_id)]
            _write_unlocked(cfg)


def effective_interval(proj_id):
    """The actual interval used: the project's, or the default, clamped to the floor."""
    e = get(proj_id)
    iv = e.get("interval")
    if iv is None:
        return config.SYNC_DEFAULT_INTERVAL
    try:
        return max(int(iv), config.SYNC_MIN_INTERVAL)
    except (TypeError, ValueError):
        return config.SYNC_DEFAULT_INTERVAL
