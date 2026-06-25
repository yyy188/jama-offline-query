"""Dashboard tab — service health overview + quick actions.

Shows the health snapshot (auth, disk, deps, model, GPU, cached projects) and
the doctor report as tables, plus buttons for the cross-cutting ops that don't
belong to a single project: login/logout/verify, deps install, model download
/purge, doctor re-run, cache cleanup."""

import tkinter as tk
from tkinter import messagebox, ttk

from .tab_base import TabBase
from .widgets import Table


class DashboardTab(TabBase):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        # ---- left: health + doctor tables; right: action buttons ----
        top = ttk.Frame(self.frame)
        top.pack(fill="both", expand=True, padx=6, pady=4)
        left = ttk.Frame(top); left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(top); right.pack(side="left", fill="y", padx=8)
        # health table (key/value)
        ttk.Label(left, text="服务状态 / Service Health").pack(anchor="w")
        self.health_tbl = Table(left, [("k", "项目", 120, "w"), ("v", "值", 320, "w")], height=10)
        self.health_tbl.pack(fill="both", expand=True, pady=4)
        # doctor table (name/status/detail)
        ttk.Label(left, text="Doctor 诊断 / Diagnostics").pack(anchor="w", pady=(8, 0))
        self.doctor_tbl = Table(left, [("name", "检查项", 160, "w"),
                                       ("status", "状态", 70, "center"),
                                       ("detail", "详情", 320, "w")], height=8)
        self.doctor_tbl.pack(fill="both", expand=True, pady=4)
        # model + GPU capability table (state / device / capable / reasons)
        ttk.Label(left, text="模型与 GPU / Model & GPU").pack(anchor="w", pady=(8, 0))
        self.model_tbl = Table(left, [("k", "项目", 130, "w"), ("v", "值", 360, "w")], height=8)
        self.model_tbl.pack(fill="both", expand=True, pady=4)
        # ---- action buttons ----
        ttk.Label(right, text="认证 / Auth").pack(anchor="w")
        ttk.Button(right, text="登录 Login", command=self._login).pack(fill="x", pady=2)
        ttk.Button(right, text="登出 Logout", command=self._logout).pack(fill="x", pady=2)
        ttk.Button(right, text="验证凭据 Verify", command=self._verify).pack(fill="x", pady=2)
        ttk.Separator(right).pack(fill="x", pady=8)
        ttk.Label(right, text="向量依赖 / Vectors").pack(anchor="w")
        ttk.Button(right, text="安装依赖 Deps install", command=self._deps_install).pack(fill="x", pady=2)
        ttk.Button(right, text="下载模型 Model download", command=self._model_download).pack(fill="x", pady=2)
        ttk.Button(right, text="重新下载模型 Redownload", command=self._model_redownload).pack(fill="x", pady=2)
        ttk.Button(right, text="清除模型 Model purge", command=self._model_purge).pack(fill="x", pady=2)
        ttk.Separator(right).pack(fill="x", pady=8)
        ttk.Label(right, text="诊断 / Diagnostics").pack(anchor="w")
        ttk.Button(right, text="运行 Doctor Run", command=self._run_doctor).pack(fill="x", pady=2)
        ttk.Button(right, text="清理临时文件 Cleanup", command=self._cleanup).pack(fill="x", pady=2)
        ttk.Button(right, text="清空任务历史 Purge jobs", command=self._purge_jobs).pack(fill="x", pady=2)

    # ---- monitor update ----------------------------------------------------
    def update(self, snap):
        h = snap.get("health") or {}
        rows = [
            {"id": "service", "k": "服务", "v": h.get("service", "?")},
            {"id": "version", "k": "版本", "v": h.get("version", "?")},
            {"id": "auth", "k": "登录", "v": "是" if h.get("auth", {}).get("logged_in") else "否"},
            {"id": "base", "k": "Jama Base", "v": h.get("auth", {}).get("base") or "—"},
            {"id": "disk", "k": "磁盘剩余", "v": f"{h.get('disk',{}).get('free_gb','?')} / {h.get('disk',{}).get('total_gb','?')} GB"},
            {"id": "deps", "k": "向量依赖", "v": "可用" if h.get("vector_deps") else "缺失"},
            {"id": "projects", "k": "缓存项目", "v": ", ".join(str(p) for p in (h.get("cached_projects") or [])) or "无"},
        ]
        self.health_tbl.replace_rows(rows, id_key="id")
        # model + GPU capability card (4-state model: absent/incomplete/downloading/ready)
        self._update_model_card(snap.get("model"))

    def _update_model_card(self, m):
        """Populate the model/GPU table. `m` is the /api/admin/model body
        (None if the monitor couldn't fetch it)."""
        if not m:
            self.model_tbl.clear()
            return
        cap = m.get("capability") or {}
        state = m.get("state", "?")
        state_label = {"absent": "未下载", "incomplete": "下载不完整",
                       "downloading": "下载中…", "ready": "已就绪"}.get(state, state)
        rows = [
            {"id": "mstate", "k": "模型状态", "v": state_label},
            {"id": "msize", "k": "模型大小", "v": f"{m.get('size_mb','?')} MB"},
            {"id": "mdl", "k": "模型", "v": m.get("model", "?")},
            {"id": "capable", "k": "可生成向量", "v": "是" if cap.get("capable") else "否"},
            {"id": "device", "k": "推理设备", "v": cap.get("device") or "—"},
            {"id": "gpu", "k": "GPU", "v": (cap.get("gpu_name") or "无") + (f" ({'CUDA EP 可用' if cap.get('cuda_ep_available') else 'CUDA EP 不可用'})")},
            {"id": "deps", "k": "依赖", "v": "可用" if cap.get("deps_importable") else "缺失"},
        ]
        if cap.get("reasons"):
            rows.append({"id": "reasons", "k": "不可用原因", "v": "; ".join(cap["reasons"])})
        self.model_tbl.replace_rows(rows, id_key="id")

    # ---- actions -----------------------------------------------------------
    def _login(self):
        d = tk.Toplevel(self.frame)
        d.title("登录 / Login")
        d.grab_set()
        ttk.Label(d, text="Jama Base URL:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        base = ttk.Entry(d, width=40); base.grid(row=0, column=1, padx=6, pady=4)
        ttk.Label(d, text="Client ID:").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        cid = ttk.Entry(d, width=40); cid.grid(row=1, column=1, padx=6, pady=4)
        ttk.Label(d, text="Client Secret:").grid(row=2, column=0, sticky="w", padx=6, pady=4)
        csec = ttk.Entry(d, width=40, show="*"); csec.grid(row=2, column=1, padx=6, pady=4)

        def do():
            if not base.get() or not cid.get() or not csec.get():
                messagebox.showwarning("提示", "请填写全部三项 (Base / Client ID / Client Secret)。", parent=d)
                return
            b, ci, cs = base.get(), cid.get(), csec.get()
            d.destroy()
            self.run_action(lambda: self.client.login(b, ci, cs),
                            ok_msg=f"登录成功 / login OK\n\nbase: {b.rstrip('/')}",
                            ok_title="登录")
        ttk.Button(d, text="登录 Login", command=do).grid(row=3, column=0, columnspan=2, pady=8)

    def _logout(self):
        if not messagebox.askyesno("确认", "登出会删除凭据文件。确认登出?"):
            return
        self.run_action(lambda: self.client.logout(),
                        ok_msg="已登出 / logged out", ok_title="登出")

    def _verify(self):
        self.run_action(lambda: self.client.auth_verify(),
                        ok_msg="凭据有效 / credentials valid", ok_title="验证凭据")

    def _deps_install(self):
        self.run_action(lambda: self.client.deps_install(),
                        ok_msg="依赖安装任务已提交 / deps-install job submitted (在「任务」标签查看进度)",
                        ok_title="安装依赖", ok_show=False)

    def _model_download(self):
        self.run_action(lambda: self.client.model_download(),
                        ok_msg="模型下载任务已提交 / model-download job submitted (在「任务」标签查看进度)",
                        ok_title="下载模型", ok_show=False)

    def _model_redownload(self):
        """Purge + re-download the model (fixes an incomplete download)."""
        if not messagebox.askyesno("重新下载模型", "将清除现有模型并重新下载 (~210MB)。确认?"):
            return
        self.run_action(lambda: self.client.model_redownload(),
                        ok_msg="模型重新下载任务已提交 / model-redownload job submitted (在「任务」标签查看进度)",
                        ok_title="重新下载模型", ok_show=False)

    def _model_purge(self):
        if not messagebox.askyesno("确认", "清除嵌入模型? 需重新下载才能用语义搜索。"):
            return
        self.run_action(lambda: self.client.model_purge(),
                        ok_msg="模型已清除 / model purged", ok_title="清除模型")

    def _run_doctor(self):
        self.log.log("运行 doctor 诊断 / running doctor …", "INFO")
        self.run_async(lambda: self.client.doctor(),
                       on_done=self._show_doctor,
                       on_error=lambda e: self.log.log(f"doctor 失败: {e}", "FAIL"))

    def _show_doctor(self, rep):
        self.doctor_tbl.replace_rows(rep.get("checks", []), id_key="name")
        fails = rep.get("fails", [])
        lvl, msg = ("OK", "doctor: 全部通过 / all passed") if not fails else \
                   ("FAIL", f"doctor: {len(fails)} 项失败 / failed: {', '.join(fails)}")
        self.log.log(msg, lvl)
        from tkinter import messagebox
        if fails:
            messagebox.showerror("Doctor 诊断", f"{len(fails)} 项失败:\n{', '.join(fails)}",
                                 parent=self.app.root)
        else:
            messagebox.showinfo("Doctor 诊断", "全部检查通过 (WARN 为非阻塞)。", parent=self.app.root)

    def _cleanup(self):
        self.run_action(lambda: self.client.cache_cleanup(),
                        ok_msg="临时文件已清理 / cleanup done", ok_title="清理")

    def _purge_jobs(self):
        if not messagebox.askyesno("确认", "清空已完成任务的历史? 运行中的任务保留。"):
            return
        self.run_action(lambda: self.client.jobs_purge(),
                        ok_msg="任务历史已清空 / jobs purged", ok_title="清空任务", ok_show=False)
