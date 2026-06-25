"""Jobs tab — the async job queue (init/rebuild/update/vectors-build/deps-install/
model-download/auto-sync).

Table of jobs (id/kind/project/state/progress/duration), fed by the monitor's
jobs snapshot. Click a row to see its full detail (result/error) in a pane.
Cancel a queued/running job; purge finished history. Progress shows pct + label."""

import tkinter as tk
from tkinter import ttk

from .tab_base import TabBase
from .widgets import Table


_COLS = [("id", "Job ID", 80, "w"), ("kind", "类型", 110, "w"),
         ("project", "项目", 60, "center"), ("state", "状态", 80, "center"),
         ("pct", "进度%", 60, "e"), ("label", "当前步骤", 180, "w"),
         ("duration", "用时(s)", 70, "e")]


class JobsTab(TabBase):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        bar = ttk.Frame(self.frame); bar.pack(fill="x", padx=6, pady=4)
        ttk.Button(bar, text="刷新 / refresh", command=app.monitor.refresh_now).pack(side="left")
        ttk.Button(bar, text="取消选中 Cancel", command=self._cancel).pack(side="left", padx=8)
        ttk.Button(bar, text="清空已完成 Purge finished", command=self._purge).pack(side="left", padx=4)
        self.tbl = Table(self.frame, _COLS, height=12)
        self.tbl.pack(fill="both", expand=True, padx=6, pady=4)
        self.tbl.tree.bind("<<TreeviewSelect>>", lambda _e: self._show_detail())
        # detail pane
        ttk.Label(self.frame, text="详情 / detail (选中一行查看):").pack(anchor="w", padx=6)
        self.detail = tk.Text(self.frame, height=8, wrap="word", state="disabled",
                              background="#fafafa", font=("Consolas", 9))
        self.detail.pack(fill="both", expand=False, padx=6, pady=4)
        self._raw = []

    def update(self, snap):
        self._raw = snap.get("jobs") or []
        rows = []
        for j in self._raw:
            prog = j.get("progress") or {}
            rows.append({"id": j.get("id"), "kind": j.get("kind"),
                         "project": j.get("project") or "—", "state": j.get("state"),
                         "pct": prog.get("pct", 0), "label": prog.get("label", ""),
                         "duration": j.get("duration_s") or "",
                         "status": j.get("state")})  # for colour tag
        # running first, then by recency (matches server sort)
        self.tbl.replace_rows(rows, id_key="id")

    def _sel_job(self):
        sid = self.tbl.selected_id()
        if not sid:
            return None
        for j in self._raw:
            if j.get("id") == sid:
                return j
        return None

    def _show_detail(self):
        j = self._sel_job()
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if not j:
            self.detail.configure(state="disabled")
            return
        import json
        self.detail.insert("end", json.dumps(j, ensure_ascii=False, indent=2))
        self.detail.configure(state="disabled")

    def _cancel(self):
        j = self._sel_job()
        if not j:
            return
        jid = j.get("id")
        if j.get("state") not in ("queued", "running"):
            from tkinter import messagebox
            messagebox.showinfo("取消任务", f"{jid} 不在排队/运行中 (当前: {j.get('state')})，无法取消。",
                                parent=self.app.root)
            return
        self.run_action(lambda: self.client.job_cancel(jid),
                        ok_msg=f"取消请求已发出: {jid}", ok_title="取消任务", ok_show=False)

    def _purge(self):
        self.run_action(lambda: self.client.jobs_purge(),
                        ok_msg="已完成任务历史已清空。", ok_title="清空任务", ok_show=False)
