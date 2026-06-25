"""Shared base for the tabs — holds a frame, a back-reference to the App (for
the shared HttpClient + log), and a no-op `update(snap)` the Monitor calls.
Each tab subclasses this and builds its UI inside `self.frame`."""

import tkinter as tk
from tkinter import messagebox, ttk

from .client import ApiUnreachableError, StatusCodeError


class TabBase:
    def __init__(self, parent, app):
        self.app = app
        self.frame = ttk.Frame(parent)
        self.client = app.client
        self.log = app.log

    def update(self, snap):
        """Called on the Tk main thread with each monitor snapshot. Override."""
        pass

    # ---- helpers shared across tabs ----------------------------------------
    def run_async(self, fn, on_done=None, on_error=None):
        """Run a blocking client call on a worker thread, then deliver the result
        (or error) to the Tk main thread. Keeps the UI responsive during long
        fetches (doctor, cache-verify)."""
        import threading

        def worker():
            try:
                res = fn()
                if on_done:
                    self.app.root.after(0, lambda: on_done(res))
            except Exception as e:
                if on_error:
                    self.app.root.after(0, lambda: on_error(e))
                else:
                    self.app.root.after(0, lambda: self.log.log(f"出错: {e}", "FAIL"))
        threading.Thread(target=worker, name="tab-async", daemon=True).start()

    def run_action(self, fn, *, ok_msg, ok_title="完成", refresh=True, ok_show=True):
        """Run a client call async; on success show an info popup (ok_msg), on
        failure show an error popup WITH THE REASON. Always logs. This is the
        single entry point that gives every GUI button visible feedback.

        ok_show=False suppresses the success popup (for ops where a log line is
        enough but failure must still pop). refresh triggers a monitor refresh
        after success so the UI reflects the new state immediately."""
        def on_done(res):
            self.log.log(f"{ok_title}: {ok_msg}", "OK")
            if ok_show:
                messagebox.showinfo(ok_title, ok_msg, parent=self.app.root)
            if refresh:
                self.app.monitor.refresh_now()

        def on_error(e):
            reason = _format_error(e)
            self.log.log(f"{ok_title} 失败: {reason}", "FAIL")
            messagebox.showerror(f"{ok_title} 失败", reason, parent=self.app.root)
        self.run_async(fn, on_done=on_done, on_error=on_error)

    def _fmt_epoch(self, v):
        if not v:
            return "—"
        try:
            import time
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(v)))
        except (TypeError, ValueError):
            return str(v)


def _format_error(e):
    """Turn a client exception into a human-readable string (Chinese + cause).
    ApiUnreachableError -> 'service not running'; StatusCodeError -> its server
    message + error code; anything else -> repr."""
    if isinstance(e, ApiUnreachableError):
        return f"服务未运行或不可达 / service unreachable\n\n{e}\n\n请先点「启动服务」。"
    if isinstance(e, StatusCodeError):
        msg = str(e) or e.code
        parts = [f"操作失败 ({e.code})"]
        if msg and msg != e.code:
            parts.append(msg)
        if e.hint:
            parts.append(f"提示: {e.hint}")
        return "\n\n".join(parts)
    return f"{type(e).__name__}: {e}"

