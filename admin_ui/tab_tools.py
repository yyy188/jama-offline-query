"""Tools tab — the cross-project ops: cache verify/inspect, vectors status,
deps/model status. These mirror the CLI-only cache-*/vectors-status/deps-status/
model-status commands (now exposed over HTTP). Results land in a table + log.

Cache verify and inspect can be slow (verify walks every cached project's
schema); they run on a worker thread so the UI stays responsive."""

import tkinter as tk
from tkinter import messagebox, ttk

from .tab_base import TabBase
from .widgets import Table


_COLS = [("k", "项目/键", 120, "w"), ("v", "值", 460, "w")]


class ToolsTab(TabBase):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        bar = ttk.Frame(self.frame); bar.pack(fill="x", padx=6, pady=4)
        ttk.Button(bar, text="Cache 验证 verify (全部)", command=self._verify_all).pack(side="left")
        ttk.Button(bar, text="Cache 检查 inspect", command=self._inspect).pack(side="left", padx=6)
        ttk.Button(bar, text="Vectors 状态 status", command=self._vectors_status).pack(side="left")
        ttk.Button(bar, text="Deps 状态", command=self._deps).pack(side="left", padx=6)
        ttk.Button(bar, text="Model 状态", command=self._model).pack(side="left")
        ttk.Button(bar, text="刷新 refresh", command=app.monitor.refresh_now).pack(side="left", padx=6)
        ttk.Label(self.frame, text="结果 / results:").pack(anchor="w", padx=6, pady=(6, 0))
        self.tbl = Table(self.frame, _COLS, height=12)
        self.tbl.pack(fill="both", expand=True, padx=6, pady=4)

    def _set_rows(self, pairs):
        self.tbl.replace_rows([{"id": str(i), "k": k, "v": v} for i, (k, v) in enumerate(pairs)],
                              id_key="id")

    def _verify_all(self):
        self.log.log("运行 cache verify (全部项目) …", "INFO")
        self.run_async(lambda: self.client.cache_verify(),
                       on_done=self._show_verify,
                       on_error=lambda e: self.log.log(f"verify 失败: {e}", "FAIL"))

    def _show_verify(self, res):
        pairs = [("总数 projects", res.get("count")), ("整体 OK", res.get("ok"))]
        for p in res.get("projects", []):
            ok = p.get("ok")
            fails = ", ".join(c["name"] for c in p.get("checks", []) if not c.get("ok")) or "—"
            pairs.append((f"项目 {p.get('project')}", f"{'OK' if ok else 'FAIL'} — {fails}"))
        self._set_rows(pairs)
        self.log.log(f"cache verify 完成: {res.get('count')} 项目, ok={res.get('ok')}",
                     "OK" if res.get("ok") else "FAIL")

    def _inspect(self):
        pid = self._ask_project("inspect")
        if pid is None:
            return
        self.run_async(lambda: self.client.cache_inspect(pid),
                       on_done=lambda r: (self._set_rows([(k, r.get(k)) for k in sorted(r)]),
                                           self.log.log(f"inspect 项目 {pid} 完成", "OK")),
                       on_error=lambda e: self.log.log(f"inspect 失败: {e}", "FAIL"))

    def _vectors_status(self):
        self.run_async(lambda: self.client.vectors_overview(),
                       on_done=self._show_vectors,
                       on_error=lambda e: self.log.log(f"vectors status 失败: {e}", "FAIL"))

    def _show_vectors(self, res):
        pairs = [("项目数", res.get("count"))]
        for p in res.get("projects", []):
            st = p.get("status") or {}
            pairs.append((f"项目 {p.get('project')}",
                          f"state={st.get('state')} vec={st.get('vec_count','?')} items={st.get('item_count','?')} "
                          f"model={st.get('model','?')}"))
        self._set_rows(pairs)
        self.log.log(f"vectors status: {res.get('count')} 项目", "OK")

    def _deps(self):
        self.run_async(lambda: self.client.deps_status(),
                       on_done=lambda r: (self._set_rows([("importable", r.get("importable"))]),
                                           self.log.log(f"deps importable={r.get('importable')}", "OK")),
                       on_error=lambda e: self.log.log(f"deps 状态失败: {e}", "FAIL"))

    def _model(self):
        self.run_async(lambda: self.client.model_status(),
                       on_done=lambda r: (self._set_rows([(k, r.get(k)) for k in
                            ("deps_importable", "model_cached", "model", "dim", "size_mb", "path")]),
                                           self.log.log(f"model cached={r.get('model_cached')}", "OK")),
                       on_error=lambda e: self.log.log(f"model 状态失败: {e}", "FAIL"))

    def _ask_project(self, what):
        d = tk.Toplevel(self.frame); d.title(f"{what} — 输入项目 ID"); d.grab_set()
        ttk.Label(d, text="项目 ID (数字):").pack(padx=8, pady=6)
        e = ttk.Entry(d, width=20); e.pack(padx=8, pady=4); e.focus_set()
        box = [None]

        def ok():
            try:
                box[0] = int(e.get())
            except ValueError:
                messagebox.showerror("错误", "需要数字项目 ID", parent=d); return
            d.destroy()

        def cancel():
            d.destroy()
        ttk.Button(d, text="确定", command=ok).pack(side="left", padx=8, pady=8)
        ttk.Button(d, text="取消", command=cancel).pack(side="left", padx=8, pady=8)
        self.app.root.wait_window(d)
        return box[0]
