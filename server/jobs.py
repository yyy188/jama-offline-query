"""Background job queue for long admin tasks (init/rebuild/update/vectors-build).

A job is a unit of background work that runs in its own thread, reports progress,
and can be cancelled (best-effort: the worker checks the cancel flag at wave
boundaries). The same project is never built concurrently — a per-project lock
serializes build jobs so the cache is never raced on. Completed jobs are kept in
history (bounded) so clients can poll results / errors.

Jobs are identified by a short id (job_<n>). State machine:
    queued -> running -> (done | failed | cancelled)
"""

import itertools
import threading
import time
import traceback
from collections import deque

from . import cache, config, vectors

_lock = threading.Lock()            # guards _jobs, _counter, _project_locks holders
_counter = itertools.count(1)
_jobs = {}                          # job_id -> Job
_done_history = deque(maxlen=50)    # recent finished job_ids (for `jobs list`)
_project_locks = {}                 # proj_id -> threading.Lock (created on demand)
_queue = deque()                    # FIFO of pending job_ids — drained by ONE worker
_worker_started = False             # guard so we start the single worker once
_queue_cv = threading.Condition()   # wakes the worker when a job is enqueued


class Job:
    def __init__(self, jid, kind, project, runner):
        self.id = jid
        self.kind = kind              # "init" | "rebuild" | "update" | "vectors_build" | ...
        self.project = project        # proj_id (int) or None
        self.runner = runner          # callable(progress, cancel_check) -> result
        self.state = "queued"
        self.progress = {"done": 0, "total": None, "pct": 0, "label": ""}
        self.result = None
        self.error = None
        self.created_at = time.time()
        self.started_at = None
        self.finished_at = None
        self._cancel = threading.Event()
        self._thread = None
        # whole-job retry state (download jobs only — see _RETRYABLE_KINDS)
        self.attempt = 0              # 1-based current attempt
        self.last_error = None        # most recent attempt's error (for the running label)

    def to_dict(self):
        return {
            "id": self.id, "kind": self.kind, "project": self.project,
            "state": self.state, "progress": self.progress,
            "result": self.result, "error": self.error,
            "created_at": self.created_at, "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_s": round(self.finished_at - self.started_at, 1)
                          if (self.started_at and self.finished_at) else None,
            "attempt": self.attempt, "max_attempts": max_attempts_for(self.kind),
        }


def _make_progress(job):
    """Build a progress callback that updates job.progress (thread-safe)."""
    def cb(done, total, label):
        with _lock:
            job.progress = {"done": done, "total": total,
                            "pct": (int(done * 100 / total) if total else 0), "label": label or ""}
    return cb


def _cancel_check(job):
    """Returns True if the job was cancelled (worker should raise CancelledError)."""
    return job._cancel.is_set()


class Cancelled(Exception):
    pass


# Download/build jobs retry as a WHOLE on failure: they're idempotent (incremental
# sync resumes from the watermark; a rebuild starts fresh). This covers the case
# where a single page fails all 6 api_get retries mid-sync — without it, a
# multi-hour init dies on one transient blip. Deps-install / model-download are
# NOT retried here (different failure modes — a half-installed package / partial
# download is better surfaced than blindly re-run).
_RETRYABLE_KINDS = {"init", "rebuild", "update", "sync", "vectors-build", "vectors-rebuild"}
_MAX_ATTEMPTS = 3          # total tries per download job (1 initial + 2 retries)
_RETRY_BACKOFF = (0, 10, 20)   # seconds to wait before attempt N (index 0 = first try, no wait)


def max_attempts_for(kind):
    """How many total attempts a job of this kind gets (1 = no retry)."""
    return _MAX_ATTEMPTS if kind in _RETRYABLE_KINDS else 1


def _run(job, proj_id):
    """Worker body: acquire the per-project lock, run the runner, set terminal state."""
    # Serialize builds on the same project (and the shared model download).
    plock = None
    if proj_id is not None:
        with _lock:
            plock = _project_locks.setdefault(proj_id, threading.Lock())
    try:
        if plock is not None:
            plock.acquire()
        job.started_at = time.time()
        job.state = "running"
        max_attempts = max_attempts_for(job.kind)
        attempts_log = []   # [(attempt, error_str)] for the final error summary
        while True:
            job.attempt += 1
            if job.attempt > 1:
                # back off before a retry (but not if cancelled)
                if _cancel_check(job):
                    raise Cancelled()
                wait = _RETRY_BACKOFF[min(job.attempt - 1, len(_RETRY_BACKOFF) - 1)]
                with _lock:
                    job.progress = {"done": 0, "total": None, "pct": 0,
                                    "label": f"重试 {job.attempt}/{max_attempts} (等待 {wait}s) / retry in {wait}s"}
                time.sleep(wait)
            try:
                if _cancel_check(job):
                    raise Cancelled()
                # tag the running label with the attempt so the GUI shows which try
                _make_progress(job)(0, None, f"尝试 {job.attempt}/{max_attempts}")
                job.result = job.runner(_make_progress(job), lambda: _cancel_check(job))
                job.state = "cancelled" if _cancel_check(job) else "done"
                break  # success (or cancelled) — stop retrying
            except Cancelled:
                job.state = "cancelled"
                break
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                job.last_error = err
                attempts_log.append((job.attempt, err))
                if job.attempt < max_attempts and not _cancel_check(job):
                    # retry: log this attempt and loop again (label updated at top)
                    continue
                # exhausted (or non-retryable) — record the full summary
                job.state = "failed"
                tail = traceback.format_exc()[-800:]
                if len(attempts_log) > 1:
                    summary = "; ".join(f"#{a}: {e[:120]}" for a, e in attempts_log)
                    job.error = f"failed after {len(attempts_log)} attempts — {summary}\n{tail}"
                else:
                    job.error = f"{err}\n{tail}"
                break
    finally:
        if plock is not None:
            try:
                plock.release()
            except RuntimeError:
                pass
        job.finished_at = time.time()
        with _lock:
            _done_history.append(job.id)
            _evict_finished()


# keep at most this many finished jobs in _jobs (older ones are dropped to bound memory)
_MAX_FINISHED_JOBS = 100


def _evict_finished():
    """Drop the oldest finished jobs beyond _MAX_FINISHED_JOBS so long-running
    services don't accumulate unbounded job state in memory. Called under _lock."""
    finished = [j for j in _jobs.values()
                if j.state in ("done", "failed", "cancelled")]
    if len(finished) <= _MAX_FINISHED_JOBS:
        return
    # evict the oldest by finished_at
    finished.sort(key=lambda j: j.finished_at or 0)
    for j in finished[:len(finished) - _MAX_FINISHED_JOBS]:
        _jobs.pop(j.id, None)


def _worker_loop():
    """The SINGLE job worker: pulls jobs from the queue FIFO and runs them ONE AT
    A TIME. This makes every job strictly serial — no two jobs run concurrently,
    even for different projects. (The per-project plock in _run is now redundant
    for serialization but kept as defense-in-depth.) A worker error never kills
    the loop — the queue is always drained."""
    while True:
        with _queue_cv:
            while not _queue:
                _queue_cv.wait()
            jid = _queue.popleft()
        with _lock:
            job = _jobs.get(jid)
        if job is None:   # evicted/purged before it ran
            continue
        try:
            _run(job, job.project)
        except Exception:
            # _run already records state/error; this only guards against a bug in
            # _run itself leaving the job stuck in 'running'. Never crash the worker.
            with _lock:
                if job.state == "running":
                    job.state = "failed"
                    job.error = (job.error or "") + "\n[worker guard] _run raised unexpectedly"
                    job.finished_at = time.time()


def _ensure_worker():
    """Start the single serial worker thread once (idempotent under _lock)."""
    global _worker_started
    if _worker_started:
        return
    _worker_started = True
    threading.Thread(target=_worker_loop, name="jobs-worker", daemon=True).start()


def submit(kind, project, runner):
    """Submit a background job. Returns the job_id immediately. `runner` is
    callable(progress_cb, cancel_check) -> result.

    Jobs run STRICTLY SERIALLY (one at a time, in submission order) on a single
    worker thread — see _worker_loop. This avoids hammering Jama with N parallel
    pulls when batching many projects."""
    with _lock:
        jid = f"job_{next(_counter)}"
        job = Job(jid, kind, project, runner)
        _jobs[jid] = job
        _queue.append(jid)
        _ensure_worker()
    with _queue_cv:
        _queue_cv.notify()
    return jid


def get(jid):
    """Return a job's dict, or None if unknown."""
    with _lock:
        j = _jobs.get(jid)
    return j.to_dict() if j else None


def list_jobs(limit=50):
    """Recent jobs (running first, then most-recently-finished)."""
    with _lock:
        items = [j.to_dict() for j in _jobs.values()]
    items.sort(key=lambda j: (j["state"] == "running", j["created_at"]), reverse=True)
    return items[:limit]


def cancel(jid):
    """Best-effort cancel: sets the flag; the worker exits at the next wave boundary.
    Returns True if the job existed and was running/queued."""
    with _lock:
        j = _jobs.get(jid)
    if not j or j.state not in ("queued", "running"):
        return False
    j._cancel.set()
    return True


def purge_history():
    """Remove finished jobs from the registry (keeps running ones). Returns count."""
    with _lock:
        keep = {}
        removed = 0
        for jid, j in _jobs.items():
            if j.state in ("done", "failed", "cancelled"):
                removed += 1
            else:
                keep[jid] = j
        _jobs.clear()
        _jobs.update(keep)
        _done_history.clear()
    return {"removed": removed}
