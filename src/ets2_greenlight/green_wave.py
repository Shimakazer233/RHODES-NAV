"""Green Wave speed advisory engine (Section 2).

Computes explainable, speed-limit-capped pass-through speed windows for:
- Single intersection A ("仅前方路口")
- Dual consecutive intersections A + B ("连续 2 个路口") via pairwise interval intersection

Core guarantees:
- Never controls throttle, brake, or cruise control (pure advisory).
- Never divides by zero when currently green (a = 0 -> upper bound capped by speed limit).
- Never actively recommends accelerating in v1 (prefers holding speed, then smooth decel).
- Never fabricates speed when speed limit is missing, distance error >= distance,
  traffic light timing is unverified/frozen/jumping, or route reroutes.
- Yields immediately to the higher-priority stop announcement ("即将绿灯").
- Completely decoupled from audio assets: submits only verified events
  (`hold_speed` or `greenwave_speed(kmh)`), and algorithm verifies any discrete tier
  strictly lies within the valid interval and matches UI display.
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
    window_id: str  # e.g. "cur" | "next"
    is_current_green: bool = False


@dataclass(frozen=True)
class SpeedInterval:
    lo_kmh: float
    hi_kmh: float
    window_a: GreenWindow
    window_b: GreenWindow | None = None


def compute_uniform_speed_interval(
    *,
    distance_m: float,
    distance_error_m: float,
    window: GreenWindow,
    min_speed_kmh: float,
    max_speed_kmh: float,
) -> tuple[float, float] | None:
    """Compute `[v_min, v_max]` in km/h for reaching `distance_m +/- distance_error_m` inside `window`."""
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


def kinematic_arrival_within_window(
    *,
    distance_m: float,
    distance_error_m: float,
    current_speed_kmh: float,
    target_speed_kmh: float,
    window: GreenWindow,
    max_decel_mps2: float = 1.2,
) -> bool:
    """Verify smooth hold or deceleration from `current_speed_kmh` to `target_speed_kmh` arrives inside `window`."""
    if distance_m <= 0.0 or target_speed_kmh <= 0.1:
        return False
    err = max(0.0, distance_error_m)
    if err >= distance_m:
        return False
    v0 = max(0.0, current_speed_kmh) / 3.6
    vt = target_speed_kmh / 3.6

    # v1 forbids proactive acceleration guidance
    if vt > v0 + (0.5 / 3.6):
        return False

    d_near = distance_m - err
    d_far = distance_m + err

    if abs(v0 - vt) <= (0.5 / 3.6):
        # Hold current speed
        if v0 <= 0.1:
            return False
        t_near = d_near / v0
        t_far = d_far / v0
    else:
        decel = max(0.3, max_decel_mps2)
        t_dec = (v0 - vt) / decel
        d_dec = (v0 * v0 - vt * vt) / (2.0 * decel)
        if d_dec > d_near:
            # Not enough distance to smoothly decelerate before stop line
            return False
        t_near = t_dec + (d_near - d_dec) / vt
        t_far = t_dec + (d_far - d_dec) / vt

    return (t_near >= window.start_sec - 1e-6) and (t_far <= window.end_sec + 1e-6)


def format_integer_bounds(lo_kmh: float, hi_kmh: float) -> tuple[int | None, int | None]:
    """Ceil lower bound and floor upper bound; return (None, None) if no integer fits."""
    d_lo = math.ceil(lo_kmh - 1e-9)
    d_hi = math.floor(hi_kmh + 1e-9)
    if d_lo > d_hi:
        return (None, None)
    return (d_lo, d_hi)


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
        # Allow close approach (< 40m) with small absolute error, reject large relative uncertainty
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

    # 1. Current GREEN window (starts at 0.0 immediately; never wait margin_start_sec!)
    if slot.state == TrafficLightState.GREEN:
        end_cur = rem - cfg.greenwave_margin_end_sec
        if end_cur > 0.0:
            windows.append(GreenWindow(start_sec=0.0, end_sec=round(end_cur, 3), window_id="cur", is_current_green=True))

    # 2. Next future GREEN window:
    #    - Prefer live-learned consistent cycles (>= greenwave_min_verified_cycles, persisted across sessions)
    #    - Otherwise allow map-defined semaphore profile timing (already live-cross-checked in TimingEstimator)
    #      so first-visit junctions can provide Green Wave immediately!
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
            a = next_start + cfg.greenwave_margin_start_sec
            b = next_start + float(ts.green_duration_sec) - cfg.greenwave_margin_end_sec
            if b > a and a <= horizon:
                windows.append(GreenWindow(start_sec=round(a, 3), end_sec=round(b, 3), window_id="next"))

    if not windows:
        if slot.state == TrafficLightState.GREEN and rem <= cfg.greenwave_margin_end_sec:
            return ([], "green_ending_soon")
        if not can_forecast_future:
            return ([], f"future_cycle_unverified({ts.cycle_verified_count}/{cfg.greenwave_min_verified_cycles})")
        return ([], "no_window_within_horizon")
    return (windows, "ok")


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
    min_speed_kmh: float = 20.0,
    max_decel_mps2: float = 1.2,
    discrete_voice_tiers: Sequence[int] | None = None,
    supports_exact_integer_voice: bool = True,
) -> GreenWaveAdvice:
    """Pure, deterministic Green Wave interval + kinematic evaluator (directly testable on Section 2.2 vectors)."""
    if speed_limit_kmh <= 0.1 or not math.isfinite(speed_limit_kmh):
        return GreenWaveAdvice(active=False, reject_reason="speed_limit_unknown")

    ivs_a: list[SpeedInterval] = []
    for wa in windows_a:
        res = compute_uniform_speed_interval(
            distance_m=dist_a_m,
            distance_error_m=err_a_m,
            window=wa,
            min_speed_kmh=min_speed_kmh,
            max_speed_kmh=speed_limit_kmh,
        )
        if res is not None:
            ivs_a.append(SpeedInterval(lo_kmh=res[0], hi_kmh=res[1], window_a=wa))

    if not ivs_a:
        return GreenWaveAdvice(
            active=False,
            speed_limit_kmh=round(speed_limit_kmh, 1),
            reject_reason="no_feasible_speed_for_a",
        )

    ivs_b: list[SpeedInterval] = []
    if dist_b_m is not None and dist_b_m > dist_a_m and windows_b:
        for wb in windows_b:
            res = compute_uniform_speed_interval(
                distance_m=dist_b_m,
                distance_error_m=err_b_m,
                window=wb,
                min_speed_kmh=min_speed_kmh,
                max_speed_kmh=speed_limit_kmh,
            )
            if res is not None:
                ivs_b.append(SpeedInterval(lo_kmh=res[0], hi_kmh=res[1], window_a=wb))

    paired_ab = intersect_speed_intervals(ivs_a, ivs_b) if ivs_b else []

    if paired_ab:
        active_ivs = paired_ab
        scope = "ab"
        ix_count = 2
    else:
        active_ivs = ivs_a
        scope = "a_only"
        ix_count = 1

    # Helper to verify kinematics for a given SpeedInterval and target speed
    def _kinematic_ok(iv: SpeedInterval, target_kmh: float) -> bool:
        if not kinematic_arrival_within_window(
            distance_m=dist_a_m,
            distance_error_m=err_a_m,
            current_speed_kmh=current_speed_kmh,
            target_speed_kmh=target_kmh,
            window=iv.window_a,
            max_decel_mps2=max_decel_mps2,
        ):
            return False
        if iv.window_b is not None and dist_b_m is not None:
            if not kinematic_arrival_within_window(
                distance_m=dist_b_m,
                distance_error_m=err_b_m,
                current_speed_kmh=current_speed_kmh,
                target_speed_kmh=target_kmh,
                window=iv.window_b,
                max_decel_mps2=max_decel_mps2,
            ):
                return False
        return True

    # Prefer interval where current speed can simply be held!
    chosen_iv: SpeedInterval | None = None
    action = "none"
    rec_kmh: int | None = None
    voice_event = ""
    voice_kmh: int | None = None

    for iv in active_ivs:
        if (
            iv.lo_kmh - 1e-6 <= current_speed_kmh <= iv.hi_kmh + 1e-6
            and current_speed_kmh <= speed_limit_kmh + 1e-6
            and current_speed_kmh >= min_speed_kmh - 1e-6
            and _kinematic_ok(iv, current_speed_kmh)
        ):
            chosen_iv = iv
            action = "hold_speed"
            rec_kmh = int(round(current_speed_kmh))
            voice_event = "hold_speed"
            voice_kmh = None
            break

    # Otherwise find best smooth deceleration target (NEVER accelerate in v1!)
    if chosen_iv is None:
        best_candidate: tuple[float, SpeedInterval, int | None, str, int | None] | None = None
        for iv in active_ivs:
            d_lo, d_hi = format_integer_bounds(iv.lo_kmh, iv.hi_kmh)
            # Check feasible decelerated integer speeds <= current_speed_kmh
            if d_lo is not None and d_hi is not None:
                # 1. If discrete tiers are constrained (e.g. only 5-km/h recordings), pick highest feasible tier STRICTLY in [lo, hi]
                if discrete_voice_tiers is not None and not supports_exact_integer_voice:
                    tiers_in = sorted(
                        [t for t in discrete_voice_tiers if iv.lo_kmh - 1e-9 <= t <= iv.hi_kmh + 1e-9 and t <= current_speed_kmh + 0.5],
                        reverse=True,
                    )
                    picked_tier = None
                    for t in tiers_in:
                        if _kinematic_ok(iv, float(t)):
                            picked_tier = t
                            break
                    if picked_tier is not None:
                        delta_v = abs(current_speed_kmh - picked_tier)
                        if best_candidate is None or delta_v < best_candidate[0]:
                            best_candidate = (delta_v, iv, picked_tier, "greenwave_speed", picked_tier)
                        continue
                    # No discrete tier strictly inside interval -> check if any integer inside interval is reachable for visual range only!
                    feasible_any = any(
                        _kinematic_ok(iv, float(k))
                        for k in range(d_hi, d_lo - 1, -1)
                        if k <= current_speed_kmh + 0.5
                    )
                    if feasible_any:
                        mid = min(d_hi, int(math.floor(current_speed_kmh)))
                        delta_v = abs(current_speed_kmh - mid)
                        if best_candidate is None or delta_v < best_candidate[0]:
                            # Range only: NEVER round outside [lo, hi] to 40 or 45!
                            best_candidate = (delta_v, iv, None, "", None)
                    continue

                # 2. General case (supports exact integer voice OR prefers clean 5-km/h tier if strictly inside interval & close)
                feasible_ints = [
                    k
                    for k in range(d_hi, d_lo - 1, -1)
                    if k <= current_speed_kmh + 0.5 and _kinematic_ok(iv, float(k))
                ]
                if feasible_ints:
                    # Prefer highest feasible speed (least braking); if a 5-km/h multiple is within 2 km/h of highest, prefer it cleanly
                    top_k = feasible_ints[0]
                    picked = top_k
                    if discrete_voice_tiers:
                        for t in sorted(discrete_voice_tiers, reverse=True):
                            if t in feasible_ints and (top_k - t) <= 3:
                                picked = t
                                break
                    delta_v = abs(current_speed_kmh - picked)
                    if best_candidate is None or delta_v < best_candidate[0]:
                        best_candidate = (delta_v, iv, picked, "greenwave_speed", picked)
            else:
                # Non-integer narrow interval (e.g. [40.2, 40.8]): check midpoint kinematically, visual range only
                mid = (iv.lo_kmh + iv.hi_kmh) * 0.5
                if mid <= current_speed_kmh + 0.5 and _kinematic_ok(iv, mid):
                    delta_v = abs(current_speed_kmh - mid)
                    if best_candidate is None or delta_v < best_candidate[0]:
                        best_candidate = (delta_v, iv, None, "", None)

        if best_candidate is not None:
            _, chosen_iv, rec_kmh, voice_event, voice_kmh = best_candidate
            action = "decelerate_to" if rec_kmh is not None else "range_only"

    if chosen_iv is None:
        return GreenWaveAdvice(
            active=False,
            scope="none",
            speed_limit_kmh=round(speed_limit_kmh, 1),
            reject_reason="cannot_reach_without_accelerating_or_hard_braking",
            intervals_a=[(i.lo_kmh, i.hi_kmh) for i in ivs_a],
            intervals_b=[(i.lo_kmh, i.hi_kmh) for i in ivs_b],
        )

    disp_lo, disp_hi = format_integer_bounds(chosen_iv.lo_kmh, chosen_iv.hi_kmh)
    prefix = "连续 2 个路口" if scope == "ab" else "仅前方路口"
    if disp_lo is not None and disp_hi is not None:
        range_str = f"{disp_lo}–{disp_hi} km/h" if disp_lo != disp_hi else f"{disp_lo} km/h"
    else:
        range_str = f"{chosen_iv.lo_kmh:.1f}–{chosen_iv.hi_kmh:.1f} km/h"

    if action == "hold_speed":
        action_str = "保持车速"
    elif action == "decelerate_to" and rec_kmh is not None:
        action_str = f"建议 {rec_kmh} km/h"
    else:
        action_str = "仅参考区间"

    basis_parts = [f"A:{int(round(dist_a_m))}m[{chosen_iv.window_a.start_sec:.0f}-{chosen_iv.window_a.end_sec:.0f}s]"]
    if scope == "ab" and chosen_iv.window_b is not None and dist_b_m is not None:
        basis_parts.append(f"B:{int(round(dist_b_m))}m[{chosen_iv.window_b.start_sec:.0f}-{chosen_iv.window_b.end_sec:.0f}s]")
    basis_parts.append(f"限速{int(round(speed_limit_kmh))}")

    win_key = f"{scope}:{chosen_iv.window_a.window_id}" + (
        f"+{chosen_iv.window_b.window_id}" if chosen_iv.window_b else ""
    )

    return GreenWaveAdvice(
        active=True,
        scope=scope,
        intersection_count=ix_count,
        action=action,
        speed_min_kmh=round(chosen_iv.lo_kmh, 2),
        speed_max_kmh=round(chosen_iv.hi_kmh, 2),
        display_min_kmh=disp_lo,
        display_max_kmh=disp_hi,
        recommended_kmh=rec_kmh,
        speed_limit_kmh=round(speed_limit_kmh, 1),
        display_text=f"{prefix} · {range_str} · {action_str}",
        basis_text=" | ".join(basis_parts),
        reject_reason="",
        voice_event=voice_event,
        voice_kmh=voice_kmh,
        window_key=win_key,
        intervals_a=[(i.lo_kmh, i.hi_kmh) for i in ivs_a],
        intervals_b=[(i.lo_kmh, i.hi_kmh) for i in ivs_b],
    )


class GreenWaveController:
    """Stateful real-time Green Wave tracker with stability gating, dedup, and immediate revocation."""

    def __init__(self, config: AppConfig) -> None:
        self.cfg = config
        self._last_speed_mps: float | None = None
        self._last_mono: float | None = None
        self._stable_sig: tuple[str, str, int | None] | None = None
        self._stable_since_mono: float | None = None
        self._spoken_window_keys: set[str] = set()
        self._was_active: bool = False

    def reset(self, *, clear_spoken: bool = False) -> None:
        self._stable_sig = None
        self._stable_since_mono = None
        self._last_speed_mps = None
        self._last_mono = None
        self._was_active = False
        if clear_spoken:
            self._spoken_window_keys.clear()

    def _revoke(self, reason: str) -> GreenWaveAdvice:
        cancel = self._was_active
        self._was_active = False
        self._stable_sig = None
        self._stable_since_mono = None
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
        if not self.cfg.greenwave_enabled:
            return self._revoke("greenwave_disabled")

        # Hard driving-state & data-health gates
        if not telemetry.is_valid_driving_data:
            if telemetry.teleport_or_reload:
                self._spoken_window_keys.clear()
            return self._revoke(f"telemetry_unhealthy:{telemetry.reason}")

        if route.rerouted:
            self._spoken_window_keys.clear()
            return self._revoke("route_rerouted")

        if telemetry.is_reversing:
            return self._revoke("reversing")

        if is_stopped or abs(telemetry.speed_kmh) < 5.0:
            # Yield cleanly to stop-at-red-light announcement!
            return self._revoke("stopped_or_low_speed")

        # Detect hard braking (> 2.5 m/s^2 deceleration)
        hard_braking = False
        if self._last_mono is not None and self._last_speed_mps is not None:
            dt = now_mono - self._last_mono
            if 0.05 <= dt <= 1.0:
                decel = (self._last_speed_mps - telemetry.speed_mps) / dt
                if decel > 2.5:
                    hard_braking = True
        self._last_mono = now_mono
        self._last_speed_mps = telemetry.speed_mps

        if hard_braking:
            return self._revoke("hard_braking_detected")

        # Speed limit must be known (conservative suppression when missing)
        if telemetry.speed_limit_mps <= 0.1 or not math.isfinite(telemetry.speed_limit_mps):
            return self._revoke("speed_limit_unknown")
        speed_limit_kmh = telemetry.speed_limit_mps * 3.6

        slot_a = preview.current
        if not slot_a.available or slot_a.intersection_id is None:
            return self._revoke("no_live_intersection_a")

        # Sharp upcoming turn at A at high speed -> conservatively cancel numeric advice
        if (
            slot_a.direction_label in (DirectionHint.LEFT.value, DirectionHint.RIGHT.value)
            and slot_a.distance_m is not None
            and slot_a.distance_m < 75.0
            and abs(telemetry.speed_kmh) > 38.0
        ):
            return self._revoke("sharp_turn_ahead")

        windows_a, reason_a = build_green_windows_from_slot(slot_a, self.cfg)
        if not windows_a or slot_a.distance_m is None:
            return self._revoke(f"a_unusable:{reason_a}")

        # Optionally include B if live, trusted, and farther along the route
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

        advice = evaluate_green_wave_math(
            dist_a_m=slot_a.distance_m,
            windows_a=windows_a,
            speed_limit_kmh=speed_limit_kmh,
            current_speed_kmh=abs(telemetry.speed_kmh),
            err_a_m=slot_a.distance_error_m,
            dist_b_m=dist_b_m,
            windows_b=windows_b,
            err_b_m=err_b_m,
            min_speed_kmh=self.cfg.greenwave_min_speed_kmh,
            max_decel_mps2=self.cfg.greenwave_max_decel_mps2,
            discrete_voice_tiers=discrete_voice_tiers,
            supports_exact_integer_voice=supports_exact_integer_voice,
        )

        if not advice.active:
            return self._revoke(advice.reject_reason)

        # Build globally-scoped dedup window key for this intersection(s) + window
        full_win_key = (
            f"{slot_a.intersection_id}"
            + (f"+{slot_b.intersection_id}" if advice.scope == "ab" and slot_b.intersection_id else "")
            + f":{advice.window_key}"
        )
        advice.window_key = full_win_key
        self._was_active = True

        # Stability gating before voice trigger (prevents boundary jitter chatter)
        sig = (full_win_key, advice.voice_event, advice.voice_kmh)
        if self._stable_sig is None or self._stable_sig[0] != sig[0] or self._stable_sig[1] != sig[1]:
            self._stable_sig = sig
            self._stable_since_mono = now_mono
        else:
            # Allow tiny +/- 1 km/h jitter without resetting stability if same voice event
            prev_kmh = self._stable_sig[2]
            if prev_kmh is not None and sig[2] is not None and abs(prev_kmh - sig[2]) > 2:
                self._stable_sig = sig
                self._stable_since_mono = now_mono

        elapsed = 0.0 if self._stable_since_mono is None else (now_mono - self._stable_since_mono)
        advice.stable_elapsed_sec = round(elapsed, 2)

        if (
            self.cfg.greenwave_voice_enabled
            and advice.voice_event in ("hold_speed", "greenwave_speed")
            and elapsed >= self.cfg.greenwave_stable_sec
            and full_win_key not in self._spoken_window_keys
        ):
            self._spoken_window_keys.add(full_win_key)
            advice.should_speak = True

        return advice
