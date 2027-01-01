"""Non-modal update panel. Tk owns all widget and engine interaction."""
from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

from .config import PROJECT_ROOT
from .models import ChannelStatus
from .update_client import Client
from .update_install import describe, handoff, prepare, read, save, voice_identity
from .update_release import TAG, TRUSTED_KEYS, IntegrityError, Pending, UpdateError, version


class Updates:
    def __init__(self, window, button):
        self.window = window
        self.portable_config = True
        self.root = window.root
        self.button = button
        self.panel = None
        self.busy = False
        self.offer = None
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.prefs = PROJECT_ROOT / "config/update-settings.json"
        self.auto = tk.BooleanVar(value=False)
        self.last = 0
        self.skip = ""
        self.message = ""
        try:
            prefs = read(self.prefs)
            self.last = int(prefs["last"])
            self.skip = str(prefs["skip"])
            self.auto.set(prefs["auto"] is True)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if self.auto.get() and time.time() - self.last >= 86400:
            self.root.after(3500, self.startup)

    def persist(self):
        try:
            save(self.prefs, dict(auto=self.auto.get(), last=self.last, skip=self.skip))
            return True
        except OSError:
            self.auto.set(False)
            self.notice("无法保存更新设置，请检查目录权限")
            return False

    def startup(self):
        if self.auto.get() and not self.busy and self.panel is None:
            self.last = int(time.time())
            if self.persist():
                self.check(automatic=True)

    def notice(self, message):
        if self.panel:
            self.message = ""
            self.status.set(message)
        else:
            self.message = message
            self.button.config(text="更新结果")
            self.window._set_footer(message)

    def open(self):
        if self.panel:
            self.panel.lift()
            return
        panel = self.panel = tk.Toplevel(self.root)
        panel.title("RHODES NAV · 检查更新")
        panel.transient(self.root)
        panel.protocol("WM_DELETE_WINDOW", self.close)
        panel.resizable(False, False)
        panel.configure(bg="#101e30", padx=18, pady=15)
        self.button.config(text="检查更新")
        self.status = tk.StringVar()
        self.details = tk.StringVar(value=f"当前版本  {TAG}     来源  Gitee · Shimakazer233/RHODES-NAV")
        tk.Label(panel, textvariable=self.details, bg="#101e30", fg="#aecce2",
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        tk.Label(panel, textvariable=self.status, bg="#101e30", fg="#45d6f9", wraplength=476,
                 justify="left", font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=10)
        self.notes = tk.Text(panel, width=64, height=10, wrap="word", relief="flat",
                             padx=10, pady=8, bg="#0b1421", fg="#e8f4ff", font=("Microsoft YaHei UI", 9))
        self.notes.pack(fill="x")
        self.progress = ttk.Progressbar(panel, maximum=100)
        self.progress.pack(fill="x", pady=10)
        tk.Checkbutton(panel, text="启动时自动检查更新（每天最多一次）", variable=self.auto,
                       command=self.persist, bg="#101e30", fg="#c6ddea", selectcolor="#142b40",
                       activebackground="#101e30", activeforeground="white").pack(anchor="w")
        row = tk.Frame(panel, bg="#101e30")
        row.pack(fill="x", pady=(10, 0))
        self.install_button = ttk.Button(row, text="立即更新", command=self.install)
        self.skip_button = ttk.Button(row, text="跳过此版本", command=self.ignore)
        self.retry = ttk.Button(row, text="重新检查", command=self.check)
        self.later = ttk.Button(row, text="稍后", command=self.close)
        for button in (self.install_button, self.skip_button, self.retry, self.later):
            button.pack(side="left", padx=(0, 8))
        self.render()
        if self.message:
            self.status.set(self.message)
            self.message = ""
        elif not self.busy:
            self.check()

    def render(self):
        if not self.panel:
            return
        enabled = "normal" if self.offer and not self.busy else "disabled"
        self.install_button.config(state=enabled)
        self.skip_button.config(state=enabled)
        self.retry.config(state="disabled" if self.busy else "normal")
        self.later.config(text="取消" if self.busy else "稍后")
        self.notes.config(state="normal")
        self.notes.delete("1.0", "end")
        text = self.offer.notes if self.offer else "检查只访问 Gitee。确认更新后下载便携包，退出程序并重启。"
        if not TRUSTED_KEYS:
            text = "仅供测试 · 尚未配置正式公钥，安装已禁用。\n\n" + text
        self.notes.insert("1.0", text)
        self.notes.config(state="disabled")

    def ignore(self):
        if self.offer:
            self.skip = self.offer.tag
            if self.persist():
                self.close()

    def close(self):
        self.cancel.set()
        if self.panel:
            self.panel.destroy()
            self.panel = None

    def check(self, automatic=False):
        if self.busy:
            return
        self.offer = None
        self.start("check", automatic)

    def idle(self):
        engine = self.window.engine
        frame = engine.latest_frame
        return (self.root.state() == "normal" and frame is not None
                and (frame.telemetry.status == ChannelStatus.OFFLINE or frame.telemetry.paused)
                and not engine.announcer.busy and engine.map_builder.status.state != "building")

    def install(self):
        if self.busy or not self.offer:
            return
        if not self.portable_config:
            self.status.set("请使用便携版默认配置入口启动后安装")
            return
        if not self.idle():
            self.status.set("请暂停或退出游戏，等待播报和建图结束后再安装")
            return
        try:
            voice = voice_identity(self.window.engine)
        except UpdateError as exc:
            self.status.set(str(exc))
            return
        self.start("install", False, voice)

    def start(self, action, automatic, voice=None):
        self.busy = True
        self.cancel = threading.Event()
        self.render()
        if self.panel:
            self.progress["value"] = 0
            self.status.set("正在检查 Gitee…" if action == "check" else "正在下载并校验…")
        client = Client(self.cancel, lambda n, size: self.events.put(("progress", n * 100 / size)))

        def work():
            try:
                if action == "check":
                    self.events.put(("checked", client.check()))
                else:
                    work_dir = prepare(client, self.offer, voice)
                    handoff(work_dir, client.cancel)
                    self.events.put(("exit", work_dir))
            except Pending as exc:
                self.events.put(("error", str(exc)))
            except IntegrityError as exc:
                self.events.put(("error", "完整性或签名检查失败 · " + str(exc)))
            except Exception as exc:
                self.events.put(("error", "更新失败 · " + describe(exc)))

        threading.Thread(target=work, daemon=True, name="GiteeUpdate").start()
        self.root.after(80, self.poll, automatic)

    def poll(self, automatic):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                self.root.after(80, self.poll, automatic)
                return
            if kind != "progress":
                break
            if self.panel:
                self.progress["value"] = value
                self.status.set(f"下载 {value:.0f}%" if value < 100 else "正在校验并准备外部助手…")
        self.busy = False
        if kind == "exit":
            if not self.cancel.is_set() and self.panel and self.idle():
                try:
                    path = PROJECT_ROOT / "config/default_config.json"
                    self.window.cfg.validate()
                    save(path, {**read(path), **self.window.cfg.to_dict()})
                    save(value / "approved", True)
                except (OSError, ValueError, TypeError):
                    self.notice("配置保存失败，已停止安装")
                else:
                    self.window._on_close()
                    return
            save(value / "cancel", True)
            self.notice("安装推迟，请在空闲时重试")
        elif not self.cancel.is_set():
            if kind == "checked":
                tag, self.offer = value
                if self.offer:
                    msg = f"发现 {tag}  ·  {self.offer.size / 1048576:.1f} MiB  ·  签名已验证"
                    if not automatic or self.skip != tag:
                        self.notice(msg)
                elif not automatic or self.panel:
                    self.notice("已是最新" if version(tag) == version(TAG) else f"Gitee 最新为 {tag}，当前版本更高")
            elif not automatic or self.panel:
                self.notice(value)
        self.render()
