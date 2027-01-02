"""Rhodes Island Blue tactical compact desktop UI for RHODES NAV · ETS2 Signal Assistant (v1.1).

Features:
- Two-line ahead-intersection live preview (Line 1: Current A, Line 2: Next B)
- Unified trust badge ('已校准' / '未校准') sharing exact state with Diagnostics
- Green Wave speed advisory strip (single or dual A+B, yields to stop reminder when stopped)
- Independent toggles for Stop Voice, Green Wave Voice, Preview, and Always-on-top
- Collapsible Diagnostics drawer (map index, route hit ratio, green wave basis/reject, top-5 lamps)
- Dedicated Voice Pack & Map Index settings window with prominent '导入语音包' and '替换这一条',
  full vs stitched 40/45 audition buttons, template export, and background map index rebuild!
"""

from __future__ import annotations

import logging
from pathlib import Path
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import __version__
from .config import PROJECT_ROOT, AppConfig
from .diagnostics import prompt_export_diagnostics_ui
from .driving_log_ui import open_driving_log
from .driving_hud import (
    HUD_AMBER,
    HUD_CYAN,
    HUD_RED,
    TOLL_INDEX_NOTICES,
    DrivingHudOverlay,
    poll_hotkey_pressed,
)
from .engine import CoreEngine
from .map_builder import MapBuildStatus
from .map_cache import CacheBusy
from .map_index import MapIndex
from .models import ChannelStatus, DynamicDegradationSnapshot, EngineFrame, TrafficLightState
from .setup_wizard import (
    FirstRunWizardDialog,
    confirm_smart_compat_first_use,
    prompt_map_failure_mode_choice,
    prompt_mod_review,
)
from .voice_pack import (
    BUILTIN_PACK_ID,
    CLIP_SCRIPTS_ZH,
    HIGHWAY_CLIP_KEYS,
    SPEED_LIMIT_AHEAD_CLIP_KEYS,
    VoicePackManager,
)


logger = logging.getLogger(__name__)

# Rhodes Island Blue tactical palette
BG_MAIN = "#0B121E"
BG_CARD = "#121F33"
BG_CARD_ALT = "#0F1A2B"
BG_GW = "#0D2434"
BORDER_ACCENT = "#00A8E8"
BORDER_GW = "#1FB58F"
BORDER_MUTED = "#1E3554"
FG_PRIMARY = "#E8F4FF"
FG_SECONDARY = "#8CB0D0"
FG_ACCENT = "#29C5F6"

COLOR_RED = "#FF5A5F"
COLOR_AMBER = "#FFB703"
COLOR_GREEN = "#2ECC71"
COLOR_MUTED = "#7F9BB8"


def _state_color(state: int | None) -> str:
    if state == TrafficLightState.RED:
        return COLOR_RED
    if state in (TrafficLightState.ORANGE_TO_GREEN, TrafficLightState.ORANGE_TO_RED, TrafficLightState.SLEEP):
        return COLOR_AMBER
    if state == TrafficLightState.GREEN:
        return COLOR_GREEN
    return COLOR_MUTED


def format_runtime_mode_badge(
    cfg: AppConfig,
    map_index: MapIndex | None,
    deg: DynamicDegradationSnapshot | None = None,
) -> tuple[str, str, str]:
    """Return concise `(badge_text, bg_hex, fg_hex)` for the main window top status badge.

    Guarantees: partial / cautious / degraded modes are NEVER mislabeled as full map mode.
    """
    eff_mode = cfg.effective_map_runtime_mode
    if eff_mode == "pure_sdk" or (deg is not None and deg.overall_mode == "forced_pure_sdk"):
        return ("纯SDK兼容模式", "#3B2F12", COLOR_AMBER)

    if map_index is not None and map_index.index_mode == "unverified_mods":
        if deg and deg.overall_mode == "degraded_pure_sdk":
            return ("自动降级(纯SDK)", "#4A2B12", COLOR_AMBER)
        return ("地图未完全验证", "#4A2B12", COLOR_AMBER)

    if deg is not None:
        om = deg.overall_mode
        if om == "degraded_pure_sdk":
            return ("自动降级(纯SDK)", "#4A2B12", COLOR_AMBER)
        if om == "partial_degraded":
            return ("局部降级", "#3B2F12", COLOR_AMBER)
        if om == "partial_map_cautious":
            return ("部分地图(谨慎)", "#14354F", FG_ACCENT)
        if om == "full_map":
            # Safety guard: NEVER label partial index or unknown override risk as full map!
            if (
                deg.index_mode != "complete"
                or deg.unknown_override_risk != "none"
                or (map_index is not None and (map_index.is_partial_index or map_index.unknown_override_risk != "none"))
            ):
                return ("部分地图(谨慎)", "#14354F", FG_ACCENT)
            return ("完整地图", "#123C34", COLOR_GREEN)
        if om == "no_map_index":
            if eff_mode == "smart_compat":
                return ("智能兼容·待建图", "#173A54", COLOR_AMBER)
            return ("无索引·直道模式", "#26384E", COLOR_AMBER)

    # Pre-frame initial display (before first CoreEngine frame)
    if eff_mode == "smart_compat":
        if map_index is not None and map_index.is_loaded and map_index.is_partial_index:
            return ("部分地图(谨慎)", "#14354F", FG_ACCENT)
        return ("智能兼容(实验)", "#173A54", FG_ACCENT)

    if map_index is not None and map_index.is_loaded and (
        map_index.is_partial_index or map_index.unknown_override_risk != "none"
    ):
        return ("部分索引·保守", "#3B2F12", COLOR_AMBER)
    return ("正常模式", "#14324A", FG_ACCENT)


def _overall_mode_zh(overall_mode: str) -> str:
    return {
        "forced_pure_sdk": "纯SDK兼容模式(手动)",
        "no_map_index": "无本地地图索引(直道降级)",
        "degraded_pure_sdk": "自动降级(纯SDK)",
        "partial_degraded": "局部功能降级",
        "partial_map_cautious": "部分地图(谨慎)",
        "full_map": "完整可信地图",
    }.get(overall_mode, overall_mode)


def _channel_mode_zh(mode: str) -> str:
    return {
        "forced_pure_sdk": "纯SDK(停用)",
        "degraded_sdk": "自动降级(纯SDK)",
        "truncated": "截断运行(仅缺口前)",
        "cautious": "部分地图(谨慎)",
        "full": "完整可用",
    }.get(mode, mode)


def _configured_mode_zh(mode: str) -> str:
    return {
        "standard": "标准模式",
        "smart_compat": "智能兼容模式(实验性)",
        "pure_sdk": "纯SDK兼容模式",
    }.get(mode, mode)


class VoiceAndMapSettingsDialog:
    """Modal/non-blocking settings window for Custom Voice Packs (Section 3) and Map Index (Section 1)."""

    def __init__(self, parent: tk.Tk, engine: CoreEngine, cfg: AppConfig, on_status_msg, *, on_mode_changed=None) -> None:
        self.parent = parent
        self.engine = engine
        self.cfg = cfg
        self.on_status_msg = on_status_msg
        self.on_mode_changed = on_mode_changed

        self.win = tk.Toplevel(parent)
        self.win.title("语音包管理与本地地图索引 // RHODES NAV")
        self.win.configure(bg=BG_MAIN)
        self.win.geometry("760x650")
        self.win.transient(parent)

        self._pack_var = tk.StringVar()
        self._fallback_var = tk.StringVar(value=self.cfg.voice_missing_fallback)
        self._speech_mode_var = tk.StringVar(value=self.cfg.greenwave_speech_mode)
        self._map_mode_var = tk.StringVar(value=self.cfg.effective_map_runtime_mode)
        self._compat_mode_var = tk.BooleanVar(value=self.cfg.map_compat_mode)
        self._map_progress_var = tk.DoubleVar(value=0.0)
        self._map_status_var = tk.StringVar(value=self._format_map_status())

        self._build_ui()
        self._refresh_pack_list()
        self._sync_compat_ui_state()
        self._poll_map_build()

    def _format_map_status(self) -> str:
        eff_mode = self.cfg.effective_map_runtime_mode
        if eff_mode == "pure_sdk":
            return (
                "当前：纯 SDK 兼容模式（本地地图索引已隔离）\n"
                "不可用功能：高速出口与分流提醒、前方降限速预告、静态地图拓扑/配时预测"
            )
        mode_zh = _configured_mode_zh(eff_mode)
        idx = self.engine.map_index
        if idx.is_loaded:
            if idx.index_mode == "unverified_mods":
                count = len(idx.integrity_summary.get("ignored_mods", []))
                return f"{mode_zh} · 已忽略 {count} 个异常模组，地图未完全验证 · 隔离扇区 {len(idx.untrusted_sectors)} 个"
            if idx.is_partial_index or idx.unknown_override_risk != "none":
                return (
                    f"{mode_zh} · 部分地图索引 [{idx.index_version_tag}] | "
                    f"策略={self.cfg.cross_file_policy} | 风险={idx.unknown_override_risk} | "
                    f"隔离扇区 {len(idx.untrusted_sectors)} · 信号灯路口 {idx.meta.get('traffic_light_prefab_count', '?')}"
                )
            return (
                f"{mode_zh} · 完整地图索引就绪 [{idx.index_version_tag}] | "
                f"节点 {idx.meta.get('node_count', '?')} · 道路 {idx.meta.get('road_count', '?')} · "
                f"信号灯路口 {idx.meta.get('traffic_light_prefab_count', '?')}"
            )
        return f"{mode_zh} · 地图索引未就绪 ({idx.load_error or '尚未构建'}) — 当前使用直道走廊降级模式"

    def _build_ui(self) -> None:
        # Header
        hdr = tk.Frame(self.win, bg=BG_MAIN, padx=12, pady=8)
        hdr.pack(fill=tk.X)
        tk.Label(
            hdr,
            text="玩家自定义语音包（本机离线处理·绝不上传）",
            bg=BG_MAIN,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side=tk.LEFT)

        # Prominent top actions: 导入语音包 & 替换这一条
        top_btns = tk.Frame(self.win, bg=BG_CARD, padx=10, pady=8, highlightbackground=BORDER_ACCENT, highlightthickness=1)
        top_btns.pack(fill=tk.X, padx=12, pady=(0, 8))

        tk.Button(
            top_btns,
            text="导入语音包 (ZIP / 文件夹 / 单条)",
            command=self._on_import_pack,
            bg="#0077B6",
            fg="#FFFFFF",
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=12,
            pady=4,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            top_btns,
            text="替换这一条",
            command=self._on_replace_selected_clip,
            bg="#1B6B5A",
            fg="#FFFFFF",
            activebackground=BORDER_GW,
            relief=tk.FLAT,
            padx=12,
            pady=4,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            top_btns,
            text="试听选中",
            command=self._on_audition_selected,
            bg="#192D47",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=10,
            pady=4,
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            top_btns,
            text="恢复单条默认",
            command=self._on_restore_single,
            bg="#192D47",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=8,
            pady=4,
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Button(
            top_btns,
            text="生成空白模板",
            command=self._on_create_template,
            bg="#192D47",
            fg=FG_ACCENT,
            relief=tk.FLAT,
            padx=8,
            pady=4,
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.RIGHT)

        # Pack selector & management bar
        pack_bar = tk.Frame(self.win, bg=BG_MAIN, padx=12, pady=4)
        pack_bar.pack(fill=tk.X)

        tk.Label(pack_bar, text="当前语音包:", bg=BG_MAIN, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
        self._pack_combo = ttk.Combobox(pack_bar, textvariable=self._pack_var, state="readonly", width=26)
        self._pack_combo.pack(side=tk.LEFT, padx=(4, 8))
        self._pack_combo.bind("<<ComboboxSelected>>", self._on_switch_pack)

        for lbl, cmd in (
            ("新建", self._on_new_pack),
            ("重命名", self._on_rename_pack),
            ("导出ZIP", self._on_export_pack),
            ("恢复整包默认", self._on_restore_pack),
            ("删除副本", self._on_delete_pack),
        ):
            tk.Button(
                pack_bar,
                text=lbl,
                command=cmd,
                bg="#192D47",
                fg=FG_PRIMARY,
                relief=tk.FLAT,
                padx=7,
                pady=2,
                font=("Microsoft YaHei UI", 8),
            ).pack(side=tk.LEFT, padx=2)

        # Fallback & speech mode + 40/45 A/B comparison bar
        opt_bar = tk.Frame(self.win, bg=BG_CARD_ALT, padx=10, pady=6)
        opt_bar.pack(fill=tk.X, padx=12, pady=(4, 6))

        tk.Label(opt_bar, text="缺失回退:", bg=BG_CARD_ALT, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        fb_cb = ttk.Combobox(
            opt_bar,
            textvariable=self._fallback_var,
            state="readonly",
            width=14,
            values=("default_voice", "same_pack_generic", "mute"),
        )
        fb_cb.pack(side=tk.LEFT, padx=(4, 10))
        fb_cb.bind("<<ComboboxSelected>>", self._on_voice_policy_change)

        tk.Label(opt_bar, text="绿波报数:", bg=BG_CARD_ALT, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        sm_cb = ttk.Combobox(
            opt_bar,
            textvariable=self._speech_mode_var,
            state="readonly",
            width=12,
            values=("auto", "full_only", "stitch_only"),
        )
        sm_cb.pack(side=tk.LEFT, padx=(4, 10))
        sm_cb.bind("<<ComboboxSelected>>", self._on_voice_policy_change)

        tk.Label(opt_bar, text="对比试听:", bg=BG_CARD_ALT, fg=FG_ACCENT, font=("Microsoft YaHei UI", 8, "bold")).pack(side=tk.LEFT)
        for text, kmh, mode in (
            ("40整句", 40, "full_only"),
            ("40拼接", 40, "stitch_only"),
            ("45整句", 45, "full_only"),
            ("45拼接", 45, "stitch_only"),
        ):
            tk.Button(
                opt_bar,
                text=text,
                command=lambda k=kmh, m=mode: self._on_audition_gw(k, m),
                bg="#173A54",
                fg=FG_PRIMARY,
                relief=tk.FLAT,
                padx=6,
                pady=2,
                font=("Microsoft YaHei UI", 8),
            ).pack(side=tk.LEFT, padx=2)

        # Clip table (Treeview)
        tbl_frame = tk.Frame(self.win, bg=BG_MAIN, padx=12)
        tbl_frame.pack(fill=tk.BOTH, expand=True)

        cols = ("key", "script", "status", "duration", "loudness")
        self._tree = ttk.Treeview(tbl_frame, columns=cols, show="headings", height=11)
        self._tree.heading("key", text="资源键名")
        self._tree.heading("script", text="参考台词")
        self._tree.heading("status", text="状态")
        self._tree.heading("duration", text="时长 (ms)")
        self._tree.heading("loudness", text="音量 (dBFS)")
        self._tree.column("key", width=130)
        self._tree.column("script", width=220)
        self._tree.column("status", width=100)
        self._tree.column("duration", width=95, anchor=tk.E)
        self._tree.column("loudness", width=110, anchor=tk.E)
        self._tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        sb = ttk.Scrollbar(tbl_frame, orient=tk.VERTICAL, command=self._tree.yview)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._tree.configure(yscrollcommand=sb.set)

        self._missing_lbl = tk.Label(
            self.win,
            text="",
            bg=BG_MAIN,
            fg=FG_SECONDARY,
            anchor="w",
            padx=12,
            pady=3,
            font=("Microsoft YaHei UI", 8),
        )
        self._missing_lbl.pack(fill=tk.X)

        # Map Index section
        tk.Frame(self.win, bg=BORDER_MUTED, height=1).pack(fill=tk.X, padx=12, pady=4)
        map_box = tk.Frame(self.win, bg=BG_CARD, padx=10, pady=8, highlightbackground=BORDER_MUTED, highlightthickness=1)
        map_box.pack(fill=tk.X, padx=12, pady=(0, 10))

        row_m1 = tk.Frame(map_box, bg=BG_CARD)
        row_m1.pack(fill=tk.X)
        tk.Label(
            row_m1,
            text="本地轻量地图索引 (SQLite)",
            bg=BG_CARD,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)

        for title, command in (
            ("导出行车日志", lambda: open_driving_log(self.win, self.cfg, self.engine.recorder)),
            ("导出诊断", self._on_export_diagnostics),
        ):
            tk.Button(
                row_m1,
                text=title,
                command=command,
                bg="#173A54",
                fg=FG_ACCENT,
                relief=tk.FLAT,
                padx=8,
                font=("Microsoft YaHei UI", 8, "bold"),
            ).pack(side=tk.RIGHT, padx=(4, 0))

        self._clear_cache_btn = tk.Button(
            row_m1,
            text="清除缓存",
            command=self._on_clear_cache,
            bg="#173A54",
            fg=FG_ACCENT,
            relief=tk.FLAT,
            padx=8,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._clear_cache_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self._cancel_map_btn = tk.Button(
            row_m1,
            text="取消",
            command=self._on_cancel_map_build,
            bg="#4A2525",
            fg=FG_PRIMARY,
            relief=tk.FLAT,
            padx=8,
            font=("Microsoft YaHei UI", 8),
        )
        self._cancel_map_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self._rebuild_map_btn = tk.Button(
            row_m1,
            text="后台重建地图索引",
            command=self._on_rebuild_map,
            bg="#0077B6",
            fg="#FFFFFF",
            relief=tk.FLAT,
            padx=10,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._rebuild_map_btn.pack(side=tk.RIGHT)
        row_m1.update_idletasks()
        self.win.minsize(max(700, map_box.winfo_reqwidth() + 24), 580)

        row_m_mode = tk.Frame(map_box, bg=BG_CARD)
        row_m_mode.pack(fill=tk.X, pady=(6, 2))
        tk.Label(
            row_m_mode,
            text="运行模式:",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 6))

        rb_style = {
            "bg": BG_CARD,
            "selectcolor": BG_MAIN,
            "activebackground": BG_CARD,
            "font": ("Microsoft YaHei UI", 8, "bold"),
        }
        self._mode_rb_standard = tk.Radiobutton(
            row_m_mode,
            text="标准模式（完整索引）",
            variable=self._map_mode_var,
            value="standard",
            command=self._on_select_map_mode,
            fg=COLOR_GREEN,
            activeforeground=COLOR_GREEN,
            **rb_style,
        )
        self._mode_rb_standard.pack(side=tk.LEFT, padx=(0, 8))

        self._mode_rb_smart = tk.Radiobutton(
            row_m_mode,
            text="智能兼容模式（实验性 · 自动降级）",
            variable=self._map_mode_var,
            value="smart_compat",
            command=self._on_select_map_mode,
            fg=FG_ACCENT,
            activeforeground=FG_ACCENT,
            **rb_style,
        )
        self._mode_rb_smart.pack(side=tk.LEFT, padx=(0, 8))

        self._mode_rb_pure_sdk = tk.Radiobutton(
            row_m_mode,
            text="纯 SDK 兼容模式",
            variable=self._map_mode_var,
            value="pure_sdk",
            command=self._on_select_map_mode,
            fg=COLOR_AMBER,
            activeforeground=COLOR_AMBER,
            **rb_style,
        )
        self._mode_rb_pure_sdk.pack(side=tk.LEFT)

        self._map_status_lbl = tk.Label(
            map_box,
            textvariable=self._map_status_var,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            anchor="w",
            justify=tk.LEFT,
            wraplength=680,
            font=("Microsoft YaHei UI", 8),
        )
        self._map_status_lbl.pack(fill=tk.X, pady=(4, 4))

        ttk.Progressbar(map_box, variable=self._map_progress_var, maximum=100.0).pack(fill=tk.X)

    def _selected_pack_id(self) -> str:
        val = self._pack_var.get()
        if " (" in val and val.endswith(")"):
            return val.rsplit(" (", 1)[1][:-1]
        return self.engine.voice_manager.active_pack_id

    def _refresh_pack_list(self) -> None:
        vm = self.engine.voice_manager
        packs = vm.list_packs()
        labels = [f"{p.name} ({p.pack_id})" for p in packs]
        self._pack_combo["values"] = labels
        active = vm.get_pack()
        if active is not None:
            self._pack_var.set(f"{active.name} ({active.pack_id})")
        self._refresh_clips_table()

    def _refresh_clips_table(self) -> None:
        for item in self._tree.get_children():
            self._tree.delete(item)
        vm = self.engine.voice_manager
        pack = vm.get_pack(self._selected_pack_id())
        if pack is None:
            return
        all_keys = list(CLIP_SCRIPTS_ZH.keys()) + sorted(k for k in pack.clips if k not in CLIP_SCRIPTS_ZH)
        for key in all_keys:
            script = CLIP_SCRIPTS_ZH.get(key, f"绿波整句 ({key})")
            meta = pack.clips.get(key)
            if meta is not None:
                status = "自定义" if meta.custom else "内置"
                dur = f"{meta.duration_ms:.0f}"
                loud = f"RMS {meta.rms_dbfs:.1f} / 峰 {meta.peak_dbfs:.1f}"
            else:
                status = "缺失(按策略回退)"
                dur = "-"
                loud = "-"
            self._tree.insert("", tk.END, iid=key, values=(key, script, status, dur, loud))

        miss_core = pack.missing_core_keys()
        miss_stitch = pack.missing_stitch_keys()
        self._missing_lbl.config(
            text=f"当前包片段: {len(pack.clips)} 条 | 缺失核心: {miss_core or '无'} | 拼接就绪: {'是' if not miss_stitch else f'缺 {len(miss_stitch)} 条'}"
        )

    def _on_switch_pack(self, _evt=None) -> None:
        pid = self._selected_pack_id()
        self.engine.update_settings(active_voice_pack=pid)
        self.cfg.save()
        self._refresh_clips_table()
        self.on_status_msg(f"已切换语音包: {pid}")

    def _on_voice_policy_change(self, _evt=None) -> None:
        self.engine.update_settings(
            voice_missing_fallback=self._fallback_var.get(),
            greenwave_speech_mode=self._speech_mode_var.get(),
        )
        self.cfg.save()
        self.on_status_msg(f"语音策略已更新: 回退={self._fallback_var.get()}, 报数={self._speech_mode_var.get()}")

    def _on_import_pack(self) -> None:
        choice = messagebox.askyesnocancel(
            "导入语音包",
            "选择导入方式：\n\n「是」= 选择 ZIP 语音包或单条 WAV/MP3 文件\n「否」= 选择包含音频的文件夹",
            parent=self.win,
        )
        if choice is None:
            return
        if choice:
            path = filedialog.askopenfilename(
                parent=self.win,
                title="选择语音包 ZIP 或音频文件",
                filetypes=[("语音包与音频", "*.zip *.wav *.mp3"), ("所有文件", "*.*")],
            )
        else:
            path = filedialog.askdirectory(parent=self.win, title="选择语音包文件夹")
        if not path:
            return
        try:
            info = self.engine.voice_manager.import_pack_from_path(path, switch_after=True)
            self.engine.update_settings(active_voice_pack=info.pack_id)
            self.cfg.save()
            self._refresh_pack_list()
            self.on_status_msg(f"导入成功: {info.name} ({len(info.clips)} 条)")
            messagebox.showinfo(
                "导入成功",
                f"已导入并切换至「{info.name}」（共 {len(info.clips)} 条音频）。\n缺失项将按所选策略回退。",
                parent=self.win,
            )
        except Exception as exc:
            messagebox.showerror("导入失败（原语音包保持不变）", str(exc), parent=self.win)

    def _on_replace_selected_clip(self) -> None:
        sel = self._tree.selection()
        clip_key = sel[0] if sel else "ready"
        path = filedialog.askopenfilename(
            parent=self.win,
            title=f"选择音频替换「{clip_key}」({CLIP_SCRIPTS_ZH.get(clip_key, '')})",
            filetypes=[("音频文件 (WAV/MP3)", "*.wav *.mp3")],
        )
        if not path:
            return
        pid = self._selected_pack_id()
        try:
            meta = self.engine.voice_manager.import_single_clip(pid, clip_key, path)
            self.engine.refresh_voice_packs()
            self._refresh_clips_table()
            self.on_status_msg(f"已替换 {clip_key}: {meta.duration_ms:.0f} ms (RMS {meta.rms_dbfs:.1f} dBFS)")
        except Exception as exc:
            messagebox.showerror("替换失败", str(exc), parent=self.win)

    def _on_audition_selected(self) -> None:
        sel = self._tree.selection()
        if not sel:
            res = self.engine.test_voice("ready")
            self.on_status_msg(f"试听 ready: {res.reason} ({res.duration_ms} ms)")
            return
        key = sel[0]
        pid = self._selected_pack_id()
        vm = self.engine.voice_manager
        clip = vm._load_clip_from_pack(pid, key)
        if clip is None:
            if key == "ready":
                res = self.engine.test_voice("ready", pack_id=pid)
            elif key == "greenwave_hold":
                res = self.engine.test_voice("hold_speed", pack_id=pid)
            elif key in ("greenwave_accelerate", "greenwave_decelerate"):
                res = self.engine.test_voice(key, pack_id=pid)
            elif key.startswith("greenwave_") and key[10:].isdigit():
                res = self.engine.test_voice("greenwave_speed", kmh=int(key[10:]), pack_id=pid)
            elif key in HIGHWAY_CLIP_KEYS or key == "toll_ahead":
                res = self.engine.test_voice(key, pack_id=pid)
            elif key in SPEED_LIMIT_AHEAD_CLIP_KEYS:
                res = self.engine.test_voice(key, pack_id=pid)
            else:
                messagebox.showinfo("未找到音频", f"当前包中尚未导入 {key}", parent=self.win)
                return
        else:
            res = self.engine.announcer.play_blocking_test(clip=clip)
        self.on_status_msg(f"试听 {key}: {'成功' if res.played else res.reason} ({res.duration_ms} ms)")

    def _on_audition_gw(self, kmh: int, mode: str) -> None:
        res = self.engine.test_voice("greenwave_speed", kmh=kmh, pack_id=self._selected_pack_id(), speech_mode=mode)
        if res.played:
            self.on_status_msg(f"试听 {kmh} ({mode}): {res.clip_label} | {res.duration_ms} ms | 延迟 {res.dispatch_latency_ms} ms")
        else:
            self.on_status_msg(f"试听 {kmh} ({mode}) 失败: {res.reason}")

    def _on_restore_single(self) -> None:
        sel = self._tree.selection()
        if not sel:
            return
        key = sel[0]
        pid = self._selected_pack_id()
        self.engine.voice_manager.restore_clip_default(pid, key)
        self.engine.refresh_voice_packs()
        self._refresh_clips_table()
        self.on_status_msg(f"已恢复单条默认: {key}")

    def _on_new_pack(self) -> None:
        name = simpledialog.askstring("新建自定义语音包", "输入语音包名称：", parent=self.win)
        if not name:
            return
        info = self.engine.voice_manager.create_pack(name)
        self.engine.update_settings(active_voice_pack=info.pack_id)
        self.cfg.save()
        self._refresh_pack_list()

    def _on_rename_pack(self) -> None:
        pid = self._selected_pack_id()
        pack = self.engine.voice_manager.get_pack(pid)
        if pack is None:
            return
        name = simpledialog.askstring("重命名语音包", "输入新名称：", initialvalue=pack.name, parent=self.win)
        if not name:
            return
        self.engine.voice_manager.rename_pack(pid, name)
        self._refresh_pack_list()

    def _on_export_pack(self) -> None:
        pid = self._selected_pack_id()
        dst = filedialog.asksaveasfilename(
            parent=self.win,
            title="导出语音包 ZIP",
            defaultextension=".zip",
            initialfile=f"{pid}.zip",
            filetypes=[("ZIP 压缩包", "*.zip")],
        )
        if not dst:
            return
        try:
            self.engine.voice_manager.export_pack_zip(pid, dst)
            messagebox.showinfo("导出完成", f"已导出至:\n{dst}", parent=self.win)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc), parent=self.win)

    def _on_restore_pack(self) -> None:
        pid = self._selected_pack_id()
        self.engine.voice_manager.restore_pack_default(pid)
        self.engine.update_settings(active_voice_pack=BUILTIN_PACK_ID)
        self.cfg.save()
        self._refresh_pack_list()
        self.on_status_msg("已恢复默认语音包")

    def _on_delete_pack(self) -> None:
        pid = self._selected_pack_id()
        if pid == BUILTIN_PACK_ID:
            messagebox.showinfo("提示", "内置默认语音包不可删除，可点击「恢复整包默认」。", parent=self.win)
            return
        if not messagebox.askyesno(
            "移除自定义副本",
            f"确定移除语音包「{pid}」的本地副本吗？\n（绝不会删除你电脑上选取的原录音文件）",
            parent=self.win,
        ):
            return
        self.engine.voice_manager.delete_pack(pid)
        self.engine.update_settings(active_voice_pack=BUILTIN_PACK_ID)
        self.cfg.save()
        self._refresh_pack_list()

    def _on_create_template(self) -> None:
        dst = filedialog.askdirectory(
            parent=self.win,
            title="选择空白语音包模板保存位置",
            initialdir=str(PROJECT_ROOT),
        )
        if not dst:
            return
        out = VoicePackManager.create_blank_template(Path(dst) / "voice_pack_template")
        messagebox.showinfo("模板已生成", f"已创建空白模板与台词清单：\n{out}", parent=self.win)

    def _sync_compat_ui_state(self) -> None:
        eff_mode = self.cfg.effective_map_runtime_mode
        in_pure_sdk = eff_mode == "pure_sdk"
        self._map_mode_var.set(eff_mode)
        self._compat_mode_var.set(in_pure_sdk)
        self._rebuild_map_btn.config(state=tk.DISABLED if in_pure_sdk else tk.NORMAL)
        self._cancel_map_btn.config(state=tk.DISABLED if in_pure_sdk else tk.NORMAL)
        self._map_status_lbl.config(
            fg=COLOR_AMBER if in_pure_sdk else (FG_ACCENT if eff_mode == "smart_compat" else FG_PRIMARY)
        )
        self._map_status_var.set(self._format_map_status())

    def _apply_map_runtime_mode(self, target_mode: str, *, show_dialogs: bool = True, auto_rebuild_smart: bool = False) -> bool:
        prev_mode = self.cfg.effective_map_runtime_mode
        if target_mode == "smart_compat" and prev_mode != "smart_compat":
            if not confirm_smart_compat_first_use(self.win, self.cfg):
                self._sync_compat_ui_state()
                return False

        loaded, reason = self.engine.set_map_runtime_mode(target_mode)
        self.cfg.save()
        self._sync_compat_ui_state()
        if self.on_mode_changed is not None:
            try:
                self.on_mode_changed()
            except Exception:
                pass

        if self.engine.pending_mod_review():
            return True
        if target_mode == "pure_sdk":
            self.on_status_msg("已切换至纯 SDK 兼容模式（静态地图索引已隔离）")
            if show_dialogs:
                messagebox.showinfo(
                    "已启用纯 SDK 兼容模式",
                    "已切换为纯 SDK 模式运行（原有地图索引文件已保留在磁盘但不会参与任何计算）。\n\n"
                    "• 保留：红绿灯实时倒计时与绿灯提前播报、直道/缓弯双行预览、当前绿灯及已学习周期绿波、当前限速变化提醒与超速提示。\n"
                    "• 停用：高速出口与分流提前提醒、前方降限速预告、静态地图拓扑/配时预测。",
                    parent=self.win,
                )
        elif target_mode == "smart_compat":
            if loaded:
                self.on_status_msg("已切换至智能兼容模式（实验性 · cautious_partial 自动降级与恢复）")
            else:
                self.on_status_msg(f"已切换至智能兼容模式（实验性），正在准备构建部分地图索引 ({reason})")
                if auto_rebuild_smart:
                    self.engine.rebuild_map_index_async(allow_partial=True)
                elif show_dialogs:
                    rebuild_now = messagebox.askyesno(
                        "已切换至智能兼容模式（实验性）",
                        f"已启用智能兼容模式（允许部分索引 + cautious_partial 自动降级）。\n"
                        f"当前本地索引不可用（{reason}），是否立即后台构建部分地图索引？",
                        parent=self.win,
                    )
                    if rebuild_now:
                        self.engine.rebuild_map_index_async(allow_partial=True)
        else:
            if loaded:
                if self.engine.map_index.is_partial_index or self.engine.map_index.unknown_override_risk != "none":
                    self.on_status_msg("已切回标准模式（保守策略）：当前磁盘索引为部分索引，未知覆盖风险区域将保持降级")
                else:
                    self.on_status_msg("已切回标准模式：完整本地地图索引校验通过并已恢复")
                if show_dialogs:
                    messagebox.showinfo(
                        "已切回标准模式",
                        "原有本地地图索引校验通过。标准模式默认执行保守策略，若需完整索引可点击「后台重建地图索引」。",
                        parent=self.win,
                    )
            else:
                self.on_status_msg(f"已切回标准模式，但本地地图索引不可用 ({reason})，请点击「后台重建地图索引」")
                if show_dialogs:
                    messagebox.showwarning(
                        "已切回标准模式（需重建索引）",
                        f"已退出纯 SDK 兼容模式，但现有本地地图索引校验未通过（{reason}）。\n\n"
                        "请点击「后台重建地图索引」生成与当前游戏/模组匹配的新索引；若使用受保护地图模组，可选择「智能兼容模式（实验性）」或「纯 SDK 兼容模式」。",
                        parent=self.win,
                    )
        return True

    def _on_select_map_mode(self) -> None:
        target = self._map_mode_var.get()
        if target not in ("standard", "smart_compat", "pure_sdk"):
            return
        self._apply_map_runtime_mode(target, show_dialogs=True)

    def _on_toggle_compat_mode(self) -> None:
        """Backward-compatible toggle handler mapping `_compat_mode_var` to `pure_sdk` vs `standard`."""
        target = "pure_sdk" if bool(self._compat_mode_var.get()) else "standard"
        self._map_mode_var.set(target)
        self._apply_map_runtime_mode(target, show_dialogs=True)

    def _on_rebuild_map(self) -> None:
        if self.cfg.map_compat_mode:
            self.on_status_msg("当前处于纯 SDK 兼容模式，请先切换至标准模式或智能兼容模式再重建索引")
            return
        started = self.engine.rebuild_map_index_async(allow_partial=self.cfg.allow_partial_map_index)
        if not started and not self.engine.pending_mod_review():
            self.on_status_msg("地图索引正在后台构建中...")

    def _on_cancel_map_build(self) -> None:
        self.engine.cancel_map_index_build()

    def _on_clear_cache(self) -> None:
        if str(self._clear_cache_btn["state"]) == tk.DISABLED:
            return
        self._clear_cache_btn.config(state=tk.DISABLED)
        try:
            if not messagebox.askyesno(
                "清除缓存",
                "清除缓存后，下次启动时将重新构建相关索引，可能需要额外时间。是否继续？",
                parent=self.win,
                default=messagebox.NO,
            ):
                return
            try:
                result = self.engine.clear_cache()
            except CacheBusy as exc:
                messagebox.showwarning("未清除缓存", str(exc), parent=self.win)
                return
            except OSError:
                logger.exception("无法访问缓存目录")
                messagebox.showerror("清除缓存失败", "请检查缓存目录的访问权限，详情见运行日志。", parent=self.win)
                return

            size = result.freed_bytes
            space = f"{size / 1048576:.2f} MiB" if size >= 1048576 else f"{size:,} 字节"
            summary = f"已清除 {len(result.removed)} 个文件，释放 {space}。"
            self.on_status_msg(summary)
            if result.failed:
                summary += f"\n未清除 {len(result.failed)} 个文件，详情见运行日志。"
            if result.removed:
                summary += "\n请重启程序，相关索引将按当前设置重新构建。"
                if self.cfg.map_compat_mode:
                    summary += "\n纯 SDK 模式下，切回地图模式后才会建图。"
            show = messagebox.showwarning if result.failed else messagebox.showinfo
            show("清除缓存", summary, parent=self.win)
        finally:
            if self.win.winfo_exists():
                self._clear_cache_btn.config(state=tk.NORMAL)

    def _on_export_diagnostics(self) -> None:
        prompt_export_diagnostics_ui(
            self.win,
            engine=self.engine,
            cfg=self.cfg,
            on_status_msg=self.on_status_msg,
        )

    def _prompt_compat_mode_after_failure(self, err_text: str) -> None:
        if not self.win.winfo_exists() or self.cfg.map_compat_mode:
            return
        picked = prompt_map_failure_mode_choice(self.win, err_text)
        if picked == "smart_compat":
            self._apply_map_runtime_mode("smart_compat", show_dialogs=False, auto_rebuild_smart=True)
        elif picked == "pure_sdk":
            self._apply_map_runtime_mode("pure_sdk", show_dialogs=False)

    def _poll_map_build(self) -> None:
        if not self.win.winfo_exists():
            return
        st: MapBuildStatus = self.engine.map_builder.status
        if self.cfg.map_compat_mode:
            self._map_progress_var.set(0.0)
            self._map_status_var.set(self._format_map_status())
            self.win.after(250, self._poll_map_build)
            return

        if self.engine.detected_env and self.engine.detected_env.needs_review:
            self._map_progress_var.set(0.0)
            self._map_status_var.set("有异常模组待确认，点击「重建地图索引」可重新选择。")
            self._map_status_lbl.config(fg=COLOR_AMBER)
        elif self.engine.map_index.is_loaded and self.engine.map_index.index_mode == "unverified_mods":
            self._map_progress_var.set(100.0)
            self._map_status_var.set(self._format_map_status())
            self._map_status_lbl.config(fg=COLOR_AMBER)
        elif st.state == "building":
            self._map_progress_var.set(st.progress_pct)
            self._map_status_var.set(f"后台构建中 ({st.progress_pct:.0f}%): {st.stage}")
            self._map_status_lbl.config(fg=FG_ACCENT)
        elif st.state == "ready" and self.engine.map_index.is_loaded:
            self._map_progress_var.set(100.0)
            idx_tag = "部分索引" if st.index_mode != "complete" else "完整索引"
            iso_s = f" · 隔离扇区 {len(st.missing_sectors)}" if st.missing_sectors else ""
            self._map_status_var.set(
                f"构建完成 [{idx_tag}] ({st.build_sec:.1f}s, {st.db_size_bytes / 1024 / 1024:.1f}MB) | "
                f"节点 {st.node_count} · 道路 {st.road_count} · 信号灯路口 {st.traffic_light_prefab_count}{iso_s}"
            )
            self._map_status_lbl.config(fg=FG_ACCENT if st.index_mode != "complete" else COLOR_GREEN)
        elif st.state == "failed":
            self._map_progress_var.set(0.0)
            self._map_status_var.set(f"{st.stage}: {st.error}")
            self._map_status_lbl.config(fg=COLOR_RED)
            if self.engine.map_builder.claim_failure(st.task_id):
                self.win.after(120, lambda err=st.error: self._prompt_compat_mode_after_failure(err))
        elif st.state == "cancelled":
            self._map_progress_var.set(0.0)
            self._map_status_var.set(f"{st.stage}: {st.error}")
            self._map_status_lbl.config(fg=COLOR_AMBER)
        else:
            self._map_status_var.set(self._format_map_status())
            self._map_status_lbl.config(fg=FG_PRIMARY)
        self.win.after(250, self._poll_map_build)


class GreenLightWindow:
    """Full Settings & Developer window paired with the minimalist DrivingHudOverlay."""

    def __init__(self, engine: CoreEngine, config: AppConfig, *, allow_first_run_wizard: bool = True) -> None:
        self.engine = engine
        self.cfg = config
        self._diag_open = False
        self._settings_dlg: VoiceAndMapSettingsDialog | None = None
        self._wizard_dlg: FirstRunWizardDialog | None = None
        self._review_open = False
        self._review_after = time.monotonic() + 0.5
        self._hotkey_l_prev = False
        self._hotkey_s_prev = False
        self._last_map_task = 0
        self._map_notice_clear_mono: float | None = None
        self._pending_after_ids: list[str] = []

        self.root = tk.Tk()
        self.root.title(f"RHODES NAV v{__version__} // 设置与开发模式")
        self.root.configure(bg=BG_MAIN)
        self.root.geometry("630x660")
        self.root.minsize(580, 620)
        self.root.attributes("-topmost", bool(self.cfg.always_on_top))

        self._voice_var = tk.BooleanVar(value=self.cfg.voice_enabled)
        self._gw_voice_var = tk.BooleanVar(value=self.cfg.greenwave_voice_enabled)
        self._gw_map_var = tk.BooleanVar(value=self.cfg.greenwave_use_map_timing)
        self._gw_near_onset_var = tk.BooleanVar(value=self.cfg.greenwave_near_onset_enabled)
        self._preview_var = tk.BooleanVar(value=self.cfg.preview_enabled)
        self._topmost_var = tk.BooleanVar(value=self.cfg.always_on_top)
        self._lead_var = tk.DoubleVar(value=self.cfg.lead_time_sec)

        # Highway exit & interchange settings vars (independent module)
        self._hw_enabled_var = tk.BooleanVar(value=self.cfg.highway_exit_enabled)
        self._hw_voice_var = tk.BooleanVar(value=self.cfg.highway_exit_voice_enabled)
        self._hw_hud_var = tk.BooleanVar(value=self.cfg.highway_hud_enabled)
        self._hw_straight_hud_var = tk.BooleanVar(value=self.cfg.highway_straight_hud_enabled)
        self._hw_straight_voice_var = tk.BooleanVar(value=self.cfg.highway_straight_voice_enabled)
        self._hw_hud_dist_var = tk.IntVar(value=int(round(self.cfg.highway_hud_show_distance_m)))
        self._hw_mode_var = tk.StringVar(
            value="动态提前" if self.cfg.highway_exit_lead_mode == "dynamic" else "固定距离"
        )
        self._hw_lead_sec_var = tk.IntVar(value=int(round(self.cfg.highway_exit_lead_sec)))
        self._hw_fixed_dist_var = tk.IntVar(value=int(round(self.cfg.highway_exit_fixed_distance_m)))

        # Driving HUD overlay vars
        self._hud_dist_var = tk.IntVar(value=int(round(self.cfg.hud_show_distance_m)))
        self._hud_scale_var = tk.DoubleVar(value=round(self.cfg.hud_scale, 2))
        self._hud_opacity_var = tk.IntVar(value=int(round(self.cfg.hud_opacity * 100)))
        self._hud_autohide_var = tk.BooleanVar(value=self.cfg.hud_auto_hide)
        self._hud_click_var = tk.BooleanVar(value=self.cfg.hud_click_through)
        self._hud_start_var = tk.BooleanVar(value=self.cfg.start_in_driving_mode)

        # Speed Limit Assist settings vars (master + 2 independent sub-switches + road voice sub-item + 3 params)
        self._toll_var = tk.BooleanVar(value=self.cfg.toll_enabled)
        self._toll_voice_var = tk.BooleanVar(value=self.cfg.toll_voice_enabled)
        self._sa_enabled_var = tk.BooleanVar(value=self.cfg.speed_assist_enabled)
        self._sa_road_var = tk.BooleanVar(value=self.cfg.road_limit_notice_enabled)
        self._sa_road_voice_var = tk.BooleanVar(value=self.cfg.road_limit_voice_enabled)
        self._sa_overspeed_var = tk.BooleanVar(value=self.cfg.overspeed_visual_enabled)
        self._sa_tol_var = tk.IntVar(value=int(round(self.cfg.overspeed_tolerance_kmh)))
        self._sa_road_sec_var = tk.IntVar(value=int(round(self.cfg.road_limit_display_sec)))
        self._sa_os_sec_var = tk.IntVar(value=int(round(self.cfg.overspeed_display_sec)))

        self._build_widgets()
        from .update_ui import Updates
        self.updates = Updates(self, self._update_btn)
        self.driving_hud = DrivingHudOverlay(
            self.root,
            self.cfg,
            on_toll_presented=self.engine.toll.presented,
            on_config_changed=self._sync_hud_vars_from_cfg,
            on_open_settings=self._restore_settings_window,
            on_edit_mode_changed=self._on_hud_edit_mode_changed,
        )
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        if allow_first_run_wizard and not self.cfg.first_run_completed:
            self._pending_after_ids.append(self.root.after(220, lambda: self._open_setup_wizard(auto_build_map=True)))
        else:
            if self.cfg.start_in_driving_mode:
                self._pending_after_ids.append(self.root.after(150, self._enter_driving_mode))
            self._pending_after_ids.append(self.root.after(260, self._check_and_auto_rebuild_map_index))

    def _build_widgets(self) -> None:
        # Top status strip
        top = tk.Frame(self.root, bg=BG_MAIN, padx=12, pady=8)
        top.pack(fill=tk.X)

        tk.Label(
            top,
            text="RHODES NAV",
            bg=BG_MAIN,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side=tk.LEFT)

        self._update_btn = tk.Button(
            top, text="检查更新", command=lambda: self.updates.open(),
            bg="#173A54", fg=FG_ACCENT, activebackground=BORDER_ACCENT,
            relief=tk.FLAT, padx=7, pady=2, font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._update_btn.pack(side=tk.LEFT, padx=(6, 0))

        init_badge_txt, init_badge_bg, init_badge_fg = format_runtime_mode_badge(self.cfg, self.engine.map_index, None)
        self._mode_badge = tk.Label(
            top,
            text=init_badge_txt,
            bg=init_badge_bg,
            fg=init_badge_fg,
            padx=7,
            pady=2,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._mode_badge.pack(side=tk.LEFT, padx=(8, 0))
        self._mode_badge.bind("<Button-1>", lambda _e: self._open_settings())

        self._drive_mode_btn = tk.Button(
            top,
            text="进入极简驾驶模式",
            command=self._enter_driving_mode,
            bg="#0077B6",
            fg="#FFFFFF",
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=9,
            pady=2,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._drive_mode_btn.pack(side=tk.RIGHT, padx=(8, 0))

        self._speed_lbl = tk.Label(
            top,
            text="0.0 km/h | 档位 N",
            bg=BG_MAIN,
            fg=FG_SECONDARY,
            font=("Consolas", 9),
        )
        self._speed_lbl.pack(side=tk.RIGHT, padx=(6, 0))

        self._status_badge = tk.Label(
            top,
            text="等待游戏连接",
            bg="#192D47",
            fg=FG_PRIMARY,
            padx=8,
            pady=2,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self._status_badge.pack(side=tk.RIGHT)

        tk.Frame(self.root, bg=BORDER_ACCENT, height=2).pack(fill=tk.X)

        cards = tk.Frame(self.root, bg=BG_MAIN, padx=12, pady=8)
        cards.pack(fill=tk.X)

        # Line 1: Current / Approaching Intersection A
        self._card_a = tk.Frame(
            cards,
            bg=BG_CARD,
            highlightbackground=BORDER_ACCENT,
            highlightthickness=1,
            padx=12,
            pady=9,
        )
        self._card_a.pack(fill=tk.X, pady=(0, 6))

        row_a1 = tk.Frame(self._card_a, bg=BG_CARD)
        row_a1.pack(fill=tk.X)
        self._a_title = tk.Label(
            row_a1,
            text="当前 · 方向待确认",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self._a_title.pack(side=tk.LEFT)

        self._a_trust_badge = tk.Label(
            row_a1,
            text="未校准",
            bg="#26384E",
            fg=FG_SECONDARY,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        )
        self._a_trust_badge.pack(side=tk.RIGHT, padx=(4, 0))

        self._a_badge = tk.Label(
            row_a1,
            text="观察中",
            bg="#17304D",
            fg=FG_ACCENT,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        )
        self._a_badge.pack(side=tk.RIGHT)

        row_a2 = tk.Frame(self._card_a, bg=BG_CARD)
        row_a2.pack(fill=tk.X, pady=(5, 0))
        self._a_icon = tk.Label(
            row_a2,
            text="○",
            bg=BG_CARD,
            fg=COLOR_MUTED,
            font=("Segoe UI Symbol", 16, "bold"),
        )
        self._a_icon.pack(side=tk.LEFT, padx=(0, 8))

        self._a_state = tk.Label(
            row_a2,
            text="等待游戏连接",
            bg=BG_CARD,
            fg=FG_PRIMARY,
            font=("Microsoft YaHei UI", 14, "bold"),
        )
        self._a_state.pack(side=tk.LEFT)

        self._a_time = tk.Label(
            row_a2,
            text="",
            bg=BG_CARD,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        self._a_time.pack(side=tk.RIGHT)

        # Line 2: Next Intersection B
        self._card_b = tk.Frame(
            cards,
            bg=BG_CARD_ALT,
            highlightbackground=BORDER_MUTED,
            highlightthickness=1,
            padx=12,
            pady=7,
        )
        self._card_b.pack(fill=tk.X, pady=(0, 6))

        row_b = tk.Frame(self._card_b, bg=BG_CARD_ALT)
        row_b.pack(fill=tk.X)

        self._b_icon = tk.Label(
            row_b,
            text="○",
            bg=BG_CARD_ALT,
            fg=COLOR_MUTED,
            font=("Segoe UI Symbol", 12, "bold"),
        )
        self._b_icon.pack(side=tk.LEFT, padx=(0, 6))

        self._b_text = tk.Label(
            row_b,
            text="下一路口 · 暂无实时灯色",
            bg=BG_CARD_ALT,
            fg=FG_PRIMARY,
            font=("Microsoft YaHei UI", 10),
            anchor="w",
        )
        self._b_text.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._b_mode = tk.Label(
            row_b,
            text="按当前道路",
            bg=BG_CARD_ALT,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 8),
        )
        self._b_mode.pack(side=tk.RIGHT)

        # Green Wave advisory strip
        self._card_gw = tk.Frame(
            cards,
            bg=BG_GW,
            highlightbackground=BORDER_MUTED,
            highlightthickness=1,
            padx=12,
            pady=6,
        )
        self._card_gw.pack(fill=tk.X)

        row_gw = tk.Frame(self._card_gw, bg=BG_GW)
        row_gw.pack(fill=tk.X)
        self._gw_tag = tk.Label(
            row_gw,
            text="绿波车速",
            bg="#153B48",
            fg=COLOR_GREEN,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._gw_tag.pack(side=tk.LEFT, padx=(0, 8))

        self._gw_text = tk.Label(
            row_gw,
            text="行驶中待命（停车自动让位于红灯提前播报）",
            bg=BG_GW,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
        )
        self._gw_text.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Controls bar
        ctrl = tk.Frame(self.root, bg=BG_MAIN, padx=12, pady=4)
        ctrl.pack(fill=tk.X)

        cb_style = {
            "bg": BG_MAIN,
            "fg": FG_PRIMARY,
            "selectcolor": BG_CARD,
            "activebackground": BG_MAIN,
            "activeforeground": FG_ACCENT,
            "font": ("Microsoft YaHei UI", 9),
        }
        tk.Checkbutton(ctrl, text="停车语音", variable=self._voice_var, command=self._on_toggle_voice, **cb_style).pack(
            side=tk.LEFT
        )
        tk.Checkbutton(
            ctrl, text="绿波语音", variable=self._gw_voice_var, command=self._on_toggle_gw_voice, **cb_style
        ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Checkbutton(
            ctrl, text="预览", variable=self._preview_var, command=self._on_toggle_preview, **cb_style
        ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Checkbutton(ctrl, text="置顶", variable=self._topmost_var, command=self._on_toggle_topmost, **cb_style).pack(
            side=tk.LEFT, padx=(4, 0)
        )

        tk.Label(ctrl, text="提前:", bg=BG_MAIN, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(
            side=tk.LEFT, padx=(6, 2)
        )
        spin = tk.Spinbox(
            ctrl,
            from_=2.0,
            to=10.0,
            increment=0.5,
            width=4,
            textvariable=self._lead_var,
            command=self._on_lead_change,
            bg=BG_CARD,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 9),
        )
        spin.pack(side=tk.LEFT)

        tk.Button(
            ctrl,
            text="诊断",
            command=self._toggle_diag,
            bg="#192D47",
            fg=FG_PRIMARY,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=7,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(4, 0))

        tk.Button(
            ctrl,
            text="插件与向导",
            command=lambda: self._open_setup_wizard(auto_build_map=False),
            bg="#173A54",
            fg=FG_ACCENT,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=7,
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(side=tk.RIGHT, padx=(4, 0))

        tk.Button(
            ctrl,
            text="语音与地图",
            command=self._open_settings,
            bg="#1B6B5A",
            fg="#FFFFFF",
            activebackground=BORDER_GW,
            relief=tk.FLAT,
            padx=8,
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(side=tk.RIGHT, padx=(4, 0))

        tk.Button(
            ctrl,
            text="试听",
            command=self._on_test_audio,
            bg="#0077B6",
            fg="#FFFFFF",
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=8,
            font=("Microsoft YaHei UI", 8, "bold"),
        ).pack(side=tk.RIGHT)

        # Minimalist Driving HUD control card
        hud_box = tk.Frame(
            self.root,
            bg=BG_CARD,
            highlightbackground=BORDER_MUTED,
            highlightthickness=1,
            padx=10,
            pady=7,
        )
        hud_box.pack(fill=tk.X, padx=12, pady=(4, 2))

        hud_r1 = tk.Frame(hud_box, bg=BG_CARD)
        hud_r1.pack(fill=tk.X)
        tk.Label(
            hud_r1,
            text="极简驾驶悬浮窗",
            bg=BG_CARD,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)

        self._hud_toggle_btn = tk.Button(
            hud_r1,
            text="开启悬浮窗",
            command=self._toggle_driving_hud,
            bg="#0077B6",
            fg="#FFFFFF",
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=8,
            pady=1,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._hud_toggle_btn.pack(side=tk.LEFT, padx=(8, 4))

        self._hud_edit_btn = tk.Button(
            hud_r1,
            text="解锁拖动位置",
            command=self._toggle_hud_edit_mode,
            bg="#192D47",
            fg=FG_PRIMARY,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=8,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        )
        self._hud_edit_btn.pack(side=tk.LEFT, padx=4)

        tk.Button(
            hud_r1,
            text="重置位置",
            command=self._on_hud_reset_pos,
            bg="#192D47",
            fg=FG_SECONDARY,
            relief=tk.FLAT,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT, padx=2)

        tk.Label(
            hud_r1,
            text="Ctrl+Alt+L 解锁拖动 · Ctrl+Alt+S 唤出设置",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 7),
        ).pack(side=tk.RIGHT)

        hud_r2 = tk.Frame(hud_box, bg=BG_CARD)
        hud_r2.pack(fill=tk.X, pady=(5, 0))

        tk.Label(hud_r2, text="显示距离(米):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        tk.Spinbox(
            hud_r2,
            from_=100,
            to=1200,
            increment=50,
            width=5,
            textvariable=self._hud_dist_var,
            command=self._on_hud_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        ).pack(side=tk.LEFT, padx=(2, 8))

        tk.Label(hud_r2, text="缩放:", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        tk.Spinbox(
            hud_r2,
            from_=0.75,
            to=1.60,
            increment=0.05,
            width=4,
            textvariable=self._hud_scale_var,
            command=self._on_hud_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        ).pack(side=tk.LEFT, padx=(2, 8))

        tk.Label(hud_r2, text="透明度(%):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        tk.Spinbox(
            hud_r2,
            from_=35,
            to=95,
            increment=5,
            width=4,
            textvariable=self._hud_opacity_var,
            command=self._on_hud_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        ).pack(side=tk.LEFT, padx=(2, 8))

        hud_cb_style = {
            "bg": BG_CARD,
            "fg": FG_PRIMARY,
            "selectcolor": BG_MAIN,
            "activebackground": BG_CARD,
            "activeforeground": FG_ACCENT,
            "font": ("Microsoft YaHei UI", 8),
        }
        tk.Checkbutton(
            hud_r2, text="无灯隐藏", variable=self._hud_autohide_var, command=self._on_hud_setting_change, **hud_cb_style
        ).pack(side=tk.LEFT, padx=(2, 2))
        tk.Checkbutton(
            hud_r2, text="鼠标穿透", variable=self._hud_click_var, command=self._on_hud_setting_change, **hud_cb_style
        ).pack(side=tk.LEFT, padx=2)

        hud_r3 = tk.Frame(hud_box, bg=BG_CARD)
        hud_r3.pack(fill=tk.X, pady=(3, 0))
        tk.Checkbutton(
            hud_r3,
            text="启动时直接进入极简驾驶模式",
            variable=self._hud_start_var,
            command=self._on_hud_setting_change,
            **hud_cb_style,
        ).pack(side=tk.LEFT)
        tk.Checkbutton(
            hud_r3,
            text="绿波优先读取地图信号灯配时（首次经过即可用）",
            variable=self._gw_map_var,
            command=self._on_toggle_gw_map_timing,
            **hud_cb_style,
        ).pack(side=tk.RIGHT)

        hud_r4 = tk.Frame(hud_box, bg=BG_CARD)
        hud_r4.pack(fill=tk.X, pady=(2, 0))
        tk.Checkbutton(
            hud_r4,
            text="近距离启绿模式（≤150m 且 12s 内转绿时放宽限速下限至 18 km/h）",
            variable=self._gw_near_onset_var,
            command=self._on_toggle_gw_near_onset,
            **hud_cb_style,
        ).pack(side=tk.LEFT)

        # Independent Highway Exit & Interchange control card (Rhodes Island Blue style)
        hw_box = tk.Frame(
            self.root,
            bg=BG_CARD,
            highlightbackground=BORDER_MUTED,
            highlightthickness=1,
            padx=10,
            pady=6,
        )
        hw_box.pack(fill=tk.X, padx=12, pady=(4, 2))

        hw_r1 = tk.Frame(hw_box, bg=BG_CARD)
        hw_r1.pack(fill=tk.X)
        tk.Label(
            hw_r1,
            text="高速出口与分流提醒",
            bg=BG_CARD,
            fg=FG_ACCENT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        tk.Checkbutton(
            hw_r1,
            text="启用模块",
            variable=self._hw_enabled_var,
            command=self._on_hw_setting_change,
            **hud_cb_style,
        ).pack(side=tk.LEFT, padx=(8, 4))
        tk.Checkbutton(
            hw_r1,
            text="高速语音",
            variable=self._hw_voice_var,
            command=self._on_hw_setting_change,
            **hud_cb_style,
        ).pack(side=tk.LEFT, padx=2)
        self._hw_summary_lbl = tk.Label(
            hw_r1,
            text="待命",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 8),
        )
        self._hw_summary_lbl.pack(side=tk.RIGHT)

        hw_r2 = tk.Frame(hw_box, bg=BG_CARD)
        hw_r2.pack(fill=tk.X, pady=(4, 0))
        tk.Label(hw_r2, text="提前模式:", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)
        hw_mode_cb = ttk.Combobox(
            hw_r2,
            textvariable=self._hw_mode_var,
            state="readonly",
            width=8,
            values=("动态提前", "固定距离"),
        )
        hw_mode_cb.pack(side=tk.LEFT, padx=(3, 8))
        hw_mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_hw_setting_change())

        tk.Label(hw_r2, text="动态提前(秒):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(
            side=tk.LEFT
        )
        tk.Spinbox(
            hw_r2,
            from_=5,
            to=60,
            increment=1,
            width=4,
            textvariable=self._hw_lead_sec_var,
            command=self._on_hw_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        ).pack(side=tk.LEFT, padx=(2, 8))

        tk.Label(hw_r2, text="固定距离(米):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(
            side=tk.LEFT
        )
        tk.Spinbox(
            hw_r2,
            from_=200,
            to=1000,
            increment=50,
            width=5,
            textvariable=self._hw_fixed_dist_var,
            command=self._on_hw_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        ).pack(side=tk.LEFT, padx=(2, 8))

        tk.Button(
            hw_r2,
            text="试听高速右出",
            command=self._on_test_hw_audio,
            bg="#173A54",
            fg=FG_PRIMARY,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT)

        hw_r3 = tk.Frame(hw_box, bg=BG_CARD)
        hw_r3.pack(fill=tk.X, pady=(4, 0))
        tk.Checkbutton(
            hw_r3,
            text="高速HUD",
            variable=self._hw_hud_var,
            command=self._on_hw_setting_change,
            **hud_cb_style,
        ).pack(side=tk.LEFT)
        tk.Checkbutton(
            hw_r3,
            text="主路直行图标",
            variable=self._hw_straight_hud_var,
            command=self._on_hw_setting_change,
            **hud_cb_style,
        ).pack(side=tk.LEFT, padx=(6, 2))
        tk.Checkbutton(
            hw_r3,
            text="主路直行语音",
            variable=self._hw_straight_voice_var,
            command=self._on_hw_setting_change,
            **hud_cb_style,
        ).pack(side=tk.LEFT, padx=(4, 8))
        tk.Label(hw_r3, text="HUD提前(米):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(
            side=tk.LEFT
        )
        tk.Spinbox(
            hw_r3,
            from_=300,
            to=1800,
            increment=50,
            width=5,
            textvariable=self._hw_hud_dist_var,
            command=self._on_hw_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        ).pack(side=tk.LEFT, padx=(2, 0))

        toll_box = tk.Frame(self.root, bg=BG_CARD, highlightbackground=BORDER_MUTED,
                            highlightthickness=1, padx=10, pady=6)
        toll_box.pack(fill=tk.X, padx=12, pady=(4, 2))
        tk.Checkbutton(
            toll_box, text="高速收费站提醒", variable=self._toll_var,
            command=self._on_toll_change, bg=BG_CARD, fg=FG_ACCENT, selectcolor=BG_MAIN,
            activebackground=BG_CARD, activeforeground=FG_ACCENT, font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)
        self._toll_voice_cb = tk.Checkbutton(
            toll_box, text="收费站语音播报", variable=self._toll_voice_var,
            command=self._on_toll_change, disabledforeground=COLOR_MUTED, **hud_cb_style,
        )
        self._toll_voice_cb.pack(side=tk.LEFT, padx=(8, 2))
        self._toll_voice_cb.config(state=tk.NORMAL if self.cfg.toll_enabled else tk.DISABLED)
        self._toll_summary = tk.Label(toll_box, bg=BG_CARD, fg=COLOR_MUTED,
                                      font=("Microsoft YaHei UI", 8), text="已关闭")
        self._toll_summary.pack(side=tk.RIGHT)

        # Independent Speed Limit Assist control card (1 master toggle + ONLY 2 independent sub-toggles)
        sa_box = tk.Frame(
            self.root,
            bg=BG_CARD,
            highlightbackground=BORDER_MUTED,
            highlightthickness=1,
            padx=10,
            pady=6,
        )
        sa_box.pack(fill=tk.X, padx=12, pady=(4, 2))

        sa_r1 = tk.Frame(sa_box, bg=BG_CARD)
        sa_r1.pack(fill=tk.X)
        tk.Checkbutton(
            sa_r1,
            text="限速辅助",
            variable=self._sa_enabled_var,
            command=self._on_sa_setting_change,
            bg=BG_CARD,
            fg=FG_ACCENT,
            selectcolor=BG_MAIN,
            activebackground=BG_CARD,
            activeforeground=FG_ACCENT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT)

        self._sa_road_cb = tk.Checkbutton(
            sa_r1,
            text="道路限速提示",
            variable=self._sa_road_var,
            command=self._on_sa_setting_change,
            disabledforeground="#4E657D",
            **hud_cb_style,
        )
        self._sa_road_cb.pack(side=tk.LEFT, padx=(8, 2))

        self._sa_road_voice_cb = tk.Checkbutton(
            sa_r1,
            text="└ 限速语音播报",
            variable=self._sa_road_voice_var,
            command=self._on_sa_setting_change,
            disabledforeground="#4E657D",
            **hud_cb_style,
        )
        self._sa_road_voice_cb.pack(side=tk.LEFT, padx=(0, 6))

        self._sa_overspeed_cb = tk.Checkbutton(
            sa_r1,
            text="超速视觉提醒",
            variable=self._sa_overspeed_var,
            command=self._on_sa_setting_change,
            disabledforeground="#4E657D",
            **hud_cb_style,
        )
        self._sa_overspeed_cb.pack(side=tk.LEFT, padx=2)

        self._sa_summary_lbl = tk.Label(
            sa_r1,
            text="已关闭",
            bg=BG_CARD,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 8),
        )
        self._sa_summary_lbl.pack(side=tk.RIGHT)

        sa_r2 = tk.Frame(sa_box, bg=BG_CARD)
        sa_r2.pack(fill=tk.X, pady=(4, 0))
        tk.Label(sa_r2, text="超速容忍(km/h):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(
            side=tk.LEFT
        )
        self._sa_tol_spin = tk.Spinbox(
            sa_r2,
            from_=0,
            to=20,
            increment=1,
            width=4,
            textvariable=self._sa_tol_var,
            command=self._on_sa_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        )
        self._sa_tol_spin.pack(side=tk.LEFT, padx=(2, 8))

        tk.Label(sa_r2, text="入段显示(秒):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(
            side=tk.LEFT
        )
        self._sa_road_sec_spin = tk.Spinbox(
            sa_r2,
            from_=2,
            to=10,
            increment=1,
            width=4,
            textvariable=self._sa_road_sec_var,
            command=self._on_sa_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        )
        self._sa_road_sec_spin.pack(side=tk.LEFT, padx=(2, 8))

        tk.Label(sa_r2, text="超速显示(秒):", bg=BG_CARD, fg=FG_SECONDARY, font=("Microsoft YaHei UI", 8)).pack(
            side=tk.LEFT
        )
        self._sa_os_sec_spin = tk.Spinbox(
            sa_r2,
            from_=3,
            to=15,
            increment=1,
            width=4,
            textvariable=self._sa_os_sec_var,
            command=self._on_sa_setting_change,
            bg=BG_MAIN,
            fg=FG_PRIMARY,
            buttonbackground=BORDER_MUTED,
            relief=tk.FLAT,
            font=("Consolas", 8),
        )
        self._sa_os_sec_spin.pack(side=tk.LEFT, padx=(2, 8))

        tk.Button(
            sa_r2,
            text="试听拼接35",
            command=lambda: self._on_test_speed_audio("speed_limit_ahead", 35),
            bg="#173A54",
            fg=FG_PRIMARY,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(3, 0))

        tk.Button(
            sa_r2,
            text="试听限速60",
            command=lambda: self._on_test_speed_audio("speed_limit_ahead", 60),
            bg="#173A54",
            fg=FG_PRIMARY,
            activebackground=BORDER_ACCENT,
            relief=tk.FLAT,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT)

        self._sync_sa_child_widget_states()

        # Footer info line
        self._footer_lbl = tk.Label(
            self.root,
            text=self._audio_status_text(),
            bg=BG_MAIN,
            fg=FG_SECONDARY,
            anchor="w",
            padx=12,
            pady=4,
            font=("Microsoft YaHei UI", 8),
        )
        self._footer_lbl.pack(fill=tk.X)

        # Keep the bottom controls reachable at the existing 580 x 620 minimum.
        groups = (top, cards, self._card_a, self._card_b, hud_box, hw_box, toll_box, sa_box)
        padding = [int(group.cget("pady")) for group in groups]

        def fit_height(event):
            if event.widget is self.root:
                reduction = max(0, min(5, (684 - event.height + 15) // 16))
                for group, original in zip(groups, padding):
                    group.config(pady=max(1, original - reduction))

        self.root.bind("<Configure>", fit_height, add="+")

        # Collapsible diagnostics panel
        self._diag_frame = tk.Frame(self.root, bg=BG_CARD_ALT, padx=10, pady=6)
        self._diag_anchor = ctrl
        self._diag_bar = tk.Frame(self.root, bg=BG_CARD_ALT, padx=10, pady=4)
        tk.Label(
            self._diag_bar,
            text="实时运行诊断（本地脱敏 · 不联网）",
            bg=BG_CARD_ALT,
            fg=FG_SECONDARY,
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT)
        for title, command in (
            ("导出行车日志", lambda: open_driving_log(self.root, self.cfg, self.engine.recorder)),
            ("导出诊断包", self._on_export_diagnostics),
        ):
            tk.Button(
                self._diag_bar,
                text=title,
                command=command,
                bg="#173A54",
                fg=FG_ACCENT,
                activebackground=BORDER_ACCENT,
                relief=tk.FLAT,
                padx=8,
                pady=2,
                font=("Microsoft YaHei UI", 8, "bold"),
            ).pack(side=tk.RIGHT, padx=(6, 0))
        self._diag_text = tk.Text(
            self._diag_frame,
            height=19,
            bg="#09101B",
            fg="#B7D7F5",
            font=("Consolas", 8),
            relief=tk.FLAT,
            state=tk.DISABLED,
        )
        self._diag_text.pack(fill=tk.BOTH, expand=True)

    def _set_footer(self, msg: str) -> None:
        self._footer_lbl.config(text=msg)

    def _audio_status_text(self) -> str:
        pack = self.engine.voice_manager.get_pack()
        pack_txt = pack.name if pack else "无"
        eff_mode = self.cfg.effective_map_runtime_mode
        if eff_mode == "pure_sdk":
            map_txt = "纯SDK兼容模式（高速提醒/前方降限预告已停用）"
        else:
            idx = self.engine.map_index
            fr = self.engine.latest_frame
            deg = fr.degradation if fr is not None else None
            if idx.is_loaded:
                if idx.index_mode == "unverified_mods":
                    map_txt = "已忽略异常模组 · 地图未完全验证"
                elif deg is not None:
                    map_txt = f"{_configured_mode_zh(eff_mode)} · {_overall_mode_zh(deg.overall_mode)}"
                elif idx.is_partial_index:
                    map_txt = f"{_configured_mode_zh(eff_mode)} · 部分索引(隔离{len(idx.untrusted_sectors)}扇区)"
                else:
                    map_txt = f"{_configured_mode_zh(eff_mode)} · 完整地图索引就绪"
            elif self.engine.map_builder.status.state == "building":
                map_txt = f"地图索引后台重建中 ({self.engine.map_builder.status.progress_pct:.0f}%)"
            else:
                map_txt = f"地图索引失效({idx.load_error or '未就绪'})·直道降级"
        return f"语音包: {pack_txt} | {map_txt} | 采样记录已开启"

    def _update_mode_badge(self, fr: EngineFrame | None = None) -> None:
        deg = fr.degradation if fr is not None else None
        txt, bg, fg = format_runtime_mode_badge(self.cfg, self.engine.map_index, deg)
        self._mode_badge.config(text=txt, bg=bg, fg=fg)

    def _refresh_mode_indicators(self) -> None:
        self._update_mode_badge(self.engine.latest_frame)
        self._set_footer(self._audio_status_text())

    def _describe_map_invalid_reason(self, reason: str) -> str:
        if reason == "compat_mode_pure_sdk":
            return "纯SDK兼容模式"
        if reason.startswith("map_fingerprint_mismatch"):
            return "DLC/Mod 变更"
        if reason.startswith("game_version_mismatch"):
            return "游戏版本更新"
        if reason.startswith(("schema_mismatch", "parser_mismatch")):
            return "索引格式升级"
        if reason in ("sqlite_index_missing", "map_index_file_missing"):
            return "本地索引缺失"
        return reason or "索引未就绪"

    def _review_mods(self) -> None:
        # One owner across the main window, first-run wizard and map settings.
        try:
            env = self.engine.pending_mod_review()
            if not env:
                return
            parent = self.root
            for dialog in (self._wizard_dlg, self._settings_dlg):
                if dialog and dialog.win.winfo_exists():
                    parent = dialog.win
                    break
            choice = prompt_mod_review(parent, env.mod_issues)
            if not self.engine.resolve_mod_review(env.review_key, choice):
                return
            if choice != "cancel":
                try:
                    self.cfg.save()
                except OSError:
                    messagebox.showwarning("无法保存选择", "本次选择已生效，请检查配置目录的写入权限。", parent=parent)
            if self._settings_dlg and self._settings_dlg.win.winfo_exists():
                self._settings_dlg._sync_compat_ui_state()
            self._refresh_mode_indicators()
            if choice == "cancel":
                self._set_footer("已取消建图，可在「语音与地图」点击重建重新选择。")
        finally:
            self._review_open = False

    def _check_and_auto_rebuild_map_index(self) -> None:
        if self.engine.pending_mod_review():
            return
        if self.cfg.map_compat_mode:
            self._refresh_mode_indicators()
            self.driving_hud.set_system_notice("纯SDK兼容模式 · 红绿灯/绿波/限速可用", accent_color=HUD_AMBER)
            self._map_notice_clear_mono = time.monotonic() + 4.0
            return

        needed, reason = self.engine.needs_map_index_rebuild()
        if not needed:
            # Even when game_dir wasn't found, warn visibly instead of silently degrading
            if not self.engine.map_index.is_loaded and self.engine.map_index.load_error:
                brief = self._describe_map_invalid_reason(self.engine.map_index.load_error)
                msg = f"⚠ 地图索引未就绪（{brief}），当前使用直道降级模式，请在「语音与地图」重建或启用兼容模式"
                self._set_footer(msg)
                self.driving_hud.set_system_notice(f"地图索引未就绪({brief}) · 直道降级", accent_color=HUD_AMBER)
                self._map_notice_clear_mono = time.monotonic() + 8.0
            return

        brief = self._describe_map_invalid_reason(reason)
        started = self.engine.maybe_auto_rebuild_map_index()
        if started:
            self._set_footer(f"⚠ 检测到地图索引失效（{brief}），正在后台自动重建，完成后自动恢复导航预告…")
            self.driving_hud.set_system_notice(f"地图索引更新中({brief}) · 暂用直道模式", accent_color=HUD_AMBER)
            self._map_notice_clear_mono = None

    def _prompt_compat_mode_after_bg_failure(self, err_text: str, task_id: int | None = None) -> None:
        if self.cfg.map_compat_mode or not self.root.winfo_exists():
            return
        # Avoid interrupting active driving HUD or duplicating open wizard/settings dialogs
        if self.driving_hud.is_active or self.root.state() == "iconic":
            return
        if self._wizard_dlg is not None and self._wizard_dlg.win.winfo_exists():
            return
        if self._settings_dlg is not None and self._settings_dlg.win.winfo_exists():
            return
        if task_id is not None and not self.engine.map_builder.claim_failure(task_id):
            return
        picked = prompt_map_failure_mode_choice(self.root, err_text)
        if picked == "smart_compat":
            if not confirm_smart_compat_first_use(self.root, self.cfg):
                return
            loaded, _ = self.engine.set_map_runtime_mode("smart_compat")
            self.cfg.save()
            self._refresh_mode_indicators()
            if not loaded:
                self.engine.rebuild_map_index_async(allow_partial=True)
            self.driving_hud.set_system_notice("已切换智能兼容模式(实验性) · 构建部分索引", accent_color=HUD_CYAN)
            self._map_notice_clear_mono = time.monotonic() + 4.0
        elif picked == "pure_sdk":
            self.engine.set_map_runtime_mode("pure_sdk")
            self.cfg.save()
            self._refresh_mode_indicators()
            self.driving_hud.set_system_notice("已切换至纯SDK兼容模式", accent_color=HUD_AMBER)
            self._map_notice_clear_mono = time.monotonic() + 4.0

    def _sync_map_build_notices(self, now_mono: float) -> None:
        st = self.engine.map_builder.status
        self._update_mode_badge(self.engine.latest_frame)
        if self.cfg.map_compat_mode:
            if self._map_notice_clear_mono is not None and now_mono >= self._map_notice_clear_mono:
                self._map_notice_clear_mono = None
                self.driving_hud.set_system_notice("")
                self._refresh_mode_indicators()
            return

        if st.state == "building":
            pct = int(round(st.progress_pct))
            self._set_footer(f"⚠ 地图索引后台重建中 ({pct}%) · {st.stage}（期间暂用直道降级）")
            self.driving_hud.set_system_notice(f"地图索引后台重建 {pct}% · 暂用直道模式", accent_color=HUD_AMBER)
            self._map_notice_clear_mono = None
        elif st.state == "ready" and st.task_id != self._last_map_task and self.engine.map_index.is_loaded:
            self._last_map_task = st.task_id
            is_part = st.index_mode != "complete" or self.engine.map_index.is_partial_index
            tag_zh = "部分地图索引（谨慎自动降级）" if is_part else "完整地图索引"
            if st.index_mode == "unverified_mods":
                tag_zh = "已忽略异常模组，地图未完全验证 · "
            self._set_footer(
                f"{tag_zh}重建完成 ({st.build_sec:.1f}s，信号灯路口 {st.traffic_light_prefab_count} 个)"
            )
            self.driving_hud.set_system_notice(
                tag_zh + "已就绪" if is_part else "地图索引已更新 · 已恢复导航路线预告",
                accent_color=HUD_CYAN,
            )
            self._map_notice_clear_mono = now_mono + 3.5
        elif st.state == "failed" and st.task_id != self._last_map_task:
            self._last_map_task = st.task_id
            self._set_footer(f"⚠ 地图索引重建失败（{st.error or '未知错误'}），可在「语音与地图」切换智能兼容或纯SDK模式")
            self.driving_hud.set_system_notice("地图索引重建失败 · 可切换兼容模式", accent_color=HUD_RED)
            self._map_notice_clear_mono = now_mono + 8.0
            self.root.after(150, lambda: self._prompt_compat_mode_after_bg_failure(st.error, st.task_id))
        elif st.state in ("cancelled", "ready") and st.task_id != self._last_map_task:
            self._last_map_task = st.task_id
            self.driving_hud.set_system_notice("")
            self._set_footer("地图环境已变化或构建已取消，等待有效索引")
        elif self._map_notice_clear_mono is not None and now_mono >= self._map_notice_clear_mono:
            self._map_notice_clear_mono = None
            self.driving_hud.set_system_notice("")
            self._set_footer(self._audio_status_text())

    def _open_settings(self) -> None:
        if self._settings_dlg is not None and self._settings_dlg.win.winfo_exists():
            self._settings_dlg.win.lift()
            return
        self._settings_dlg = VoiceAndMapSettingsDialog(
            self.root,
            self.engine,
            self.cfg,
            self._set_footer,
            on_mode_changed=self._refresh_mode_indicators,
        )

    def _open_setup_wizard(self, *, auto_build_map: bool = False) -> None:
        if self._wizard_dlg is not None and self._wizard_dlg.win.winfo_exists():
            self._wizard_dlg.win.lift()
            return

        def _on_wizard_done(enter_driving: bool) -> None:
            self._refresh_mode_indicators()
            if enter_driving:
                self._enter_driving_mode()

        self._wizard_dlg = FirstRunWizardDialog(
            self.root,
            self.engine,
            self.cfg,
            auto_build_map=auto_build_map,
            on_status_msg=self._set_footer,
            on_complete=_on_wizard_done,
        )

    def _on_toggle_voice(self) -> None:
        self.engine.update_settings(voice_enabled=self._voice_var.get())
        self.cfg.save()

    def _on_toggle_gw_voice(self) -> None:
        self.engine.update_settings(greenwave_voice_enabled=self._gw_voice_var.get())
        self.cfg.save()

    def _on_toggle_gw_map_timing(self) -> None:
        self.engine.update_settings(greenwave_use_map_timing=self._gw_map_var.get())
        self.cfg.save()
        self._set_footer("已更新绿波地图配时设置")

    def _on_toggle_gw_near_onset(self) -> None:
        enabled = self._gw_near_onset_var.get()
        self.engine.update_settings(greenwave_near_onset_enabled=enabled)
        self.cfg.save()
        self._set_footer("已开启绿波近距离启绿模式" if enabled else "已关闭绿波近距离启绿模式")

    def _enter_driving_mode(self) -> None:
        self.driving_hud.activate(edit_mode=False)
        self._hud_toggle_btn.config(text="关闭悬浮窗", bg="#1B6B5A")
        self._set_footer("已进入极简驾驶模式（点击任务栏图标或按 Ctrl+Alt+S 可回到设置窗口）")
        self.root.iconify()

    def _restore_settings_window(self) -> None:
        self.root.deiconify()
        self.root.lift()

    def _toggle_driving_hud(self) -> None:
        if self.driving_hud.is_active:
            self.driving_hud.deactivate()
            self._hud_toggle_btn.config(text="开启悬浮窗", bg="#0077B6")
            self._hud_edit_btn.config(text="解锁拖动位置", bg="#192D47")
            self._set_footer("已关闭驾驶悬浮窗")
        else:
            self.driving_hud.activate(edit_mode=False)
            self._hud_toggle_btn.config(text="关闭悬浮窗", bg="#1B6B5A")
            self._set_footer("已开启极简驾驶悬浮窗（无灯时自动隐藏）")

    def _toggle_hud_edit_mode(self) -> None:
        if not self.driving_hud.is_active:
            self.driving_hud.activate(edit_mode=True)
            self._hud_toggle_btn.config(text="关闭悬浮窗", bg="#1B6B5A")
        else:
            self.driving_hud.set_edit_mode(not self.driving_hud.is_edit_mode)

    def _on_hud_edit_mode_changed(self, editing: bool) -> None:
        if editing:
            self._hud_edit_btn.config(text="锁定穿透", bg="#1B6B5A")
            self._set_footer("悬浮窗已解锁：拖动移动位置，滚轮缩放，Shift+滚轮调透明度，右键可锁定")
        else:
            self._hud_edit_btn.config(text="解锁拖动位置", bg="#192D47")
            self._set_footer(
                f"悬浮窗已锁定穿透 (位置 {self.cfg.hud_x},{self.cfg.hud_y} | 缩放 {self.cfg.hud_scale:.2f} | 透明度 {int(self.cfg.hud_opacity*100)}%)"
            )

    def _on_hud_reset_pos(self) -> None:
        self.driving_hud.reset_position()
        self._sync_hud_vars_from_cfg()
        self._set_footer("已重置悬浮窗位置与缩放")

    def _sync_hud_vars_from_cfg(self) -> None:
        self._hud_dist_var.set(int(round(self.cfg.hud_show_distance_m)))
        self._hud_scale_var.set(round(self.cfg.hud_scale, 2))
        self._hud_opacity_var.set(int(round(self.cfg.hud_opacity * 100)))
        self._hud_autohide_var.set(bool(self.cfg.hud_auto_hide))
        self._hud_click_var.set(bool(self.cfg.hud_click_through))
        self._hud_start_var.set(bool(self.cfg.start_in_driving_mode))

    def _on_hud_setting_change(self) -> None:
        try:
            self.cfg.hud_show_distance_m = max(50.0, min(2000.0, float(self._hud_dist_var.get())))
            self.cfg.hud_scale = round(max(0.75, min(1.60, float(self._hud_scale_var.get()))), 2)
            self.cfg.hud_opacity = round(max(0.30, min(0.98, float(self._hud_opacity_var.get()) / 100.0)), 2)
            self.cfg.hud_auto_hide = bool(self._hud_autohide_var.get())
            self.cfg.hud_click_through = bool(self._hud_click_var.get())
            self.cfg.start_in_driving_mode = bool(self._hud_start_var.get())
            self.cfg.save()
            self.driving_hud.apply_settings()
        except (ValueError, tk.TclError):
            pass

    def _on_toggle_preview(self) -> None:
        self.engine.update_settings(preview_enabled=self._preview_var.get())
        self.cfg.save()

    def _on_toggle_topmost(self) -> None:
        val = bool(self._topmost_var.get())
        self.cfg.always_on_top = val
        self.root.attributes("-topmost", val)
        self.cfg.save()

    def _on_lead_change(self) -> None:
        try:
            val = float(self._lead_var.get())
            self.engine.update_settings(lead_time_sec=val)
            self.cfg.save()
        except ValueError:
            pass

    def _on_hw_setting_change(self) -> None:
        try:
            mode = "dynamic" if self._hw_mode_var.get() == "动态提前" else "fixed"
            lead_sec = max(5.0, min(60.0, float(self._hw_lead_sec_var.get())))
            fixed_m = max(200.0, min(1000.0, float(self._hw_fixed_dist_var.get())))
            hud_dist_m = max(300.0, min(1800.0, float(self._hw_hud_dist_var.get())))
            self.engine.update_settings(
                highway_exit_enabled=bool(self._hw_enabled_var.get()),
                highway_exit_voice_enabled=bool(self._hw_voice_var.get()),
                highway_hud_enabled=bool(self._hw_hud_var.get()),
                highway_hud_show_distance_m=hud_dist_m,
                highway_straight_hud_enabled=bool(self._hw_straight_hud_var.get()),
                highway_straight_voice_enabled=bool(self._hw_straight_voice_var.get()),
                highway_exit_lead_mode=mode,
                highway_exit_lead_sec=lead_sec,
                highway_exit_fixed_distance_m=fixed_m,
            )
            self.cfg.save()
            self._set_footer(
                f"高速导航设置已保存: {'开启' if self.cfg.highway_exit_enabled else '关闭'} | "
                f"{'动态 ' + str(int(lead_sec)) + 's+40m' if mode == 'dynamic' else '固定 ' + str(int(fixed_m)) + 'm'} | "
                f"HUD {int(hud_dist_m)}m"
            )
        except (ValueError, tk.TclError):
            pass

    def _on_test_hw_audio(self) -> None:
        res = self.engine.test_voice("highway_exit_right")
        if res.played:
            self._set_footer(
                f"高速试听完成: {res.clip_label} | 调度延迟 {res.dispatch_latency_ms} ms | 时长 {res.duration_ms} ms"
            )
        else:
            self._set_footer(f"高速试听失败: {res.reason}")

    def _sync_sa_child_widget_states(self) -> None:
        """Gray out child toggles while preserving their saved boolean values when parent switch is OFF."""
        master_on = bool(self._sa_enabled_var.get())
        road_on = bool(self._sa_road_var.get())
        state = tk.NORMAL if master_on else tk.DISABLED
        road_voice_state = tk.NORMAL if (master_on and road_on) else tk.DISABLED
        self._sa_road_cb.config(state=state)
        self._sa_road_voice_cb.config(state=road_voice_state)
        self._sa_overspeed_cb.config(state=state)
        self._sa_tol_spin.config(state=state)
        self._sa_road_sec_spin.config(state=state)
        self._sa_os_sec_spin.config(state=state)

    def _on_toll_change(self) -> None:
        enabled = self._toll_var.get()
        self._toll_voice_cb.config(state=tk.NORMAL if enabled else tk.DISABLED)
        self.engine.update_settings(toll_enabled=enabled, toll_voice_enabled=self._toll_voice_var.get())
        if not enabled:
            self.driving_hud.toll_hud.hide()
        self.cfg.save()
        self._set_footer("高速收费站提醒已保存" if enabled else "收费站提醒已关闭（已保留语音选择）")

    def _on_sa_setting_change(self) -> None:
        self._sync_sa_child_widget_states()
        try:
            master = bool(self._sa_enabled_var.get())
            road = bool(self._sa_road_var.get())
            road_voice = bool(self._sa_road_voice_var.get())
            overspeed = bool(self._sa_overspeed_var.get())
            tol = max(0.0, min(20.0, float(self._sa_tol_var.get())))
            road_sec = max(2.0, min(10.0, float(self._sa_road_sec_var.get())))
            os_sec = max(3.0, min(15.0, float(self._sa_os_sec_var.get())))
            self.engine.update_settings(
                speed_assist_enabled=master,
                road_limit_notice_enabled=road,
                road_limit_voice_enabled=road_voice,
                overspeed_visual_enabled=overspeed,
                overspeed_tolerance_kmh=tol,
                road_limit_display_sec=road_sec,
                overspeed_display_sec=os_sec,
            )
            self.cfg.save()
            if not master:
                self._set_footer("限速辅助已关闭（已保留子开关记忆）")
            else:
                self._set_footer(
                    f"限速辅助已保存: 道路提示={'开' if road else '关'}(语音={'开' if road_voice else '关'}) | "
                    f"超速视觉={'开' if overspeed else '关'} | "
                    f"容忍 +{int(tol)} km/h | 入段 {int(road_sec)}s | 超速 {int(os_sec)}s"
                )
        except (ValueError, tk.TclError):
            pass

    def _on_test_speed_audio(self, event: str, kmh: int) -> None:
        res = self.engine.test_voice(event, kmh=kmh)
        if res.played:
            self._set_footer(
                f"限速试听完成: {res.clip_label} | 调度延迟 {res.dispatch_latency_ms} ms | 时长 {res.duration_ms} ms"
            )
        else:
            self._set_footer(f"限速试听失败: {res.reason}")

    def _on_test_audio(self) -> None:
        res = self.engine.test_voice("ready")
        if res.played:
            self._set_footer(
                f"试听完成: {res.clip_label} | 调度延迟 {res.dispatch_latency_ms} ms | 时长 {res.duration_ms} ms"
            )
        else:
            self._set_footer(f"试听失败: {res.reason}")

    def _toggle_diag(self) -> None:
        self._diag_open = not self._diag_open
        if self._diag_open:
            # Keep export actions reachable when the screen is shorter than the drawer.
            self._diag_bar.pack(fill=tk.X, padx=12, pady=(0, 4), after=self._diag_anchor)
            self._diag_frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 8))
            self.root.geometry("630x970")
        else:
            self._diag_bar.pack_forget()
            self._diag_frame.pack_forget()
            self.root.geometry("630x660")

    def _on_export_diagnostics(self) -> None:
        prompt_export_diagnostics_ui(
            self.root,
            engine=self.engine,
            cfg=self.cfg,
            on_status_msg=self._set_footer,
        )

    def _poll_global_hotkeys(self) -> None:
        # Ctrl+Alt+L: Toggle HUD drag unlock / click-through lock
        l_now = poll_hotkey_pressed(0x4C)
        if l_now and not self._hotkey_l_prev:
            self._toggle_hud_edit_mode()
        self._hotkey_l_prev = l_now

        # Ctrl+Alt+S: Restore or minimize Settings & Developer window
        s_now = poll_hotkey_pressed(0x53)
        if s_now and not self._hotkey_s_prev:
            if self.root.state() == "iconic":
                self._restore_settings_window()
            else:
                self._enter_driving_mode()
        self._hotkey_s_prev = s_now

    def _refresh_ui(self) -> None:
        now_mono = time.monotonic()
        self._poll_global_hotkeys()
        self._sync_map_build_notices(now_mono)
        if now_mono >= self._review_after and not self._review_open and self.engine.pending_mod_review():
            self._review_open = True
            self.root.after_idle(self._review_mods)
        fr = self.engine.latest_frame
        if fr is not None:
            if self.driving_hud.is_active:
                self.driving_hud.update_frame(fr, now_mono)
            if self.root.state() != "iconic":
                self._render_frame(fr)
        self.root.after(100, self._refresh_ui)

    def _render_frame(self, fr: EngineFrame) -> None:
        tel = fr.telemetry
        sems = fr.semaphores

        # Top connection badge
        if tel.status == ChannelStatus.OFFLINE:
            badge_txt, badge_bg = ("离线 · 等待游戏", "#243447")
        elif tel.status == ChannelStatus.STALE:
            badge_txt, badge_bg = ("连接停滞", "#5C3A21")
        elif tel.status == ChannelStatus.DATA_INVALID:
            badge_txt, badge_bg = ("遥测异常", "#6B2424")
        elif tel.paused:
            badge_txt, badge_bg = ("已暂停 · 静音", "#4A3F1A")
        elif sems.status == ChannelStatus.OFFLINE:
            badge_txt, badge_bg = ("无信号灯插件", "#5C3A21")
        elif sems.status == ChannelStatus.ONLINE_EMPTY:
            badge_txt, badge_bg = ("在线 · 附近无灯", "#173A54")
        else:
            badge_txt, badge_bg = (f"在线 · {len(sems.items)} 盏灯", "#0D4F6B")

        self._status_badge.config(text=badge_txt, bg=badge_bg)
        gear_str = "R" if tel.gear < 0 else ("N" if tel.gear == 0 else str(tel.gear))
        lim_str = f" | 限速 {int(round(tel.speed_limit_mps * 3.6))}" if tel.speed_limit_mps > 0.1 else ""
        self._speed_lbl.config(text=f"{abs(tel.speed_kmh):5.1f} km/h | {gear_str}{lim_str}")

        # Line 1 (Current Intersection A)
        slot_a = fr.preview.current
        dist_a_str = f" · 约 {int(round(slot_a.distance_m))} 米({slot_a.distance_ref})" if slot_a.distance_m is not None else ""
        self._a_title.config(text=f"当前 · {slot_a.direction_label}{dist_a_str}")
        self._a_icon.config(text=slot_a.icon, fg=_state_color(slot_a.state))
        self._a_state.config(text=slot_a.state_text, fg=_state_color(slot_a.state) if slot_a.available else FG_PRIMARY)
        self._a_time.config(text=slot_a.time_text)

        # Unified calibration / trust badge (reads SAME timing_trusted as Diagnostics!)
        trusted_now = bool(fr.timing.timing_trusted) if fr.timing is not None else bool(slot_a.timing_trusted)
        if trusted_now:
            self._a_trust_badge.config(text="已校准", bg="#144D3A", fg=COLOR_GREEN)
        else:
            self._a_trust_badge.config(text="未校准", bg="#26384E", fg=FG_SECONDARY)

        # Decision / lock badge on Line 1
        dec = fr.decision
        if fr.match.lane_uncertain:
            a_badge = "车道不确定·静音"
        elif dec.state_name == "ANNOUNCED":
            a_badge = "本轮已播报"
        elif dec.state_name == "STOPPED_WAITING":
            a_badge = "停车等待中"
        elif dec.state_name == "STOPPING_DEBOUNCE":
            a_badge = "停车确认中"
        elif dec.state_name == "MUTED":
            a_badge = f"静音({dec.event_tag or dec.reason})"
        else:
            a_badge = "行驶预览"
        self._a_badge.config(text=a_badge)

        # Line 2 (Next Intersection B)
        slot_b = fr.preview.next_intersection
        b_parts = [f"下一路口 · {slot_b.direction_label}"]
        if slot_b.distance_m is not None:
            b_parts.append(f"约 {int(round(slot_b.distance_m))} 米")
        b_parts.append(slot_b.state_text)
        if slot_b.time_text:
            b_parts.append(slot_b.time_text)
        self._b_icon.config(text=slot_b.icon, fg=_state_color(slot_b.state))
        self._b_text.config(text="  ".join(b_parts))
        self._b_mode.config(text=slot_b.mode_tag or fr.preview.route_mode)

        # Green Wave strip
        gw = fr.green_wave
        if gw.active:
            self._card_gw.config(highlightbackground=BORDER_GW)
            self._gw_tag.config(text="绿波建议", fg=COLOR_GREEN)
            self._gw_text.config(text=gw.display_text, fg=FG_PRIMARY)
        else:
            self._card_gw.config(highlightbackground=BORDER_MUTED)
            self._gw_tag.config(text="绿波待命", fg=FG_SECONDARY)
            hint = "停车中 · 优先红灯提前播报" if gw.reject_reason == "stopped_or_low_speed" else f"无可用建议 ({gw.reject_reason or '-'})"
            self._gw_text.config(text=hint, fg=FG_SECONDARY)

        # Highway exit compact status summary
        hw = fr.highway_exit
        deg = fr.degradation
        self._update_mode_badge(fr)
        if self.cfg.map_compat_mode:
            self._hw_summary_lbl.config(text="纯SDK模式已停用（需静态地图）", fg=COLOR_AMBER)
        elif not self.cfg.highway_exit_enabled:
            self._hw_summary_lbl.config(text="模块已关闭", fg=COLOR_MUTED)
        elif deg.highway_exit_mode == "degraded_sdk":
            self._hw_summary_lbl.config(
                text=f"自动降级暂停 ({deg.highway_exit_reason or '不可信路段'})",
                fg=COLOR_AMBER,
            )
        elif hw.active or hw.hud_visible:
            side_zh = "右侧" if hw.side == "right" else ("左侧" if hw.side == "left" else "未知")
            kind_zh = {
                "highway_exit": "驶离高速",
                "highway_split": "高速分流",
                "straight_pass": hw.hud_title or "直行",
            }.get(hw.kind, hw.kind)
            w_str = f"{int(round(hw.world_distance_m))}m" if hw.world_distance_m is not None else "-"
            t_str = f"{int(round(hw.trigger_distance_m))}m" if hw.trigger_distance_m is not None else "-"
            nxt_s = f" -> 随后{hw.next_hud_title}{int(round(hw.next_world_distance_m))}m" if (hw.next_hud_visible and hw.next_world_distance_m is not None) else ""
            self._hw_summary_lbl.config(
                text=f"{kind_zh}({side_zh}) 剩{w_str}/阈{t_str}{nxt_s}",
                fg=COLOR_AMBER if hw.should_speak else FG_ACCENT,
            )
        else:
            trunc_s = " · 前路截断" if deg.highway_exit_mode == "truncated" else ""
            self._hw_summary_lbl.config(
                text=f"{hw.current_road_label or '-'} | {hw.reject_reason or '待命'}{trunc_s}",
                fg=FG_SECONDARY,
            )

        # The side database may still be loading while the game is paused.
        reason = fr.toll.reason if self.cfg.toll_enabled else "disabled"
        index_state = fr.toll.index_state if self.cfg.toll_enabled and not self.cfg.map_compat_mode else ""
        status = {
            "disabled": "已关闭", "waiting": "等待地图加载", "environment_pending": "正在核对地图环境",
            "compat_mode_pure_sdk": "纯 SDK 模式已停用", "disconnected": "等待车辆连接",
            "no_navigation": "等待导航", "in_untrusted_sector": "当前区域不可信，已暂停",
            "untrusted_neighbor": "邻近道路数据不可信，已暂停",
            "crossed_untrusted_sector": "前方经过隔离区，已暂停",
            "road_trust": "前方道路不可信，已暂停",
            "unknown_arm": "分岔信息不足，等待选路",
            "sector_recovery": "正在确认可信区域", "boundary": "前方地图不完整，已暂停",
            "corridor_recovery": "正在确认道路可信度", "branch_wait": "等待分岔选路",
            "branch_conflict": "分岔路线不一致", "paused": "游戏暂停",
            "cross_file_override_risk_conservative_degrade": "跨文件覆盖风险，标准模式已停用",
        }.get(reason, "数据已就绪 · 待命" if index_state == "ready" else "待命")
        color = COLOR_MUTED if reason == "disabled" else FG_SECONDARY
        if self.cfg.toll_enabled and not self.engine.map_index.is_loaded and reason not in (
            "compat_mode_pure_sdk", "disconnected", "environment_pending"
        ):
            status = "等待主地图索引"
        elif index_state in TOLL_INDEX_NOTICES:
            status, color = TOLL_INDEX_NOTICES[index_state]
        elif index_state == "ready" and reason in ("paused", "no_navigation", "disconnected"):
            status = f"数据已就绪 · {status}"
        elif fr.toll.show and fr.toll.distance_m is not None and self.cfg.toll_enabled:
            status = f"前方 {max(1, round(fr.toll.distance_m))} 米"
        if self.cfg.toll_enabled and fr.toll.audio == "missing_clip":
            status = "当前语音包缺少收费站语音"
        self._toll_summary.config(text=status, fg=color)
        # Speed Limit Assist compact status summary
        sa = fr.speed_assist
        if not self.cfg.speed_assist_enabled:
            self._sa_summary_lbl.config(text="已关闭", fg=COLOR_MUTED)
        elif sa.hud_mode == "ahead" and sa.hud_ahead_limit_kmh is not None:
            d_s = f"{int(round(sa.hud_ahead_distance_m))}m" if sa.hud_ahead_distance_m is not None else "-"
            self._sa_summary_lbl.config(
                text=f"前方 {d_s}: {sa.hud_primary_limit_kmh}→{sa.hud_ahead_limit_kmh}",
                fg=COLOR_AMBER,
            )
        elif sa.hud_mode == "overspeed" and sa.hud_primary_limit_kmh is not None:
            self._sa_summary_lbl.config(
                text=f"超速提示 · 限速 {sa.hud_primary_limit_kmh} (剩{sa.overspeed_display_remaining_sec:.1f}s)",
                fg=COLOR_RED,
            )
        elif sa.hud_mode == "current" and sa.hud_primary_limit_kmh is not None:
            self._sa_summary_lbl.config(
                text=f"当前限速 {sa.hud_primary_limit_kmh} km/h",
                fg=FG_ACCENT,
            )
        elif sa.current_limit_trusted and sa.current_limit_kmh is not None:
            if self.cfg.map_compat_mode:
                ahead_tag = "纯SDK·仅当前/超速"
            elif deg.speed_ahead_mode == "degraded_sdk":
                ahead_tag = "自动降级·仅当前/超速"
            else:
                ahead_tag = "预告就绪" if sa.ahead_available_capability else "仅入段"
            self._sa_summary_lbl.config(
                text=f"限速 {sa.current_limit_kmh} · {sa.overspeed_state} ({ahead_tag})",
                fg=COLOR_AMBER if deg.speed_ahead_mode == "degraded_sdk" else FG_SECONDARY,
            )
        else:
            self._sa_summary_lbl.config(text=f"待命 ({sa.suppress_reason or '无限速'})", fg=FG_SECONDARY)

        # Diagnostics drawer
        if self._diag_open:
            hw_side_zh = {"right": "右侧", "left": "左侧"}.get(hw.side, hw.side or "-")
            hw_kind_zh = {
                "highway_exit": "高速出口",
                "highway_split": "高速分流",
                "service_area": "服务区",
                "straight_pass": "直行经过",
                "none": "无",
            }.get(hw.kind, hw.kind)
            hw_road_info = hw.current_road_label or "-"
            if hw.road_class_inference_reason:
                hw_road_info += f" (原始C{hw.raw_in_road_class}->推断C{hw.inferred_in_road_class}:{hw.road_class_inference_reason})"
            hw_lane_note = f" 推荐保持{hw.recommended_lane_count}车道" if hw.recommended_lane_count >= 2 else ""

            # Sector trust & truck vs free-camera separation (Phase 3C live testing aid)
            if deg.truck_sector_trusted is True:
                sec_trust_zh = "可信扇区"
            elif deg.truck_sector_trusted is False:
                sec_trust_zh = f"不可信隔离({deg.truck_sector_reason or 'untrusted'})"
            elif self.cfg.map_compat_mode:
                sec_trust_zh = "已隔离(纯SDK)"
            else:
                sec_trust_zh = "未知(无索引)"

            if deg.camera_available:
                cam_dist_s = f"{deg.camera_truck_distance_m:.1f}m" if deg.camera_truck_distance_m is not None else "-"
                cam_warn = " [⚠摄像机已脱离车辆! goto后请按F9/Ctrl+F9传送]" if deg.free_cam_detached else " [跟随车辆]"
                cam_line = (
                    f"自由摄像机=({deg.camera_world_x:.1f}, {deg.camera_world_y:.1f}, {deg.camera_world_z:.1f}) "
                    f"| 扇区={deg.camera_sector_id or '-'} | 距车={cam_dist_s}{cam_warn}"
                )
            else:
                cam_line = "自由摄像机=未连接 (仅以车辆实际坐标判定扇区)"

            any_recovering = (
                deg.recovery_progress_sec > 0.0
                or deg.recovery_progress_dist_m > 0.0
                or deg.recovery_stopped_sec > 0.0
            )
            if any_recovering:
                rec_line = (
                    f"恢复中: 行驶 {deg.recovery_progress_sec:.1f}/{deg.recovery_required_sec:.1f}s "
                    f"· {deg.recovery_progress_dist_m:.0f}/{deg.recovery_required_dist_m:.0f}m "
                    f"| 停车 {deg.recovery_stopped_sec:.1f}/{deg.recovery_stopped_required_sec:.1f}s"
                )
            elif deg.overall_mode in ("degraded_pure_sdk", "partial_degraded"):
                rec_line = "当前处于降级状态（等待进入可信路段后触发稳定恢复）"
            else:
                rec_line = "已稳定"

            def _fmt_safe(d: float | None) -> str:
                return f"{d:.0f}m" if d is not None else "无限"

            lines = [
                f"帧 #{fr.frame_seq} | 配置={_configured_mode_zh(deg.configured_mode)} | 实际={_overall_mode_zh(deg.overall_mode)} ({deg.overall_mode}) | 遥测={tel.status.value}({tel.reason})",
                f"灯={sems.status.value}({len(sems.items)}) | 路线={fr.route.status.value}({len(fr.route.nodes)}节点) | 地图索引={fr.preview.map_index_version} ({deg.index_mode})",
                "--- 车辆定位、扇区可信与动态降级 ---",
                f"车辆实际坐标=({tel.world_x:.1f}, {tel.world_y:.1f}, {tel.world_z:.1f}) | 扇区={deg.truck_sector_id or '-'} | 状态={sec_trust_zh}",
                cam_line,
                f"隔离扇区数={deg.isolated_sector_count} | 覆盖风险={deg.unknown_override_risk}(保留={deg.cross_file_risk_preserved}) | 策略={deg.cross_file_policy} | 恢复={rec_line}",
                f"功能可用: 预览={_channel_mode_zh(deg.preview_mode)}({deg.preview_reason or '-'},安全={_fmt_safe(deg.preview_safe_dist_m)}) | 静态配时={'可用' if deg.static_timing_allowed else '停用'}",
                f"          高速={_channel_mode_zh(deg.highway_exit_mode)}({deg.highway_exit_reason or '-'},安全={_fmt_safe(deg.highway_safe_dist_m)}) | 前方降限={_channel_mode_zh(deg.speed_ahead_mode)}({deg.speed_ahead_reason or '-'},安全={_fmt_safe(deg.speed_safe_dist_m)})",
                f"路线模式={fr.preview.route_mode} | 命中率={fr.preview.route_node_hit_ratio} | 丢弃={fr.preview.discard_reason or '-'}",
                f"匹配={fr.match.reason} | 目标ID={fr.match.target_lamp_id} | 组={fr.match.target_group_id} | 锁定={fr.match.locked_while_stopped}",
                f"计时={fr.timing.transition_mode if fr.timing else 'none'} | 信任(统一)={trusted_now} | 周期={fr.timing.cycle_verified_count if fr.timing else 0} | 来源={fr.preview.current.timing_snapshot.timing_source if fr.preview.current.timing_snapshot else '-'}({fr.preview.current.bound_semaphore_profile or '-'}) | ETA={fr.timing.eta_to_green_sec if fr.timing else None}",
                f"绿波: active={gw.active} | scope={gw.scope} | text={gw.display_text or '-'} | basis={gw.basis_text or '-'} | reject={gw.reject_reason or '-'}",
                f"状态机: {dec.state_name} | tag={dec.event_tag} | reason={dec.reason}",
                "--- 高速导航诊断 ---",
                f"当前道路={hw_road_info} | 类别={hw_kind_zh}({hw.classify_reason or '-'}) | 方向={hw_side_zh}({hw.side_basis or '-'}){hw_lane_note}",
                f"HUD={hw.hud_action}({hw.hud_title or '-'}) vis={hw.hud_visible} | 主路连续={hw.mainline_lanes_continuous} keep={hw.keep_side or '-'} | 随后={hw.next_hud_action}({hw.next_world_distance_m}m) coupled={hw.coupled_consecutive}",
                f"剩余世界距离={hw.world_distance_m if hw.world_distance_m is not None else '-'}m (GPS={hw.gps_distance_m if hw.gps_distance_m is not None else '-'}m) | 触发阈值={hw.trigger_distance_m if hw.trigger_distance_m is not None else '-'}m | 中间出口={hw.intermediate_same_side_exits}/服务区={hw.intermediate_same_side_services}",
                f"状态: active={hw.active} | stable={hw.stable_elapsed_sec}s | 抑制/拒绝={hw.reject_reason or '-'} | 延后={hw.deferred_reason or '-'} | 目标={hw.exit_key or '-'}",
                "--- 限速辅助诊断 ---",
                f"开关={sa.enabled}(道路={sa.road_notice_enabled},语音={sa.road_voice_enabled},超速={sa.overspeed_enabled}) | 当前限速={sa.current_limit_kmh}({sa.current_limit_source}) | 前方={sa.ahead_limit_kmh}@{sa.ahead_distance_m}m({sa.ahead_source})",
                f"HUD={sa.hud_mode}({sa.hud_primary_limit_kmh}->{sa.hud_ahead_limit_kmh}) | 超速={sa.overspeed_state}({sa.overspeed_reason or '-'}) | 语音={sa.voice_event or '-'}({sa.voice_audio_state}) | 抑制={sa.suppress_reason or '-'}",
                "--- 最近候选灯 (Top 4) ---",
            ]
            for c in fr.match.candidates[:4]:
                mark = "*" if c.selected else " "
                lines.append(
                    f"{mark} id={c.lamp_id:<4} {TrafficLightState.label_zh(c.state):<6} rem={c.time_remaining:5.1f}s "
                    f"前={c.ahead_m:6.1f}m 侧={c.lateral_m:+5.1f}m 角={c.facing_angle_deg:5.1f}° [{c.reason}]"
                )
            self._diag_text.config(state=tk.NORMAL)
            self._diag_text.delete("1.0", tk.END)
            self._diag_text.insert("1.0", "\n".join(lines))
            self._diag_text.config(state=tk.DISABLED)

    def _on_close(self) -> None:
        self.updates.close()
        for aid in self._pending_after_ids:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        self._pending_after_ids.clear()
        self.driving_hud.destroy()
        self.engine.stop()
        self.root.destroy()

    def run(self) -> None:
        self.engine.start()
        self.root.after(100, self._refresh_ui)
        self.root.mainloop()
