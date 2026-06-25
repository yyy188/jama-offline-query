"""Query tab — a lightweight read-only query console (the QUERY surface).

Two query modes only (SQL pass-through was REMOVED per request):
  * search   — keyword (boolean) + optional natural-language query, FTS+LIKE fused
  * semantic — natural-language query, vector (KNN) search

Project is a searchable Combobox (loaded from the online projects list on demand).
Type is a Combobox populated from that project's cached distinct typeKeys (loaded
once a project is chosen). Results render ALL item fields, not just the search
card subset. Strictly read-only: only calls query endpoints that never sync / never
touch Jama."""

import tkinter as tk
from tkinter import ttk

from .tab_base import TabBase, _format_error
from .widgets import Table


class QueryTab(TabBase):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self._online = []          # [{id,key,name}, ...] from /api/projects
        self._proj_display_all = []  # combo display strings (full list, for fuzzy filter)
        self._types = []           # [{typeKey,typeName}, ...] for the selected project
        # ---- row 1: project (searchable combo) + mode + run ----
        top = ttk.Frame(self.frame); top.pack(fill="x", padx=6, pady=4)
        ttk.Label(top, text="项目 Project:").pack(side="left")
        self.proj_var = tk.StringVar()
        self.proj = ttk.Combobox(top, textvariable=self.proj_var, width=34)
        self.proj.pack(side="left", padx=4)
        ttk.Button(top, text="加载项目列表", command=self._load_projects).pack(side="left", padx=2)
        ttk.Label(top, text="查询类型:").pack(side="left", padx=(12, 0))
        self.mode = tk.StringVar(value="search")
        ttk.Radiobutton(top, text="search (keyword)", variable=self.mode, value="search").pack(side="left", padx=2)
        ttk.Radiobutton(top, text="semantic (自然语言)", variable=self.mode, value="semantic").pack(side="left", padx=2)
        ttk.Button(top, text="执行 Run", command=self._run).pack(side="left", padx=8)
        # ---- row 2: params ----
        params = ttk.Frame(self.frame); params.pack(fill="x", padx=6, pady=4)
        ttk.Label(params, text="keyword:").grid(row=0, column=0, sticky="w")
        self.kw = ttk.Entry(params, width=28); self.kw.grid(row=0, column=1, padx=4)
        ttk.Label(params, text="query (自然语言):").grid(row=0, column=2, sticky="w")
        self.q = ttk.Entry(params, width=32); self.q.grid(row=0, column=3, padx=4)
        ttk.Label(params, text="type:").grid(row=0, column=4, sticky="w")
        self.typ_var = tk.StringVar()
        self.typ = ttk.Combobox(params, textvariable=self.typ_var, width=18, state="readonly")
        self.typ.grid(row=0, column=5, padx=4)
        ttk.Label(params, text="top:").grid(row=0, column=6, sticky="w")
        self.top = ttk.Entry(params, width=6); self.top.insert(0, "20"); self.top.grid(row=0, column=7, padx=4)
        params.columnconfigure(3, weight=1)
        # ---- results: PanedWindow (top = short-field table, bottom = full detail) ----
        # The table shows only short scan-friendly columns; long-text fields
        # (description, stepsText) are unreadable in a narrow Treeview column, so
        # clicking a row shows ALL its fields in the detail pane below.
        from tkinter import ttk as _ttk
        pane = _ttk.PanedWindow(self.frame, orient="vertical")
        pane.pack(fill="both", expand=True, padx=6, pady=4)
        self.results = Table(pane, [("c1", "—", 200, "w")], height=10, on_select=self._on_row_select)
        pane.add(self.results, weight=3)
        # detail pane: scrollable text showing every field of the selected item
        detail_wrap = _ttk.Frame(pane)
        _ttk.Label(detail_wrap, text="选中行详情 / item detail (全部字段):").pack(anchor="w")
        self.detail = tk.Text(detail_wrap, height=8, wrap="word", state="disabled",
                              background="#fafafa", font=("Consolas", 9))
        dsb = _ttk.Scrollbar(detail_wrap, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=dsb.set)
        self.detail.pack(side="left", fill="both", expand=True); dsb.pack(side="right", fill="y")
        pane.add(detail_wrap, weight=2)
        # keep the last result rows so _on_row_select can look up the full record
        self._last_rows = []
        self.info = ttk.Label(self.frame, text="", anchor="w")
        self.info.pack(fill="x", padx=6)
        # load project list when the combo is first focused / a project is chosen
        self.proj.bind("<<ComboboxSelected>>", lambda _e: self._on_project_chosen())
        # fuzzy filter: as the user types in the combo's entry, narrow the dropdown
        # to projects whose name/key/id contains the typed text (anywhere, not just
        # prefix — ttk.Combobox only matches prefixes by default). Ignored when the
        # text is a full selection (so picking an item doesn't re-filter it away).
        self.proj.bind("<KeyRelease>", self._on_proj_type)

    def _on_proj_type(self, _e=None):
        """Narrow the project dropdown to entries containing the typed text."""
        text = self.proj_var.get().strip().lower()
        if not text or not self._online:
            self.proj["values"] = self._proj_display_all
            return
        filtered = [d for d, p in zip(self._proj_display_all, self._online)
                    if text in d.lower()]
        self.proj["values"] = filtered if filtered else self._proj_display_all

    # ---- project list (searchable combo) ----
    def _load_projects(self):
        self.log.log("加载线上项目列表 / loading projects …", "INFO")

        def on_done(res):
            self._online = res.get("projects", [])
            # combo shows "id | key | name" for searchability; value is the id
            self._proj_display_all = [f"{p.get('id')} | {p.get('key','')} | {p.get('name','')}"
                                      for p in self._online]
            self.proj["values"] = self._proj_display_all
            self.log.log(f"已加载 {len(self._online)} 个项目 / {len(self._online)} projects loaded "
                         f"(可输入名称模糊搜索 / type to fuzzy-search)", "OK")
        self.run_async(lambda: self.client.projects_list(), on_done=on_done,
                       on_error=lambda e: self.log.log(f"加载项目失败: {e}", "FAIL"))

    def _on_project_chosen(self):
        """When a project is picked, load its distinct types into the type combo."""
        pid = self._pid()
        if pid is None:
            return
        self.typ_var.set("")  # clear previous project's type
        self.run_async(lambda: self.client.list_types(pid),
                       on_done=self._set_types,
                       on_error=lambda e: self.log.log(f"加载 type 列表失败: {e}", "WARN"))

    def _set_types(self, res):
        self._types = res.get("types", [])
        self.typ["values"] = [""] + [f"{t.get('typeKey','')}" for t in self._types]
        if self._types:
            self.log.log(f"项目类型 {len(self._types)} 种 / {len(self._types)} types", "OK")

    def _pid(self):
        """Resolve the combo selection to an int project id (or None)."""
        raw = self.proj_var.get().strip()
        if not raw:
            from tkinter import messagebox
            messagebox.showwarning("提示", "请先选择一个项目 (点「加载项目列表」)。", parent=self.app.root)
            return None
        # combo format is "id | key | name" — take the leading id; also accept a bare id
        tok = raw.split("|", 1)[0].strip()
        try:
            return int(tok)
        except ValueError:
            # maybe a bare name typed in the combo's entry
            for p in self._online:
                if str(p.get("name", "")).lower() == raw.lower():
                    return p.get("id")
            from tkinter import messagebox
            messagebox.showwarning("提示", f"无法识别项目: {raw}\n请从下拉框选择。", parent=self.app.root)
            return None

    def _type_value(self):
        """The selected typeKey (or '' for any)."""
        v = self.typ_var.get().strip()
        return v if v else None

    def _run(self):
        pid = self._pid()
        if pid is None:
            return
        if self.mode.get() == "semantic":
            self._run_semantic(pid)
        else:
            self._run_search(pid)

    def _run_search(self, pid):
        body = {"field": "all", "match": "any"}
        if self.kw.get():
            body["keyword"] = self.kw.get()
        if self.q.get():
            body["query"] = self.q.get()
        tv = self._type_value()
        if tv:
            body["type"] = tv
        try:
            body["top"] = int(self.top.get() or 0)
        except ValueError:
            body["top"] = 0
        self.run_async(lambda: self.client.query_search(pid, body),
                       on_done=self._render_matches,
                       on_error=lambda e: self._fail(e, "search"))

    def _run_semantic(self, pid):
        body = {"query": self.q.get() or self.kw.get()}
        if not body["query"]:
            from tkinter import messagebox
            messagebox.showwarning("提示", "semantic 模式需要填写 query (自然语言)。", parent=self.app.root)
            return
        tv = self._type_value()
        if tv:
            body["type"] = tv
        try:
            body["top"] = int(self.top.get() or 0)
        except ValueError:
            body["top"] = 0
        self.run_async(lambda: self.client.query_semantic(pid, body),
                       on_done=self._render_matches,
                       on_error=lambda e: self._fail(e, "semantic"))

    def _fail(self, e, title):
        from tkinter import messagebox
        reason = _format_error(e)
        self.log.log(f"{title} 失败: {reason}", "FAIL")
        messagebox.showerror(f"{title} 失败", reason, parent=self.app.root)

    # ---- renderers: table shows short scan columns; detail pane shows ALL fields ----
    # These are the columns shown in the table. Long-text fields (description,
    # stepsText) are deliberately excluded from the table — they're unreadable in
    # a narrow column. Click a row to see every field (incl. description/stepsText)
    # in the detail pane below.
    _TABLE_COLS = [("id", "ID", 70, "center"), ("documentKey", "Key", 110, "w"),
                   ("typeKey", "Type", 60, "center"), ("name", "名称", 220, "w"),
                   ("statusName", "状态", 90, "w"), ("score", "score", 60, "e"),
                   ("via", "via", 80, "w"), ("modifiedDate", "修改日期", 110, "center")]

    def _render_matches(self, r):
        self._last_rows = r.get("matches", [])
        self._rebuild_table()
        rows = [{"id": str(m.get("id")),
                 **{c: (m.get(c, "") if c != "name" else (m.get("name", "") or "")[:60])
                    for c in [col[0] for col in self._TABLE_COLS]}}
                for m in self._last_rows]
        self.results.replace_rows(rows, id_key="id")
        self.info.configure(text=f"{r.get('count', 0)} 匹配 / matches  legs={r.get('legs')}"
                                 f"  (点击行查看全部字段 / click a row for full detail)")

    def _render_items(self, r):
        self._last_rows = r.get("items", [])
        self._rebuild_table()
        rows = [{"id": str(it.get("id")),
                 **{c: (it.get(c, "") if c != "name" else (it.get("name", "") or "")[:60])
                    for c in [col[0] for col in self._TABLE_COLS]}}
                for it in self._last_rows]
        self.results.replace_rows(rows, id_key="id")
        self.info.configure(text=f"{r.get('count', 0)} / {r.get('total', 0)} 条目 / items"
                                 f"  (点击行查看全部字段 / click a row for full detail)")

    def _rebuild_table(self):
        """Reset the result table to the fixed short-field column set. Uses
        Table.set_columns so BOTH the Treeview columns AND the Table's internal
        _ids (which replace_rows uses to map row dicts -> cells) are updated
        together — otherwise rows insert with blank cells."""
        self.results.set_columns(self._TABLE_COLS)

    def _on_row_select(self, iid):
        """Show ALL fields of the selected item in the detail pane (incl. the
        long-text description / stepsText that don't fit in the table)."""
        if iid is None:
            return
        try:
            pid = int(iid)
        except (TypeError, ValueError):
            pid = iid
        row = next((r for r in self._last_rows if str(r.get("id")) == str(pid)), None)
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if not row:
            self.detail.configure(state="disabled")
            return
        # show every field, label : value (one per line), long fields full-length
        for k, v in row.items():
            if v is None or v == "":
                continue
            sv = str(v)
            self.detail.insert("end", f"{k}: ", "lbl")
            self.detail.insert("end", sv + "\n", "val")
        self.detail.configure(state="disabled")
        self.detail.tag_configure("lbl", foreground="#1565c0", font=("Consolas", 9, "bold"))
        self.detail.tag_configure("val", foreground="#212121")
