"""Minimalist Rhodes Island Blue borderless driving HUD overlay for RHODES NAV.

Design goals:
- Borderless, translucent, always-on-top, click-through (WS_EX_TRANSPARENT)
- Never steals keyboard/mouse focus from Euro Truck Simulator 2 (WS_EX_NOACTIVATE + SW_SHOWNOACTIVATE)
- Minimal footprint: strictly shows signal light, remaining time, distance, direction, and green-wave speed
- Hides title bar, buttons, diagnostics, and technical metadata during normal driving
- Auto-hides smoothly when no relevant traffic light is within user-configured display distance
- Unlockable layout mode (drag to move, wheel to scale, Shift+wheel for opacity, right-click to lock)
  with automatic position/scale/opacity persistence in config
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from typing import Callable

from .config import AppConfig
from .models import ChannelStatus, DirectionHint, EngineFrame, PreviewSlot, TrafficLightState


# Rhodes Island Blue minimalist glass palette
HUD_BG = "#09131F"
HUD_BG_GW = "#0D2434"
HUD_BG_NEXT = "#0D1A2B"
HUD_BORDER_IDLE = "#156A94"
HUD_BORDER_EDIT = "#29C5F6"
HUD_BORDER_GW = "#1FB58F"
HUD_FG_MAIN = "#EDF6FF"
HUD_FG_SUB = "#92B6D6"
HUD_FG_GW = "#3CE6A6"

HUD_RED = "#FF5A5F"
HUD_AMBER = "#FFB703"
HUD_GREEN = "#2ECC71"
HUD_CYAN = "#29C5F6"
HUD_MUTED = "#6D8BA8"

# Win32 constants
_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020
_SWP_SHOWWINDOW = 0x0040
_SW_SHOWNOACTIVATE = 4
_SW_HIDE = 0


def _hud_state_color(state: int | None) -> str:
    if state == TrafficLightState.RED:
        return HUD_RED
    if state in (TrafficLightState.ORANGE_TO_GREEN, TrafficLightState.ORANGE_TO_RED, TrafficLightState.SLEEP):
        return HUD_AMBER
    if state == TrafficLightState.GREEN:
        return HUD_GREEN
    return HUD_MUTED


def _direction_arrow(label: str) -> str:
    if DirectionHint.LEFT.value in label:
        return "←"
    if DirectionHint.RIGHT.value in label:
        return "→"
    if DirectionHint.STRAIGHT.value in label:
        return "↑"
    return "·"


def _direction_short(label: str) -> str:
    if DirectionHint.LEFT.value in label:
        return "左转"
    if DirectionHint.RIGHT.value in label:
        return "右转"
    if DirectionHint.STRAIGHT.value in label:
        return "直行"
    return ""


def _resolve_win32_hwnd(win: tk.Toplevel) -> int:
    """Resolve the outer Win32 HWND of a Tkinter Toplevel window."""
    wid = int(win.winfo_id())
    if sys.platform != "win32":
        return wid
    try:
        parent = ctypes.windll.user32.GetParent(wid)
        return int(parent) if parent else wid
    except Exception:
        return wid


def apply_win32_overlay_styles(
    win: tk.Toplevel,
    *,
    click_through: bool,
    no_activate: bool = True,
) -> bool:
    """Apply borderless non-activating topmost (+ optional click-through) Win32 extended styles."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = _resolve_win32_hwnd(win)
        if not hwnd:
            return False
        style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        style |= _WS_EX_LAYERED | _WS_EX_TOOLWINDOW
        if no_activate:
            style |= _WS_EX_NOACTIVATE
        else:
            style &= ~_WS_EX_NOACTIVATE
        if click_through:
            style |= _WS_EX_TRANSPARENT
        else:
            style &= ~_WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)
        user32.SetWindowPos(
            hwnd,
            _HWND_TOPMOST,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
        return True
    except Exception:
        return False


def show_win32_no_activate(win: tk.Toplevel) -> bool:
    """Show a hidden Toplevel without stealing focus from ETS2."""
    if sys.platform != "win32":
        win.deiconify()
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = _resolve_win32_hwnd(win)
        if hwnd:
            user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
            user32.SetWindowPos(
                hwnd,
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
            )
            return True
    except Exception:
        pass
    win.deiconify()
    return False


def poll_hotkey_pressed(vk_key: int, *, ctrl: bool = True, alt: bool = True) -> bool:
    """Non-blocking Windows global key combo state check (no admin rights required)."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        if ctrl and not (user32.GetAsyncKeyState(0x11) & 0x8000):
            return False
        if alt and not (user32.GetAsyncKeyState(0x12) & 0x8000):
            return False
        return bool(user32.GetAsyncKeyState(vk_key) & 0x8000)
    except Exception:
        return False


def is_multi_phase_preview_slot(slot: PreviewSlot) -> bool:
    """Return True when slot represents a live multi-phase junction awaiting lane confirmation."""
    return bool(slot.available and slot.lane_uncertain and slot.reason == "multiple_live_phases")


def is_gray_advance_preview_slot(slot: PreviewSlot, route_mode: str) -> bool:
    """Return True when a route-indexed signalized junction is ahead within range, awaiting live SHM state."""
    return bool(
        route_mode == "route_indexed"
        and slot.intersection_id is not None
        and not slot.available
        and slot.reason == "no_live_semaphore_for_intersection"
        and slot.distance_m is not None
        and slot.distance_m >= 15.0
    )


def format_minimal_multiphase(slot: PreviewSlot) -> str:
    """Format compact neutral summary for a multi-phase junction (never fabricates a single lane color)."""
    if slot.phase_summary:
        compact = " / ".join(slot.phase_summary[:3])
        return f"多相位分灯 · {compact}"
    return "多相位分灯 · 方向待确认"


def evaluate_hud_visibility(
    frame: EngineFrame | None,
    cfg: AppConfig,
    *,
    edit_mode: bool,
    currently_visible: bool,
    now_mono: float,
    last_relevant_mono: float | None,
    hide_grace_sec: float = 1.2,
    hysteresis_m: float = 25.0,
    status_notice: str = "",
) -> tuple[bool, float | None]:
    """Pure visibility gate with distance threshold, hysteresis, and anti-flicker grace period.

    Supports:
    - Live single-phase traffic lights within `hud_show_distance_m`
    - Live multi-phase junctions (shown neutrally, without Green Wave advice)
    - Far-distance gray advance previews for route-indexed signalized junctions awaiting live SHM state
    - Active system notices (e.g. automatic map-index rebuild) so degradation is never silent

    Returns `(should_be_visible, updated_last_relevant_mono)`.
    """
    if edit_mode:
        return (True, now_mono)
    if status_notice:
        return (True, now_mono)
    if not cfg.hud_auto_hide:
        return (True, now_mono)
    if frame is None:
        return (False, last_relevant_mono)

    tel = frame.telemetry
    slot_a = frame.preview.current
    max_d = cfg.hud_show_distance_m + (hysteresis_m if currently_visible else 0.0)
    in_range = slot_a.distance_m is None or slot_a.distance_m <= max_d

    live_single = (
        slot_a.available
        and slot_a.state is not None
        and slot_a.state != TrafficLightState.OFF
    )
    live_multi = is_multi_phase_preview_slot(slot_a)
    gray_advance = is_gray_advance_preview_slot(slot_a, frame.preview.route_mode)

    has_relevant_light = (
        tel.status == ChannelStatus.ONLINE
        and not tel.teleport_or_reload
        and in_range
        and (live_single or live_multi or gray_advance)
    )

    if has_relevant_light:
        return (True, now_mono)

    if currently_visible and last_relevant_mono is not None and (now_mono - last_relevant_mono) < hide_grace_sec:
        return (True, last_relevant_mono)

    return (False, last_relevant_mono)


def format_minimal_countdown(slot: PreviewSlot) -> str:
    """Format compact countdown text (seconds only, no technical calibration noise)."""
    if slot.state is None:
        return "--"
    if slot.state == TrafficLightState.SLEEP:
        return "黄闪"
    if slot.state == TrafficLightState.OFF:
        return "--"
    if slot.state in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN):
        sec = slot.eta_to_green_sec if (slot.timing_trusted and slot.eta_to_green_sec is not None) else slot.raw_remaining_sec
    else:
        sec = slot.raw_remaining_sec
    if sec is None or sec < 0:
        return "--"
    return f"{int(round(sec))}s"


def format_minimal_greenwave(frame: EngineFrame) -> str:
    """Format compact green wave guidance for the minimalist driving HUD."""
    gw = frame.green_wave
    if not gw.active:
        return ""
    tag = "连续绿波" if gw.scope == "ab" else "绿波"
    if gw.action == "hold_speed" and gw.recommended_kmh is not None:
        return f"{tag} · 保持 {gw.recommended_kmh} km/h"
    if gw.action == "decelerate_to" and gw.recommended_kmh is not None:
        return f"{tag} · 建议 {gw.recommended_kmh} km/h"
    if gw.display_min_kmh is not None and gw.display_max_kmh is not None:
        if gw.display_min_kmh == gw.display_max_kmh:
            return f"{tag} · {gw.display_min_kmh} km/h"
        return f"{tag} · {gw.display_min_kmh}–{gw.display_max_kmh} km/h"
    return ""


class DrivingHudOverlay:
    """Borderless, translucent, click-through minimalist HUD for in-game driving."""

    def __init__(
        self,
        root: tk.Tk,
        cfg: AppConfig,
        *,
        on_config_changed: Callable[[], None] | None = None,
        on_open_settings: Callable[[], None] | None = None,
        on_edit_mode_changed: Callable[[bool], None] | None = None,
    ) -> None:
        self.root = root
        self.cfg = cfg
        self.on_config_changed = on_config_changed
        self.on_open_settings = on_open_settings
        self.on_edit_mode_changed = on_edit_mode_changed

        self._active = False
        self._edit_mode = False
        self._target_visible = False
        self._window_mapped = False
        self._current_alpha = 0.0
        self._last_relevant_mono: float | None = None
        self._fade_job: str | None = None
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._last_frame: EngineFrame | None = None
        self._notice_text: str = ""
        self._notice_color: str = HUD_AMBER

        # Independent Toplevel (NOT transient of root, so minimizing settings keeps HUD on top of ETS2!)
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.configure(bg=HUD_BG)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", 0.0)
        self.win.geometry(f"+{int(self.cfg.hud_x)}+{int(self.cfg.hud_y)}")

        self._build_widgets()
        self._apply_scale()
        self._bind_edit_events()

        # Realize HWND once then hide cleanly until driving mode is activated
        self.win.update_idletasks()
        apply_win32_overlay_styles(
            self.win,
            click_through=bool(self.cfg.hud_click_through),
            no_activate=True,
        )
        self.win.withdraw()

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_edit_mode(self) -> bool:
        return self._edit_mode

    def _s(self, px: float) -> int:
        return max(1, int(round(px * self.cfg.hud_scale)))

    def _build_widgets(self) -> None:
        self._outer = tk.Frame(
            self.win,
            bg=HUD_BG,
            highlightbackground=HUD_BORDER_IDLE,
            highlightthickness=1,
        )
        self._outer.pack(fill=tk.BOTH, expand=True)

        # Left 3px Rhodes tactical accent bar colored by signal state
        self._accent_bar = tk.Frame(self._outer, bg=HUD_CYAN, width=3)
        self._accent_bar.pack(side=tk.LEFT, fill=tk.Y)

        self._body = tk.Frame(self._outer, bg=HUD_BG)
        self._body.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Row 1: Signal light dot + remaining seconds + direction & distance
        self._row1 = tk.Frame(self._body, bg=HUD_BG)
        self._row1.pack(fill=tk.X)

        self._lamp_canvas = tk.Canvas(
            self._row1,
            width=26,
            height=26,
            bg=HUD_BG,
            highlightthickness=0,
        )
        self._lamp_canvas.pack(side=tk.LEFT)
        self._lamp_halo = self._lamp_canvas.create_oval(2, 2, 24, 24, outline=HUD_MUTED, width=1)
        self._lamp_dot = self._lamp_canvas.create_oval(5, 5, 21, 21, fill=HUD_MUTED, outline="")

        self._time_lbl = tk.Label(
            self._row1,
            text="18s",
            bg=HUD_BG,
            fg=HUD_FG_MAIN,
            font=("Consolas", 18, "bold"),
            anchor="w",
        )
        self._time_lbl.pack(side=tk.LEFT)

        self._dir_dist_lbl = tk.Label(
            self._row1,
            text="↑ 直行 · 140m",
            bg=HUD_BG,
            fg=HUD_FG_SUB,
            font=("Microsoft YaHei UI", 10, "bold"),
            anchor="e",
        )
        self._dir_dist_lbl.pack(side=tk.RIGHT)

        # Row 2: Green wave advisory pill (packed ONLY when active or edit preview)
        self._gw_row = tk.Frame(self._body, bg=HUD_BG_GW)
        self._gw_lbl = tk.Label(
            self._gw_row,
            text="",
            bg=HUD_BG_GW,
            fg=HUD_FG_GW,
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
        )
        self._gw_lbl.pack(fill=tk.X)

        # Row 3: Compact next intersection B strip (packed ONLY when live & relevant)
        self._next_row = tk.Frame(self._body, bg=HUD_BG_NEXT)
        self._next_dot_lbl = tk.Label(
            self._next_row,
            text="●",
            bg=HUD_BG_NEXT,
            fg=HUD_MUTED,
            font=("Segoe UI Symbol", 9, "bold"),
        )
        self._next_dot_lbl.pack(side=tk.LEFT)
        self._next_info_lbl = tk.Label(
            self._next_row,
            text="",
            bg=HUD_BG_NEXT,
            fg=HUD_FG_SUB,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        )
        self._next_info_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Temporary system notice strip (e.g. map index invalidation / auto-rebuild progress)
        self._notice_lbl = tk.Label(
            self._body,
            text="",
            bg="#152438",
            fg=HUD_AMBER,
            font=("Microsoft YaHei UI", 8, "bold"),
            anchor="w",
        )

        # Temporary edit-mode micro hint (completely hidden when locked!)
        self._edit_hint = tk.Label(
            self._body,
            text="拖动移动 · 滚轮缩放 · Shift+滚轮透明度 · 右键锁定",
            bg="#10273D",
            fg=HUD_CYAN,
            font=("Microsoft YaHei UI", 7),
            anchor="center",
        )

        # Right-click context menu (only reachable when edit_mode is unlocked)
        self._ctx_menu = tk.Menu(self.win, tearoff=0, bg=HUD_BG, fg=HUD_FG_MAIN)
        self._ctx_menu.add_command(label="锁定穿透（开始驾驶）", command=lambda: self.set_edit_mode(False))
        self._ctx_menu.add_command(label="打开完整设置窗口", command=self._trigger_open_settings)
        self._ctx_menu.add_separator()
        self._ctx_menu.add_command(label="重置窗口位置", command=self.reset_position)

    def _apply_scale(self) -> None:
        sc = self.cfg.hud_scale
        self._accent_bar.config(width=max(2, int(round(3 * sc))))
        self._body.pack_configure(padx=self._s(9), pady=self._s(6))

        c_sz = self._s(26)
        self._lamp_canvas.config(width=c_sz, height=c_sz)
        self._lamp_canvas.coords(self._lamp_halo, self._s(2), self._s(2), c_sz - self._s(2), c_sz - self._s(2))
        self._lamp_canvas.coords(self._lamp_dot, self._s(5), self._s(5), c_sz - self._s(5), c_sz - self._s(5))
        self._lamp_canvas.pack_configure(padx=(0, self._s(6)))

        self._time_lbl.config(font=("Consolas", max(11, int(round(17 * sc))), "bold"))
        self._dir_dist_lbl.config(font=("Microsoft YaHei UI", max(8, int(round(10 * sc))), "bold"))
        self._dir_dist_lbl.pack_configure(padx=(self._s(12), 0))

        self._gw_lbl.config(
            font=("Microsoft YaHei UI", max(8, int(round(9 * sc))), "bold"),
            padx=self._s(6),
            pady=self._s(2),
        )
        self._next_dot_lbl.config(font=("Segoe UI Symbol", max(7, int(round(9 * sc))), "bold"), padx=self._s(4))
        self._next_info_lbl.config(font=("Microsoft YaHei UI", max(7, int(round(8 * sc)))), pady=self._s(1))
        self._notice_lbl.config(
            font=("Microsoft YaHei UI", max(7, int(round(8 * sc))), "bold"),
            padx=self._s(6),
            pady=self._s(2),
        )
        self._edit_hint.config(font=("Microsoft YaHei UI", max(7, int(round(7 * sc)))), pady=self._s(2))

    def _bind_edit_events(self) -> None:
        widgets = (
            self.win,
            self._outer,
            self._accent_bar,
            self._body,
            self._row1,
            self._lamp_canvas,
            self._time_lbl,
            self._dir_dist_lbl,
            self._gw_row,
            self._gw_lbl,
            self._next_row,
            self._next_dot_lbl,
            self._next_info_lbl,
            self._notice_lbl,
            self._edit_hint,
        )
        for w in widgets:
            w.bind("<ButtonPress-1>", self._on_drag_start)
            w.bind("<B1-Motion>", self._on_drag_motion)
            w.bind("<ButtonRelease-1>", self._on_drag_end)
            w.bind("<MouseWheel>", self._on_wheel)
            w.bind("<Button-3>", self._on_right_click)

    def _on_drag_start(self, event: tk.Event) -> None:
        if not self._edit_mode:
            return
        self._drag_origin = (event.x_root, event.y_root, self.win.winfo_x(), self.win.winfo_y())

    def _on_drag_motion(self, event: tk.Event) -> None:
        if not self._edit_mode or self._drag_origin is None:
            return
        ox, oy, wx, wy = self._drag_origin
        nx = wx + (event.x_root - ox)
        ny = wy + (event.y_root - oy)
        self.cfg.hud_x = int(nx)
        self.cfg.hud_y = int(ny)
        self.win.geometry(f"+{int(nx)}+{int(ny)}")

    def _on_drag_end(self, _event: tk.Event) -> None:
        if not self._edit_mode or self._drag_origin is None:
            return
        self._drag_origin = None
        self.cfg.save()
        if self.on_config_changed:
            self.on_config_changed()

    def _on_wheel(self, event: tk.Event) -> None:
        if not self._edit_mode:
            return
        delta = 1 if event.delta > 0 else -1
        shift_held = bool(event.state & 0x0001)
        if shift_held:
            new_op = round(max(0.30, min(0.98, self.cfg.hud_opacity + delta * 0.05)), 2)
            self.cfg.hud_opacity = new_op
            self._current_alpha = new_op
            self.win.attributes("-alpha", new_op)
        else:
            new_sc = round(max(0.75, min(1.60, self.cfg.hud_scale + delta * 0.05)), 2)
            self.cfg.hud_scale = new_sc
            self._apply_scale()
        self.cfg.save()
        if self.on_config_changed:
            self.on_config_changed()

    def _on_right_click(self, event: tk.Event) -> None:
        if not self._edit_mode:
            return
        try:
            self._ctx_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._ctx_menu.grab_release()

    def _trigger_open_settings(self) -> None:
        if self.on_open_settings:
            self.on_open_settings()

    def activate(self, *, edit_mode: bool = False) -> None:
        """Enable driving HUD overlay."""
        self._active = True
        self.set_edit_mode(edit_mode)
        self.win.geometry(f"+{int(self.cfg.hud_x)}+{int(self.cfg.hud_y)}")
        self._render_current()

    def deactivate(self) -> None:
        """Completely disable and hide driving HUD overlay."""
        self._active = False
        self._edit_mode = False
        self._target_visible = False
        if self._fade_job is not None:
            try:
                self.root.after_cancel(self._fade_job)
            except Exception:
                pass
            self._fade_job = None
        self._current_alpha = 0.0
        if self.win.winfo_exists():
            self.win.attributes("-alpha", 0.0)
            self.win.withdraw()
        self._window_mapped = False

    def set_edit_mode(self, enabled: bool) -> None:
        """Toggle between movable/scalable unlock mode and locked click-through driving mode."""
        self._edit_mode = bool(enabled)
        if self._edit_mode:
            self._outer.config(highlightbackground=HUD_BORDER_EDIT, highlightthickness=2)
            self._edit_hint.pack(fill=tk.X, pady=(self._s(4), 0))
            apply_win32_overlay_styles(self.win, click_through=False, no_activate=False)
            self._set_target_visible(True)
        else:
            self._outer.config(highlightbackground=HUD_BORDER_IDLE, highlightthickness=1)
            self._edit_hint.pack_forget()
            apply_win32_overlay_styles(
                self.win,
                click_through=bool(self.cfg.hud_click_through),
                no_activate=True,
            )
            if self._active:
                self._render_current()
        if self.on_edit_mode_changed:
            self.on_edit_mode_changed(self._edit_mode)

    def apply_settings(self) -> None:
        """Apply updated scale, opacity, position, and click-through config live."""
        if not self.win.winfo_exists():
            return
        self._apply_scale()
        self.win.geometry(f"+{int(self.cfg.hud_x)}+{int(self.cfg.hud_y)}")
        if not self._edit_mode:
            apply_win32_overlay_styles(
                self.win,
                click_through=bool(self.cfg.hud_click_through),
                no_activate=True,
            )
        if self._target_visible and self._window_mapped:
            self._current_alpha = float(self.cfg.hud_opacity)
            self.win.attributes("-alpha", self._current_alpha)

    def reset_position(self) -> None:
        self.cfg.hud_x = 40
        self.cfg.hud_y = 40
        self.cfg.hud_scale = 1.0
        self.cfg.save()
        self.apply_settings()
        if self.on_config_changed:
            self.on_config_changed()

    def _set_target_visible(self, visible: bool) -> None:
        self._target_visible = visible
        target_alpha = float(self.cfg.hud_opacity) if visible else 0.0
        if visible and not self._window_mapped:
            self.win.geometry(f"+{int(self.cfg.hud_x)}+{int(self.cfg.hud_y)}")
            self.win.attributes("-alpha", max(0.02, self._current_alpha))
            show_win32_no_activate(self.win)
            apply_win32_overlay_styles(
                self.win,
                click_through=(not self._edit_mode) and bool(self.cfg.hud_click_through),
                no_activate=not self._edit_mode,
            )
            self._window_mapped = True
        if abs(self._current_alpha - target_alpha) > 0.015 or (not visible and self._window_mapped):
            if self._fade_job is None:
                self._fade_job = self.root.after(20, self._step_fade)

    def _step_fade(self) -> None:
        self._fade_job = None
        if not self.win.winfo_exists():
            return
        target = float(self.cfg.hud_opacity) if (self._active and self._target_visible) else 0.0
        if target > self._current_alpha:
            # Smooth ~220ms fade-in
            step = max(0.08, target / 7.0)
            self._current_alpha = min(target, self._current_alpha + step)
        else:
            # Gentle ~320ms fade-out
            step = max(0.06, float(self.cfg.hud_opacity) / 10.0)
            self._current_alpha = max(0.0, self._current_alpha - step)

        self.win.attributes("-alpha", round(self._current_alpha, 3))

        if self._current_alpha <= 0.01 and target == 0.0:
            self.win.withdraw()
            self._window_mapped = False
            return

        if abs(self._current_alpha - target) > 0.015:
            self._fade_job = self.root.after(33, self._step_fade)

    def set_system_notice(self, text: str, *, accent_color: str = HUD_AMBER) -> None:
        """Display or clear a compact non-blocking system status strip (e.g. map index auto-rebuild)."""
        self._notice_text = text.strip()
        self._notice_color = accent_color
        if not self.win.winfo_exists():
            return
        if self._notice_text:
            self._notice_lbl.config(text=self._notice_text, fg=self._notice_color)
        else:
            self._notice_lbl.pack_forget()
        if self._active and self._last_frame is not None:
            self._render_frame_content(self._last_frame)

    def update_frame(self, frame: EngineFrame, now_mono: float) -> None:
        self._last_frame = frame
        if not self._active or not self.win.winfo_exists():
            return

        should_show, self._last_relevant_mono = evaluate_hud_visibility(
            frame,
            self.cfg,
            edit_mode=self._edit_mode,
            currently_visible=self._target_visible,
            now_mono=now_mono,
            last_relevant_mono=self._last_relevant_mono,
            status_notice=self._notice_text,
        )
        if should_show:
            self._render_frame_content(frame)
        self._set_target_visible(should_show)

    def _render_current(self) -> None:
        if self._last_frame is not None and (
            self._last_frame.preview.current.available
            or is_gray_advance_preview_slot(self._last_frame.preview.current, self._last_frame.preview.route_mode)
            or bool(self._notice_text)
        ):
            self._render_frame_content(self._last_frame)
        else:
            self._render_sample_preview()

    def _render_sample_preview(self) -> None:
        """Clean preview layout shown ONLY when user unlocks HUD position while offline/no light."""
        self._accent_bar.config(bg=HUD_RED)
        self._lamp_canvas.itemconfig(self._lamp_dot, fill=HUD_RED)
        self._lamp_canvas.itemconfig(self._lamp_halo, outline=HUD_RED)
        self._time_lbl.config(text="18s", fg=HUD_RED)
        self._dir_dist_lbl.config(text="↑ 直行 · 180m", fg=HUD_FG_MAIN)
        self._gw_row.config(bg=HUD_BG_GW)
        self._gw_lbl.config(text="绿波 · 建议 45 km/h", bg=HUD_BG_GW, fg=HUD_FG_GW)
        self._gw_row.pack(fill=tk.X, pady=(self._s(4), 0))
        self._next_dot_lbl.config(fg=HUD_GREEN)
        self._next_info_lbl.config(text="下路口 12s · ↑ 360m")
        self._next_row.pack(fill=tk.X, pady=(self._s(3), 0))
        self._sync_notice_and_hint_packing()

    def _sync_notice_and_hint_packing(self) -> None:
        self._notice_lbl.pack_forget()
        if self._notice_text:
            self._notice_lbl.config(text=self._notice_text, fg=self._notice_color)
            self._notice_lbl.pack(fill=tk.X, pady=(self._s(3), 0))
        if self._edit_mode:
            self._edit_hint.pack_forget()
            self._edit_hint.pack(fill=tk.X, pady=(self._s(4), 0))

    def _render_frame_content(self, fr: EngineFrame) -> None:
        slot_a = fr.preview.current
        multi_phase = is_multi_phase_preview_slot(slot_a)
        gray_advance = is_gray_advance_preview_slot(slot_a, fr.preview.route_mode)
        live_single = slot_a.available and slot_a.state is not None and slot_a.state != TrafficLightState.OFF

        if not (live_single or multi_phase or gray_advance):
            if self._edit_mode and not self._notice_text:
                self._render_sample_preview()
            else:
                bar_col = self._notice_color if self._notice_text else HUD_CYAN
                self._accent_bar.config(bg=bar_col)
                self._lamp_canvas.itemconfig(self._lamp_dot, fill=HUD_MUTED)
                self._lamp_canvas.itemconfig(self._lamp_halo, outline=bar_col)
                self._time_lbl.config(text="--", fg=HUD_FG_SUB)
                self._dir_dist_lbl.config(text="系统提示" if self._notice_text else "前方无灯", fg=HUD_FG_SUB)
                self._gw_row.pack_forget()
                self._next_row.pack_forget()
                if not self._edit_mode:
                    self._outer.config(highlightbackground=HUD_BORDER_IDLE)
                self._sync_notice_and_hint_packing()
            return

        arrow = _direction_arrow(slot_a.direction_label)
        dshort = _direction_short(slot_a.direction_label)
        dist_txt = f"{int(round(slot_a.distance_m))}m" if slot_a.distance_m is not None else ""
        parts = [p for p in (f"{arrow} {dshort}".strip() if dshort else arrow, dist_txt) if p and p != "·"]

        if gray_advance:
            # Far-distance gray advance preview: route-indexed signalized junction awaiting live SHM state
            self._accent_bar.config(bg=HUD_MUTED)
            self._lamp_canvas.itemconfig(self._lamp_dot, fill=HUD_MUTED)
            self._lamp_canvas.itemconfig(self._lamp_halo, outline=HUD_MUTED)
            self._time_lbl.config(text="预告", fg=HUD_FG_SUB)
            self._dir_dist_lbl.config(text=" · ".join(parts) if parts else "前方信号灯", fg=HUD_FG_SUB)
            self._gw_row.pack_forget()
            if not self._edit_mode:
                self._outer.config(highlightbackground=HUD_BORDER_IDLE)
        elif multi_phase:
            # Neutral multi-phase display: never claims a single red/green/amber color or Green Wave speed
            self._accent_bar.config(bg=HUD_MUTED)
            self._lamp_canvas.itemconfig(self._lamp_dot, fill=HUD_MUTED)
            self._lamp_canvas.itemconfig(self._lamp_halo, outline=HUD_CYAN)
            self._time_lbl.config(text="分灯", fg=HUD_FG_MAIN)
            mp_header = " · ".join(parts) if parts else "前方多相位"
            self._dir_dist_lbl.config(text=mp_header, fg=HUD_FG_SUB)
            self._gw_row.config(bg=HUD_BG_NEXT)
            self._gw_lbl.config(text=format_minimal_multiphase(slot_a), bg=HUD_BG_NEXT, fg=HUD_FG_SUB)
            self._gw_row.pack(fill=tk.X, pady=(self._s(4), 0))
            if not self._edit_mode:
                self._outer.config(highlightbackground=HUD_BORDER_IDLE)
        else:
            color_a = _hud_state_color(slot_a.state)
            self._accent_bar.config(bg=color_a)
            self._lamp_canvas.itemconfig(self._lamp_dot, fill=color_a)
            self._lamp_canvas.itemconfig(self._lamp_halo, outline=color_a)

            cd_text = format_minimal_countdown(slot_a)
            self._time_lbl.config(text=cd_text, fg=color_a if slot_a.state != TrafficLightState.OFF else HUD_FG_MAIN)
            self._dir_dist_lbl.config(text=" · ".join(parts) if parts else "前方路口", fg=HUD_FG_MAIN)

            # Row 2: Green wave recommended speed (ONLY when active)
            gw_txt = format_minimal_greenwave(fr)
            if gw_txt:
                self._gw_row.config(bg=HUD_BG_GW)
                self._gw_lbl.config(text=gw_txt, bg=HUD_BG_GW, fg=HUD_FG_GW)
                self._gw_row.pack(fill=tk.X, pady=(self._s(4), 0))
                if not self._edit_mode:
                    self._outer.config(highlightbackground=HUD_BORDER_GW)
            else:
                self._gw_row.pack_forget()
                if not self._edit_mode:
                    self._outer.config(highlightbackground=HUD_BORDER_IDLE)

        # Row 3: Next intersection B (compact, live or gray advance within extended display distance)
        slot_b = fr.preview.next_intersection
        b_limit = max(self.cfg.hud_show_distance_m * 1.6, self.cfg.hud_show_distance_m + 150.0)
        b_in_range = slot_b.distance_m is None or slot_b.distance_m <= b_limit
        b_live_single = slot_b.available and slot_b.state is not None and slot_b.state != TrafficLightState.OFF
        b_multi = is_multi_phase_preview_slot(slot_b)
        b_gray = is_gray_advance_preview_slot(slot_b, fr.preview.route_mode)
        if b_in_range and (b_live_single or b_multi or b_gray):
            if b_live_single:
                cb = _hud_state_color(slot_b.state)
                b_cd = format_minimal_countdown(slot_b)
            elif b_multi:
                cb = HUD_MUTED
                b_cd = "分灯"
            else:
                cb = HUD_MUTED
                b_cd = "预告"
            self._next_dot_lbl.config(fg=cb)
            b_arrow = _direction_arrow(slot_b.direction_label)
            b_dist = f"{int(round(slot_b.distance_m))}m" if slot_b.distance_m is not None else ""
            b_parts = [f"下路口 {b_cd}"]
            if b_dist:
                b_parts.append(f"{b_arrow} {b_dist}".strip())
            self._next_info_lbl.config(text=" · ".join(b_parts))
            self._next_row.pack(fill=tk.X, pady=(self._s(3), 0))
        else:
            self._next_row.pack_forget()

        self._sync_notice_and_hint_packing()

    def destroy(self) -> None:
        self.deactivate()
        if self.win.winfo_exists():
            self.win.destroy()
