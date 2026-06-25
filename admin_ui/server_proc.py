"""Launch / probe / stop the `server` HTTP service as a child process.

The GUI auto-launches the service if `GET /api/health` is unreachable, so a
single double-click of `admin_ui.pyw` brings the whole stack up. The child runs
detached from the GUI's console (none, under pythonw) with stdout/stderr
redirected to a log file in the data dir, so a crash is diagnosable. On GUI
shutdown the child is terminated (best-effort; a separately-started service is
left running — see `started_by_us`).

Standard library only (subprocess + the client's health probe).
"""

import os
import subprocess
import sys
import time

from .client import ApiUnreachableError, server_base


def _server_log_path():
    """Where the auto-launched service's stdout/stderr go (in the data dir)."""
    try:
        from server import config
        return str(config.user_data_dir() / "admin_ui_server.log")
    except Exception:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "admin_ui_server.log")


def probe(timeout=15, once=10):
    """Return True if the service answers /api/health within `timeout` seconds.

    `once` is the per-request timeout. The first /api/health on a fresh service
    process can take several seconds: it runs vectors.gpu_diagnostic() (nvidia-smi
    + torch import) with no cache yet. A short per-request timeout (the old 4s)
    would abort mid-response -> the server logs ConnectionAbortedError and probe
    reports not-ready even though the service IS up. 10s comfortably covers the
    cold-start GPU diagnostic; subsequent calls hit the 30s gpu_diagnostic cache."""
    from .client import _request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            _request("GET", "/api/health", timeout=once)
            return True
        except Exception:
            time.sleep(0.5)
    return False


class ServerProc:
    """Owns an optional child service process. `ensure_running()` probes first
    and only launches if needed (so a pre-existing service is reused, not
    duplicated). `started_by_us` records whether WE started it (so shutdown
    only stops what we started)."""

    def __init__(self):
        self.proc = None
        self.started_by_us = False

    def ensure_running(self, on_status=None):
        """Probe; if unreachable, launch `python -m server serve` and wait for
        readiness. `on_status(msg)` is called with human progress lines. Returns
        True if the service is reachable on return."""
        def _tell(m):
            if on_status:
                try:
                    on_status(m)
                except Exception:
                    pass
        if probe(timeout=8):
            self.started_by_us = False
            _tell("服务已运行 / service already running")
            return True
        _tell("正在启动服务 / starting service …")
        log = _server_log_path()
        try:
            os.makedirs(os.path.dirname(log), exist_ok=True)
        except OSError:
            pass
        # The child must run from the project root so `-m server` resolves the
        # `server` package. When the GUI is launched by double-clicking admin_ui.pyw,
        # the OS sets the cwd to System32 (or the user dir), NOT the project — so
        # without an explicit cwd the child dies with "No module named server".
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # pythonw has no console; the service prints to its log. CREATE_NO_WINDOW
        # keeps a launched-from-console GUI from spawning a second console.
        env = dict(os.environ)
        # PYTHONPATH belt-and-suspenders: cwd already covers it, but an explicit
        # entry makes -m server resolve even if the child later chdir's.
        pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = project_root + (os.pathsep + pp if pp else "")
        kwargs = {"stdout": open(log, "ab"), "stderr": subprocess.STDOUT,
                  "stdin": subprocess.DEVNULL, "cwd": project_root, "env": env}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.proc = subprocess.Popen([sys.executable, "-m", "server", "serve"], **kwargs)
        except OSError as e:
            _tell(f"启动失败 / launch failed: {e}")
            return False
        self.started_by_us = True
        _tell("等待就绪 / waiting for readiness …")
        if probe(timeout=40):
            _tell("服务就绪 / service ready")
            return True
        _tell("服务未在超时内就绪 / service did not become ready (see log)")
        return False

    def stop(self):
        """Terminate the child we started (if any). A pre-existing service is
        left running. Best-effort: never raises."""
        if self.proc is None or not self.started_by_us:
            return
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        except Exception:
            pass
        finally:
            self.proc = None
            self.started_by_us = False

    def stop_now(self):
        """Force-stop the service, REGARDLESS of who started it.

        First asks the service to self-shutdown via POST /api/admin/shutdown —
        this works for ANY service (GUI-launched child OR an externally-started
        `python -m server serve` in another terminal), because the service exits
        itself. Falls back to terminating a child process we own only if the HTTP
        call can't reach it (e.g. already gone, or frozen mid-request). Returns
        True if the service was stopped (either way), False if it's still up."""
        # 1) ask the service to die (handles the externally-started case)
        stopped = self._http_shutdown()
        # 2) if we ALSO own a child proc and it's somehow still alive, kill it
        if not stopped and self.proc is not None:
            stopped = self._kill_child()
        # 3) whether we killed via HTTP or proc, drop the child reference so a
        # later ensure_running() starts fresh (the old Popen points at a dead proc)
        if stopped:
            self.proc = None
            self.started_by_us = False
        return stopped

    def _http_shutdown(self):
        """POST /api/admin/shutdown, then confirm the service is GONE. Returns
        True once the service no longer answers /api/health.

        Note: we can't reuse probe() for the confirmation — probe returns True
        on the FIRST successful health check, and the service stays alive ~0.5s
        after acknowledging shutdown. A probe fired in that window would hit a
        still-alive service, return True, and we'd wrongly conclude 'still up'.
        So instead we poll until health is UNREACHABLE (the service has exited)."""
        try:
            from .client import _request
            _request("POST", "/api/admin/shutdown", sync_retries=0, timeout=8)
        except Exception:
            pass  # unreachable / already gone / connection aborted on exit — fine
        # poll until the service stops answering (it self-exits ~0.5s after
        # responding); give it up to 8s to actually die.
        from .client import _request as _req
        deadline = time.time() + 8
        while time.time() < deadline:
            try:
                _req("GET", "/api/health", timeout=3, sync_retries=0)
                # still alive — service hasn't exited yet, keep waiting
                time.sleep(0.3)
            except Exception:
                return True  # unreachable => shutdown took effect
        return False  # still answering after 8s => shutdown failed

    def _kill_child(self):
        """Terminate a child process we launched (fallback when HTTP shutdown
        can't reach a frozen service). Best-effort."""
        if self.proc is None:
            return False
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        except Exception:
            pass
        finally:
            self.proc = None
            self.started_by_us = False
        return True

    def is_running(self):
        """True if the service currently answers /api/health (quick probe).
        Used by the GUI's start/stop buttons to reflect the real state. Uses a
        short per-request timeout (4s): if the service is up, /api/health hits
        the gpu_diagnostic cache and returns fast; a cold service under 4s is
        treated as 'not yet' rather than blocking the button."""
        return probe(timeout=3, once=4)
