"""Background monitor: auto-refreshes service + project state and alerts.

A daemon thread ticks every `interval` seconds, fetches health / sync / jobs /
projects-overview from the service, and hands the snapshot to the Tk main thread
via `root.after(0, cb)`. It detects three alert conditions and surfaces them:
  * service down         (a previously-OK probe now fails)
  * a job newly failed   (state flipped to failed since last tick)
  * a sync newly errored (a project's last_error appeared/changed since last tick)

On an alert it calls the optional `on_alert(text)` hook (the App beeps + logs).
Each tick is fully wrapped so a single fetch failure can never kill the loop —
mirrors the scheduler's resilience. The monitor never touches widgets directly.
"""

import threading
import time

from .client import ApiUnreachableError, HttpClient, StatusCodeError


class Monitor:
    """Owns the refresh thread. `start()` once; `stop()` on shutdown.

    `on_snapshot(snapshot)` and `on_alert(text)` are called on the Tk main
    thread (via root.after). `snapshot` is a dict with keys:
        reachable(bool), health(dict|None), sync(list|None), jobs(list|None),
        projects(list|None), error(str|None), fetched_at(float)."""

    def __init__(self, root, interval=15, on_snapshot=None, on_alert=None):
        self.root = root
        self.interval = interval
        self.on_snapshot = on_snapshot
        self.on_alert = on_alert
        self.client = HttpClient()
        self._stop = threading.Event()
        self._thread = None
        # alert state: track last-seen values to detect *new* failures only
        self._was_reachable = None
        self._failed_jobs = set()        # job ids known to be failed
        self._sync_errors = {}           # proj_id -> last_error string
        self._tick_count = 0

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="admin-monitor",
                                        daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 2)

    def set_interval(self, seconds):
        self.interval = max(5, int(seconds))

    def refresh_now(self):
        """Trigger one immediate tick (non-blocking; runs on the worker thread)."""
        threading.Thread(target=self._tick, name="admin-monitor-now",
                         daemon=True).start()

    # ---- the loop ----------------------------------------------------------
    def _loop(self):
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(self.interval)

    def _tick(self):
        snap = self._collect()
        alerts = self._detect_alerts(snap)
        # hand both to the main thread
        try:
            self.root.after(0, lambda s=snap: self._deliver(s, alerts))
        except RuntimeError:
            pass  # root already destroyed (shutdown) — drop quietly

    def _collect(self):
        """Fetch the dashboard/monitor endpoints; never raises. Missing pieces are None."""
        snap = {"reachable": False, "health": None, "sync": None, "jobs": None,
                "projects": None, "model": None,
                "error": None, "fetched_at": time.time()}
        try:
            snap["health"] = self.client.health()
            snap["reachable"] = True
        except ApiUnreachableError as e:
            snap["error"] = f"服务不可达 / service unreachable: {e}"
            return snap
        except Exception as e:
            snap["error"] = f"health 探测失败: {e}"
            return snap
        # these are best-effort: a partial outage shouldn't blank the whole UI.
        # sync_list/admin_projects return {"projects":[...]}; jobs_list returns
        # {"jobs":[...]} — extract the inner list for each so tabs get a bare list
        # (and a None never silently empties a tab).
        getters = [("sync", lambda: self.client.sync_list().get("projects")),
                   ("jobs", lambda: self.client.jobs_list().get("jobs")),
                   ("projects", lambda: self.client.admin_projects().get("projects")),
                   ("model", self.client.model_status)]
        for key, fn in getters:
            try:
                snap[key] = fn()
            except Exception:
                snap[key] = None
        return snap

    def _detect_alerts(self, snap):
        """Compare against last tick; return list of alert strings (new failures)."""
        alerts = []
        reachable = snap["reachable"]
        # service down transition
        if self._was_reachable and not reachable:
            alerts.append("⚠ 服务掉线 / service DOWN — " + (snap.get("error") or "unreachable"))
        self._was_reachable = reachable
        if not reachable:
            return alerts  # nothing else to check
        # newly-failed jobs
        for j in (snap.get("jobs") or []):
            jid = j.get("id")
            st = j.get("state")
            if st == "failed" and jid not in self._failed_jobs:
                self._failed_jobs.add(jid)
                alerts.append(f"⚠ 任务失败 / job failed: {jid} ({j.get('kind')}) — "
                              + (j.get("error") or "")[:120])
            elif st in ("done", "cancelled"):
                self._failed_jobs.discard(jid)
        # newly-errored syncs
        for s in (snap.get("sync") or []):
            pid = s.get("project")
            err = s.get("last_error")
            prev = self._sync_errors.get(pid)
            if err and err != prev:
                alerts.append(f"⚠ 同步失败 / sync error: 项目 {pid} — {err[:120]}")
            self._sync_errors[pid] = err
        return alerts

    def _deliver(self, snap, alerts):
        """Runs on the Tk main thread."""
        if self.on_snapshot:
            try:
                self.on_snapshot(snap)
            except Exception:
                pass  # a tab update bug must never kill the monitor callback
        for a in alerts:
            if self.on_alert:
                try:
                    self.on_alert(a)
                except Exception:
                    pass
