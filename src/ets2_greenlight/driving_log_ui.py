"""Local driving session picker. Only the Tk thread touches widgets."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .diagnostics import sanitize_text
from .driving_log import export_session, list_sessions


def _run_task(results, task, args):
    try:
        results.put((task(*args), None))
    except Exception as exc:
        results.put((None, sanitize_text(str(exc))))


def open_driving_log(parent, cfg, recorder):
    existing = parent.children.get("driving_log_export")
    if existing is not None:
        existing.deiconify()
        existing.lift()
        return
    DrivingLogDialog(parent, cfg, recorder)


class DrivingLogDialog:
    def __init__(self, parent, cfg, recorder):
        self.cfg = cfg
        self.recorder = recorder
        self.sessions = []
        self.poll_id = None
        self.output = None
        self.win = tk.Toplevel(parent, name="driving_log_export")
        self.win.title("RHODES NAV · 导出行车日志")
        self.win.transient(parent)
        self.win.resizable(False, False)
        self.win.configure(bg="#101E30", padx=18, pady=16)
        self.win.bind("<Destroy>", self._stop_polling)

        label = dict(bg="#101E30", anchor="w", justify=tk.LEFT, font=("Microsoft YaHei UI", 9))
        row = tk.Frame(self.win, bg="#101E30")
        row.pack(fill=tk.X)
        tk.Label(row, text="驾驶会话", fg="#29C5F6", **label).pack(side=tk.LEFT)
        self.refresh = ttk.Button(row, text="刷新", command=self._scan)
        self.refresh.pack(side=tk.RIGHT)
        self.picker = ttk.Combobox(self.win, state="disabled", width=60)
        self.picker.pack(fill=tk.X, pady=(6, 8))
        self.picker.bind("<<ComboboxSelected>>", self._describe)
        self.details = tk.Label(self.win, fg="#E8F4FF", height=2, **label)
        self.details.pack(fill=tk.X)
        tk.Label(
            self.win, fg="#8CB0D0", **label,
            text="日志包含游戏内驾驶轨迹及遥测数据，仅在本机生成脱敏 ZIP。",
        ).pack(fill=tk.X, pady=(12, 8))
        self.status = tk.Label(self.win, fg="#E8F4FF", wraplength=self.picker.winfo_reqwidth(), **label)
        self.status.pack(fill=tk.X, pady=(0, 10))
        actions = tk.Frame(self.win, bg="#101E30")
        actions.pack(fill=tk.X)
        self.folder = ttk.Button(actions, text="打开所在文件夹", command=self._open_folder)
        self.save = ttk.Button(actions, text="导出 ZIP…", command=self._choose_destination)
        self.save.pack(side=tk.RIGHT)
        ttk.Button(actions, text="关闭", command=self.win.destroy).pack(side=tk.RIGHT, padx=8)
        self._scan()

    def _stop_polling(self, event):
        if event.widget is self.win and self.poll_id is not None:
            self.win.after_cancel(self.poll_id)
            self.poll_id = None

    def _start(self, task, args, on_success, *, daemon):
        self.refresh.configure(state="disabled")
        self.picker.configure(state="disabled")
        self.save.configure(state="disabled")
        self.folder.pack_forget()
        results = SimpleQueue()
        # Pass data only. A closed dialog can release all Tk objects immediately.
        worker = threading.Thread(
            target=_run_task, args=(results, task, args), name="DrivingLogExport", daemon=daemon
        )
        try:
            worker.start()
        except RuntimeError:
            results.put((None, "无法启动后台任务。"))

        def poll():
            try:
                result, error = results.get_nowait()
            except Empty:
                self.poll_id = self.win.after(80, poll)
                return
            self.poll_id = None
            if error is not None:
                self.status.configure(text=f"操作失败，请刷新或重试。{error}")
            else:
                on_success(result)
            self.refresh.configure(state="normal")
            if self.sessions:
                self.picker.configure(state="readonly")
                self.save.configure(state="normal")

        self.poll_id = self.win.after(80, poll)

    def _scan(self):
        self.sessions = []
        self.picker.set("")
        self.picker.configure(values=())
        self.details.configure(text="")
        self.status.configure(text="正在查找本地行车日志…")
        self._start(list_sessions, (self.cfg, self.recorder), self._loaded, daemon=True)

    def _loaded(self, sessions):
        if not sessions:
            self.status.configure(text="暂无有效行车记录。请确认已开启记录，行驶后点击刷新。")
            return
        self.sessions = sessions
        choices = []
        for item in sessions:
            start = item.created_local.replace("T", " ")[:19]
            active = " · 当前" if item.active else ""
            size = item.size_bytes / 1024
            capacity = f"{size:.1f} KiB" if size < 1024 else f"{size / 1024:.2f} MiB"
            choices.append(f"{start}   ·   {item.session_id}   ·   {capacity}{active}")
        self.picker.configure(values=choices)
        self.picker.current(0)
        self._describe()

    def _describe(self, event=None):
        selection = self.picker.current()
        if selection < 0:
            return
        item = self.sessions[selection]
        rotation = "已轮转" if item.rotated else "未轮转"
        missing = "有数据缺失" if item.incomplete else "未发现缺失"
        self.details.configure(text=f"有效覆盖   {item.coverage}\n{rotation}  ·  {missing}")
        self.status.configure(text="导出时将重新读取所选会话的最新记录。" if item.active else "")
        self.folder.pack_forget()

    def _choose_destination(self):
        item = self.sessions[self.picker.current()]
        destination = filedialog.asksaveasfilename(
            parent=self.win, title="导出行车日志", defaultextension=".zip",
            initialfile=f"RHODES_NAV_drive_{datetime.now():%Y%m%d_%H%M%S}.zip",
            filetypes=[("行车日志压缩包", "*.zip")],
        )
        if destination and self.win.winfo_exists():
            self.status.configure(text="正在后台脱敏并压缩行车日志…")
            # Let an accepted ZIP write finish even if the user closes the window.
            self._start(export_session, (item, Path(destination), self.recorder), self._saved, daemon=False)

    def _saved(self, path):
        self.output = path
        self.status.configure(text=f"已保存到 {path}")
        self.folder.pack(side=tk.LEFT)

    def _open_folder(self):
        try:
            os.startfile(str(self.output.parent))
        except (AttributeError, OSError):
            messagebox.showerror("打开文件夹失败", f"请手动打开 {self.output.parent}", parent=self.win)
