"""App — the top-level window controller.

Wires the Notebook tabs, the status banner, the menu, and the refresh-interval
control. Owns the shared HttpClient, the Monitor, and the ServerProc. The
Monitor hands each snapshot to `on_snapshot`, which fans it out to every tab's
`update(snapshot)` so tabs stay decoupled from the fetch machinery.

Tabs are imported lazily in `_build_tabs` so a missing/slow tab import can't
block the whole window, and so `python -c "import admin_ui"` stays light.
"""

import tkinter as tk
from tkinter import messagebox, ttk


class App:
    def __init__(self, root):
        self.root = root
        from .client import HttpClient
        from .monitor import Monitor
        from .server_proc import ServerProc
        from .widgets import StatusBanner
        self.client = HttpClient()
        self.server = ServerProc()
        self.banner = StatusBanner(root)
        self.banner.pack(fill="x")
        # control bar: refresh interval + manual refresh + server status
        bar = ttk.Frame(root)
        bar.pack(fill="x", padx=6, pady=4)
        ttk.Label(bar, text="刷新间隔 / refresh (s):").pack(side="left")
        self.interval_var = tk.IntVar(value=15)
        ttk.Spinbox(bar, from_=5, to=600, width=5, textvariable=self.interval_var,
                    command=self._on_interval_change).pack(side="left", padx=4)
        ttk.Button(bar, text="立即刷新 / refresh", command=self._manual_refresh).pack(side="left", padx=4)
        self.svc_label = ttk.Label(bar, text="服务: 连接中…")
        self.svc_label.pack(side="left", padx=8)
        ttk.Button(bar, text="启动服务", command=self._start_service).pack(side="left", padx=4)
        ttk.Button(bar, text="关闭服务", command=self._stop_service).pack(side="left", padx=4)
        # shared log pane + status line are CREATED early (tabs read app.log in
        # their __init__) but packed AFTER the notebook so they sit below it.
        from .widgets import LogPane
        self.log = LogPane(root, height=7)
        self.status = ttk.Label(root, text="就绪 / ready", anchor="w")
        # notebook + tabs
        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True, padx=6, pady=4)
        # monitor created BEFORE tabs: several tabs reference app.monitor in
        # their __init__ (the refresh buttons). It's not started until the
        # service is reachable (see _launch_server).
        self.monitor = Monitor(root, interval=15,
                               on_snapshot=self._on_snapshot,
                               on_alert=self._on_alert)
        self.tabs = self._build_tabs()
        # now pack the (already-created) log + status below the notebook
        self.log.pack(fill="x", padx=6, pady=4)
        self.status.pack(fill="x", padx=6)
        self._menu()
        self.log.log("管理控制台启动 / admin console started", "OK")
        self._launch_server()

    # ---- build tabs --------------------------------------------------------
    def _build_tabs(self):
        tabs = {}
        # each tab class: (key, label, module, class_name)
        spec = [("dashboard", "概览 Dashboard", "tab_dashboard", "DashboardTab"),
                ("projects", "项目 Projects", "tab_projects", "ProjectsTab"),
                ("sync", "同步 Sync", "tab_sync", "SyncTab"),
                ("jobs", "任务 Jobs", "tab_jobs", "JobsTab"),
                ("tools", "工具 Tools", "tab_tools", "ToolsTab"),
                ("query", "查询 Query", "tab_query", "QueryTab")]
        for key, label, mod, cls in spec:
            try:
                m = __import__(f"admin_ui.{mod}", fromlist=[cls])
                tab = getattr(m, cls)(self.nb, app=self)
                self.nb.add(tab.frame, text=label)
                tabs[key] = tab
            except Exception as e:
                # a broken tab shouldn't blank the window — show a placeholder
                ph = ttk.Frame(self.nb)
                ttk.Label(ph, text=f"标签加载失败 / tab load failed: {e}").pack(padx=20, pady=20)
                self.nb.add(ph, text=label + " ⚠")
        return tabs

    # ---- server launch + monitor lifecycle ---------------------------------
    def _launch_server(self):
        """Probe + auto-launch the service in a worker thread (non-blocking)."""
        self.banner.set("info", "正在连接服务 / connecting to service …")

        def worker():
            ok = self.server.ensure_running(on_status=self._log_threadsafe)

            def done():
                if ok:
                    self.banner.set("ok", "服务已连接 / service connected")
                    self.log.log("服务已连接 / service connected", "OK")
                    self.monitor.start()  # begin auto-refresh once reachable
                    self.monitor.refresh_now()
                else:
                    self.banner.set("down", "服务未就绪 / service not ready — 查看日志 / see log")
                    self.log.log("服务未就绪，请手动启动: python -m server serve", "FAIL")
            self.root.after(0, done)
        import threading
        threading.Thread(target=worker, name="server-launch", daemon=True).start()

    def _log_threadsafe(self, msg):
        try:
            self.root.after(0, lambda: self.log.log(msg, "INFO"))
        except RuntimeError:
            pass

    # ---- explicit start / stop service (toolbar buttons) -------------------
    def _start_service(self):
        """Toolbar 「启动服务」: launch the service if not running (worker thread).
        Reuses ServerProc.ensure_running so the auto-launch path is shared. The
        monitor (already running) picks up the new state on its next tick; we also
        nudge an immediate refresh once ready."""
        if self.server.is_running():
            self.log.log("服务已在运行 / service already running", "INFO")
            self.monitor.refresh_now()
            return
        self.banner.set("info", "正在启动服务 / starting service …")
        self.log.log("手动启动服务 / manually starting service …", "INFO")

        def worker():
            ok = self.server.ensure_running(on_status=self._log_threadsafe)

            def done():
                if ok:
                    self.banner.set("ok", "服务已启动 / service started")
                    self.log.log("服务已启动 / service started", "OK")
                    self.monitor.refresh_now()
                    messagebox.showinfo("启动服务", "服务已启动 / service started.", parent=self.root)
                else:
                    self.banner.set("down", "服务未就绪 / service not ready — 查看日志")
                    self.log.log("服务未就绪，详见日志 / service not ready (see log)", "FAIL")
                    messagebox.showerror("启动服务", "服务未在超时内就绪 / service did not become ready.\n\n请查看底部日志，或手动运行: python -m server serve", parent=self.root)
            self.root.after(0, done)
        import threading
        threading.Thread(target=worker, name="server-start", daemon=True).start()

    def _stop_service(self):
        """Toolbar 「关闭服务」: force-stop the service via POST /api/admin/shutdown
        (the service exits itself, so this works whether WE launched it or it was
        started externally in another terminal). Falls back to killing a child
        process we own if the service is frozen and can't answer HTTP."""
        if not self.server.is_running():
            messagebox.showinfo("关闭服务", "服务未在运行 / service not running.", parent=self.root)
            return
        self.banner.set("warn", "正在关闭服务 / stopping service …")
        self.log.log("关闭服务 / stopping service (force) …", "INFO")

        def worker():
            stopped = self.server.stop_now()

            def done():
                if stopped:
                    self.banner.set("down", "服务已关闭 / service stopped")
                    self.log.log("服务已关闭 / service stopped", "OK")
                    messagebox.showinfo("关闭服务", "服务已关闭 / service stopped.", parent=self.root)
                else:
                    self.banner.set("down", "服务关闭失败 / failed to stop")
                    self.log.log("服务关闭失败，可能已不可达 / failed to stop (may be unreachable)", "FAIL")
                    messagebox.showerror("关闭服务", "服务关闭失败 / failed to stop.\n\n服务可能已无响应，请手动结束进程。", parent=self.root)
                self.monitor.refresh_now()
            self.root.after(0, done)
        import threading
        threading.Thread(target=worker, name="server-stop", daemon=True).start()

    # ---- monitor callbacks (run on the Tk main thread) ---------------------
    def _on_snapshot(self, snap):
        reachable = snap.get("reachable")
        self.svc_label.configure(
            text=f"服务: {'在线 ●' if reachable else '离线 ✕'}  "
                 f"({len(snap.get('projects') or [])} 项目, "
                 f"{sum(1 for j in (snap.get('jobs') or []) if j.get('state') in ('queued','running'))} 活动任务)")
        if reachable:
            h = snap.get("health") or {}
            self.banner.set("ok", f"在线 ●  {h.get('service','')} v{h.get('version','')}  "
                                  f"登录={h.get('auth',{}).get('logged_in')}  "
                                  f"磁盘剩余={h.get('disk',{}).get('free_gb')}GB")
        else:
            self.banner.set("down", "服务离线 / service offline — " + (snap.get("error") or ""))
        for tab in self.tabs.values():
            if hasattr(tab, "update"):
                try:
                    tab.update(snap)
                except Exception as e:
                    self.log.log(f"标签更新出错 / tab update error: {e}", "WARN")
        self.status.configure(text=f"上次刷新 / last refresh: "
                                   f"{snap.get('fetched_at') and __import__('time').strftime('%H:%M:%S', __import__('time').localtime(snap['fetched_at']))}")

    def _on_alert(self, text):
        self.log.log(text, "FAIL")
        try:
            import winsound
            winsound.Beep(880, 250)
        except Exception:
            pass
        self.banner.set("warn", text)

    # ---- controls ----------------------------------------------------------
    def _on_interval_change(self):
        self.monitor.set_interval(self.interval_var.get())
        self.log.log(f"刷新间隔设为 {self.interval_var.get()}s", "INFO")

    def _manual_refresh(self):
        self.monitor.refresh_now()
        self.log.log("手动刷新 / manual refresh", "INFO")

    def _menu(self):
        menubar = tk.Menu(self.root)
        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="立即刷新 / refresh now", command=self._manual_refresh)
        m.add_command(label="清空日志 / clear log", command=lambda: self.log.txt.delete("1.0", "end"))
        m.add_separator()
        m.add_command(label="退出 / quit", command=self.root.destroy)
        menubar.add_cascade(label="操作 / Action", menu=m)
        h = tk.Menu(menubar, tearoff=0)
        h.add_command(label="关于 / about", command=lambda: messagebox.showinfo(
            "关于", "Jama Query 管理控制台 / Admin Console\n纯标准库 tkinter GUI\n"
                    "Jama 只读 (GET only) — 不写 Jama 数据"))
        menubar.add_cascade(label="帮助 / Help", menu=h)
        self.root.configure(menu=menubar)

    def shutdown(self):
        """Called from __main__ on mainloop exit. Stop monitor + child service."""
        try:
            self.monitor.stop()
        except Exception:
            pass
        try:
            self.server.stop()
        except Exception:
            pass
