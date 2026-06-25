"""Cross-process file lock for serializing cache writes.

The per-project `threading.Lock` in `jobs.py` only serializes builds WITHIN one
process. But the CLI (`python -m server admin init`) and the resident `serve`
process are DIFFERENT processes — both can write the same project's cache. Without
a cross-process lock, two concurrent builds of the same project race on the
temp+swap (the later swap wins, silently losing the other's updates) or worse,
corrupt the live cache.

This module provides a re-entrant (per-thread) cross-process lock keyed by a
lock file next to the cache. Re-entrancy lets `sync_project` hold the lock while
calling `incremental_sync` / `reconcile_deletions` / `refresh_vectors` (which also
lock) without deadlocking. Cross-PROCESS mutual exclusion is still enforced.

Windows uses `msvcrt.locking` (blocking `LK_LOCK`); POSIX uses `fcntl.flock`.
No third-party dependency — standard library only (per the project's design).
"""

import os
import threading
import time

try:
    import msvcrt

    def _lock_fd(fd):
        # LK_LOCK blocks (retries internally) until the lock is acquired.
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

    def _unlock_fd(fd):
        try:
            # rewind so locking() unlocks the same byte we locked
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
except ImportError:  # POSIX
    import fcntl

    def _lock_fd(fd):
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock_fd(fd):
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


# Per-thread set of lock paths currently held by THIS thread (re-entrancy guard).
# Cross-thread mutual exclusion within a process is already handled by jobs'
# threading.Lock; this only prevents a single thread from self-deadlocking when
# sync_project -> incremental_sync both try to acquire the same file lock.
_local = threading.local()


class file_lock:
    """Context manager: acquire a cross-process exclusive lock on `path`.

    Re-entrant within the same thread (a no-op nested acquire). Blocks across
    processes/threads until the lock is available. The lock file is created if
    absent; it is NOT deleted on release (left for reuse; it's tiny)."""

    def __init__(self, path):
        self.path = str(path)
        self._fd = None
        self._acquired = False

    def __enter__(self):
        held = getattr(_local, "held", None)
        if held is None:
            held = set()
            _local.held = held
        if self.path in held:
            self._acquired = False
            return self
        # ensure parent dir exists (lock file lives next to the cache)
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR)
        _lock_fd(self._fd)
        self._acquired = True
        held.add(self.path)
        return self

    def __exit__(self, *exc):
        if self._acquired:
            _unlock_fd(self._fd)
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            self._acquired = False
            held = getattr(_local, "held", None)
            if held is not None:
                held.discard(self.path)
        return False


def lock_path_for(proj_id):
    """The lock file path for a project's main cache (sibling of the .db)."""
    from . import config
    return config.user_data_dir() / f".lock-{proj_id}"


def lock_path_for_vec(proj_id):
    """The lock file path for a project's VECTOR index (sibling of the .vec.db).

    Separate from the main-cache lock so a vector build/refresh and an unrelated
    main-cache build on DIFFERENT projects don't contend, while still serializing
    concurrent writers of the SAME project's vec.db across processes (CLI vs. the
    resident service). Lock ordering when both are held: main -> vec (only
    _apply_deletions nests them), so there is no deadlock cycle."""
    from . import config
    return config.user_data_dir() / f".lock-vec-{proj_id}"
