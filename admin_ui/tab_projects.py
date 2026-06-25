"""Projects tab — online project list + per-project and BATCH admin ops.

Two views in one table:
  * shows ALL online Jama projects (GET /api/projects), marking which are already
    cached locally (via the monitor's admin-projects snapshot). This lets the
    operator init projects that have no cache yet — the previous tab only showed
    already-cached projects.
  * extended (multi-)select so init/rebuild/update can be run on several projects
    at once via POST /api/admin/projects/batch.

Single-project row actions (init/rebuild/update/purge/vectors/status) stay for
convenience; the batch buttons act on every selected row. Builds submit async
jobs; the user watches progress on the Jobs tab."""

import tkinter as tk
from tkinter import messagebox, ttk

from .tab_base import TabBase
from .widgets import Table


# Columns for the online-projects table. `sel` is a checkbox column (☑/☐) the
# user toggles by clicking; operations act on CHECKED rows, not Treeview selection.
# `cached` marks local-cache presence (merged from the admin-projects snapshot);
# `syncing` from the sync snapshot.
_COLS = [("sel", "选", 40, "center"), ("id", "ID", 70, "center"),
         ("key", "Key", 90, "center"), ("name", "名称", 220, "w"),
         ("cached", "已缓存", 60, "center"), ("state", "缓存状态", 80, "center"),
         ("items", "条目", 60, "e"), ("last_sync", "上次同步", 120, "center"),
         ("syncing", "同步中", 60, "center")]

_CHECKED = "☑"
_UNCHECKED = "☐"


class ProjectsTab(TabBase):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self._cached_meta = {}     # proj_id -> admin-projects row (for merge)
        self._sync_meta = {}       # proj_id -> sync row
        # ---- toolbar ----
        bar = ttk.Frame(self.frame); bar.pack(fill="x", padx=6, pady=4)
        ttk.Label(bar, text="名称过滤:").pack(side="left")
        self.filter_var = tk.StringVar()
        ent = ttk.Entry(bar, textvariable=self.filter_var, width=20)
        ent.pack(side="left", padx=4)
        ent.bind("<Return>", lambda _e: self._reload_online())
        ttk.Button(bar, text="加载线上项目", command=self._reload_online).pack(side="left", padx=4)
        ttk.Button(bar, text="刷新状态", command=app.monitor.refresh_now).pack(side="left", padx=4)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(bar, text="批量操作 (对所选行):").pack(side="left")
        ttk.Button(bar, text="批量 Init", command=lambda: self._batch("init")).pack(side="left", padx=2)
        ttk.Button(bar, text="批量 Rebuild", command=lambda: self._batch("rebuild")).pack(side="left", padx=2)
        ttk.Button(bar, text="批量 Update", command=lambda: self._batch("update")).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Button(bar, text="全选", command=self._check_all).pack(side="left", padx=2)
        ttk.Button(bar, text="全不选", command=self._uncheck_all).pack(side="left", padx=2)
        # ---- table ----
        self._checked = set()   # project ids (str) whose checkbox is ticked
        self.tbl = Table(self.frame, _COLS, height=16)
        self.tbl.tree.configure(selectmode="browse")  # row highlight only; ops use checkboxes
        self.tbl.pack(fill="both", expand=True, padx=6, pady=4)
        # click the `sel` column (column #0's values index 0) to toggle the checkbox
        self.tbl.tree.bind("<Button-1>", self._on_tree_click)
        # ---- single-project actions ----
        acts = ttk.Frame(self.frame); acts.pack(fill="x", padx=6, pady=4)
        ttk.Label(acts, text="单项目操作 (对勾选行):").pack(side="left")
        for txt, cmd in [("Init", lambda: self._build_one("init")),
                         ("Rebuild", lambda: self._build_one("rebuild")),
                         ("Update", lambda: self._build_one("update")),
                         ("Vectors build", self._vectors_build),
                         ("Vectors purge", self._vectors_purge),
                         ("状态 Status", self._status),
                         ("清除 Purge", self._purge)]:
            ttk.Button(acts, text=txt, command=cmd).pack(side="left", padx=2)
        self._online = []          # raw online projects list

    # ---- monitor update: merge cached/sync state onto the table ----
    def update(self, snap):
        self._cached_meta = {str(p.get("project")): p for p in (snap.get("projects") or [])}
        self._sync_meta = {str(s.get("project")): s for s in (snap.get("sync") or [])}
        self._refresh_rows()

    # ---- online project loading (on demand — 341 projects is too heavy for
    #      the 15s monitor poll, so it's a button click) ----
    def _reload_online(self):
        self.log.log("加载线上项目列表 / loading online projects …", "INFO")

        def do():
            return self.client.projects_list(name=self.filter_var.get() or None)
        self.run_async(do, on_done=self._on_online, on_error=lambda e: self.log.log(f"加载失败: {e}", "FAIL"))

    def _on_online(self, res):
        self._online = res.get("projects", [])
        self.log.log(f"线上项目 {len(self._online)} 个 / online projects loaded", "OK")
        self._refresh_rows()

    def _refresh_rows(self):
        """Rebuild the table from the online list, merging cached/sync state.
        The `sel` column reflects the checkbox (☑/☐) from self._checked."""
        rows = []
        for p in self._online:
            pid = str(p.get("id"))
            cm = self._cached_meta.get(pid, {})
            sm = self._sync_meta.get(pid, {})
            state = cm.get("state") or "—"
            rows.append({
                "id": pid,
                "sel": _CHECKED if pid in self._checked else _UNCHECKED,
                "key": p.get("key", ""), "name": p.get("name", ""),
                "cached": "是" if cm else "否", "state": state,
                "items": cm.get("item_count") or "",
                "last_sync": self._fmt_epoch(cm.get("last_sync_at")),
                "syncing": "●" if sm.get("syncing") else "",
                "status": "running" if sm.get("syncing") else ("done" if cm else None),
            })
        self.tbl.replace_rows(rows, id_key="id")

    # ---- checkbox toggle ----
    def _on_tree_click(self, event):
        """Toggle the checkbox when the user clicks the `sel` column of a row.

        Bound on <Button-1> (not <TreeviewSelect>) so it fires on the raw click.
        Only acts when the click lands on a data cell in the first column (sel);
        clicks elsewhere are left to the Treeview's default row-selection behavior."""
        region = self.tbl.tree.identify("region", event.x, event.y)
        # 'cell' / 'tree' = data area; 'heading' / 'separator' / '' = ignore
        if region not in ("cell", "tree"):
            return
        col = self.tbl.tree.identify_column(event.x)  # '#1' = first data column (sel)
        if col != "#1":
            return
        iid = self.tbl.tree.identify_row(event.y)
        if not iid:
            return
        if iid in self._checked:
            self._checked.discard(iid)
            self.tbl.tree.set(iid, "sel", _UNCHECKED)
        else:
            self._checked.add(iid)
            self.tbl.tree.set(iid, "sel", _CHECKED)

    def _check_all(self):
        for p in self._online:
            self._checked.add(str(p.get("id")))
        self._refresh_rows()

    def _uncheck_all(self):
        self._checked.clear()
        self._refresh_rows()

    # ---- selection helpers (read CHECKED rows, not Treeview selection) ----
    def _checked_ids(self):
        """Return the list of CHECKED project ids (strings), in table order."""
        return [str(p.get("id")) for p in self._online if str(p.get("id")) in self._checked]

    def _need_selection(self):
        ids = self._checked_ids()
        if not ids:
            messagebox.showinfo("提示", "请先勾选一个或多个项目 (点击「选」列的 ☐)。")
            return None
        return ids

    # ---- batch (multi-project) builds ----
    def _batch(self, kind):
        ids = self._need_selection()
        if not ids:
            return
        # confirm + options
        d = tk.Toplevel(self.frame); d.title(f"批量 {kind} — {len(ids)} 个项目"); d.grab_set()
        ttk.Label(d, text=f"将对 {len(ids)} 个项目执行 {kind}。确认?").pack(padx=10, pady=8)
        nv = tk.BooleanVar(value=False); pr = tk.BooleanVar(value=False)
        ttk.Checkbutton(d, text="跳过向量 (--no-vectors)", variable=nv).pack(anchor="w", padx=10)
        ttk.Checkbutton(d, text="清理已删除项 (prune)", variable=pr).pack(anchor="w", padx=10)
        ids_ref = [ids]

        def go():
            d.destroy()
            self._submit_batch(ids_ref[0], kind, nv.get(), pr.get())
        ttk.Button(d, text="提交 Submit", command=go).pack(pady=8)

    def _submit_batch(self, ids, kind, no_vectors, prune):
        self.log.log(f"提交批量 {kind}: {len(ids)} 个项目 …", "INFO")

        def on_done(r):
            self._log_batch(r, kind)
            from tkinter import messagebox
            msg = (f"批量 {kind} 完成:\n  提交 {r.get('submitted_count')} 个, 跳过 {r.get('skipped_count')} 个\n\n"
                   + "\n".join(f"  + 项目 {s.get('project')}" for s in r.get("submitted", [])))
            if r.get("skipped"):
                msg += "\n\n跳过:\n" + "\n".join(f"  - {s.get('project')}: {s.get('reason')}" for s in r.get("skipped", []))
            messagebox.showinfo(f"批量 {kind}", msg, parent=self.app.root)
        self.run_async(lambda: self.client.batch_build(ids, kind, no_vectors=no_vectors, prune=prune),
                       on_done=lambda r: (on_done(r), self.app.monitor.refresh_now()),
                       on_error=lambda e: self._fail_popup(e, f"批量 {kind}"))

    def _fail_popup(self, e, title):
        """Log + popup with the reason (shared by projects-tab ops)."""
        from .tab_base import _format_error
        from tkinter import messagebox
        reason = _format_error(e)
        self.log.log(f"{title} 失败: {reason}", "FAIL")
        messagebox.showerror(f"{title} 失败", reason, parent=self.app.root)

    def _log_batch(self, r, kind):
        self.log.log(f"批量 {kind}: 提交 {r.get('submitted_count')}, 跳过 {r.get('skipped_count')}", "OK")
        for s in r.get("submitted", []):
            self.log.log(f"  + 项目 {s.get('project')} 已提交", "OK")
        for s in r.get("skipped", []):
            self.log.log(f"  - 项目 {s.get('project')} 跳过: {s.get('reason')}", "WARN")

    # ---- single-project builds (act on the FIRST selected row) ----
    def _build_one(self, kind):
        ids = self._need_selection()
        if not ids:
            return
        pid = ids[0]
        d = tk.Toplevel(self.frame); d.title(f"{kind} 项目 {pid}"); d.grab_set()
        nv = tk.BooleanVar(value=False); pr = tk.BooleanVar(value=False)
        ttk.Checkbutton(d, text="跳过向量 (--no-vectors)", variable=nv).pack(anchor="w", padx=10, pady=4)
        ttk.Checkbutton(d, text="清理已删除项 (prune)", variable=pr).pack(anchor="w", padx=10, pady=4)

        def go():
            d.destroy()
            self._submit_one(pid, kind, nv.get(), pr.get())
        ttk.Button(d, text="提交 Submit", command=go).pack(pady=8)

    def _submit_one(self, pid, kind, no_vectors, prune):
        self.run_action(lambda: self.client.build(pid, kind, no_vectors=no_vectors, prune=prune),
                        ok_msg=f"已提交 {kind} 任务 (项目 {pid})\n在「任务」标签查看进度。",
                        ok_title=kind, ok_show=False)

    def _vectors_build(self):
        self._vectors("build")

    def _vectors_rebuild(self):
        self._vectors("rebuild")

    def _vectors(self, which):
        ids = self._need_selection()
        if not ids:
            return
        pid = ids[0]
        fn = self.client.vectors_build if which == "build" else self.client.vectors_rebuild
        self.run_action(lambda: fn(pid),
                        ok_msg=f"已提交 vectors-{which} 任务 (项目 {pid})\n在「任务」标签查看进度。",
                        ok_title=f"vectors-{which}", ok_show=False)

    def _vectors_purge(self):
        ids = self._need_selection()
        if not ids:
            return
        pid = ids[0]
        if not messagebox.askyesno("确认", f"清除项目 {pid} 的向量索引?"):
            return
        self.run_action(lambda: self.client.vectors_purge(pid),
                        ok_msg=f"项目 {pid} 向量索引已清除。", ok_title="清除向量")

    def _status(self):
        ids = self._need_selection()
        if not ids:
            return
        pid = ids[0]

        def on_done(r):
            from tkinter import messagebox
            msg = (f"项目 {r.get('project')}: {r.get('name','—')}\n\n"
                   f"条目数 items: {r.get('item_count')}\n"
                   f"上次同步: {self._fmt_epoch(r.get('last_sync_at'))}\n"
                   f"watermark: {r.get('watermark','')}")
            messagebox.showinfo(f"项目状态 {pid}", msg, parent=self.app.root)
            self.log.log(f"项目 {r.get('project')}: {r.get('name','—')}  items={r.get('item_count')}", "OK")
        self.run_async(lambda: self.client.project_status(pid),
                       on_done=on_done,
                       on_error=lambda e: self._fail_popup(e, "状态查询"))

    def _purge(self):
        ids = self._need_selection()
        if not ids:
            return
        pid = ids[0]
        if not messagebox.askyesno("确认删除", f"清除项目 {pid} 的整个缓存? 此操作不可撤销。"):
            return
        self.run_action(lambda: self.client.purge_project(pid),
                        ok_msg=f"项目 {pid} 缓存已清除。", ok_title="清除缓存")
