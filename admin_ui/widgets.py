"""Reusable tkinter widgets for the admin UI.

  * `Table`     — a scrolled Treeview with column defs; supports replace_rows,
                  a selected-id getter, and a per-row status colour tag.
  * `LogPane`   — a scrolled, append-only text widget with a severity colour
                  map and a size cap (trims old lines).
  * `StatusBanner` — a one-line coloured banner for service up/down + alerts.

All widgets are plain tkinter/ttk (standard library). Only the Tk main thread
constructs/mutates them; background threads hand data to the main thread first.
"""

import tkinter as tk
from tkinter import ttk

# Treeview row tag -> background, for status colouring (OK green, WARN amber,
# FAIL red, running blue). Applied via Table.tag_configure in _apply_tags.
_STATUS_TAGS = {
    "OK": ("#e8f5e9", "#1b5e20"),
    "PASS": ("#e8f5e9", "#1b5e20"),
    "running": ("#e3f2fd", "#0d47a1"),
    "queued": ("#f5f5f5", "#424242"),
    "WARN": ("#fff8e1", "#e65100"),
    "INFO": ("#f5f5f5", "#424242"),
    "SKIP": ("#f5f5f5", "#616161"),
    "FAIL": ("#ffebee", "#b71c1c"),
    "failed": ("#ffebee", "#b71c1c"),
    "cancelled": ("#eeeeee", "#616161"),
    "done": ("#e8f5e9", "#1b5e20"),
}


class Table(ttk.Frame):
    """A scrolled Treeview table.

    columns: list of (id, header, width, anchor). The first column is shown as
    the tree column (hidden) and carries the row's item id for selection."""
    def __init__(self, parent, columns, height=14, on_select=None):
        super().__init__(parent)
        self._ids = [c[0] for c in columns]
        self._on_select = on_select
        self.tree = ttk.Treeview(self, columns=self._ids, show="headings",
                                 height=height, selectmode="browse")
        for cid, header, width, anchor in columns:
            self.tree.heading(cid, text=header)
            self.tree.column(cid, width=width, anchor=anchor, stretch=False)
        vsb = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(self, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns"); hsb.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1); self.columnconfigure(0, weight=1)
        self._apply_tags()
        if on_select:
            self.tree.bind("<<TreeviewSelect>>", lambda _e: on_select(self.selected_id()))

    def set_columns(self, columns):
        """Replace the column set (id/header/width/anchor) at runtime. Updates
        BOTH the Treeview's column config AND this Table's _ids (which
        replace_rows uses to map row dicts -> cell values). Clearing rows first
        avoids stale values under old column ids."""
        self._ids = [c[0] for c in columns]
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.tree.configure(columns=self._ids)
        for cid, header, width, anchor in columns:
            self.tree.heading(cid, text=header)
            self.tree.column(cid, width=width, anchor=anchor, stretch=False)

    def _apply_tags(self):
        for tag, (bg, fg) in _STATUS_TAGS.items():
            try:
                self.tree.tag_configure(tag, background=bg, foreground=fg)
            except tk.TclError:
                pass

    def replace_rows(self, rows, id_key="id"):
        """rows: list of dict (or None). Each dict's `id_key` value is the row id;
        remaining keys map to columns by id. A `status`/`state` key (if present)
        drives the row's colour tag (best-matched to _STATUS_TAGS)."""
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for r in (rows or []):
            iid = str(r.get(id_key, ""))
            vals = [r.get(c, "") for c in self._ids]
            tag = self._tag_for(r)
            self.tree.insert("", "end", iid=iid, values=vals, tags=(tag,) if tag else ())

    @staticmethod
    def _tag_for(r):
        for k in ("status", "state", "result"):
            v = r.get(k)
            if v and str(v) in _STATUS_TAGS:
                return str(v)
        return None

    def selected_id(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def clear(self):
        for iid in self.tree.get_children():
            self.tree.delete(iid)


class LogPane(ttk.Frame):
    """Append-only scrolled text log with severity colours and a line cap."""
    _LEVELS = {"INFO": "#424242", "WARN": "#e65100", "FAIL": "#b71c1c",
               "OK": "#1b5e20", "TS": "#9e9e9e"}
    MAX_LINES = 2000

    def __init__(self, parent, height=8):
        super().__init__(parent)
        import time
        self.txt = tk.Text(self, height=height, wrap="word", state="disabled",
                           background="#fafafa", font=("Consolas", 9))
        sb = ttk.Scrollbar(self, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.grid(row=0, column=0, sticky="nsew"); sb.grid(row=0, column=1, sticky="ns")
        self.rowconfigure(0, weight=1); self.columnconfigure(0, weight=1)
        for lvl, col in self._LEVELS.items():
            self.txt.tag_configure(lvl, foreground=col)
        self._time = time

    def log(self, message, level="INFO"):
        ts = self._time.strftime("%H:%M:%S")
        self.txt.configure(state="normal")
        self.txt.insert("end", f"[{ts}] ", "TS")
        self.txt.insert("end", message + "\n", level if level in self._LEVELS else "INFO")
        # cap: drop old lines past MAX_LINES
        if int(self.txt.index("end-1c").split(".")[0]) > self.MAX_LINES:
            self.txt.delete("1.0", f"{int(self.txt.index('end-1c').split('.')[0]) - self.MAX_LINES}.0")
        self.txt.configure(state="disabled")
        self.txt.see("end")


class StatusBanner(ttk.Frame):
    """A one-line banner: green=ok, amber=warn, red=down. `set(level, text)`."""
    _BG = {"ok": "#e8f5e9", "warn": "#fff8e1", "down": "#ffebee", "info": "#e3f2fd"}

    def __init__(self, parent):
        super().__init__(parent)
        self.label = tk.Label(self, text="连接中…", anchor="w",
                              bg=self._BG["info"], fg="#424242", padx=8, pady=4)
        self.label.pack(fill="x", expand=True)

    def set(self, level, text):
        self.label.configure(text=text, bg=self._BG.get(level, self._BG["info"]))
