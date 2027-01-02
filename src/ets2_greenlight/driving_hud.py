"""Minimalist Rhodes Island Blue borderless driving HUD overlay for RHODES NAV.

Design goals:
- Borderless, translucent, always-on-top, click-through (WS_EX_TRANSPARENT)
- Never steals keyboard/mouse focus from Euro Truck Simulator 2 (WS_EX_NOACTIVATE + SW_SHOWNOACTIVATE)
- Unified Rhodes Island Blue glass visual language for:
    * Traffic-light countdown, direction, distance, and Green Wave advisory
    * Highway exit, interchange split, mainline straight-pass, and consecutive-exit preview
      rendered with crisp programmatic vector arrows on tk.Canvas (zero Emoji font dependency)
- Zero wasted footprint: hides traffic-light section when only highway nav is active, hides highway
  section when no highway event is active, and stacks both cleanly without overlap when co-occurring
- Auto-hides smoothly when neither traffic lights nor highway events are within display range
- Unlockable layout mode (drag to move, wheel to scale, Shift+wheel for opacity, right-click to lock)
  with automatic position/scale/opacity persistence in config
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from typing import Callable

from .config import AppConfig
from .models import (
    ChannelStatus,
    DirectionHint,
    EngineFrame,
    HighwayExitAdvice,
    PreviewSlot,
    SpeedAssistSnapshot,
    TrafficLightState,
)


# Rhodes Island Blue minimalist glass palette
HUD_BG = "#09131F"
HUD_BG_GW = "#0D2434"
HUD_BG_NEXT = "#0D1A2B"
HUD_BG_HW_NEAR = "#18232F"
HUD_BORDER_IDLE = "#156A94"
HUD_BORDER_EDIT = "#29C5F6"
HUD_BORDER_GW = "#1FB58F"
HUD_BORDER_HW_NEAR = "#FFB703"
HUD_DIVIDER = "#163550"
HUD_FG_MAIN = "#EDF6FF"
HUD_FG_SUB = "#92B6D6"
HUD_FG_GW = "#3CE6A6"

HUD_RED = "#FF5A5F"
HUD_AMBER = "#FFB703"
HUD_AMBER_HI = "#FFD166"
HUD_GREEN = "#2ECC71"
HUD_CYAN = "#29C5F6"
HUD_STRAIGHT = "#4CE0B3"
HUD_MUTED = "#6D8BA8"
HUD_GHOST_BRANCH = "#3A5774"

TOLL_INDEX_NOTICES = {
    "checking": ("收费站数据校验中 · 提醒暂不可用", HUD_AMBER),
    "building": ("收费站数据构建中 · 提醒暂不可用", HUD_AMBER),
    "failed": ("收费站数据异常 · 请重新启用", HUD_RED),
    "stale": ("收费站地图已变化 · 等待重新加载", HUD_AMBER),
}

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


def format_highway_distance_m(dist_m: float | None) -> str:
    """Format 1:1 game-world along-route distance with progressive anti-jitter rounding.

    - >= 500 m : rounded to nearest 20 m (e.g. 680 m, 520 m)
    - 150..499 m : rounded to nearest 10 m (e.g. 300 m, 180 m)
    - 50..149 m : rounded to nearest 5 m (e.g. 125 m, 80 m)
    - < 50 m : 1 m precision (e.g. 38 m, 12 m)
    """
    if dist_m is None:
        return ""
    d = max(0.0, float(dist_m))
    if d >= 500.0:
        val = int(round(d / 20.0) * 20)
    elif d >= 150.0:
        val = int(round(d / 10.0) * 10)
    elif d >= 50.0:
        val = int(round(d / 5.0) * 5)
    else:
        val = int(round(d))
    return f"{val} m"


def draw_highway_vector_arrow(
    canvas: tk.Canvas,
    action: str,
    size_px: int,
    primary_color: str,
    *,
    secondary_color: str = HUD_GHOST_BRANCH,
    stroke_scale: float = 1.0,
) -> None:
    """Draw a crisp programmatic vector navigation arrow on `canvas` (zero system Emoji dependency).

    Supported actions:
    - `straight` / `keep_left` / `keep_right`: bold vertical upward arrow
    - `exit_right` / `exit_left`: dimmed straight mainline stem + bold 45-degree exit branch with arrowhead
    - `split_right` / `split_left`: balanced Y-bifurcation with dimmed alternate fork & bold active fork
    """
    canvas.delete("all")
    s = max(12.0, float(size_px))
    w_main = max(2.0, round(s * 0.135 * stroke_scale, 1))
    w_sub = max(1.5, round(s * 0.095 * stroke_scale, 1))

    def _p(nx: float, ny: float) -> tuple[float, float]:
        return (nx * s, ny * s)

    def _draw_arrowhead(tip_x: float, tip_y: float, ux: float, uy: float, head_len: float, half_w: float, col: str) -> None:
        # (ux, uy) is unit direction vector pointing toward tip
        bx = tip_x - ux * head_len
        by = tip_y - uy * head_len
        px, py = -uy, ux
        pts = [
            tip_x, tip_y,
            bx + px * half_w, by + py * half_w,
            bx + ux * (head_len * 0.18), by + uy * (head_len * 0.18),
            bx - px * half_w, by - py * half_w,
        ]
        canvas.create_polygon(*pts, fill=col, outline="")

    if action in ("straight", "keep_left", "keep_right"):
        # Vertical upward shaft + sharp aerodynamic arrowhead
        x0, y_bot = _p(0.50, 0.88)
        _, y_top = _p(0.50, 0.14)
        _, y_shaft_end = _p(0.50, 0.32)
        canvas.create_line(x0, y_bot, x0, y_shaft_end, fill=primary_color, width=w_main, capstyle=tk.ROUND)
        _draw_arrowhead(x0, y_top, 0.0, -1.0, s * 0.34, s * 0.24, primary_color)
        return

    if action in ("exit_right", "exit_left"):
        sign = 1.0 if action == "exit_right" else -1.0
        # Mainline vertical stem positioned slightly opposite to exit side
        mx = 0.50 - sign * 0.16
        # Dimmed continuation straight ahead
        canvas.create_line(
            *_p(mx, 0.88), *_p(mx, 0.18),
            fill=secondary_color,
            width=w_sub,
            capstyle=tk.ROUND,
        )
        # Active exit path: bottom stem -> fork bend -> 45 deg diagonal branch
        fx, fy = _p(mx, 0.56)
        bx, by = _p(mx, 0.88)
        tx, ty = _p(0.50 + sign * 0.34, 0.18)
        # Unit vector from fork to tip
        dx, dy = tx - fx, ty - fy
        ln = max(1e-3, (dx * dx + dy * dy) ** 0.5)
        ux, uy = dx / ln, dy / ln
        # Shorten shaft slightly before arrowhead tip
        sx_end = tx - ux * (s * 0.18)
        sy_end = ty - uy * (s * 0.18)
        canvas.create_line(
            bx, by, fx, fy, sx_end, sy_end,
            fill=primary_color,
            width=w_main,
            capstyle=tk.ROUND,
            joinstyle=tk.ROUND,
        )
        _draw_arrowhead(tx, ty, ux, uy, s * 0.33, s * 0.23, primary_color)
        return

    if action in ("split_right", "split_left"):
        sign = 1.0 if action == "split_right" else -1.0
        # Y-bifurcation from bottom center
        bx, by = _p(0.50, 0.88)
        fx, fy = _p(0.50, 0.56)
        # Dimmed alternate branch
        alt_x, alt_y = _p(0.50 - sign * 0.28, 0.22)
        canvas.create_line(
            fx, fy, alt_x, alt_y,
            fill=secondary_color,
            width=w_sub,
            capstyle=tk.ROUND,
        )
        # Active branch
        tx, ty = _p(0.50 + sign * 0.30, 0.18)
        dx, dy = tx - fx, ty - fy
        ln = max(1e-3, (dx * dx + dy * dy) ** 0.5)
        ux, uy = dx / ln, dy / ln
        sx_end = tx - ux * (s * 0.18)
        sy_end = ty - uy * (s * 0.18)
        canvas.create_line(
            bx, by, fx, fy, sx_end, sy_end,
            fill=primary_color,
            width=w_main,
            capstyle=tk.ROUND,
            joinstyle=tk.ROUND,
        )
        _draw_arrowhead(tx, ty, ux, uy, s * 0.33, s * 0.23, primary_color)
        return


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


def has_relevant_highway_hud(
    frame: EngineFrame | None,
    cfg: AppConfig,
    *,
    currently_visible: bool = False,
    hysteresis_m: float = 25.0,
) -> bool:
    """Return True when a highway exit/split/straight-pass visual cue should be rendered in HUD.

    Completely decoupled from voice toggles (`highway_exit_voice_enabled`, `highway_straight_voice_enabled`).
    """
    if frame is None or not cfg.highway_exit_enabled or not cfg.highway_hud_enabled:
        return False
    tel = frame.telemetry
    if tel.status != ChannelStatus.ONLINE or tel.teleport_or_reload or tel.paused or tel.is_reversing:
        return False
    hw: HighwayExitAdvice = frame.highway_exit
    if not hw.hud_visible or hw.hud_action == "none" or hw.world_distance_m is None:
        return False
    max_d = cfg.highway_hud_show_distance_m + (hysteresis_m if currently_visible else 0.0)
    return hw.world_distance_m <= max_d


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
    - Highway exit, interchange split, and mainline straight-pass navigation within `highway_hud_show_distance_m`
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
    has_hw = has_relevant_highway_hud(
        frame,
        cfg,
        currently_visible=currently_visible,
        hysteresis_m=hysteresis_m,
    )

    if has_relevant_light or has_hw:
        return (True, now_mono)

    # Immediate clear on teleport / reload / pause / reversing when no light is active
    if tel.teleport_or_reload or tel.paused or tel.is_reversing:
        return (False, last_relevant_mono)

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
    """Format compact V2 green wave interval + direction guidance for the minimalist driving HUD."""
    gw = frame.green_wave
    if not gw.active:
        return ""
    tag = "连续绿波" if gw.scope == "ab" else "绿波"
    if gw.hud_text:
        return f"{tag} · {gw.hud_text}"
    if gw.display_min_kmh is not None and gw.display_max_kmh is not None:
        range_str = (
            f"{gw.display_min_kmh} km/h"
            if gw.display_min_kmh == gw.display_max_kmh
            else f"{gw.display_min_kmh}–{gw.display_max_kmh} km/h"
        )
        arrow = gw.direction_arrow
        if not arrow:
            arrow = {
                "accelerate": "↑",
                "hold_speed": "→",
                "decelerate": "↓",
                "decelerate_to": "↓",
            }.get(gw.action, "")
        if arrow:
            return f"{tag} · {arrow} {range_str}"
        return f"{tag} · {range_str}"
    return ""


def format_speed_ahead_distance_zh(dist_m: float | None) -> str:
    """Format along-route ahead distance as '前方 XXX 米' with smooth progressive rounding."""
    if dist_m is None:
        return ""
    d = max(0.0, float(dist_m))
    if d >= 100.0:
        val = int(round(d / 10.0) * 10)
    elif d >= 30.0:
        val = int(round(d / 5.0) * 5)
    else:
        val = max(1, int(round(d)))
    return f"前方 {val} 米"


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    s = h.lstrip("#")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def _render_speed_sign_ring_photo(
    diameter_px: int,
    bg_hex: str,
    *,
    overspeed_ring: bool = False,
) -> tk.PhotoImage:
    """Render an anti-aliased circular road speed-limit sign background (zero external deps).

    Uses 4x4 supersampling for crisp, true-circular geometry at any DPI:
    - Outer subtle dark contrast border (+ optional soft overspeed halo)
    - Continuous bold crimson-red ring (~10% of diameter)
    - Pure white circular interior
    """
    d = max(36, int(round(diameter_px)))
    pad = max(4, int(round(d * 0.11))) if overspeed_ring else max(2, int(round(d * 0.05)))
    sz = d + pad * 2
    cx = (sz - 1) / 2.0
    cy = (sz - 1) / 2.0

    r_outer = d / 2.0
    ring_thick = max(3.5, d * 0.105)
    r_inner = r_outer - ring_thick
    r_border = r_outer + max(1.0, d * 0.025)
    r_halo = r_border + (pad * 0.72 if overspeed_ring else 0.0)

    bg_r, bg_g, bg_b = _hex_to_rgb(bg_hex)
    red_r, red_g, red_b = (217, 30, 42)         # #D91E2A standard traffic-sign red
    white_r, white_g, white_b = (255, 255, 255)
    border_r, border_g, border_b = (16, 22, 30)  # subtle dark contrast rim
    halo_r, halo_g, halo_b = (255, 90, 95)       # soft silent overspeed outer ring

    img = tk.PhotoImage(width=sz, height=sz)
    rows: list[str] = []
    # 4x4 subpixel offsets
    sub = (-0.375, -0.125, 0.125, 0.375)

    for y in range(sz):
        row_colors: list[str] = []
        dy0 = y - cy
        for x in range(sz):
            dx0 = x - cx
            dist_c = (dx0 * dx0 + dy0 * dy0) ** 0.5
            # Fast interior/exterior short-circuits (keeps render < 3 ms!)
            if dist_c <= r_inner - 1.0:
                row_colors.append("#FFFFFF")
                continue
            if dist_c >= r_inner + 1.0 and dist_c <= r_outer - 1.0:
                row_colors.append("#D91E2A")
                continue
            if dist_c >= (r_halo if overspeed_ring else r_border) + 1.2:
                row_colors.append(bg_hex)
                continue

            acc_r = 0.0
            acc_g = 0.0
            acc_b = 0.0
            for sy in sub:
                dy = dy0 + sy
                for sx in sub:
                    dx = dx0 + sx
                    dist = (dx * dx + dy * dy) ** 0.5
                    if dist <= r_inner:
                        acc_r += white_r
                        acc_g += white_g
                        acc_b += white_b
                    elif dist <= r_outer:
                        acc_r += red_r
                        acc_g += red_g
                        acc_b += red_b
                    elif dist <= r_border:
                        acc_r += border_r
                        acc_g += border_g
                        acc_b += border_b
                    elif overspeed_ring and dist <= r_halo:
                        t = max(0.0, 1.0 - (dist - r_border) / max(1e-3, r_halo - r_border))
                        a = 0.65 * t
                        acc_r += halo_r * a + bg_r * (1.0 - a)
                        acc_g += halo_g * a + bg_g * (1.0 - a)
                        acc_b += halo_b * a + bg_b * (1.0 - a)
                    else:
                        acc_r += bg_r
                        acc_g += bg_g
                        acc_b += bg_b
            rr = int(round(acc_r / 16.0))
            gg = int(round(acc_g / 16.0))
            bb = int(round(acc_b / 16.0))
            row_colors.append(f"#{rr:02x}{gg:02x}{bb:02x}")
        rows.append("{" + " ".join(row_colors) + "}")
    img.put(" ".join(rows))
    return img


def draw_speed_limit_sign_on_canvas(
    canvas: tk.Canvas,
    cx: float,
    cy: float,
    diameter_px: int,
    limit_kmh: int,
    bg_hex: str,
    *,
    overspeed_ring: bool = False,
    photo_cache: dict[tuple[int, str, bool], tk.PhotoImage] | None = None,
) -> tuple[int, int]:
    """Draw a true circular speed-limit sign (red ring, white fill, bold black centered digits only).

    Automatically scales font size for 2-digit vs 3-digit limits and centers by actual glyph bbox
    so digits never touch the red ring at any DPI. Returns `(img_item_id, text_item_id)`.
    """
    d = max(36, int(round(diameter_px)))
    ckey = (d, bg_hex, bool(overspeed_ring))
    if photo_cache is not None and ckey in photo_cache:
        photo = photo_cache[ckey]
    else:
        photo = _render_speed_sign_ring_photo(d, bg_hex, overspeed_ring=overspeed_ring)
        if photo_cache is not None:
            if len(photo_cache) > 24:
                photo_cache.clear()
            photo_cache[ckey] = photo

    img_id = canvas.create_image(cx, cy, image=photo, anchor=tk.CENTER)
    num_str = str(int(limit_kmh))
    # Pixel-sized negative font ensures DPI-consistent glyph height inside the white inner circle
    inner_d = d * 0.78
    if len(num_str) >= 3:
        font_px = max(12, int(round(inner_d * 0.44)))
    elif len(num_str) == 2:
        font_px = max(14, int(round(inner_d * 0.58)))
    else:
        font_px = max(15, int(round(inner_d * 0.62)))

    txt_id = canvas.create_text(
        cx,
        cy,
        text=num_str,
        fill="#111418",
        font=("Arial", -font_px, "bold"),
        anchor=tk.CENTER,
    )
    # Fine-tune centering using actual rendered glyph bbox (compensates font ascent/descent)
    bbox = canvas.bbox(txt_id)
    if bbox is not None:
        bx1, by1, bx2, by2 = bbox
        # Shrink slightly if a wide 3-digit string still approaches the inner red ring
        max_w = inner_d * 0.86
        if (bx2 - bx1) > max_w and font_px > 11:
            scale_down = max_w / max(1.0, float(bx2 - bx1))
            font_px = max(11, int(font_px * scale_down))
            canvas.itemconfig(txt_id, font=("Arial", -font_px, "bold"))
            bbox = canvas.bbox(txt_id)
        if bbox is not None:
            bx1, by1, bx2, by2 = bbox
            gcx = (bx1 + bx2) / 2.0
            gcy = (by1 + by2) / 2.0
            canvas.move(txt_id, cx - gcx, cy - gcy)
    return (img_id, txt_id)


def draw_speed_transition_arrow(
    canvas: tk.Canvas,
    x1: float,
    x2: float,
    cy: float,
    *,
    color: str = HUD_FG_MAIN,
    stroke_px: float = 3.0,
) -> None:
    """Draw a clean horizontal right-pointing vector arrow outside the circular speed signs."""
    head_len = max(6.0, (x2 - x1) * 0.36)
    head_half_h = max(4.5, head_len * 0.68)
    shaft_end = x2 - head_len * 0.72
    canvas.create_line(x1, cy, shaft_end, cy, fill=color, width=stroke_px, capstyle=tk.ROUND)
    canvas.create_polygon(
        x2, cy,
        x2 - head_len, cy - head_half_h,
        x2 - head_len * 0.78, cy,
        x2 - head_len, cy + head_half_h,
        fill=color,
        outline="",
    )


class SpeedLimitHudOverlay:
    """Dedicated top-right translucent borderless HUD for road speed-limit signs and silent overspeed visual.

    - Strictly hidden (withdrawn, zero residual blank panel) whenever `hud_mode == "hidden"`.
    - Shares existing click-through, non-activating topmost, scale, opacity, and unlockable drag UX.
    - Ahead mode: top centered '前方 XXX 米', bottom row '[current sign] → [new sign]'.
    - Current / Overspeed mode: single circular sign in-place (with subtle red outer halo when overspeeding).
    """

    BASE_DIAMETER_PX = 56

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
        self._fade_job: str | None = None
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._last_snap: SpeedAssistSnapshot | None = None
        self._last_render_sig: tuple[object, ...] | None = None
        self._photo_cache: dict[tuple[int, str, bool], tk.PhotoImage] = {}

        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.configure(bg=HUD_BG)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", 0.0)

        self._outer = tk.Frame(
            self.win,
            bg=HUD_BG,
            highlightbackground=HUD_BORDER_IDLE,
            highlightthickness=1,
        )
        self._outer.pack(fill=tk.BOTH, expand=True)

        self._body = tk.Frame(self._outer, bg=HUD_BG)
        self._body.pack(fill=tk.BOTH, expand=True)

        self._dist_lbl = tk.Label(
            self._body,
            text="",
            bg=HUD_BG,
            fg=HUD_FG_MAIN,
            font=("Microsoft YaHei UI", 10, "bold"),
            anchor="center",
        )
        self._canvas = tk.Canvas(
            self._body,
            width=76,
            height=76,
            bg=HUD_BG,
            highlightthickness=0,
        )
        self._canvas.pack()

        self._edit_hint = tk.Label(
            self._body,
            text="限速牌 · 拖动定位",
            bg="#10273D",
            fg=HUD_CYAN,
            font=("Microsoft YaHei UI", 7),
            anchor="center",
        )

        self._bind_events()
        self.win.update_idletasks()
        apply_win32_overlay_styles(
            self.win,
            click_through=bool(self.cfg.hud_click_through),
            no_activate=True,
        )
        self.win.withdraw()

    def _s(self, px: float) -> int:
        return max(1, int(round(px * self.cfg.hud_scale)))

    def _bind_events(self) -> None:
        for w in (self.win, self._outer, self._body, self._dist_lbl, self._canvas, self._edit_hint):
            w.bind("<ButtonPress-1>", self._on_drag_start)
            w.bind("<B1-Motion>", self._on_drag_motion)
            w.bind("<ButtonRelease-1>", self._on_drag_end)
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
        self.cfg.speed_hud_x = int(nx)
        self.cfg.speed_hud_y = int(ny)
        self.win.geometry(f"+{int(nx)}+{int(ny)}")

    def _on_drag_end(self, _event: tk.Event) -> None:
        if not self._edit_mode or self._drag_origin is None:
            return
        self._drag_origin = None
        self.cfg.save()
        if self.on_config_changed:
            self.on_config_changed()

    def _on_right_click(self, _event: tk.Event) -> None:
        if self._edit_mode and self.on_edit_mode_changed:
            self.set_edit_mode(False)

    def _compute_anchor_pos(self) -> tuple[int, int]:
        self.win.update_idletasks()
        req_w = max(80, self.win.winfo_reqwidth())
        if int(self.cfg.speed_hud_x) >= 0:
            return (int(self.cfg.speed_hud_x), int(self.cfg.speed_hud_y))
        sw = max(640, self.root.winfo_screenwidth())
        x = max(20, sw - req_w - 36)
        y = max(16, int(self.cfg.speed_hud_y))
        return (x, y)

    def _reposition(self) -> None:
        x, y = self._compute_anchor_pos()
        self.win.geometry(f"+{x}+{y}")

    def activate(self, *, edit_mode: bool = False) -> None:
        self._active = True
        self.set_edit_mode(edit_mode)

    def deactivate(self) -> None:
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
        self._edit_mode = bool(enabled)
        if not self.win.winfo_exists():
            return
        if self._edit_mode and self.cfg.speed_assist_enabled:
            self._outer.config(highlightbackground=HUD_BORDER_EDIT, highlightthickness=2)
            self._edit_hint.pack(fill=tk.X, pady=(self._s(3), 0))
            apply_win32_overlay_styles(self.win, click_through=False, no_activate=False)
            self.render_snapshot(
                self._last_snap
                if (self._last_snap is not None and self._last_snap.hud_mode != "hidden")
                else SpeedAssistSnapshot(
                    enabled=True,
                    road_notice_enabled=True,
                    hud_mode="ahead",
                    hud_primary_limit_kmh=80,
                    hud_ahead_limit_kmh=60,
                    hud_ahead_distance_m=300.0,
                )
            )
            self._set_target_visible(True)
        else:
            self._outer.config(highlightbackground=HUD_BORDER_IDLE, highlightthickness=1)
            self._edit_hint.pack_forget()
            apply_win32_overlay_styles(
                self.win,
                click_through=bool(self.cfg.hud_click_through),
                no_activate=True,
            )
            if self._active and self._last_snap is not None:
                self.update_snapshot(self._last_snap)
            else:
                self._set_target_visible(False)

    def apply_settings(self) -> None:
        if not self.win.winfo_exists():
            return
        self._last_render_sig = None
        self._photo_cache.clear()
        if not self._edit_mode:
            apply_win32_overlay_styles(
                self.win,
                click_through=bool(self.cfg.hud_click_through),
                no_activate=True,
            )
        if self._last_snap is not None and self._last_snap.hud_mode != "hidden":
            self.render_snapshot(self._last_snap)
        if self._target_visible and self._window_mapped:
            self._current_alpha = float(self.cfg.hud_opacity)
            self.win.attributes("-alpha", self._current_alpha)

    def reset_position(self) -> None:
        self.cfg.speed_hud_x = -1
        self.cfg.speed_hud_y = 40
        self._reposition()

    def render_snapshot(self, sa: SpeedAssistSnapshot) -> None:
        """Render the circular speed-limit HUD synchronously (also used for offline preview captures)."""
        mode = sa.hud_mode
        if mode == "hidden" or sa.hud_primary_limit_kmh is None:
            self._dist_lbl.pack_forget()
            self._canvas.delete("all")
            self._last_render_sig = ("hidden",)
            return

        d_px = self._s(self.BASE_DIAMETER_PX)
        pad_x = self._s(10)
        pad_y = self._s(8)
        self._body.pack_configure(padx=pad_x, pady=pad_y)
        self._dist_lbl.config(font=("Microsoft YaHei UI", max(9, int(round(10 * self.cfg.hud_scale))), "bold"))

        dist_text = format_speed_ahead_distance_zh(sa.hud_ahead_distance_m) if mode == "ahead" else ""
        sig = (
            mode,
            int(sa.hud_primary_limit_kmh),
            int(sa.hud_ahead_limit_kmh) if sa.hud_ahead_limit_kmh is not None else None,
            dist_text,
            bool(sa.hud_overspeed_emphasis),
            d_px,
        )
        if sig == self._last_render_sig:
            return
        self._last_render_sig = sig

        self._canvas.delete("all")
        sign_margin = max(6, int(round(d_px * 0.14)))

        if mode == "ahead" and sa.hud_ahead_limit_kmh is not None:
            self._dist_lbl.config(text=dist_text, fg=HUD_FG_MAIN)
            self._dist_lbl.pack(side=tk.TOP, fill=tk.X, pady=(0, self._s(4)))
            self._canvas.pack_forget()
            self._canvas.pack(side=tk.TOP)

            arrow_gap = max(24, int(round(d_px * 0.56)))
            cw = d_px * 2 + arrow_gap + sign_margin * 2
            ch = d_px + sign_margin * 2
            self._canvas.config(width=cw, height=ch, bg=HUD_BG)

            cy = ch / 2.0
            cx1 = sign_margin + d_px / 2.0
            cx2 = cw - sign_margin - d_px / 2.0
            draw_speed_limit_sign_on_canvas(
                self._canvas,
                cx1,
                cy,
                d_px,
                int(sa.hud_primary_limit_kmh),
                HUD_BG,
                overspeed_ring=bool(sa.hud_overspeed_emphasis),
                photo_cache=self._photo_cache,
            )
            ax1 = cx1 + d_px / 2.0 + max(5.0, d_px * 0.10)
            ax2 = cx2 - d_px / 2.0 - max(5.0, d_px * 0.10)
            draw_speed_transition_arrow(
                self._canvas,
                ax1,
                ax2,
                cy,
                color=HUD_FG_MAIN,
                stroke_px=max(2.2, d_px * 0.055),
            )
            draw_speed_limit_sign_on_canvas(
                self._canvas,
                cx2,
                cy,
                d_px,
                int(sa.hud_ahead_limit_kmh),
                HUD_BG,
                overspeed_ring=False,
                photo_cache=self._photo_cache,
            )
            if not self._edit_mode:
                self._outer.config(highlightbackground=HUD_AMBER if sa.hud_overspeed_emphasis else HUD_BORDER_IDLE)
        else:
            # Single sign in-place (entry / raise / overspeed)
            self._dist_lbl.pack_forget()
            self._canvas.pack_forget()
            self._canvas.pack(side=tk.TOP)

            cw = d_px + sign_margin * 2
            ch = d_px + sign_margin * 2
            self._canvas.config(width=cw, height=ch, bg=HUD_BG)
            draw_speed_limit_sign_on_canvas(
                self._canvas,
                cw / 2.0,
                ch / 2.0,
                d_px,
                int(sa.hud_primary_limit_kmh),
                HUD_BG,
                overspeed_ring=(mode == "overspeed" or bool(sa.hud_overspeed_emphasis)),
                photo_cache=self._photo_cache,
            )
            if not self._edit_mode:
                self._outer.config(highlightbackground=HUD_RED if mode == "overspeed" else HUD_BORDER_IDLE)

        if self._edit_mode and self.cfg.speed_assist_enabled:
            self._edit_hint.pack_forget()
            self._edit_hint.pack(side=tk.TOP, fill=tk.X, pady=(self._s(3), 0))

        self._reposition()

    def update_snapshot(self, sa: SpeedAssistSnapshot) -> None:
        self._last_snap = sa
        if not self._active or not self.win.winfo_exists():
            return
        if self._edit_mode and self.cfg.speed_assist_enabled:
            if sa.hud_mode != "hidden":
                self.render_snapshot(sa)
            self._set_target_visible(True)
            return

        visible = bool(sa.enabled and sa.hud_mode != "hidden" and sa.hud_primary_limit_kmh is not None)
        if visible:
            self.render_snapshot(sa)
        self._set_target_visible(visible)

    def _set_target_visible(self, visible: bool) -> None:
        self._target_visible = visible
        target_alpha = float(self.cfg.hud_opacity) if visible else 0.0
        if visible and not self._window_mapped:
            self._reposition()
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
            step = max(0.10, target / 6.0)
            self._current_alpha = min(target, self._current_alpha + step)
        else:
            step = max(0.08, float(self.cfg.hud_opacity) / 8.0)
            self._current_alpha = max(0.0, self._current_alpha - step)

        self.win.attributes("-alpha", round(self._current_alpha, 3))
        if self._current_alpha <= 0.01 and target == 0.0:
            self.win.withdraw()
            self._window_mapped = False
            return
        if abs(self._current_alpha - target) > 0.015:
            self._fade_job = self.root.after(33, self._step_fade)

    def destroy(self) -> None:
        self.deactivate()
        if self.win.winfo_exists():
            self.win.destroy()


def _booth_photo(size: int) -> tk.PhotoImage:
    """RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only. Supersampled booth and striped barrier."""
    bg, roof, body, stripe = map(_hex_to_rgb, (HUD_BG, HUD_CYAN, HUD_FG_MAIN, HUD_AMBER))

    def color(x, y):
        if 3 <= y < 8 and 3 - (y - 3) * .4 <= x <= 20 + (y - 3) * .4:
            return roof
        if 4 <= x < 19 and 9 <= y < 28:
            if 6 <= x < 17 and 11 <= y < 18:
                return bg
            return body
        if 20 <= x < 31 and 15 <= y < 18:
            return stripe if int((x + y) / 3) % 2 else body
        if 21 <= x < 24 and 18 <= y < 28:
            return stripe
        if 1 <= x < 31 and 28 <= y < 30:
            return roof
        return bg

    image = tk.PhotoImage(width=size, height=size)
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            pixels = [color((x + dx) * 32 / size, (y + dy) * 32 / size)
                      for dx in (.125, .375, .625, .875) for dy in (.125, .375, .625, .875)]
            row.append("#%02x%02x%02x" % tuple(sum(channel) // 16 for channel in zip(*pixels)))
        rows.append("{" + " ".join(row) + "}")
    image.put(" ".join(rows))
    return image


class TollHudOverlay:
    def __init__(self, speed, presented):
        self.speed = speed
        self.presented = presented
        self.token = None
        self.scale = None
        self.win = tk.Toplevel(speed.root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=HUD_BG, highlightbackground=HUD_BORDER_IDLE, highlightthickness=1)
        self.icon = tk.Label(self.win, bg=HUD_BG, bd=0)
        self.icon.grid(row=0, column=0, rowspan=2)
        self.name = tk.Label(self.win, text="收费站", fg=HUD_CYAN, bg=HUD_BG, anchor="w")
        self.name.grid(row=0, column=1, sticky="sw")
        self.distance = tk.Label(self.win, fg=HUD_FG_MAIN, bg=HUD_BG, anchor="w")
        self.distance.grid(row=1, column=1, sticky="nw")

    def hide(self):
        if self.token is not None:
            self.win.withdraw()
            if self.presented:
                self.presented(self.token, False)
            self.token = None

    def update(self, advice):
        speed = self.speed
        cfg = speed.cfg
        if not cfg.toll_enabled or not advice.show or advice.distance_m is None:
            self.hide()
            return
        if self.scale != cfg.hud_scale:
            self.scale = cfg.hud_scale
            self.photo = _booth_photo(speed._s(37))
            self.icon.config(image=self.photo, padx=0)
            self.icon.grid_configure(padx=speed._s(9), pady=speed._s(9))
            self.name.config(font=("Microsoft YaHei UI", -speed._s(14), "bold"))
            self.distance.config(font=("Microsoft YaHei UI", -speed._s(17), "bold"), width=6)
            self.distance.grid_configure(padx=(0, speed._s(7)))
        self.distance.config(text=f"{max(1, round(advice.distance_m))} 米")
        self.win.update_idletasks()
        width, height = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        screen = speed.root.winfo_screenwidth()
        if speed._window_mapped:
            right = speed.win.winfo_rootx() - speed._s(10)
            y = speed.win.winfo_rooty()
        else:
            right = screen - 36 if cfg.speed_hud_x < 0 else cfg.speed_hud_x + speed._s(80)
            y = cfg.speed_hud_y
        x = min(screen - 4, right) - width
        screen_height = speed.root.winfo_screenheight()
        if x < 0 or height > screen_height:
            self.hide()
            return
        # A dragged speed window may straddle the top or bottom edge. Keep
        # the toll icon visible without writing back to the speed HUD settings.
        y = min(max(0, y), screen_height - height)
        self.win.geometry(f"+{x}+{y}")
        self.win.attributes("-alpha", cfg.hud_opacity)
        if self.token != advice.token:
            self.token = advice.token
            self.win.update_idletasks()
            show_win32_no_activate(self.win)
            apply_win32_overlay_styles(self.win, click_through=cfg.hud_click_through, no_activate=True)
            self.win.update_idletasks()
            if not self.win.winfo_viewable() or (self.presented and not self.presented(self.token, True)):
                self.hide()


class DrivingHudOverlay:
    """Borderless, translucent, click-through minimalist HUD for in-game driving."""

    def __init__(
        self,
        root: tk.Tk,
        cfg: AppConfig,
        *,
        on_toll_presented: Callable[[int, bool], bool] | None = None,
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
        self._system_notice = ("", HUD_AMBER)
        self._toll_ready_until = 0.0
        self._notice_text: str = ""
        self._notice_color: str = HUD_AMBER
        self._last_hw_arrow_sig: tuple[str, int, str] | None = None
        self._last_hw_next_arrow_sig: tuple[str, int, str] | None = None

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

        # Independent top-right speed-limit sign overlay (zero overlap with TL/Highway HUD!)
        self.speed_hud = SpeedLimitHudOverlay(
            root,
            cfg,
            on_config_changed=on_config_changed,
            on_open_settings=on_open_settings,
            on_edit_mode_changed=on_edit_mode_changed,
        )

        self.toll_hud = TollHudOverlay(self.speed_hud, on_toll_presented)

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

        # Left 3px Rhodes tactical accent bar colored by active primary state
        self._accent_bar = tk.Frame(self._outer, bg=HUD_CYAN, width=3)
        self._accent_bar.pack(side=tk.LEFT, fill=tk.Y)

        self._body = tk.Frame(self._outer, bg=HUD_BG)
        self._body.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # --- Traffic Light Section Container (hidden when ONLY highway nav is active) ---
        self._tl_section = tk.Frame(self._body, bg=HUD_BG)

        self._row1 = tk.Frame(self._tl_section, bg=HUD_BG)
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
        self._gw_row = tk.Frame(self._tl_section, bg=HUD_BG_GW)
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
        self._next_row = tk.Frame(self._tl_section, bg=HUD_BG_NEXT)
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

        # Subtle divider shown ONLY when BOTH traffic light and highway nav are visible simultaneously
        self._section_divider = tk.Frame(self._body, bg=HUD_DIVIDER, height=1)

        # --- Highway Navigation Section Container (packed ONLY when highway event active; 0 footprint otherwise) ---
        self._hw_section = tk.Frame(self._body, bg=HUD_BG)

        self._hw_main_row = tk.Frame(self._hw_section, bg=HUD_BG)
        self._hw_main_row.pack(fill=tk.X)

        self._hw_arrow_canvas = tk.Canvas(
            self._hw_main_row,
            width=30,
            height=30,
            bg=HUD_BG,
            highlightthickness=0,
        )
        self._hw_arrow_canvas.pack(side=tk.LEFT)

        self._hw_title_lbl = tk.Label(
            self._hw_main_row,
            text="驶离高速",
            bg=HUD_BG,
            fg=HUD_FG_MAIN,
            font=("Microsoft YaHei UI", 12, "bold"),
            anchor="w",
        )
        self._hw_title_lbl.pack(side=tk.LEFT)

        self._hw_dist_lbl = tk.Label(
            self._hw_main_row,
            text="680 m",
            bg=HUD_BG,
            fg=HUD_CYAN,
            font=("Consolas", 15, "bold"),
            anchor="e",
        )
        self._hw_dist_lbl.pack(side=tk.RIGHT)

        # Secondary consecutive-exit preview strip (packed ONLY when consecutive next exit/split exists)
        self._hw_next_row = tk.Frame(self._hw_section, bg=HUD_BG_NEXT)
        self._hw_next_prefix_lbl = tk.Label(
            self._hw_next_row,
            text="随后",
            bg=HUD_BG_NEXT,
            fg=HUD_FG_SUB,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._hw_next_prefix_lbl.pack(side=tk.LEFT)

        self._hw_next_arrow_canvas = tk.Canvas(
            self._hw_next_row,
            width=16,
            height=16,
            bg=HUD_BG_NEXT,
            highlightthickness=0,
        )
        self._hw_next_arrow_canvas.pack(side=tk.LEFT)

        self._hw_next_title_lbl = tk.Label(
            self._hw_next_row,
            text="驶离高速",
            bg=HUD_BG_NEXT,
            fg=HUD_FG_MAIN,
            font=("Microsoft YaHei UI", 8, "bold"),
            anchor="w",
        )
        self._hw_next_title_lbl.pack(side=tk.LEFT)

        self._hw_next_dist_lbl = tk.Label(
            self._hw_next_row,
            text="700 m",
            bg=HUD_BG_NEXT,
            fg=HUD_CYAN,
            font=("Consolas", 9, "bold"),
            anchor="e",
        )
        self._hw_next_dist_lbl.pack(side=tk.RIGHT)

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
        self._body.pack_configure(padx=self._s(10), pady=self._s(6))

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

        # Highway vector navigation scaling
        hw_sz = self._s(30)
        self._hw_arrow_canvas.config(width=hw_sz, height=hw_sz)
        self._hw_arrow_canvas.pack_configure(padx=(0, self._s(8)))
        self._hw_title_lbl.config(font=("Microsoft YaHei UI", max(9, int(round(12 * sc))), "bold"))
        self._hw_dist_lbl.config(font=("Consolas", max(11, int(round(15 * sc))), "bold"))
        self._hw_dist_lbl.pack_configure(padx=(self._s(16), 0))

        hn_sz = self._s(16)
        self._hw_next_prefix_lbl.config(
            font=("Microsoft YaHei UI", max(7, int(round(8 * sc))), "bold"),
            padx=self._s(5),
            pady=self._s(2),
        )
        self._hw_next_arrow_canvas.config(width=hn_sz, height=hn_sz)
        self._hw_next_arrow_canvas.pack_configure(padx=(0, self._s(4)))
        self._hw_next_title_lbl.config(
            font=("Microsoft YaHei UI", max(7, int(round(8 * sc))), "bold"),
            pady=self._s(2),
        )
        self._hw_next_dist_lbl.config(
            font=("Consolas", max(8, int(round(9 * sc))), "bold"),
            padx=self._s(6),
            pady=self._s(2),
        )
        self._last_hw_arrow_sig = None
        self._last_hw_next_arrow_sig = None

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
            self._tl_section,
            self._row1,
            self._lamp_canvas,
            self._time_lbl,
            self._dir_dist_lbl,
            self._gw_row,
            self._gw_lbl,
            self._next_row,
            self._next_dot_lbl,
            self._next_info_lbl,
            self._section_divider,
            self._hw_section,
            self._hw_main_row,
            self._hw_arrow_canvas,
            self._hw_title_lbl,
            self._hw_dist_lbl,
            self._hw_next_row,
            self._hw_next_prefix_lbl,
            self._hw_next_arrow_canvas,
            self._hw_next_title_lbl,
            self._hw_next_dist_lbl,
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
            if self._last_frame is not None:
                self._render_frame_content(self._last_frame)
            elif self._edit_mode:
                self._render_sample_preview()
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
        self.speed_hud.activate(edit_mode=edit_mode)

    def deactivate(self) -> None:
        """Completely disable and hide driving HUD overlay."""
        self.toll_hud.hide()
        self.speed_hud.deactivate()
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
        self.speed_hud.set_edit_mode(self._edit_mode)

    def apply_settings(self) -> None:
        """Apply updated scale, opacity, position, and click-through config live."""
        self.speed_hud.apply_settings()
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
        self.speed_hud.reset_position()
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
            step = max(0.08, target / 7.0)
            self._current_alpha = min(target, self._current_alpha + step)
        else:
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
        self._system_notice = (text.strip(), accent_color)
        self._notice_text, self._notice_color = self._system_notice
        if not self.win.winfo_exists():
            return
        if self._notice_text:
            self._notice_lbl.config(text=self._notice_text, fg=self._notice_color)
        else:
            self._notice_lbl.pack_forget()
        if self._active and self._last_frame is not None:
            self._render_frame_content(self._last_frame)

    def _sync_toll_notice(self, frame: EngineFrame, now_mono: float) -> None:
        state = frame.toll.index_state if self.cfg.toll_enabled and not self.cfg.map_compat_mode else ""
        if state != "ready":
            self._toll_ready_until = 0.0
        elif self._last_frame and self._last_frame.toll.index_state in ("checking", "building"):
            self._toll_ready_until = now_mono + 3.0

        # The main map's notices own the strip until their own expiry.
        self._notice_text, self._notice_color = self._system_notice
        if self._notice_text:
            return
        if state in TOLL_INDEX_NOTICES:
            self._notice_text, self._notice_color = TOLL_INDEX_NOTICES[state]
        elif state == "waiting" and frame.toll.reason in ("waiting", "environment_pending"):
            self._notice_text = "收费站提醒等待地图加载"
        elif now_mono < self._toll_ready_until:
            self._notice_text, self._notice_color = "收费站数据已就绪", HUD_CYAN

    def update_frame(self, frame: EngineFrame, now_mono: float) -> None:
        self._sync_toll_notice(frame, now_mono)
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
        self.speed_hud.update_snapshot(frame.speed_assist)
        if now_mono - frame.timestamp_mono > 0.3:
            self.toll_hud.hide()
        else:
            self.toll_hud.update(frame.toll)

    def render_frame_for_preview(self, frame: EngineFrame) -> None:
        """Render a frame synchronously (used for automated verification & HUD rendering captures)."""
        self._last_frame = frame
        self._render_frame_content(frame)
        self.speed_hud.render_snapshot(frame.speed_assist)
        self.win.update_idletasks()

    def _render_current(self) -> None:
        if self._last_frame is not None and (
            self._last_frame.preview.current.available
            or is_gray_advance_preview_slot(self._last_frame.preview.current, self._last_frame.preview.route_mode)
            or has_relevant_highway_hud(self._last_frame, self.cfg, currently_visible=True)
            or bool(self._notice_text)
        ):
            self._render_frame_content(self._last_frame)
        else:
            self._render_sample_preview()

    def _render_highway_block(
        self,
        *,
        action: str,
        title: str,
        dist_m: float,
        next_visible: bool = False,
        next_action: str = "none",
        next_title: str = "",
        next_dist_m: float | None = None,
    ) -> tuple[str, str]:
        """Configure highway navigation widgets & vector arrows; returns `(accent_color, border_color)`."""
        is_straight = action in ("straight", "keep_left", "keep_right")
        near_thresh = 200.0 if is_straight else 300.0
        very_near = (not is_straight) and dist_m <= 150.0
        approaching = dist_m <= near_thresh

        if is_straight:
            arrow_col = HUD_FG_GW if approaching else HUD_STRAIGHT
            dist_col = "#FFFFFF" if approaching else HUD_FG_MAIN
            title_col = HUD_FG_MAIN
            row_bg = HUD_BG
            accent_col = arrow_col
            border_col = HUD_BORDER_GW if approaching else HUD_BORDER_IDLE
        else:
            if very_near:
                arrow_col = HUD_AMBER_HI
                dist_col = HUD_AMBER_HI
                title_col = "#FFFFFF"
                row_bg = HUD_BG_HW_NEAR
                accent_col = HUD_AMBER
                border_col = HUD_BORDER_HW_NEAR
            elif approaching:
                arrow_col = HUD_AMBER
                dist_col = HUD_AMBER_HI
                title_col = HUD_FG_MAIN
                row_bg = HUD_BG_HW_NEAR
                accent_col = HUD_AMBER
                border_col = HUD_BORDER_HW_NEAR
            else:
                arrow_col = HUD_CYAN
                dist_col = HUD_FG_MAIN
                title_col = HUD_FG_MAIN
                row_bg = HUD_BG
                accent_col = HUD_CYAN
                border_col = HUD_BORDER_IDLE

        self._hw_main_row.config(bg=row_bg)
        self._hw_arrow_canvas.config(bg=row_bg)
        self._hw_title_lbl.config(text=title, bg=row_bg, fg=title_col)
        self._hw_dist_lbl.config(text=format_highway_distance_m(dist_m), bg=row_bg, fg=dist_col)

        hw_sz = self._s(30)
        sig = (action, hw_sz, arrow_col)
        if sig != self._last_hw_arrow_sig:
            draw_highway_vector_arrow(
                self._hw_arrow_canvas,
                action,
                hw_sz,
                arrow_col,
                stroke_scale=1.12 if approaching else 1.0,
            )
            self._last_hw_arrow_sig = sig

        if next_visible and next_action != "none" and next_dist_m is not None:
            next_col = HUD_AMBER if next_dist_m <= 350.0 else HUD_CYAN
            self._hw_next_title_lbl.config(text=next_title)
            self._hw_next_dist_lbl.config(text=format_highway_distance_m(next_dist_m), fg=next_col)
            hn_sz = self._s(16)
            nsig = (next_action, hn_sz, next_col)
            if nsig != self._last_hw_next_arrow_sig:
                draw_highway_vector_arrow(self._hw_next_arrow_canvas, next_action, hn_sz, next_col)
                self._last_hw_next_arrow_sig = nsig
            self._hw_next_row.pack(fill=tk.X, pady=(self._s(4), 0))
        else:
            self._hw_next_row.pack_forget()

        return (accent_col, border_col)

    def _render_sample_preview(self) -> None:
        """Clean preview layout shown ONLY when user unlocks HUD position while offline/no event."""
        self._tl_section.pack_forget()
        self._section_divider.pack_forget()
        self._hw_section.pack_forget()

        self._accent_bar.config(bg=HUD_RED)
        self._lamp_canvas.itemconfig(self._lamp_dot, fill=HUD_RED)
        self._lamp_canvas.itemconfig(self._lamp_halo, outline=HUD_RED)
        self._time_lbl.config(text="18s", fg=HUD_RED)
        self._dir_dist_lbl.config(text="↑ 直行 · 180m", fg=HUD_FG_MAIN)
        self._gw_row.config(bg=HUD_BG_GW)
        self._gw_lbl.config(text="绿波 · → 40–48 km/h", bg=HUD_BG_GW, fg=HUD_FG_GW)
        self._gw_row.pack(fill=tk.X, pady=(self._s(4), 0))
        self._next_dot_lbl.config(fg=HUD_GREEN)
        self._next_info_lbl.config(text="下路口 12s · ↑ 360m")
        self._next_row.pack(fill=tk.X, pady=(self._s(3), 0))
        self._tl_section.pack(fill=tk.X)

        if self.cfg.highway_exit_enabled and self.cfg.highway_hud_enabled:
            self._section_divider.pack(fill=tk.X, pady=self._s(4))
            self._render_highway_block(
                action="exit_right",
                title="驶离高速",
                dist_m=680.0,
            )
            self._hw_section.pack(fill=tk.X)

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
        max_tl_d = self.cfg.hud_show_distance_m + 25.0
        tl_in_range = slot_a.distance_m is None or slot_a.distance_m <= max_tl_d
        multi_phase = is_multi_phase_preview_slot(slot_a)
        gray_advance = is_gray_advance_preview_slot(slot_a, fr.preview.route_mode)
        live_single = slot_a.available and slot_a.state is not None and slot_a.state != TrafficLightState.OFF
        show_tl = bool(
            fr.telemetry.status == ChannelStatus.ONLINE
            and not fr.telemetry.teleport_or_reload
            and tl_in_range
            and (live_single or multi_phase or gray_advance)
        )
        show_hw = has_relevant_highway_hud(fr, self.cfg, currently_visible=self._target_visible)

        self._tl_section.pack_forget()
        self._section_divider.pack_forget()
        self._hw_section.pack_forget()

        if not show_tl and not show_hw:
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
                self._tl_section.pack(fill=tk.X)
                if not self._edit_mode:
                    self._outer.config(highlightbackground=HUD_BORDER_IDLE)
                self._sync_notice_and_hint_packing()
            return

        accent_col = HUD_CYAN
        border_col = HUD_BORDER_IDLE

        # 1. Traffic-light section (packed ONLY when relevant)
        if show_tl:
            arrow = _direction_arrow(slot_a.direction_label)
            dshort = _direction_short(slot_a.direction_label)
            dist_txt = f"{int(round(slot_a.distance_m))}m" if slot_a.distance_m is not None else ""
            parts = [p for p in (f"{arrow} {dshort}".strip() if dshort else arrow, dist_txt) if p and p != "·"]

            if gray_advance:
                accent_col = HUD_MUTED
                self._lamp_canvas.itemconfig(self._lamp_dot, fill=HUD_MUTED)
                self._lamp_canvas.itemconfig(self._lamp_halo, outline=HUD_MUTED)
                self._time_lbl.config(text="预告", fg=HUD_FG_SUB)
                self._dir_dist_lbl.config(text=" · ".join(parts) if parts else "前方信号灯", fg=HUD_FG_SUB)
                self._gw_row.pack_forget()
            elif multi_phase:
                accent_col = HUD_MUTED
                self._lamp_canvas.itemconfig(self._lamp_dot, fill=HUD_MUTED)
                self._lamp_canvas.itemconfig(self._lamp_halo, outline=HUD_CYAN)
                self._time_lbl.config(text="分灯", fg=HUD_FG_MAIN)
                mp_header = " · ".join(parts) if parts else "前方多相位"
                self._dir_dist_lbl.config(text=mp_header, fg=HUD_FG_SUB)
                self._gw_row.config(bg=HUD_BG_NEXT)
                self._gw_lbl.config(text=format_minimal_multiphase(slot_a), bg=HUD_BG_NEXT, fg=HUD_FG_SUB)
                self._gw_row.pack(fill=tk.X, pady=(self._s(4), 0))
            else:
                color_a = _hud_state_color(slot_a.state)
                accent_col = color_a
                self._lamp_canvas.itemconfig(self._lamp_dot, fill=color_a)
                self._lamp_canvas.itemconfig(self._lamp_halo, outline=color_a)

                cd_text = format_minimal_countdown(slot_a)
                self._time_lbl.config(text=cd_text, fg=color_a if slot_a.state != TrafficLightState.OFF else HUD_FG_MAIN)
                self._dir_dist_lbl.config(text=" · ".join(parts) if parts else "前方路口", fg=HUD_FG_MAIN)

                gw_txt = format_minimal_greenwave(fr)
                if gw_txt:
                    self._gw_row.config(bg=HUD_BG_GW)
                    self._gw_lbl.config(text=gw_txt, bg=HUD_BG_GW, fg=HUD_FG_GW)
                    self._gw_row.pack(fill=tk.X, pady=(self._s(4), 0))
                    border_col = HUD_BORDER_GW
                else:
                    self._gw_row.pack_forget()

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

            self._tl_section.pack(fill=tk.X)

        # 2. Divider ONLY when BOTH traffic light and highway nav are visible simultaneously
        if show_tl and show_hw:
            self._section_divider.pack(fill=tk.X, pady=self._s(4))

        # 3. Highway Navigation section (packed ONLY when relevant; zero footprint otherwise!)
        if show_hw:
            hw = fr.highway_exit
            hw_accent, hw_border = self._render_highway_block(
                action=hw.hud_action,
                title=hw.hud_title,
                dist_m=float(hw.world_distance_m or 0.0),
                next_visible=hw.next_hud_visible,
                next_action=hw.next_hud_action,
                next_title=hw.next_hud_title,
                next_dist_m=hw.next_world_distance_m,
            )
            self._hw_section.pack(fill=tk.X)
            if not show_tl:
                accent_col = hw_accent
                border_col = hw_border

        self._accent_bar.config(bg=accent_col)
        if not self._edit_mode:
            self._outer.config(highlightbackground=border_col)

        self._sync_notice_and_hint_packing()

    def destroy(self) -> None:
        self.deactivate()
        self.toll_hud.win.destroy()
        self.speed_hud.destroy()
        if self.win.winfo_exists():
            self.win.destroy()
