"""Green Wave V2 speed-interval advisory engine & stateful continuity controller.

Design guarantees (RHODES-NAV Green Wave V2):
- Pure advisory: never controls throttle, brake, or cruise control.
- Rejects slow crawl trajectories (respects speed-limit floor & locked reference-speed drop cap)
  while permitting gentle, kinematically verified acceleration or deceleration.
- Models full 1D kinematics in m/s (reaction delay + smooth accel/decel + cruise) against both
  nearest/farthest stop-line bounds AND both immediate (`r = 0`) and delayed (`r = r_eff`) driver
  response endpoints, guaranteeing the entire displayed integer interval is continuously reachable
  without crossing infeasible gaps or splicing distinct green cycles.
- Completely decoupled from voice-pack tiers or number stitching: voice capabilities never alter
  mathematical intervals or HUD display.
- Intersection A first; intersection B is an additive bonus only when the same trajectory passes
  both without noticeably increasing driver workload, falling back to A on the same frame without
  clearing the HUD card.
- Voice emits action-only cues (`hold_speed`, `greenwave_accelerate`, `greenwave_decelerate`),
  at most once per passing opportunity, with parallel display (0.5s) and voice (2.0s) confirmation.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

from .config import AppConfig
from .models import (
    DirectionHint,
    GreenWaveAdvice,
    PreviewSlot,
    PreviewState,
    RouteSnapshot,
    TelemetrySnapshot,
    TrafficLightState,
)


@dataclass(frozen=True)
class GreenWindow:
    start_sec: float  # >= 0.0 (already margin-adjusted)
    end_sec: float  # > start_sec
    window_id: str  # "cur" | "next"
    is_current_green: bool = False
    raw_end_sec: float | None = None  # unadjusted end time relative to now (continuous across next -> cur)
    green_duration_sec: float | None = None


@dataclass(frozen=True)
class SpeedInterval:
    lo_kmh: float
    hi_kmh: float
    window_a: GreenWindow
    window_b: GreenWindow | None = None
    display_lo: int | None = None
    display_hi: int | None = None


def compute_uniform_speed_interval(
    *,
    distance_m: float,
    distance_error_m: float,
    window: GreenWindow,
    min_speed_kmh: float,
    max_speed_kmh: float,
) -> tuple[float, float] | None:
    """Compute uniform-speed reference interval `[v_min, v_max]` (km/h) for `distance_m +/- err` in `window`."""
    if distance_m <= 0.0 or window.end_sec <= 0.0 or window.end_sec <= window.start_sec:
        return None
    err = max(0.0, distance_error_m)
    if err >= distance_m:
        return None
    if max_speed_kmh <= 0.0 or min_speed_kmh > max_speed_kmh:
        return None

    v_lo = 3.6 * (distance_m + err) / window.end_sec
    if window.start_sec <= 0.0:
        v_hi = max_speed_kmh
    else:
        v_hi = 3.6 * (distance_m - err) / window.start_sec

    lo = max(v_lo, min_speed_kmh)
    hi = min(v_hi, max_speed_kmh)
    if lo > hi + 1e-9:
        return None
    return (round(lo, 4), round(hi, 4))


def intersect_speed_intervals(
    intervals_a: Sequence[SpeedInterval],
    intervals_b: Sequence[SpeedInterval],
) -> list[SpeedInterval]:
    """Pairwise intersect disjoint speed intervals for A and B without ever merging gaps."""
    out: list[SpeedInterval] = []
    for ia in intervals_a:
        for ib in intervals_b:
            lo = max(ia.lo_kmh, ib.lo_kmh)
            hi = min(ia.hi_kmh, ib.hi_kmh)
            if lo <= hi + 1e-9:
                out.append(
                    SpeedInterval(
                        lo_kmh=round(lo, 4),
                        hi_kmh=round(hi, 4),
                        window_a=ia.window_a,
                        window_b=ib.window_a,
                    )
                )
    out.sort(key=lambda iv: (iv.lo_kmh, iv.hi_kmh))
    return out


def compute_comfort_speed_bounds(
    *,
    speed_limit_kmh: float,
    current_speed_kmh: float,
    reference_speed_kmh: float | None = None,
    min_speed_kmh: float = 20.0,
    min_speed_limit_ratio: float = 0.70,
    max_drop_ratio: float = 0.20,
    max_drop_kmh: float = 10.0,
    max_boost_kmh: float = 10.0,
) -> tuple[float | None, float | None, str]:
    """Compute comfort-constrained target speed bounds `[u_floor, u_ceil]` in km/h.

    - Minimum suggested speed >= `max(min_speed_kmh, speed_limit_kmh * min_speed_limit_ratio)`
    - Maximum drop from locked reference speed <= `min(ref_speed * max_drop_ratio, max_drop_kmh)`
    - Maximum boost from current speed <= `max_boost_kmh` and never above `speed_limit_kmh`
    - If a speed-limit drop conflicts with the drop-floor (new limit < drop_floor), revoke cleanly.
    """
    if speed_limit_kmh <= 0.1 or not math.isfinite(speed_limit_kmh):
        return (None, None, "speed_limit_unknown")

    v_cur = max(0.0, current_speed_kmh)
    v_ref = v_cur if reference_speed_kmh is None else max(0.0, reference_speed_kmh)

    v_min_limit = max(min_speed_kmh, speed_limit_kmh * min_speed_limit_ratio)
    allowed_drop = min(v_ref * max_drop_ratio, max_drop_kmh)
    v_min_drop = v_ref - allowed_drop

    # If road speed limit drops below our locked reference drop floor, revoke so normal braking takes priority.
    if speed_limit_kmh < v_min_drop - 1e-6:
        return (None, None, "speed_limit_drop_conflict")

    u_floor = max(v_min_limit, v_min_drop)
    u_ceil = min(speed_limit_kmh, v_cur + max_boost_kmh)

    if u_floor > u_ceil + 1e-6:
        if v_cur + max_boost_kmh < u_floor - 1e-6:
            return (None, None, "too_slow_for_comfort_boost")
        return (None, None, "comfort_bounds_empty")

    return (round(u_floor, 4), round(u_ceil, 4), "ok")


def arrival_times_1d(
    *,
    distance_m: float,
    distance_error_m: float,
    v0_mps: float,
    u_mps: float,
    reaction_sec: float,
    comfort_accel_mps2: float,
    comfort_decel_mps2: float,
) -> tuple[float, float] | None:
    """Compute `(T(D_near), T(D_far))` in seconds for a 1D reaction + constant-rate speed-change trajectory.

    Returns `None` if target speed is non-positive or speed adjustment cannot finish before `D_near`.
    """
    if distance_m <= 0.0 or u_mps <= 0.1:
        return None
    err = max(0.0, distance_error_m)
    if err >= distance_m:
        return None

    d_near = distance_m - err
    d_far = distance_m + err
    r = max(0.0, reaction_sec)

    if abs(u_mps - v0_mps) <= 1e-6:
        return (d_near / u_mps, d_far / u_mps)

    k = comfort_accel_mps2 if u_mps > v0_mps else comfort_decel_mps2
    if k <= 1e-6:
        return None

    t_change = abs(u_mps - v0_mps) / k
    d_change = 0.5 * (v0_mps + u_mps) * t_change
    d_used = v0_mps * r + d_change
    if d_used > d_near + 1e-6:
        return None

    t_near = r + t_change + (d_near - d_used) / u_mps
    t_far = r + t_change + (d_far - d_used) / u_mps
    return (t_near, t_far)


def kinematic_arrival_within_window(
    *,
    distance_m: float,
    distance_error_m: float,
    current_speed_kmh: float,
    target_speed_kmh: float,
    window: GreenWindow,
    max_decel_mps2: float = 1.2,
    comfort_accel_mps2: float = 0.5,
    reaction_sec: float = 1.5,
    check_both_reaction_ends: bool = True,
) -> bool:
    """Verify hold, smooth acceleration, or smooth deceleration arrives inside `window` for both reaction bounds."""
    if distance_m <= 0.0 or target_speed_kmh <= 0.1:
        return False
    err = max(0.0, distance_error_m)
    if err >= distance_m:
        return False

    v0 = max(0.0, current_speed_kmh) / 3.6
    u = target_speed_kmh / 3.6
    r_max = max(0.0, reaction_sec)

    reaction_points = (0.0, r_max) if (check_both_reaction_ends and r_max > 1e-6) else (r_max,)
    for r in reaction_points:
        res = arrival_times_1d(
            distance_m=distance_m,
            distance_error_m=err,
            v0_mps=v0,
            u_mps=u,
            reaction_sec=r,
            comfort_accel_mps2=comfort_accel_mps2,
            comfort_decel_mps2=max_decel_mps2,
        )
        if res is None:
            return False
        t_near, t_far = res
        if t_near < window.start_sec - 1e-6 or t_far > window.end_sec + 1e-6:
            return False
    return True


def format_integer_bounds(lo_kmh: float, hi_kmh: float) -> tuple[int | None, int | None]:
    """Ceil lower bound and floor upper bound; return (None, None) if no integer fits."""
    d_lo = math.ceil(lo_kmh - 1e-9)
    d_hi = math.floor(hi_kmh + 1e-9)
    if d_lo > d_hi:
        return (None, None)
    return (d_lo, d_hi)


def _solve_continuous_segments_for_predicate(
    u_floor: float,
    u_ceil: float,
    predicate,
    *,
    window_a: GreenWindow,
    window_b: GreenWindow | None,
    min_width_kmh: float,
    step_kmh: float = 0.25,
) -> list[SpeedInterval]:
    """Scan `[u_floor, u_ceil]` and extract verified continuous integer-bounded segments without crossing gaps."""
    if u_floor > u_ceil + 1e-9:
        return []

    n_steps = max(1, int(math.ceil((u_ceil - u_floor) / step_kmh)))
    grid = [min(u_ceil, u_floor + i * step_kmh) for i in range(n_steps + 1)]
    if grid[-1] < u_ceil - 1e-9:
        grid.append(u_ceil)

    flags = [bool(predicate(u)) for u in grid]

    # Collect raw contiguous feasible runs and refine continuous endpoints via binary search
    raw_runs: list[tuple[float, float]] = []
    i = 0
    m = len(grid)
    while i < m:
        if not flags[i]:
            i += 1
            continue
        start_idx = i
        while i + 1 < m and flags[i + 1]:
            i += 1
        end_idx = i

        lo = grid[start_idx]
        if start_idx > 0:
            left_bad = grid[start_idx - 1]
            right_ok = lo
            for _ in range(10):
                mid = 0.5 * (left_bad + right_ok)
                if predicate(mid):
                    right_ok = mid
                else:
                    left_bad = mid
            lo = right_ok

        hi = grid[end_idx]
        if end_idx + 1 < m:
            left_ok = hi
            right_bad = grid[end_idx + 1]
            for _ in range(10):
                mid = 0.5 * (left_ok + right_bad)
                if predicate(mid):
                    left_ok = mid
                else:
                    right_bad = mid
            hi = left_ok

        raw_runs.append((lo, hi))
        i += 1

    # Convert each continuous run into inward integer bounds and strictly verify every integer & midpoint inside
    segments: list[SpeedInterval] = []
    min_int_span = max(0, int(math.ceil(min_width_kmh - 1e-9)))
    for lo, hi in raw_runs:
        d_lo, d_hi = format_integer_bounds(lo, hi)
        if d_lo is None or d_hi is None or (d_hi - d_lo) < min_int_span:
            continue

        # Verify each integer AND half-integer midpoint inside [d_lo, d_hi] so no internal gap is ever bridged
        run_start: int | None = None
        for k in range(d_lo, d_hi + 1):
            k_ok = bool(predicate(float(k)))
            link_ok = True if run_start is None else bool(predicate(k - 0.5))
            if k_ok and link_ok:
                if run_start is None:
                    run_start = k
            else:
                if run_start is not None:
                    sub_end = k - 1
                    if (sub_end - run_start) >= min_int_span:
                        seg_lo = max(lo, float(run_start)) if run_start > d_lo else lo
                        seg_hi = min(hi, float(sub_end)) if sub_end < d_hi else hi
                        segments.append(
                            SpeedInterval(
                                lo_kmh=round(seg_lo, 4),
                                hi_kmh=round(seg_hi, 4),
                                window_a=window_a,
                                window_b=window_b,
                                display_lo=run_start,
                                display_hi=sub_end,
                            )
                        )
                    run_start = k if k_ok else None
        if run_start is not None:
            sub_end = d_hi
            if (sub_end - run_start) >= min_int_span:
                seg_lo = max(lo, float(run_start)) if run_start > d_lo else lo
                seg_hi = hi
                segments.append(
                    SpeedInterval(
                        lo_kmh=round(seg_lo, 4),
                        hi_kmh=round(seg_hi, 4),
                        window_a=window_a,
                        window_b=window_b,
                        display_lo=run_start,
                        display_hi=sub_end,
                    )
                )

    segments.sort(key=lambda s: (s.display_lo or 0, s.display_hi or 0))
    return segments


def build_green_windows_from_slot(slot: PreviewSlot, cfg: AppConfig) -> tuple[list[GreenWindow], str]:
    """Construct verified green pass-through windows `[a, b]` (relative to now) from a PreviewSlot."""
    if not slot.available or slot.state is None:
        return ([], "no_live_light")
    if slot.lane_uncertain:
        return ([], "lane_uncertain")
    if slot.direction_label == DirectionHint.UNKNOWN.value or "(多相位)" in slot.direction_label:
        return ([], "direction_uncertain")
    if slot.state in (TrafficLightState.OFF, TrafficLightState.SLEEP):
        return ([], "lamp_off_or_flashing")
    if slot.distance_m is None or slot.distance_m <= 0.0:
        return ([], "distance_unavailable")
    if slot.distance_error_m >= slot.distance_m:
        return ([], "distance_error_exceeds_distance")
    if slot.distance_m > 0.0 and (slot.distance_error_m / slot.distance_m) > cfg.greenwave_max_distance_error_ratio:
        if slot.distance_m >= 40.0 or slot.distance_error_m >= slot.distance_m:
            return ([], "distance_error_ratio_too_high")

    ts = slot.timing_snapshot
    if ts is None:
        return ([], "timing_missing")
    if ts.transition_mode in ("frozen", "jump", "paused"):
        return ([], f"timing_{ts.transition_mode}")
    if ts.decrement_rate is not None and not (0.65 <= ts.decrement_rate <= 1.35):
        return ([], "abnormal_countdown_rate")

    rem = slot.raw_remaining_sec
    if rem is None or not math.isfinite(rem) or rem < 0.0:
        return ([], "invalid_remaining_sec")

    windows: list[GreenWindow] = []
    horizon = cfg.greenwave_max_horizon_sec

    # 1. Current GREEN window (starts immediately at 0.0; no start margin)
    if slot.state == TrafficLightState.GREEN:
        end_cur = rem - cfg.greenwave_margin_end_sec
        if end_cur > 0.0:
            windows.append(
                GreenWindow(
                    start_sec=0.0,
                    end_sec=round(end_cur, 3),
                    window_id="cur",
                    is_current_green=True,
                    raw_end_sec=round(rem, 3),
                    green_duration_sec=ts.green_duration_sec,
                )
            )

    # 2. Next future GREEN window (live-learned verified cycles OR live-cross-checked map profile timing)
    min_usable_green = cfg.greenwave_margin_start_sec + cfg.greenwave_margin_end_sec + 0.5
    live_cycle_ready = (
        ts.cycle_consistent
        and ts.cycle_verified_count >= cfg.greenwave_min_verified_cycles
        and ts.green_duration_sec is not None
        and ts.green_duration_sec > min_usable_green
    )
    map_cycle_ready = (
        cfg.greenwave_use_map_timing
        and ts.map_timing_available
        and ts.green_duration_sec is not None
        and ts.green_duration_sec > min_usable_green
    )
    can_forecast_future = live_cycle_ready or map_cycle_ready
    if can_forecast_future:
        next_start: float | None = None
        otg = ts.orange_to_green_sec or 0.0
        if slot.state == TrafficLightState.RED:
            if ts.timing_trusted and ts.eta_to_green_sec is not None:
                next_start = ts.eta_to_green_sec
            elif map_cycle_ready:
                next_start = rem + otg
        elif slot.state == TrafficLightState.ORANGE_TO_GREEN and (ts.timing_trusted or map_cycle_ready):
            next_start = rem
        elif slot.state == TrafficLightState.ORANGE_TO_RED and ts.red_duration_sec is not None:
            next_start = rem + ts.red_duration_sec + otg
        elif (
            slot.state == TrafficLightState.GREEN
            and ts.red_duration_sec is not None
            and ts.orange_to_red_sec is not None
        ):
            next_start = rem + ts.orange_to_red_sec + ts.red_duration_sec + otg

        if next_start is not None:
            gdur = float(ts.green_duration_sec)
            a = next_start + cfg.greenwave_margin_start_sec
            b = next_start + gdur - cfg.greenwave_margin_end_sec
            if b > a and a <= horizon:
                windows.append(
                    GreenWindow(
                        start_sec=round(a, 3),
                        end_sec=round(b, 3),
                        window_id="next",
                        is_current_green=False,
                        raw_end_sec=round(next_start + gdur, 3),
                        green_duration_sec=gdur,
                    )
                )

    if not windows:
        if slot.state == TrafficLightState.GREEN and rem <= cfg.greenwave_margin_end_sec:
            return ([], "green_ending_soon")
        if not can_forecast_future:
            return ([], f"future_cycle_unverified({ts.cycle_verified_count}/{cfg.greenwave_min_verified_cycles})")
        return ([], "no_window_within_horizon")
    return (windows, "ok")


def _distance_to_display_interval(speed_kmh: float, d_lo: int, d_hi: int) -> float:
    if speed_kmh < d_lo:
        return float(d_lo) - speed_kmh
    if speed_kmh > d_hi:
        return speed_kmh - float(d_hi)
    return 0.0


def _classify_action_for_display_bounds(current_speed_kmh: float, d_lo: int, d_hi: int) -> tuple[str, str, str]:
    """Use consistent integer display precision so HUD never shows 40 while asking to accelerate to 40."""
    v_disp = int(round(current_speed_kmh))
    if d_lo <= v_disp <= d_hi:
        return ("hold_speed", "→", "hold_speed")
    if v_disp < d_lo:
        return ("accelerate", "↑", "greenwave_accelerate")
    return ("decelerate", "↓", "greenwave_decelerate")


def format_v2_hud_text(direction_arrow: str, d_lo: int, d_hi: int) -> str:
    range_str = f"{d_lo}–{d_hi} km/h" if d_lo != d_hi else f"{d_lo} km/h"
    if direction_arrow:
        return f"{direction_arrow} {range_str}"
    return range_str


def format_v2_display_text(scope: str, action: str, hud_text: str) -> str:
    prefix = "连续 2 个路口" if scope == "ab" else "仅前方路口"
    act_zh = {
        "hold_speed": "保持车速",
        "accelerate": "稍加速",
        "decelerate": "稍减速",
        "range_only": "参考区间",
    }.get(action, "参考区间")
    return f"{prefix} · {hud_text} · {act_zh}"


def _pick_best_segment(
    segments: Sequence[SpeedInterval],
    current_speed_kmh: float,
    *,
    preferred_window_id: str | None = None,
    preferred_bounds: tuple[int, int] | None = None,
) -> SpeedInterval:
    """Rank feasible segments: preserve active opportunity first, then hold-in-range, smallest adjustment, widest."""
    v_disp = int(round(current_speed_kmh))

    def _score(seg: SpeedInterval) -> tuple[int, int, float, int, int]:
        d_lo = seg.display_lo if seg.display_lo is not None else math.ceil(seg.lo_kmh - 1e-9)
        d_hi = seg.display_hi if seg.display_hi is not None else math.floor(seg.hi_kmh + 1e-9)
        # 0 if matches existing active window (or overlaps previous bounds), else 1
        pref_miss = 1
        if preferred_window_id is not None and seg.window_a.window_id == preferred_window_id:
            pref_miss = 0
        elif preferred_bounds is not None:
            p_lo, p_hi = preferred_bounds
            if max(d_lo, p_lo) <= min(d_hi, p_hi):
                pref_miss = 0
        in_range_miss = 0 if (d_lo <= v_disp <= d_hi) else 1
        delta = round(_distance_to_display_interval(current_speed_kmh, d_lo, d_hi), 3)
        width = d_hi - d_lo
        return (pref_miss, in_range_miss, delta, -width, -d_hi)

    return min(segments, key=_score)


def evaluate_green_wave_math(
    *,
    dist_a_m: float,
    windows_a: Sequence[GreenWindow],
    speed_limit_kmh: float,
    current_speed_kmh: float,
    err_a_m: float = 0.0,
    dist_b_m: float | None = None,
    windows_b: Sequence[GreenWindow] = (),
    err_b_m: float = 0.0,
    reference_speed_kmh: float | None = None,
    min_speed_kmh: float = 20.0,
    min_speed_limit_ratio: float = 0.70,
    max_drop_ratio: float = 0.20,
    max_drop_kmh: float = 10.0,
    max_boost_kmh: float = 10.0,
    reaction_sec: float = 1.5,
    comfort_accel_mps2: float = 0.5,
    max_decel_mps2: float = 1.2,
    min_interval_width_kmh: float = 3.0,
    preferred_window_id: str | None = None,
    preferred_bounds: tuple[int, int] | None = None,
    # Legacy parameters retained ONLY for call-site backward compatibility; NEVER affect math or HUD!
    discrete_voice_tiers: Sequence[int] | None = None,
    supports_exact_integer_voice: bool = True,
) -> GreenWaveAdvice:
    """Pure, deterministic Green Wave V2 kinematic interval evaluator."""
    del discrete_voice_tiers, supports_exact_integer_voice

    u_floor, u_ceil, bound_reason = compute_comfort_speed_bounds(
        speed_limit_kmh=speed_limit_kmh,
        current_speed_kmh=current_speed_kmh,
        reference_speed_kmh=reference_speed_kmh,
        min_speed_kmh=min_speed_kmh,
        min_speed_limit_ratio=min_speed_limit_ratio,
        max_drop_ratio=max_drop_ratio,
        max_drop_kmh=max_drop_kmh,
        max_boost_kmh=max_boost_kmh,
    )
    if u_floor is None or u_ceil is None:
        return GreenWaveAdvice(
            active=False,
            speed_limit_kmh=round(speed_limit_kmh, 1) if math.isfinite(speed_limit_kmh) and speed_limit_kmh > 0 else None,
            reference_speed_kmh=round(reference_speed_kmh, 1) if reference_speed_kmh is not None else None,
            reject_reason=bound_reason,
        )

    # 1. Solve continuous kinematically-verified segments for intersection A independently
    segments_a: list[SpeedInterval] = []
    any_raw_uniform_a = False
    for wa in windows_a:
        raw_u = compute_uniform_speed_interval(
            distance_m=dist_a_m,
            distance_error_m=err_a_m,
            window=wa,
            min_speed_kmh=min_speed_kmh,
            max_speed_kmh=speed_limit_kmh,
        )
        if raw_u is not None:
            any_raw_uniform_a = True

        def _pred_a(u_kmh: float, _wa: GreenWindow = wa) -> bool:
            return kinematic_arrival_within_window(
                distance_m=dist_a_m,
                distance_error_m=err_a_m,
                current_speed_kmh=current_speed_kmh,
                target_speed_kmh=u_kmh,
                window=_wa,
                max_decel_mps2=max_decel_mps2,
                comfort_accel_mps2=comfort_accel_mps2,
                reaction_sec=reaction_sec,
                check_both_reaction_ends=True,
            )

        segs = _solve_continuous_segments_for_predicate(
            u_floor,
            u_ceil,
            _pred_a,
            window_a=wa,
            window_b=None,
            min_width_kmh=min_interval_width_kmh,
        )
        segments_a.extend(segs)

    if not segments_a:
        # Differentiate diagnostic reject reason cleanly
        reject = "no_feasible_speed_for_a"
        if any_raw_uniform_a:
            # Check if uniform intervals existed below u_floor (crawl rejected) vs kinematic/narrow failure
            any_above_floor = any(
                compute_uniform_speed_interval(
                    distance_m=dist_a_m,
                    distance_error_m=err_a_m,
                    window=wa,
                    min_speed_kmh=u_floor,
                    max_speed_kmh=u_ceil,
                )
                is not None
                for wa in windows_a
            )
            reject = "kinematic_or_too_narrow_for_a" if any_above_floor else "crawl_or_comfort_floor_rejected"
        return GreenWaveAdvice(
            active=False,
            scope="none",
            speed_limit_kmh=round(speed_limit_kmh, 1),
            reference_speed_kmh=round(reference_speed_kmh, 1) if reference_speed_kmh is not None else None,
            effective_reaction_sec=round(reaction_sec, 2),
            reject_reason=reject,
        )

    best_a = _pick_best_segment(
        segments_a,
        current_speed_kmh,
        preferred_window_id=preferred_window_id,
        preferred_bounds=preferred_bounds,
    )
    a_lo = best_a.display_lo if best_a.display_lo is not None else math.ceil(best_a.lo_kmh - 1e-9)
    a_hi = best_a.display_hi if best_a.display_hi is not None else math.floor(best_a.hi_kmh + 1e-9)
    a_delta = _distance_to_display_interval(current_speed_kmh, a_lo, a_hi)
    a_action, _, _ = _classify_action_for_display_bounds(current_speed_kmh, a_lo, a_hi)

    # 2. Evaluate intersection B as an additive bonus ONLY if same trajectory passes A+B without added burden
    segments_b_preview: list[SpeedInterval] = []
    segments_ab: list[SpeedInterval] = []
    if dist_b_m is not None and dist_b_m > dist_a_m + 20.0 and windows_b:
        for wb in windows_b:
            def _pred_b(u_kmh: float, _wb: GreenWindow = wb) -> bool:
                return kinematic_arrival_within_window(
                    distance_m=dist_b_m,
                    distance_error_m=err_b_m,
                    current_speed_kmh=current_speed_kmh,
                    target_speed_kmh=u_kmh,
                    window=_wb,
                    max_decel_mps2=max_decel_mps2,
                    comfort_accel_mps2=comfort_accel_mps2,
                    reaction_sec=reaction_sec,
                    check_both_reaction_ends=True,
                )

            segments_b_preview.extend(
                _solve_continuous_segments_for_predicate(
                    u_floor,
                    u_ceil,
                    _pred_b,
                    window_a=wb,
                    window_b=None,
                    min_width_kmh=min_interval_width_kmh,
                )
            )

        for wa in windows_a:
            for wb in windows_b:
                def _pred_ab(u_kmh: float, _wa: GreenWindow = wa, _wb: GreenWindow = wb) -> bool:
                    if not kinematic_arrival_within_window(
                        distance_m=dist_a_m,
                        distance_error_m=err_a_m,
                        current_speed_kmh=current_speed_kmh,
                        target_speed_kmh=u_kmh,
                        window=_wa,
                        max_decel_mps2=max_decel_mps2,
                        comfort_accel_mps2=comfort_accel_mps2,
                        reaction_sec=reaction_sec,
                        check_both_reaction_ends=True,
                    ):
                        return False
                    return kinematic_arrival_within_window(
                        distance_m=dist_b_m,
                        distance_error_m=err_b_m,
                        current_speed_kmh=current_speed_kmh,
                        target_speed_kmh=u_kmh,
                        window=_wb,
                        max_decel_mps2=max_decel_mps2,
                        comfort_accel_mps2=comfort_accel_mps2,
                        reaction_sec=reaction_sec,
                        check_both_reaction_ends=True,
                    )

                segments_ab.extend(
                    _solve_continuous_segments_for_predicate(
                        u_floor,
                        u_ceil,
                        _pred_ab,
                        window_a=wa,
                        window_b=wb,
                        min_width_kmh=min_interval_width_kmh,
                    )
                )

    acceptable_ab: list[SpeedInterval] = []
    for seg in segments_ab:
        b_lo = seg.display_lo if seg.display_lo is not None else math.ceil(seg.lo_kmh - 1e-9)
        b_hi = seg.display_hi if seg.display_hi is not None else math.floor(seg.hi_kmh + 1e-9)
        ab_delta = _distance_to_display_interval(current_speed_kmh, b_lo, b_hi)
        ab_action, _, _ = _classify_action_for_display_bounds(current_speed_kmh, b_lo, b_hi)
        # Rule 3.3: If A can be passed by holding current speed, NEVER force accel/decel just for B!
        if a_action == "hold_speed":
            if ab_action != "hold_speed":
                continue
        else:
            # Never flip direction or add noticeable workload (> +3 km/h extra delta) just for B
            if ab_action != a_action and ab_action != "hold_speed":
                continue
            if ab_delta > a_delta + 3.0:
                continue
        acceptable_ab.append(seg)

    if acceptable_ab:
        chosen = _pick_best_segment(
            acceptable_ab,
            current_speed_kmh,
            preferred_window_id=preferred_window_id or best_a.window_a.window_id,
            preferred_bounds=preferred_bounds,
        )
        scope = "ab"
        ix_count = 2
    else:
        chosen = best_a
        scope = "a_only"
        ix_count = 1

    d_lo = chosen.display_lo if chosen.display_lo is not None else math.ceil(chosen.lo_kmh - 1e-9)
    d_hi = chosen.display_hi if chosen.display_hi is not None else math.floor(chosen.hi_kmh + 1e-9)
    action, arrow, voice_event = _classify_action_for_display_bounds(current_speed_kmh, d_lo, d_hi)
    hud_text = format_v2_hud_text(arrow, d_lo, d_hi)
    display_text = format_v2_display_text(scope, action, hud_text)

    basis_parts = [f"A:{int(round(dist_a_m))}m[{chosen.window_a.start_sec:.0f}-{chosen.window_a.end_sec:.0f}s]"]
    if scope == "ab" and chosen.window_b is not None and dist_b_m is not None:
        basis_parts.append(f"B:{int(round(dist_b_m))}m[{chosen.window_b.start_sec:.0f}-{chosen.window_b.end_sec:.0f}s]")
    basis_parts.append(f"限速{int(round(speed_limit_kmh))}")

    win_key = f"{scope}:{chosen.window_a.window_id}" + (
        f"+{chosen.window_b.window_id}" if chosen.window_b else ""
    )

    return GreenWaveAdvice(
        active=True,
        scope=scope,
        intersection_count=ix_count,
        action=action,
        direction_arrow=arrow,
        speed_min_kmh=round(chosen.lo_kmh, 2),
        speed_max_kmh=round(chosen.hi_kmh, 2),
        display_min_kmh=d_lo,
        display_max_kmh=d_hi,
        recommended_kmh=None,
        speed_limit_kmh=round(speed_limit_kmh, 1),
        reference_speed_kmh=round(reference_speed_kmh, 1) if reference_speed_kmh is not None else round(current_speed_kmh, 1),
        effective_reaction_sec=round(reaction_sec, 2),
        hud_text=hud_text,
        display_text=display_text,
        basis_text=" | ".join(basis_parts),
        reject_reason="",
        voice_event=voice_event,
        voice_kmh=None,
        window_key=win_key,
        intervals_a=[(float(s.display_lo or s.lo_kmh), float(s.display_hi or s.hi_kmh)) for s in segments_a],
        intervals_b=[(float(s.display_lo or s.lo_kmh), float(s.display_hi or s.hi_kmh)) for s in segments_b_preview],
    )


@dataclass
class _TrackedOpportunity:
    opportunity_key: str
    intersection_id: str
    direction_label: str
    green_end_mono: float
    green_dur_sec: float
    reference_speed_kmh: float
    first_feasible_mono: float
    last_seen_mono: float
    window_id: str
    display_confirmed: bool = False
    displayed_lo: int | None = None
    displayed_hi: int | None = None
    pending_expand_bounds: tuple[int, int] | None = None
    pending_expand_since: float | None = None
    last_action: str = "none"
    last_direction_arrow: str = ""
    boundary_cross_since: float | None = None
    voice_action: str = ""
    voice_action_since: float | None = None
    spoken: bool = False
    effective_reaction_sec: float = 1.5
    accel_guide_since: float | None = None
    accel_effort_samples: list[float] | None = None
    decel_responding_sec: float = 0.0
    accel_responding_sec: float = 0.0
    effective_accel_mps2: float = 0.5
    near_onset_mode: bool = False


class GreenWaveController:
    """Stateful real-time Green Wave V2 tracker with opportunity continuity, locked ref speed, and action voice."""

    _BOUNDARY_HYSTERESIS_KMH = 1.2
    _BOUNDARY_HOLD_SEC = 0.8
    _EXPAND_CONFIRM_SEC = 0.4
    _OPPORTUNITY_MEMORY_SEC = 180.0
    _BRIEF_DROPOUT_GRACE_SEC = 5.0
    _SPEED_LIMIT_DROPOUT_GRACE_SEC = 6.0

    def __init__(self, config: AppConfig) -> None:
        self.cfg = config
        self._last_speed_mps: float | None = None
        self._last_mono: float | None = None
        self._speed_history: list[tuple[float, float]] = []
        self._was_active: bool = False
        self._active_opp: _TrackedOpportunity | None = None
        self._epoch_counter: int = 0
        self._last_valid_speed_limit_kmh: float | None = None
        self._last_valid_speed_limit_mono: float | None = None
        # Recent opportunities (for surviving brief dropouts without resetting ref speed or re-speaking)
        self._recent_opps: list[_TrackedOpportunity] = []
        # Spoken opportunity records: (ix_id, direction_label, green_end_mono, green_dur, spoken_at_mono)
        self._spoken_records: list[tuple[str, str, float, float, float]] = []

    def reset(self, *, clear_spoken: bool = False) -> None:
        self._last_speed_mps = None
        self._last_mono = None
        self._speed_history.clear()
        self._was_active = False
        self._active_opp = None
        if clear_spoken:
            self._last_valid_speed_limit_kmh = None
            self._last_valid_speed_limit_mono = None
            self._recent_opps.clear()
            self._spoken_records.clear()

    def _prune_memories(self, now_mono: float) -> None:
        self._recent_opps = [
            o for o in self._recent_opps if (now_mono - o.last_seen_mono) <= self._OPPORTUNITY_MEMORY_SEC
        ]
        self._spoken_records = [
            r for r in self._spoken_records if (now_mono - r[4]) <= self._OPPORTUNITY_MEMORY_SEC
        ]

    @staticmethod
    def _window_green_end_mono(now_mono: float, w: GreenWindow) -> tuple[float, float]:
        raw_end = w.raw_end_sec if w.raw_end_sec is not None else (w.end_sec + 2.0)
        gdur = w.green_duration_sec if (w.green_duration_sec is not None and w.green_duration_sec > 0.0) else max(8.0, w.end_sec - w.start_sec + 3.0)
        return (now_mono + raw_end, gdur)

    @staticmethod
    def _same_cycle_end(end1: float, end2: float, gdur: float) -> bool:
        tol = max(4.5, min(8.0, 0.40 * gdur))
        return abs(end1 - end2) <= tol

    def _was_cycle_spoken(self, ix_id: str, direction: str, green_end_mono: float, gdur: float) -> bool:
        for r_ix, r_dir, r_end, r_gdur, _ts in self._spoken_records:
            if r_ix == ix_id and r_dir == direction and self._same_cycle_end(r_end, green_end_mono, max(gdur, r_gdur)):
                return True
        return False

    def _find_matching_opportunity(
        self,
        ix_id: str,
        direction: str,
        green_end_mono: float,
        gdur: float,
        now_mono: float,
    ) -> _TrackedOpportunity | None:
        # 1. Active opportunity first
        if self._active_opp is not None:
            o = self._active_opp
            if o.intersection_id == ix_id and o.direction_label == direction:
                if self._same_cycle_end(o.green_end_mono, green_end_mono, max(gdur, o.green_dur_sec)):
                    return o
        # 2. Recent opportunity surviving brief frame/telemetry dropout
        for o in reversed(self._recent_opps):
            if o.intersection_id == ix_id and o.direction_label == direction:
                if (now_mono - o.last_seen_mono) <= self._BRIEF_DROPOUT_GRACE_SEC and self._same_cycle_end(
                    o.green_end_mono, green_end_mono, max(gdur, o.green_dur_sec)
                ):
                    return o
        return None

    def _archive_active_opp(self) -> None:
        if self._active_opp is not None:
            opp = self._active_opp
            self._recent_opps = [o for o in self._recent_opps if o.opportunity_key != opp.opportunity_key]
            self._recent_opps.append(opp)
            self._active_opp = None

    @staticmethod
    def _compute_actual_eta_to_green(slot: PreviewSlot, cfg: AppConfig) -> float | None:
        """Return trusted seconds until actual GREEN onset (including RED->ORANGE_TO_GREEN->GREEN)."""
        ts = slot.timing_snapshot
        if ts is None or slot.raw_remaining_sec is None or not math.isfinite(slot.raw_remaining_sec):
            return None
        rem = float(slot.raw_remaining_sec)
        otg = float(ts.orange_to_green_sec or 0.0)
        min_usable_green = cfg.greenwave_margin_start_sec + cfg.greenwave_margin_end_sec + 0.5
        live_cycle_ready = (
            ts.cycle_consistent
            and ts.cycle_verified_count >= cfg.greenwave_min_verified_cycles
            and ts.green_duration_sec is not None
            and ts.green_duration_sec > min_usable_green
        )
        map_cycle_ready = (
            cfg.greenwave_use_map_timing
            and ts.map_timing_available
            and ts.green_duration_sec is not None
            and ts.green_duration_sec > min_usable_green
        )
        if not (live_cycle_ready or map_cycle_ready):
            return None
        if slot.state == TrafficLightState.RED:
            if ts.timing_trusted and ts.eta_to_green_sec is not None:
                return float(ts.eta_to_green_sec)
            if map_cycle_ready:
                return rem + otg
        elif slot.state == TrafficLightState.ORANGE_TO_GREEN and (ts.timing_trusted or map_cycle_ready):
            return rem
        return None

    def _revoke(self, reason: str, *, clear_active_opp: bool = True) -> GreenWaveAdvice:
        cancel = self._was_active or (self._active_opp is not None and self._active_opp.voice_action != "")
        self._was_active = False
        if clear_active_opp:
            self._archive_active_opp()
        return GreenWaveAdvice(
            active=False,
            reject_reason=reason,
            cancel_pending_audio=cancel,
        )

    def step(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        preview: PreviewState,
        route: RouteSnapshot,
        *,
        is_stopped: bool = False,
        discrete_voice_tiers: Sequence[int] | None = None,
        supports_exact_integer_voice: bool = True,
    ) -> GreenWaveAdvice:
        del discrete_voice_tiers, supports_exact_integer_voice
        self._prune_memories(now_mono)

        if not self.cfg.greenwave_enabled:
            return self._revoke("greenwave_disabled")

        # Hard driving-state & data-health gates
        if not telemetry.is_valid_driving_data:
            res = self._revoke(f"telemetry_unhealthy:{telemetry.reason}")
            if telemetry.teleport_or_reload:
                self.reset(clear_spoken=True)
            return res

        if route.rerouted:
            res = self._revoke("route_rerouted")
            self.reset(clear_spoken=True)
            return res

        if telemetry.is_reversing:
            return self._revoke("reversing")

        speed_kmh = abs(telemetry.speed_kmh)
        if is_stopped or speed_kmh < 5.0:
            # Yield cleanly to higher-priority stop-at-red-light reminder; end current approach opportunity
            res = self._revoke("stopped_or_low_speed")
            self._active_opp = None
            return res

        # Compute instantaneous acceleration & noise-resistant hard-braking check (> 2.5 m/s^2 sustained or sharp drop)
        dt = 0.0
        inst_accel_mps2: float | None = None
        hard_braking = False
        if self._last_mono is not None and self._last_speed_mps is not None:
            dt = now_mono - self._last_mono
            if 0.04 <= dt <= 1.0:
                inst_accel_mps2 = (telemetry.speed_mps - self._last_speed_mps) / dt
                # Guard against 1-frame ~1 km/h quantization jitter (1 km/h / 0.1s = 2.78 m/s^2):
                # trigger immediately on sharp drop (>= 2.5 km/h drop at > 2.5 m/s^2) OR sustained >= 0.25s window > 2.5 m/s^2
                drop_kmh = (self._last_speed_mps - telemetry.speed_mps) * 3.6
                if (-inst_accel_mps2 > 2.5) and (drop_kmh >= 2.5):
                    hard_braking = True

        self._speed_history.append((now_mono, telemetry.speed_mps))
        self._speed_history = [(t, v) for t, v in self._speed_history if (now_mono - t) <= 0.6]
        if not hard_braking and len(self._speed_history) >= 3:
            # Find oldest sample within [0.25s, 0.55s] ago
            for t_old, v_old in self._speed_history:
                win_dt = now_mono - t_old
                if 0.25 <= win_dt <= 0.55:
                    win_decel = (v_old - telemetry.speed_mps) / win_dt
                    if win_decel > 2.5 and (v_old - telemetry.speed_mps) * 3.6 >= 2.2:
                        hard_braking = True
                    break

        self._last_mono = now_mono
        self._last_speed_mps = telemetry.speed_mps

        if hard_braking:
            return self._revoke("hard_braking_detected")

        slot_a = preview.current

        # Speed limit must be known; tolerate brief ETS2 prefab/junction telemetry dropouts
        # (speed_limit_mps == 0 for ~3-5s on unlabelled connectors) ONLY while staying on the
        # same tracked intersection approach within the grace window.
        speed_limit_held = False
        if telemetry.speed_limit_mps > 0.1 and math.isfinite(telemetry.speed_limit_mps):
            speed_limit_kmh = telemetry.speed_limit_mps * 3.6
            self._last_valid_speed_limit_kmh = speed_limit_kmh
            self._last_valid_speed_limit_mono = now_mono
        elif (
            self._active_opp is not None
            and slot_a.available
            and slot_a.intersection_id == self._active_opp.intersection_id
            and self._last_valid_speed_limit_kmh is not None
            and self._last_valid_speed_limit_mono is not None
            and 0.0 <= (now_mono - self._last_valid_speed_limit_mono) <= self._SPEED_LIMIT_DROPOUT_GRACE_SEC
        ):
            speed_limit_kmh = self._last_valid_speed_limit_kmh
            speed_limit_held = True
        else:
            return self._revoke("speed_limit_unknown")

        if not slot_a.available or slot_a.intersection_id is None:
            return self._revoke("no_live_intersection_a")

        # Imminent sharp turn right before stop line at high speed -> conservatively suppress
        # (Tightened from legacy V1 75m/38kmh so urban left/right turns stay visible through approach.)
        if (
            slot_a.direction_label in (DirectionHint.LEFT.value, DirectionHint.RIGHT.value)
            and slot_a.distance_m is not None
            and slot_a.distance_m < 35.0
            and speed_kmh > 42.0
        ):
            return self._revoke("sharp_turn_ahead")

        windows_a, reason_a = build_green_windows_from_slot(slot_a, self.cfg)
        if not windows_a or slot_a.distance_m is None:
            return self._revoke(f"a_unusable:{reason_a}")

        # Optional B intersection
        slot_b = preview.next_intersection
        windows_b: list[GreenWindow] = []
        dist_b_m: float | None = None
        err_b_m: float = 0.0
        if (
            slot_b.available
            and slot_b.intersection_id is not None
            and slot_b.intersection_id != slot_a.intersection_id
            and slot_b.distance_m is not None
            and slot_b.distance_m > slot_a.distance_m + 20.0
        ):
            wb, _ = build_green_windows_from_slot(slot_b, self.cfg)
            if wb:
                windows_b = wb
                dist_b_m = slot_b.distance_m
                err_b_m = slot_b.distance_error_m

        # Match existing opportunity (preserving locked reference_speed_kmh across next->cur, a_only<->ab, brief dropouts)
        matched_opp: _TrackedOpportunity | None = None
        matched_win: GreenWindow | None = None
        for wa in windows_a:
            g_end, g_dur = self._window_green_end_mono(now_mono, wa)
            cand = self._find_matching_opportunity(slot_a.intersection_id, slot_a.direction_label, g_end, g_dur, now_mono)
            if cand is not None:
                matched_opp = cand
                matched_win = wa
                break

        ref_speed_for_eval = matched_opp.reference_speed_kmh if matched_opp is not None else speed_kmh
        eff_reaction = matched_opp.effective_reaction_sec if matched_opp is not None else self.cfg.greenwave_reaction_sec
        eff_accel = matched_opp.effective_accel_mps2 if matched_opp is not None else self.cfg.greenwave_comfort_accel_mps2
        pref_wid = matched_win.window_id if matched_win is not None else None
        pref_bounds = (
            (matched_opp.displayed_lo, matched_opp.displayed_hi)
            if (matched_opp is not None and matched_opp.displayed_lo is not None and matched_opp.displayed_hi is not None)
            else None
        )

        # Update dynamic reaction time & measured heavy-load/uphill acceleration capability BEFORE solving
        if matched_opp is not None and dt > 0.0 and inst_accel_mps2 is not None:
            if matched_opp.last_action == "accelerate":
                if inst_accel_mps2 >= 0.15:
                    matched_opp.accel_responding_sec += dt
                    matched_opp.effective_reaction_sec = max(0.0, matched_opp.effective_reaction_sec - dt * 5.0)
                elif matched_opp.accel_responding_sec > 0.0 and inst_accel_mps2 < 0.05:
                    matched_opp.accel_responding_sec = max(0.0, matched_opp.accel_responding_sec - dt)
                    matched_opp.effective_reaction_sec = min(
                        self.cfg.greenwave_reaction_sec, matched_opp.effective_reaction_sec + dt * 0.5
                    )

                # Track heavy-load / uphill insufficient acceleration capability
                if matched_opp.accel_guide_since is None:
                    matched_opp.accel_guide_since = now_mono
                if matched_opp.accel_effort_samples is None:
                    matched_opp.accel_effort_samples = []

                elapsed_acc = now_mono - matched_opp.accel_guide_since
                uphill = telemetry.pitch_turns > 0.006
                if inst_accel_mps2 > 0.03 or (elapsed_acc > self.cfg.greenwave_reaction_sec + 1.0):
                    matched_opp.accel_effort_samples.append(inst_accel_mps2)
                    if len(matched_opp.accel_effort_samples) > 30:
                        matched_opp.accel_effort_samples = matched_opp.accel_effort_samples[-30:]

                # After reaction time + observation window, tighten accel budget if truck struggles to accelerate
                if elapsed_acc >= self.cfg.greenwave_reaction_sec + 2.0 and len(matched_opp.accel_effort_samples) >= 15:
                    avg_acc = sum(matched_opp.accel_effort_samples) / len(matched_opp.accel_effort_samples)
                    if avg_acc < self.cfg.greenwave_comfort_accel_mps2 * 0.65:
                        if avg_acc <= 0.08 or (uphill and avg_acc < 0.15):
                            # Truck cannot meaningfully accelerate (heavy uphill / full throttle stall) -> give up quietly
                            return self._revoke("insufficient_accel_capability")
                        matched_opp.effective_accel_mps2 = max(0.15, min(self.cfg.greenwave_comfort_accel_mps2, avg_acc))
            elif matched_opp.last_action == "decelerate":
                matched_opp.accel_guide_since = None
                matched_opp.accel_effort_samples = []
                matched_opp.effective_accel_mps2 = self.cfg.greenwave_comfort_accel_mps2
                if -inst_accel_mps2 >= 0.20:
                    matched_opp.decel_responding_sec += dt
                    matched_opp.effective_reaction_sec = max(0.0, matched_opp.effective_reaction_sec - dt * 5.0)
                else:
                    matched_opp.effective_reaction_sec = min(
                        self.cfg.greenwave_reaction_sec, matched_opp.effective_reaction_sec + dt * 0.5
                    )
            else:
                # Holding inside interval -> no reaction delay penalty needed
                matched_opp.effective_reaction_sec = 0.0
                matched_opp.accel_guide_since = None
                matched_opp.accel_effort_samples = []
                matched_opp.effective_accel_mps2 = self.cfg.greenwave_comfort_accel_mps2

            eff_reaction = matched_opp.effective_reaction_sec
            eff_accel = matched_opp.effective_accel_mps2

        # Near-junction green-onset mode: when close to stop line (<=150m) and imminent green (<=12s)
        # on RED/ORANGE_TO_GREEN with trusted timing, relax the fixed 70% speed-limit floor down to
        # the configured near-onset minimum (default 18 km/h) while retaining all V2 drop/boost/width/
        # kinematic/margin/safety constraints. If an opportunity already entered near-onset mode,
        # smoothly carry over its relaxed floor across RED/OTG -> GREEN to prevent flicker/jumps.
        near_onset_triggered = False
        near_onset_handover = False
        if self.cfg.greenwave_near_onset_enabled:
            has_next_win = any(w.window_id == "next" for w in windows_a)
            eta_to_green = self._compute_actual_eta_to_green(slot_a, self.cfg)
            near_floor = min(self.cfg.greenwave_min_speed_kmh, self.cfg.greenwave_near_onset_min_speed_kmh)
            if (
                slot_a.distance_m <= self.cfg.greenwave_near_onset_max_distance_m
                and slot_a.state in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN)
                and has_next_win
                and eta_to_green is not None
                and 0.0 <= eta_to_green <= self.cfg.greenwave_near_onset_max_eta_sec
                and (
                    speed_kmh >= near_floor
                    or (matched_opp is not None and matched_opp.near_onset_mode)
                )
            ):
                near_onset_triggered = True
            elif (
                matched_opp is not None
                and matched_opp.near_onset_mode
                and slot_a.state == TrafficLightState.GREEN
                and matched_win is not None
                and matched_win.window_id == "cur"
            ):
                near_onset_handover = True

        eff_min_speed_kmh = (
            min(self.cfg.greenwave_min_speed_kmh, self.cfg.greenwave_near_onset_min_speed_kmh)
            if (near_onset_triggered or near_onset_handover)
            else self.cfg.greenwave_min_speed_kmh
        )
        eff_min_limit_ratio = (
            0.0 if (near_onset_triggered or near_onset_handover) else self.cfg.greenwave_min_speed_limit_ratio
        )

        # Solve V2 kinematic intervals
        advice = evaluate_green_wave_math(
            dist_a_m=slot_a.distance_m,
            windows_a=windows_a,
            speed_limit_kmh=speed_limit_kmh,
            current_speed_kmh=speed_kmh,
            err_a_m=slot_a.distance_error_m,
            dist_b_m=dist_b_m,
            windows_b=windows_b,
            err_b_m=err_b_m,
            reference_speed_kmh=ref_speed_for_eval,
            min_speed_kmh=eff_min_speed_kmh,
            min_speed_limit_ratio=eff_min_limit_ratio,
            max_drop_ratio=self.cfg.greenwave_max_drop_ratio,
            max_drop_kmh=self.cfg.greenwave_max_drop_kmh,
            max_boost_kmh=self.cfg.greenwave_max_boost_kmh,
            reaction_sec=eff_reaction,
            comfort_accel_mps2=eff_accel,
            max_decel_mps2=self.cfg.greenwave_max_decel_mps2,
            min_interval_width_kmh=self.cfg.greenwave_min_interval_width_kmh,
            preferred_window_id=pref_wid,
            preferred_bounds=pref_bounds,
        )

        # If previously matched opportunity became unreachable, NEVER splice to a different window seamlessly:
        # revoke if this opportunity is dead, or start a brand-new unconfirmed opportunity for the other window.
        if not advice.active:
            return self._revoke(advice.reject_reason)

        # Identify which window_a was actually chosen
        chosen_wid = advice.window_key.split(":", 1)[1].split("+", 1)[0] if ":" in advice.window_key else "next"
        chosen_wa = next((w for w in windows_a if w.window_id == chosen_wid), windows_a[0])
        chosen_end_mono, chosen_gdur = self._window_green_end_mono(now_mono, chosen_wa)

        opp = self._find_matching_opportunity(
            slot_a.intersection_id, slot_a.direction_label, chosen_end_mono, chosen_gdur, now_mono
        )
        if opp is None:
            # Brand-new passing opportunity (new intersection, new cycle, or switched from dead cur -> next)
            was_prev_active = self._was_active
            self._archive_active_opp()
            self._epoch_counter += 1
            opp_key = f"{slot_a.intersection_id}:{slot_a.direction_label}:ep{self._epoch_counter}"
            already_spoken = self._was_cycle_spoken(
                slot_a.intersection_id, slot_a.direction_label, chosen_end_mono, chosen_gdur
            )
            opp = _TrackedOpportunity(
                opportunity_key=opp_key,
                intersection_id=slot_a.intersection_id,
                direction_label=slot_a.direction_label,
                green_end_mono=chosen_end_mono,
                green_dur_sec=chosen_gdur,
                reference_speed_kmh=speed_kmh,
                first_feasible_mono=now_mono,
                last_seen_mono=now_mono,
                window_id=chosen_wa.window_id,
                spoken=already_spoken,
                effective_reaction_sec=0.0 if advice.action == "hold_speed" else self.cfg.greenwave_reaction_sec,
                effective_accel_mps2=self.cfg.greenwave_comfort_accel_mps2,
                near_onset_mode=near_onset_triggered,
            )
            self._active_opp = opp
            # If we just dropped an old active opportunity to switch to a separate window, cancel old pending audio
            if was_prev_active and self.cfg.greenwave_display_confirm_sec > 0.0:
                advice.cancel_pending_audio = True
        else:
            # Continue existing opportunity: smooth green_end_mono against small drift, keep locked ref speed!
            opp.green_end_mono = 0.8 * opp.green_end_mono + 0.2 * chosen_end_mono
            opp.last_seen_mono = now_mono
            opp.window_id = chosen_wa.window_id
            if near_onset_triggered:
                opp.near_onset_mode = True
            self._active_opp = opp

        # Apply asymmetric display-bound smoothing:
        # - Contraction (part of old interval invalidated): TRIM IMMEDIATELY on the same frame!
        # - Expansion (wider bounds): delay confirmation slightly to prevent digit chatter.
        raw_lo = int(advice.display_min_kmh or 0)
        raw_hi = int(advice.display_max_kmh or 0)
        disp_lo, disp_hi = raw_lo, raw_hi
        if opp.displayed_lo is not None and opp.displayed_hi is not None:
            # Immediately apply any inward tightening
            tight_lo = max(opp.displayed_lo, raw_lo)
            tight_hi = min(opp.displayed_hi, raw_hi)
            min_span = max(0, int(math.ceil(self.cfg.greenwave_min_interval_width_kmh - 1e-9)))
            if tight_hi - tight_lo >= min_span:
                # Check if raw bounds want to expand beyond tight bounds
                wants_expand = (raw_lo < tight_lo) or (raw_hi > tight_hi)
                if wants_expand:
                    if opp.pending_expand_bounds == (raw_lo, raw_hi):
                        if opp.pending_expand_since is not None and (now_mono - opp.pending_expand_since) >= self._EXPAND_CONFIRM_SEC:
                            disp_lo, disp_hi = raw_lo, raw_hi
                            opp.pending_expand_bounds = None
                            opp.pending_expand_since = None
                        else:
                            disp_lo, disp_hi = tight_lo, tight_hi
                    else:
                        opp.pending_expand_bounds = (raw_lo, raw_hi)
                        opp.pending_expand_since = now_mono
                        disp_lo, disp_hi = tight_lo, tight_hi
                else:
                    disp_lo, disp_hi = tight_lo, tight_hi
                    opp.pending_expand_bounds = None
                    opp.pending_expand_since = None
            else:
                # Shifted interval -> update directly on the same frame so card never flashes empty!
                disp_lo, disp_hi = raw_lo, raw_hi
                opp.pending_expand_bounds = None
                opp.pending_expand_since = None

        opp.displayed_lo = disp_lo
        opp.displayed_hi = disp_hi

        # Direction classification with boundary anti-flicker hysteresis
        raw_action, raw_arrow, raw_voice_event = _classify_action_for_display_bounds(speed_kmh, disp_lo, disp_hi)
        final_action = raw_action
        final_arrow = raw_arrow
        final_voice_event = raw_voice_event

        if raw_action == "hold_speed":
            opp.boundary_cross_since = None
        elif opp.last_action in ("hold_speed", "range_only"):
            # Slightly outside boundary -> brief neutral range_only before flipping arrow to prevent arrow flicker
            dist_out = _distance_to_display_interval(speed_kmh, disp_lo, disp_hi)
            if dist_out <= self._BOUNDARY_HYSTERESIS_KMH:
                if opp.boundary_cross_since is None:
                    opp.boundary_cross_since = now_mono
                if (now_mono - opp.boundary_cross_since) < self._BOUNDARY_HOLD_SEC:
                    final_action = "range_only"
                    final_arrow = ""
                    final_voice_event = ""
            else:
                opp.boundary_cross_since = None
        else:
            opp.boundary_cross_since = None

        # Track parallel timers: display confirmation (0.5s) and voice confirmation (2.0s)
        display_elapsed = now_mono - opp.first_feasible_mono
        if display_elapsed >= self.cfg.greenwave_display_confirm_sec:
            opp.display_confirmed = True

        # Update voice stability timer independently (parallel with display confirmation!)
        # If player entered interval (action changed from accel/decel -> hold) BEFORE voice spoke,
        # immediately cancel stale accel/decel eligibility and reset to the new action!
        # Once already spoken for this opportunity, never emit cancel_pending_audio on normal action shifts.
        prev_voice_action = opp.voice_action
        cancel_stale_voice = False
        if final_voice_event:
            if opp.voice_action != final_voice_event:
                if (
                    not opp.spoken
                    and opp.voice_action in ("greenwave_accelerate", "greenwave_decelerate")
                    and final_voice_event == "hold_speed"
                ):
                    cancel_stale_voice = True
                opp.voice_action = final_voice_event
                opp.voice_action_since = now_mono
        else:
            if not opp.spoken and opp.voice_action != "":
                cancel_stale_voice = True
            opp.voice_action = ""
            opp.voice_action_since = None

        voice_elapsed = (
            0.0 if (opp.voice_action_since is None or not final_voice_event) else (now_mono - opp.voice_action_since)
        )

        opp.last_action = final_action
        opp.last_direction_arrow = final_arrow

        # Populate final V2 fields on advice
        hud_text = format_v2_hud_text(final_arrow, disp_lo, disp_hi)
        display_text = format_v2_display_text(advice.scope, final_action, hud_text)

        advice.display_min_kmh = disp_lo
        advice.display_max_kmh = disp_hi
        advice.action = final_action
        advice.direction_arrow = final_arrow
        advice.hud_text = hud_text
        advice.display_text = display_text
        advice.voice_event = final_voice_event
        advice.voice_kmh = None
        advice.recommended_kmh = None
        advice.reference_speed_kmh = round(opp.reference_speed_kmh, 1)
        advice.effective_reaction_sec = round(opp.effective_reaction_sec, 2)
        advice.measured_accel_mps2 = round(inst_accel_mps2, 3) if inst_accel_mps2 is not None else None
        advice.opportunity_key = opp.opportunity_key
        advice.window_key = opp.opportunity_key
        advice.display_elapsed_sec = round(display_elapsed, 2)
        advice.stable_elapsed_sec = round(voice_elapsed, 2)
        if speed_limit_held and advice.basis_text:
            advice.basis_text = f"{advice.basis_text} | 限速暂保"
        if (near_onset_triggered or near_onset_handover) and advice.basis_text:
            advice.basis_text = f"{advice.basis_text} | {'近距启绿' if near_onset_triggered else '近距启绿延续'}"
        if cancel_stale_voice:
            advice.cancel_pending_audio = True

        # Hold HUD hidden until first-display confirmation completes (prevents brief flash-ins)
        if not opp.display_confirmed:
            self._was_active = False
            return GreenWaveAdvice(
                active=False,
                scope=advice.scope,
                intersection_count=advice.intersection_count,
                action="none",
                speed_limit_kmh=advice.speed_limit_kmh,
                reference_speed_kmh=advice.reference_speed_kmh,
                effective_reaction_sec=advice.effective_reaction_sec,
                measured_accel_mps2=advice.measured_accel_mps2,
                opportunity_key=opp.opportunity_key,
                window_key=opp.opportunity_key,
                display_elapsed_sec=round(display_elapsed, 2),
                stable_elapsed_sec=round(voice_elapsed, 2),
                reject_reason="confirming_display",
                cancel_pending_audio=advice.cancel_pending_audio,
                intervals_a=advice.intervals_a,
                intervals_b=advice.intervals_b,
            )

        self._was_active = True

        # Voice gating: action-only, max ONCE per passing opportunity
        if not self.cfg.greenwave_voice_enabled:
            advice.voice_dedup_reason = "voice_disabled"
        elif not final_voice_event:
            advice.voice_dedup_reason = "no_voice_action"
        elif opp.spoken:
            advice.voice_dedup_reason = "already_spoken_in_opportunity"
        elif voice_elapsed < self.cfg.greenwave_stable_sec:
            advice.voice_dedup_reason = f"confirming_voice({voice_elapsed:.2f}/{self.cfg.greenwave_stable_sec:.1f}s)"
        else:
            opp.spoken = True
            self._spoken_records.append(
                (opp.intersection_id, opp.direction_label, opp.green_end_mono, opp.green_dur_sec, now_mono)
            )
            advice.should_speak = True
            advice.voice_dedup_reason = "triggered"

        del prev_voice_action
        return advice
