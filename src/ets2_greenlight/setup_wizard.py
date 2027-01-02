"""First-run Chinese initialization wizard & game plugin / directory manager dialog.

Guides first-time portable users through 3 plain-Chinese steps:
1. Auto-detect (or manually select) Euro Truck Simulator 2 installation directory
2. One-click safe install / uninstall / backup-restore of read-only SDK plugins
3. Automatic local SQLite map index build with live progress & cancel
"""

from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable

from . import __version__
from .config import AppConfig
from .diagnostics import prompt_export_diagnostics_ui
from .driving_log_ui import open_driving_log
from .engine import CoreEngine
from .map_builder import MapBuildStatus
from .plugin_ops import import_plugin_update, inspect_plugins, install_plugins, uninstall_plugins


BG_MAIN = "#0B121E"
BG_CARD = "#121F33"
BG_CARD_ALT = "#0F1A2B"
BORDER_ACCENT = "#00A8E8"
BORDER_GW = "#1FB58F"
BORDER_MUTED = "#1E3554"
FG_PRIMARY = "#E8F4FF"
FG_SECONDARY = "#8CB0D0"
FG_ACCENT = "#29C5F6"
COLOR_GREEN = "#2ECC71"
COLOR_AMBER = "#FFB703"
COLOR_RED = "#FF5A5F"


def confirm_smart_compat_first_use(parent: tk.Misc, cfg: AppConfig) -> bool:
    """One-time explicit risk confirmation when enabling experimental Smart Compatibility Mode."""
    if cfg.smart_compat_notice_ack:
        return True
    ok = messagebox.askyesno(
        "启用智能兼容模式（实验性）· 风险提示",
        "您即将启用「智能兼容模式（实验性）」。请先了解以下说明：\n\n"
        "1. 允许隔离受保护或不可读取的地图模组资源，基于其余可信区域构建部分地图索引。\n"
        "2. 地图数据可能不完整；若加密模组存在跨文件定义覆盖风险（cross_file_possible），\n"
        "   高速出口提醒、前方降限速预告与静态信号灯配时预测可能存在兼容性风险。\n"
        "3. 驶入不可信或加密区域时，系统会自动降级至纯 SDK 模式，并在驶回可信路段\n"
        "   且稳定确认后自动恢复，驾驶过程中不会频繁弹窗或额外语音打扰。\n"
        "4. 当前尚未验证 ProMods + Beyond + RIW + WBPD 等多地图组合的完整兼容性。\n"
        "5. 您随时可在「语音与地图」中切换回「标准模式」或「纯 SDK 兼容模式」。\n\n"
        "是否确认启用「智能兼容模式（实验性）」？",
        parent=parent,
    )
    if ok:
        cfg.smart_compat_notice_ack = True
    return bool(ok)


def prompt_mod_review(parent: tk.Misc, issues: list[str]) -> str:
    reasons = {
        "missing_workshop_mod": "未找到创意工坊目录",
        "empty_workshop_mod": "工坊目录为空，或未找到匹配当前游戏版本的资源包",
        "missing_local_mod": "未找到本地模组文件",
        "mod_unreadable": "无法读取模组目录或版本信息",
        "aem_archive": "暂不支持 AEM 封装",
        "mod_open_failed": "无法挂载归档",
    }
    choice = "cancel"
    previous = parent.grab_current()
    dlg = tk.Toplevel(parent, bg=BG_MAIN)
    dlg.title("检测到部分模组无法读取")
    if parent.winfo_viewable():
        dlg.transient(parent)
    dlg.withdraw()

    def finish(value: str) -> None:
        nonlocal choice
        choice = value
        dlg.destroy()

    scale = dlg.winfo_fpixels("1i") / 96
    width = min(int(680 * scale), dlg.winfo_screenwidth() - 40)
    pad = int(16 * scale)
    body = tk.Frame(dlg, bg=BG_MAIN, padx=pad, pady=pad)
    body.pack(fill="both", expand=True)
    font = ("Microsoft YaHei UI", 10)
    for row, text in (
        (0, "以下模组无法正常加载，可能影响地图索引的完整性。"),
        (2, "如果您确认上述模组不涉及地图、道路、交通设施或红绿灯配时修改，可以选择忽略并继续构建。"),
        (3, "忽略地图相关模组可能导致错误播报、道路识别异常或部分辅助功能失效。如不确定，建议使用纯 SDK 模式。"),
    ):
        label = tk.Label(body, text=text, font=font, bg=BG_MAIN, fg=COLOR_AMBER if row == 3 else FG_PRIMARY,
                         justify="left", anchor="w", wraplength=width - 2 * pad - 8)
        label.grid(row=row, column=0, sticky="ew", pady=(0, pad // 2))
    body.columnconfigure(0, weight=1)
    body.rowconfigure(1, weight=1)
    listing = tk.Frame(body, bg=BG_CARD)
    listing.grid(row=1, column=0, sticky="nsew", pady=(0, pad))
    scrollbar = ttk.Scrollbar(listing)
    scrollbar.pack(side="right", fill="y")
    box = tk.Text(listing, wrap="char", width=1, height=3, padx=10, pady=8, relief="flat",
                  bg=BG_CARD, fg=FG_PRIMARY, font=font, yscrollcommand=scrollbar.set)
    scrollbar.configure(command=box.yview)
    box.pack(fill="both", expand=True)
    box.tag_configure("reason", foreground=FG_SECONDARY, spacing3=8)
    for issue in issues:
        code, _, name = issue.partition(":")
        box.insert("end", name + "\n")
        box.insert("end", reasons.get(code, code) + "\n", "reason")
    box.configure(state="disabled")

    actions = tk.Frame(body, bg=BG_MAIN)
    actions.grid(row=4, column=0, sticky="ew")
    for option, title in (("ignore", "忽略并继续构建"), ("pure_sdk", "使用纯 SDK 模式（推荐）"), ("cancel", "取消")):
        primary = option == "pure_sdk"
        button = tk.Button(actions, text=title, font=font, padx=10, pady=6, relief="flat",
                           bg=FG_ACCENT if primary else BG_CARD_ALT, fg=BG_MAIN if primary else FG_PRIMARY,
                           default="active" if primary else "normal", command=lambda val=option: finish(val))
        button.pack(side="left", fill="x", expand=True, padx=3)
        if primary:
            default_button = button
    dlg.protocol("WM_DELETE_WINDOW", lambda: finish("cancel"))
    dlg.bind("<Escape>", lambda event: finish("cancel"))
    dlg.bind("<Return>", lambda event: finish("pure_sdk"))
    dlg.update_idletasks()
    width = max(width, dlg.winfo_reqwidth())
    height = min(dlg.winfo_screenheight() - 80, dlg.winfo_reqheight() + int(110 * scale))
    dlg.minsize(width, min(height, dlg.winfo_reqheight()))
    x = max(0, (dlg.winfo_screenwidth() - width) // 2)
    y = max(0, (dlg.winfo_screenheight() - height) // 2)
    dlg.geometry(f"{width}x{height}+{x}+{y}")
    dlg.deiconify()
    dlg.grab_set()
    default_button.focus_set()
    parent.wait_window(dlg)
    if previous and previous.winfo_exists():
        previous.grab_set()
    return choice


def prompt_map_failure_mode_choice(parent: tk.Misc, err_text: str) -> str:
    """Modal Rhodes-Blue dialog offering Smart Compat (Experimental) vs Pure SDK on build failure.

    Returns one of: `"smart_compat"`, `"pure_sdk"`, or `"cancel"`.
    """
    choice: dict[str, str] = {"val": "cancel"}
    dlg = tk.Toplevel(parent)
    dlg.title("地图索引构建受阻 · 选择兼容运行模式")
    dlg.configure(bg=BG_MAIN)
    dlg.geometry("560x355")
    dlg.resizable(False, False)
    dlg.transient(parent)
    dlg.grab_set()

    body = tk.Frame(dlg, bg=BG_MAIN, padx=16, pady=14)
    body.pack(fill=tk.BOTH, expand=True)

    tk.Label(
        body,
        text="检测到受保护地图模组或索引构建失败",
        bg=BG_MAIN,
        fg=COLOR_AMBER,
        font=("Microsoft YaHei UI", 11, "bold"),
        anchor="w",
    ).pack(fill=tk.X)

    tk.Label(
        body,
        text=f"原因：{err_text}",
        bg=BG_CARD,
        fg=FG_PRIMARY,
        justify=tk.LEFT,
        anchor="w",
        wraplength=510,
        padx=10,
        pady=8,
        font=("Microsoft YaHei UI", 8),
    ).pack(fill=tk.X, pady=(8, 10))

    tk.Label(
        body,
        text=(
            "请选择下一步运行方式（原索引文件不会被删除，随时可在「语音与地图」切换）：\n\n"
            "• 智能兼容模式（实验性）：隔离受保护资源构建部分索引，在可信区域保留地图功能，\n"
            "  进入不可信路段自动降级至纯 SDK 并可自动恢复（存在未知覆盖兼容性风险）。\n"
            "• 纯 SDK 兼容模式：完全隔离静态地图索引，仅保留红绿灯倒计时/绿波/当前限速与超速。"
        ),
        bg=BG_MAIN,
        fg=FG_SECONDARY,
        justify=tk.LEFT,
        anchor="w",
        wraplength=520,
        font=("Microsoft YaHei UI", 9),
    ).pack(fill=tk.X, pady=(0, 14))

    btns = tk.Frame(body, bg=BG_MAIN)
    btns.pack(fill=tk.X, side=tk.BOTTOM)

    def _pick(val: str) -> None:
        choice["val"] = val
        if dlg.winfo_exists():
            dlg.destroy()

    tk.Button(
        btns,
        text="智能兼容模式（实验性）",
        command=lambda: _pick("smart_compat"),
        bg="#0077B6",
        fg="#FFFFFF",
        activebackground=BORDER_ACCENT,
        relief=tk.FLAT,
        padx=12,
        pady=6,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side=tk.LEFT, padx=(0, 8))

    tk.Button(
        btns,
        text="纯 SDK 兼容模式",
        command=lambda: _pick("pure_sdk"),
        bg="#3B2F12",
        fg=COLOR_AMBER,
        activebackground="#57441A",
        relief=tk.FLAT,
        padx=12,
        pady=6,
        font=("Microsoft YaHei UI", 9, "bold"),
    ).pack(side=tk.LEFT, padx=(0, 8))

    tk.Button(
        btns,
        text="暂不切换",
        command=lambda: _pick("cancel"),
        bg="#192D47",
        fg=FG_SECONDARY,
        relief=tk.FLAT,
        padx=10,
        pady=6,
        font=("Microsoft YaHei UI", 9),
    ).pack(side=tk.RIGHT)

    dlg.protocol("WM_DELETE_WINDOW", lambda: _pick("cancel"))
    parent.wait_window(dlg)
    return choice["val"]


class FirstRunWizardDialog:
    """Plain-Chinese initialization wizard & plugin/game-path manager."""

    def __init__(
        self,
        parent: tk.Tk,
        engine: CoreEngine,
        cfg: AppConfig,
        *,
        auto_build_map: bool = True,
        on_status_msg: Callable[[str], None] | None = None,
        on_complete: Callable[[bool], None] | None = None,
    ) -> None:
        self.parent = parent
        self.engine = engine
        self.cfg = cfg
        self.on_status_msg = on_status_msg
        self.on_complete = on_complete
        self._auto_build_triggered = False
        self._poll_job: str | None = None

        self.win = tk.Toplevel(parent)
        self.win.title(f"RHODES NAV v{__version__} · 初始化向导与插件管理")
        self.win.configure(bg=BG_MAIN)
        self.win.geometry("680x610")
        self.win.transient(parent)

        self._game_dir_var = tk.StringVar()
        self._env_detail_var = tk.StringVar()
        self._plugin_status_var = tk.StringVar()
        self._plugin_hint_var = tk.StringVar()
        self._map_status_var = tk.StringVar()
        self._map_progress_var = tk.DoubleVar(value=0.0)
        self._env = self.engine.detected_env or self.engine.refresh_environment()
        self._build_ui()
        self._refresh_all_status(rescan=False)
        self._poll_status()

        if auto_build_map:
            self.win.after(350, self._maybe_auto_build_map)

    def _build_ui(self) -> None:
        # Top header
        hdr = tk.Frame(self.win, bg=BG_MAIN, padx=16, pady=12)
        hdr.pack(fill=tk.X)
        tk.Label(
            hdr,
            text="欢迎使用 RHODES NAV · 欧卡2信号灯助手",
            bg=BG_MAIN,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(anchor="w")
        tk.Label(
            hdr,
            text="只需下面 3 步即可完成本地准备（纯本机只读运行，不联网、不修改游戏本体和存档）",
            bg=BG_MAIN,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 0))

        tk.Frame(self.win, bg=BORDER_ACCENT, height=2).pack(fill=tk.X)

        body = tk.Frame(self.win, bg=BG_MAIN, padx=16, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        # Step 1: Game directory detection & manual override
        c1 = tk.Frame(body, bg=BG_CARD, highlightbackground=BORDER_MUTED, highlightthickness=1, padx=12, pady=10)
        c1.pack(fill=tk.X, pady=(0, 10))

        r1_top = tk.Frame(c1, bg=BG_CARD)
        r1_top.pack(fill=tk.X)
        tk.Label(
            r1_top,
            text="第 1 步 · 确认《欧洲卡车模拟 2》游戏目录",
            bg=BG_CARD,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side=tk.LEFT)
        tk.Button(
            r1_top,
            text="自动识别",
            command=self._on_auto_detect_dir,
            bg="#192D47",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=9,
            pady=2,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(
            r1_top,
            text="手动选择目录",
            command=self._on_browse_game_dir,
            bg="#0077B6",
            fg="#FFFFFF",
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=10,
            pady=2,
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(side=tk.RIGHT)

        tk.Label(
            c1,
            textvariable=self._game_dir_var,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            anchor="w",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(fill=tk.X, pady=(6, 2))
        tk.Label(
            c1,
            textvariable=self._env_detail_var,
            bg=BG_CARD,
            fg=FG_SECONDARY,
            anchor="w",
            font=("Microsoft YaHei UI", 8),
        ).pack(fill=tk.X)

        # Step 2: One-click plugin install / uninstall / backup
        c2 = tk.Frame(body, bg=BG_CARD, highlightbackground=BORDER_MUTED, highlightthickness=1, padx=12, pady=10)
        c2.pack(fill=tk.X, pady=(0, 10))

        r2_top = tk.Frame(c2, bg=BG_CARD)
        r2_top.pack(fill=tk.X)
        tk.Label(
            r2_top,
            text="第 2 步 · 安装游戏数据插件（只读，绝不影响其他插件）",
            bg=BG_CARD,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side=tk.LEFT)

        tk.Button(
            r2_top,
            text="刷新",
            command=self._refresh_all_status,
            bg="#192D47",
            fg=FG_SECONDARY,
            relief=tk.FLAT,
            padx=7,
            pady=2,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(4, 0))
        tk.Button(
            r2_top,
            text="导入新版插件",
            command=self._on_import_plugin_update,
            bg="#192D47",
            fg=FG_ACCENT,
            relief=tk.FLAT,
            padx=7,
            pady=2,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(4, 0))
        tk.Button(
            r2_top,
            text="卸载 / 还原备份",
            command=self._on_uninstall_plugins,
            bg="#4A2525",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=8,
            pady=2,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(4, 0))
        self._install_btn = tk.Button(
            r2_top,
            text="一键安装插件",
            command=self._on_install_plugins,
            bg="#1B6B5A",
            fg="#FFFFFF",
            activebackground=BORDER_GW,
            relief=tk.FLAT,
            padx=10,
            pady=2,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._install_btn.pack(side=tk.RIGHT)

        self._plugin_status_lbl = tk.Label(
            c2,
            textvariable=self._plugin_status_var,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            anchor="w",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self._plugin_status_lbl.pack(fill=tk.X, pady=(6, 2))
        tk.Label(
            c2,
            textvariable=self._plugin_hint_var,
            bg=BG_CARD,
            fg=FG_SECONDARY,
            anchor="w",
            font=("Microsoft YaHei UI", 8),
        ).pack(fill=tk.X)

        # Step 3: Local map index build
        c3 = tk.Frame(body, bg=BG_CARD, highlightbackground=BORDER_MUTED, highlightthickness=1, padx=12, pady=10)
        c3.pack(fill=tk.X, pady=(0, 10))

        r3_top = tk.Frame(c3, bg=BG_CARD)
        r3_top.pack(fill=tk.X)
        tk.Label(
            r3_top,
            text="第 3 步 · 构建本机地图与信号灯索引（约 10～15 秒）",
            bg=BG_CARD,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side=tk.LEFT)

        tk.Button(
            r3_top,
            text="取消",
            command=self._on_cancel_map,
            bg="#4A2525",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=8,
            pady=2,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(4, 0))
        self._compat_mode_btn = tk.Button(
            r3_top,
            text="使用兼容模式",
            command=self._on_use_compat_mode,
            bg="#3B2F12",
            fg=COLOR_AMBER,
            activebackground="#57441A",
            relief=tk.FLAT,
            padx=9,
            pady=2,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._compat_mode_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self._smart_compat_btn = tk.Button(
            r3_top,
            text="智能兼容(实验)",
            command=self._on_use_smart_compat_mode,
            bg="#173A54",
            fg=FG_ACCENT,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=9,
            pady=2,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._smart_compat_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self._build_map_btn = tk.Button(
            r3_top,
            text="开始 / 重建索引",
            command=self._on_start_map_build,
            bg="#0077B6",
            fg="#FFFFFF",
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=10,
            pady=2,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._build_map_btn.pack(side=tk.RIGHT)

        self._map_status_lbl = tk.Label(
            c3,
            textvariable=self._map_status_var,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            anchor="w",
            justify=tk.LEFT,
            wraplength=590,
            font=("Microsoft YaHei UI", 9),
        )
        self._map_status_lbl.pack(fill=tk.X, pady=(6, 4))
        ttk.Progressbar(c3, variable=self._map_progress_var, maximum=100.0).pack(fill=tk.X)
        tk.Label(
            c3,
            text="说明：直接只读扫描你本机游戏文件生成轻量索引，用于精准识别前方弯道红绿灯与首次经过路口的绿波车速。",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            anchor="w",
            font=("Microsoft YaHei UI", 8),
        ).pack(fill=tk.X, pady=(4, 0))

        # Bottom action buttons
        foot = tk.Frame(self.win, bg=BG_MAIN, padx=16, pady=10)
        foot.pack(fill=tk.X, side=tk.BOTTOM, before=body)

        tk.Button(
            foot,
            text="完成并进入极简驾驶模式",
            command=lambda: self._finish(enter_driving_mode=True),
            bg="#0077B6",
            fg="#FFFFFF",
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=14,
            pady=6,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.RIGHT)

        tk.Button(
            foot,
            text="完成并打开设置界面",
            command=lambda: self._finish(enter_driving_mode=False),
            bg="#1B6B5A",
            fg="#FFFFFF",
            activebackground=BORDER_GW,
            relief=tk.FLAT,
            padx=12,
            pady=6,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.RIGHT, padx=(0, 8))

        tk.Button(
            foot,
            text="稍后设置",
            command=self._skip_for_now,
            bg="#192D47",
            fg=FG_SECONDARY,
            relief=tk.FLAT,
            padx=10,
            pady=6,
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT)

        self._export_diag_btn = tk.Button(
            foot,
            text="导出诊断报告",
            command=self._on_export_diagnostics,
            bg="#173A54",
            fg=FG_ACCENT,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=10,
            pady=6,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self._export_diag_btn.pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(
            foot,
            text="导出行车日志",
            command=lambda: open_driving_log(self.win, self.cfg, self.engine.recorder),
            bg="#173A54",
            fg=FG_ACCENT,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=10,
            pady=6,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(8, 0))

        # Keep both export actions accessible at higher desktop text scales.
        foot.update_idletasks()
        self.win.minsize(max(640, foot.winfo_reqwidth()), 560)

    def _refresh_all_status(self, *, rescan: bool = True) -> None:
        if rescan:
            self._env = self.engine.refresh_environment()

        if self._env.game_dir is not None:
            self._game_dir_var.set(f"已识别游戏目录：{self._env.game_dir}")
            ver = self._env.game_version or "待首次启动游戏识别"
            prof = self._env.active_profile or "默认"
            self._env_detail_var.set(
                f"游戏版本：{ver} ｜ 当前档案：{prof} ｜ 已发现本地地图档案：{len(self._env.archives)} 个"
            )
        else:
            self._game_dir_var.set("未自动检测到《欧洲卡车模拟 2》目录，请点击右上角「手动选择目录」")
            self._env_detail_var.set("请选择包含 base_map.scs 和 def.scs 的游戏根目录")

        pinfo = inspect_plugins(self._env.game_dir, game_version=self._env.game_version)
        self._plugin_status_var.set(pinfo.summary_zh)
        if pinfo.is_ready:
            self._plugin_status_lbl.config(fg=COLOR_GREEN)
            self._plugin_hint_var.set("启动欧卡2时若弹出 SDK 插件确认框，点「确认」即可正常读取信号灯数据。")
        elif pinfo.game_running:
            self._plugin_status_lbl.config(fg=COLOR_AMBER)
            self._plugin_hint_var.set("检测到欧卡2正在运行，如需安装或卸载插件，请先正常退出游戏。")
        else:
            self._plugin_status_lbl.config(fg=COLOR_AMBER if pinfo.plugins_dir else COLOR_RED)
            self._plugin_hint_var.set("安装前会自动备份原有目录清单到 backups/，可随时一键卸载还原。")

        self._refresh_map_labels()

    def _refresh_map_labels(self) -> None:
        st: MapBuildStatus = self.engine.map_builder.status
        idx = self.engine.map_index
        eff_mode = self.cfg.effective_map_runtime_mode
        if eff_mode == "pure_sdk":
            self._map_progress_var.set(0.0)
            self._map_status_var.set(
                "已启用纯 SDK 兼容模式（跳过静态地图索引 · 适用于受保护地图模组）。\n"
                "不可用功能：高速出口/分流提醒、前方降限速预告、静态地图远距/配时预测。"
            )
            self._map_status_lbl.config(fg=COLOR_AMBER)
            self._compat_mode_btn.config(text="当前：纯SDK", state=tk.DISABLED)
            self._smart_compat_btn.config(text="智能兼容(实验)", state=tk.NORMAL)
            return

        self._compat_mode_btn.config(text="使用兼容模式", state=tk.NORMAL)
        if eff_mode == "smart_compat":
            self._smart_compat_btn.config(text="当前：智能兼容", state=tk.DISABLED)
        else:
            self._smart_compat_btn.config(text="智能兼容(实验)", state=tk.NORMAL)

        mode_prefix = "智能兼容模式（实验性）" if eff_mode == "smart_compat" else "标准模式"
        if idx.is_loaded and idx.index_mode == "unverified_mods":
            self._map_progress_var.set(100.0)
            self._map_status_var.set(f"{mode_prefix} · 已忽略异常模组，地图未完全验证 · 隔离扇区 {len(idx.untrusted_sectors)} 个")
            self._map_status_lbl.config(fg=COLOR_AMBER)
        elif self.engine.detected_env and self.engine.detected_env.needs_review:
            self._map_progress_var.set(0.0)
            self._map_status_var.set("有异常模组待确认，点击「开始 / 重建索引」可重新选择。")
            self._map_status_lbl.config(fg=COLOR_AMBER)
        elif st.state == "building":
            self._map_progress_var.set(st.progress_pct)
            self._map_status_var.set(f"{mode_prefix} · 正在构建地图索引 ({st.progress_pct:.0f}%)：{st.stage}")
            self._map_status_lbl.config(fg=FG_ACCENT)
        elif st.state == "ready" and self.engine.map_index.is_loaded:
            self._map_progress_var.set(100.0)
            if st.index_mode != "complete" or idx.is_partial_index:
                iso_cnt = len(idx.untrusted_sectors) if idx.is_loaded else len(st.missing_sectors)
                self._map_status_var.set(
                    f"{mode_prefix} · 部分地图索引已就绪（耗时 {st.build_sec:.1f} 秒 · 信号灯路口 {st.traffic_light_prefab_count} 个 · 隔离扇区 {iso_cnt} 个）"
                )
                self._map_status_lbl.config(fg=FG_ACCENT)
            else:
                self._map_status_var.set(
                    f"{mode_prefix} · 完整地图索引已就绪（耗时 {st.build_sec:.1f} 秒 · 信号灯路口 {st.traffic_light_prefab_count} 个）"
                )
                self._map_status_lbl.config(fg=COLOR_GREEN)
        elif st.state == "failed":
            self._map_progress_var.set(0.0)
            self._map_status_var.set(
                f"{st.stage}：{st.error}\n（遇到受保护地图模组时，可选择「智能兼容(实验)」或「使用兼容模式」，或导出诊断报告）"
            )
            self._map_status_lbl.config(fg=COLOR_RED)
            if self.engine.map_builder.claim_failure(st.task_id):
                self.win.after(120, lambda err=st.error: self._prompt_mode_choice_on_failure(err))
        elif st.state == "cancelled":
            self._map_progress_var.set(0.0)
            self._map_status_var.set(f"{st.stage}：{st.error}")
            self._map_status_lbl.config(fg=COLOR_AMBER)
        elif idx.is_loaded:
            self._map_progress_var.set(100.0)
            if idx.is_partial_index:
                self._map_status_var.set(
                    f"{mode_prefix} · 部分地图索引已就绪（隔离扇区 {len(idx.untrusted_sectors)} 个 · 风险 {idx.unknown_override_risk} · 信号灯路口 {idx.meta.get('traffic_light_prefab_count', '?')} 个）"
                )
                self._map_status_lbl.config(fg=FG_ACCENT)
            else:
                self._map_status_var.set(
                    f"{mode_prefix} · 完整地图索引已就绪（信号灯路口 {idx.meta.get('traffic_light_prefab_count', '?')} 个 · 节点 {idx.meta.get('node_count', '?')} 个）"
                )
                self._map_status_lbl.config(fg=COLOR_GREEN)
        else:
            self._map_progress_var.set(0.0)
            self._map_status_var.set(
                f"{mode_prefix} · 尚未构建本机地图索引（可点「开始 / 重建索引」，或选择「智能兼容(实验)」/「使用兼容模式」）"
            )
            self._map_status_lbl.config(fg=COLOR_AMBER)

    def _maybe_auto_build_map(self) -> None:
        if not self.win.winfo_exists() or self._auto_build_triggered or self.cfg.map_compat_mode:
            return
        if (
            self._env.game_dir is not None
            and not self.engine.map_index.is_loaded
            and self.engine.map_builder.status.state != "building"
        ):
            self._auto_build_triggered = True
            started = self.engine.maybe_auto_rebuild_map_index()
            if started and self.on_status_msg:
                self.on_status_msg("首次启动：已自动开始后台构建本机地图索引...")

    def _on_auto_detect_dir(self) -> None:
        self.cfg.ets2_game_dir = ""
        self.cfg.save()
        self._refresh_all_status()
        if not self.cfg.map_compat_mode and self._env.game_dir is not None and not self.engine.map_index.is_loaded:
            self._on_start_map_build()

    def _on_browse_game_dir(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self.win,
            title="选择《欧洲卡车模拟 2》安装根目录（包含 base_map.scs 与 def.scs）",
        )
        if not chosen:
            return
        p = Path(chosen)
        if not ((p / "base_map.scs").exists() and (p / "def.scs").exists()):
            messagebox.showwarning(
                "目录不正确",
                "所选目录中未找到 base_map.scs 与 def.scs。\n请选择《欧洲卡车模拟 2》游戏安装根目录（例如 ...\\steamapps\\common\\Euro Truck Simulator 2）。",
                parent=self.win,
            )
            return
        self.cfg.ets2_game_dir = str(p)
        self.cfg.save()
        self._refresh_all_status()
        if self.on_status_msg:
            self.on_status_msg(f"已手动设置游戏目录：{p}")
        if not self.cfg.map_compat_mode and not self.engine.map_index.is_loaded:
            self._on_start_map_build()

    def _on_install_plugins(self) -> None:
        if self._env.game_dir is None:
            messagebox.showwarning("未找到游戏目录", "请先在第 1 步识别或手动选择欧卡2游戏安装目录。", parent=self.win)
            return
        res = install_plugins(
            self._env.game_dir,
            game_version=self._env.game_version,
            backup_and_replace_conflicts=False,
        )
        if not res.ok and res.code == "conflict":
            confirm = messagebox.askyesno(
                "发现同名旧版插件",
                f"{res.message}\n\n是否先将原有同名插件自动备份到 backups 目录，再安装适配版本？\n（绝不会动其他第三方插件）",
                parent=self.win,
            )
            if not confirm:
                return
            res = install_plugins(
                self._env.game_dir,
                game_version=self._env.game_version,
                backup_and_replace_conflicts=True,
            )

        self._refresh_all_status()
        if res.ok:
            if self.on_status_msg:
                self.on_status_msg(res.message)
            messagebox.showinfo("安装成功", res.message, parent=self.win)
        else:
            messagebox.showwarning("无法安装插件", res.message, parent=self.win)

    def _on_import_plugin_update(self) -> None:
        choice = messagebox.askyesnocancel(
            "独立更新 ETS2LA 插件包",
            "欧卡2 大版本升级后，无需重新下载软件本体，可直接导入新版插件 DLL：\n\n"
            "「是」= 选择新版插件 ZIP 压缩包或单个 DLL 文件\n"
            "「否」= 选择包含新版 DLL 的文件夹",
            parent=self.win,
        )
        if choice is None:
            return
        if choice:
            path = filedialog.askopenfilename(
                parent=self.win,
                title="选择新版 ETS2LA 插件 ZIP 或 DLL",
                filetypes=[("插件包或 DLL", "*.zip *.dll"), ("所有文件", "*.*")],
            )
        else:
            path = filedialog.askdirectory(parent=self.win, title="选择包含新版 DLL 的文件夹")
        if not path:
            return
        default_ver = (self._env.game_version or "1.62").split(".")
        suggest_ver = ".".join(default_ver[:2]) if len(default_ver) >= 2 else "1.62"
        ver = simpledialog.askstring(
            "插件适配游戏版本",
            "输入该插件包对应的欧卡2版本号（例如 1.63）：",
            initialvalue=suggest_ver,
            parent=self.win,
        )
        if ver is None:
            return
        res = import_plugin_update(path, target_version=ver)
        self._refresh_all_status()
        if res.ok:
            if self.on_status_msg:
                self.on_status_msg(res.message)
            messagebox.showinfo("导入成功", res.message, parent=self.win)
        else:
            messagebox.showerror("导入失败", res.message, parent=self.win)

    def _on_uninstall_plugins(self) -> None:
        if not messagebox.askyesno(
            "确认卸载并还原",
            "将安全移除本工具安装的数据插件，如有覆盖备份会自动还原，绝不影响其他第三方插件。\n确定继续吗？",
            parent=self.win,
        ):
            return
        res = uninstall_plugins(self._env.game_dir)
        self._refresh_all_status()
        if res.ok:
            if self.on_status_msg:
                self.on_status_msg(res.message)
            messagebox.showinfo("操作完成", res.message, parent=self.win)
        else:
            messagebox.showwarning("提示", res.message, parent=self.win)

    def _on_use_compat_mode(self, *, show_notice: bool = True) -> None:
        self.engine.set_map_compat_mode(True)
        self.cfg.save()
        self._refresh_map_labels()
        if self.on_status_msg:
            self.on_status_msg("已启用地图兼容模式（纯 SDK，不加载静态地图索引）")
        if show_notice and self.win.winfo_exists():
            messagebox.showinfo(
                "已启用地图兼容模式（纯 SDK）",
                "已跳过本地静态地图索引，仅使用游戏 SDK 实时数据运行（不删除原有索引，随时可在「语音与地图」切回正常模式）。\n\n"
                "【保留功能】\n"
                "• 红绿灯实时倒计时与绿灯提前播报\n"
                "• 直道、缓弯红绿灯双行预览\n"
                "• 当前绿灯及已学习周期的绿波建议\n"
                "• 当前限速变化提醒与超速视觉提示\n\n"
                "【不可用功能】\n"
                "• 高速出口与分流提前提醒\n"
                "• 前方降限速提前预告\n"
                "• 依赖静态地图拓扑与配时的远距/首次过灯预测",
                parent=self.win,
            )

    def _on_use_smart_compat_mode(self, *, auto_rebuild: bool = True) -> None:
        if not confirm_smart_compat_first_use(self.win, self.cfg):
            return
        loaded, _reason = self.engine.set_map_runtime_mode("smart_compat")
        self.cfg.save()
        self._refresh_map_labels()
        if self.on_status_msg:
            self.on_status_msg("已启用智能兼容模式（实验性 · cautious_partial 自动降级与恢复）")
        if auto_rebuild and self._env.game_dir is not None and not loaded:
            self.engine.rebuild_map_index_async(allow_partial=True)

    def _prompt_mode_choice_on_failure(self, err_text: str) -> None:
        if not self.win.winfo_exists() or self.cfg.map_compat_mode:
            return
        picked = prompt_map_failure_mode_choice(self.win, err_text)
        if picked == "smart_compat":
            self._on_use_smart_compat_mode(auto_rebuild=True)
        elif picked == "pure_sdk":
            self._on_use_compat_mode(show_notice=False)

    def _prompt_compat_mode_on_failure(self, err_text: str) -> None:
        if not self.win.winfo_exists() or self.cfg.map_compat_mode:
            return
        switch = messagebox.askyesno(
            "地图索引构建失败 · 是否切换兼容模式？",
            f"本次构建本地地图索引失败：\n{err_text}\n\n"
            "如果你正在使用受保护地图模组，推荐切换至「纯 SDK 兼容模式」或「智能兼容模式（实验性）」：\n"
            "• 纯 SDK 保留：红绿灯实时倒计时与绿灯提前播报、直道/缓弯双行预览、当前绿灯/已学习周期绿波、当前限速变化提醒与超速提示。\n"
            "• 纯 SDK 停用：高速出口与分流提醒、前方降限速预告、静态地图拓扑/配时预测。\n\n"
            "是否立即切换为「纯 SDK 兼容模式」？\n（不会删除原有索引文件，随时可在设置切回；也可点左下角「导出诊断报告」反馈排查）",
            parent=self.win,
        )
        if switch:
            self._on_use_compat_mode(show_notice=False)

    def _on_start_map_build(self) -> None:
        if self._env.game_dir is None:
            messagebox.showwarning("未找到游戏目录", "请先在第 1 步选择《欧洲卡车模拟 2》安装目录。", parent=self.win)
            return
        if self.cfg.map_compat_mode:
            confirm = messagebox.askyesno(
                "退出兼容模式并构建索引",
                "当前处于「地图兼容模式（纯 SDK）」。\n是否切换回正常模式并尝试构建本地地图索引？",
                parent=self.win,
            )
            if not confirm:
                return
            self.engine.set_map_compat_mode(False)
            self.cfg.save()
        started = self.engine.rebuild_map_index_async()
        if not started and self.on_status_msg and not self.engine.pending_mod_review():
            self.on_status_msg("地图索引正在后台构建中...")

    def _on_cancel_map(self) -> None:
        self.engine.cancel_map_index_build()

    def _on_export_diagnostics(self) -> None:
        prompt_export_diagnostics_ui(
            self.win,
            engine=self.engine,
            cfg=self.cfg,
            on_status_msg=self.on_status_msg,
        )

    def _poll_status(self) -> None:
        self._poll_job = None
        if not self.win.winfo_exists():
            return
        self._refresh_map_labels()
        self._poll_job = self.win.after(250, self._poll_status)

    def _cancel_timers_and_destroy(self) -> None:
        if self._poll_job is not None:
            try:
                self.win.after_cancel(self._poll_job)
            except Exception:
                pass
            self._poll_job = None
        if self.win.winfo_exists():
            self.win.destroy()

    def _finish(self, *, enter_driving_mode: bool) -> None:
        self.cfg.first_run_completed = True
        self.cfg.save()
        self._cancel_timers_and_destroy()
        if self.on_complete:
            self.on_complete(enter_driving_mode)

    def _skip_for_now(self) -> None:
        self._cancel_timers_and_destroy()
