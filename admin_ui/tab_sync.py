"""Sync tab — per-project auto-sync schedule management.

Table of the scheduler status (project/name/enabled/interval/last/next/syncing/
last_error), fed by the monitor's sync snapshot. Each row's enabled/interval/
no_vectors/prune can be edited and saved; plus run-now and remove actions.
Mirrors the `sync-*` CLI commands over their HTTP equivalents."""

import tkinter as tk
from tkinter import messagebox, ttk

from .tab_base import TabBase
from .widgets import Table


_COLS = [("project", "ID", 70, "center"), ("name", "名称", 160, "w"),
         ("enabled", "启用", 60, "center"), ("interval", "间隔(s)", 70, "e"),
         ("last", "上次同步", 120, "center"), ("next", "下次同步", 120, "center"),
         ("syncing", "同步中", 60, "center"), ("last_error", "最近错误", 200, "w")]


class SyncTab(TabBase):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        bar = ttk.Frame(self.frame); bar.pack(fill="x", padx=6, pady=4)
        ttk.Button(bar, text="刷新 / refresh", command=app.monitor.refresh_now).pack(side="left")
        ttk.Button(bar, text="保存编辑 Save", command=self._save).pack(side="left", padx=8)
        ttk.Button(bar, text="立即同步 Run now", command=self._run).pack(side="left", padx=4)
        ttk.Button(bar, text="移除计划 Remove", command=self._remove).pack(side="left", padx=4)
        self.tbl = Table(self.frame, _COLS, height=14)
        self.tbl.pack(fill="both", expand=True, padx=6, pady=4)
        # edit panel for the selected project
        ed = ttk.LabelFrame(self.frame, text="编辑选中项目 / edit selected")
        ed.pack(fill="x", padx=6, pady=4)
        ttk.Label(ed, text="启用 enabled:").grid(row=0, column=0, padx=6, pady=4, sticky="w")
        self.en_var = tk.BooleanVar()
        ttk.Checkbutton(ed, variable=self.en_var).grid(row=0, column=1, sticky="w")
        ttk.Label(ed, text="间隔 interval(s, ≥300):").grid(row=0, column=2, padx=6, pady=4, sticky="w")
        self.iv_var = tk.IntVar(value=3600)
        ttk.Spinbox(ed, from_=300, to=86400, width=8, textvariable=self.iv_var).grid(row=0, column=3)
        ttk.Label(ed, text="跳过向量 no-vectors:").grid(row=0, column=4, padx=6, pady=4, sticky="w")
        self.nv_var = tk.BooleanVar()
        ttk.Checkbutton(ed, variable=self.nv_var).grid(row=0, column=5, sticky="w")
        ttk.Label(ed, text="清理 prune:").grid(row=1, column=0, padx=6, pady=4, sticky="w")
        self.pr_var = tk.BooleanVar()
        ttk.Checkbutton(ed, variable=self.pr_var).grid(row=1, column=1, sticky="w")
        self.tbl.tree.bind("<<TreeviewSelect>>", lambda _e: self._load_selected())

    def update(self, snap):
        self._raw = snap.get("sync") or []
        rows = []
        for s in self._raw:
            rows.append({"id": s.get("project"), "project": s.get("project"),
                         "name": s.get("name") or "—",
                         "enabled": "是" if s.get("enabled") else "否",
                         "interval": s.get("interval"),
                         "last": self._fmt_epoch(s.get("last_sync")),
                         "next": self._fmt_epoch(s.get("next_sync")),
                         "syncing": "●" if s.get("syncing") else "",
                         "last_error": s.get("last_error") or "—",
                         "state": "running" if s.get("syncing") else "done"})
        self.tbl.replace_rows(rows, id_key="id")

    def _selected_raw(self):
        sid = self.tbl.selected_id()
        if not sid:
            messagebox.showinfo("提示", "请先选中一个项目。")
            return None
        for s in getattr(self, "_raw", []):
            if str(s.get("project")) == sid:
                return s
        return None

    def _load_selected(self):
        s = self._selected_raw()
        if not s:
            return
        self.en_var.set(bool(s.get("enabled")))
        self.iv_var.set(int(s.get("interval") or 3600))
        self.nv_var.set(bool(s.get("no_vectors")))
        self.pr_var.set(bool(s.get("prune")))

    def _save(self):
        s = self._selected_raw()
        if not s:
            return
        pid = s.get("project")
        self.run_action(lambda: self.client.sync_set(pid, enabled=self.en_var.get(),
                                                      interval=self.iv_var.get(),
                                                      no_vectors=self.nv_var.get(),
                                                      prune=self.pr_var.get()),
                        ok_msg=f"项目 {pid} 同步配置已更新。", ok_title="保存同步配置", ok_show=False)

    def _run(self):
        s = self._selected_raw()
        if not s:
            return
        pid = s.get("project")
        self.run_action(lambda: self.client.sync_run(pid),
                        ok_msg=f"已触发项目 {pid} 的同步任务。\n在「任务」标签查看进度。",
                        ok_title="立即同步", ok_show=False)

    def _remove(self):
        s = self._selected_raw()
        if not s:
            return
        pid = s.get("project")
        if not messagebox.askyesno("确认", f"移除项目 {pid} 的同步计划? (缓存保留)"):
            return
        self.run_action(lambda: self.client.sync_remove(pid),
                        ok_msg=f"已移除项目 {pid} 的同步计划 (缓存保留)。",
                        ok_title="移除同步计划")
