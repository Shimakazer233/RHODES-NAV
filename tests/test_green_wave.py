"""Green Wave V2 comprehensive test suite: retained V1 regressions + all 14 V2 acceptance cases + replay/queue tests.

Legacy V1 assertion updates (per Section 6 of RHODES-NAV Green Wave V2 Spec):
- Vector 3: V2 outputs an action-only continuous interval (`→ 36–43 km/h`) with `recommended_kmh=None`
  and `voice_event='greenwave_decelerate'` (no numeric `greenwave_speed` / `voice_kmh=40`).
- Vector 6: V2 decouples solver completely from voice-pack tiers AND enforces 1D reaction-delay kinematics +
  minimum 3 km/h width; narrow deceleration intervals that violate reaction bounds are rejected.
- Vector 7: V2 introduces 0.5 s first-display confirmation (parallel with 2.0 s voice confirmation) and
  permits gentle acceleration within +10 km/h when kinematically feasible while still rejecting >10 km/h boosts.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.audio import PRIORITY_GREENWAVE, PRIORITY_STOP, VoiceAnnouncer
from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_hud import format_minimal_greenwave
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.green_wave import (
    GreenWaveController,
    GreenWindow,
    arrival_times_1d,
    compute_uniform_speed_interval,
    evaluate_green_wave_math,
    format_integer_bounds,
    kinematic_arrival_within_window,
)
from ets2_greenlight.green_wave_logger import GreenWaveDebugLogger
from ets2_greenlight.models import (
    AnnounceDecision,
    ChannelStatus,
    EngineFrame,
    PreviewSlot,
    PreviewState,
    RouteSnapshot,
    SemaphoreItem,
    SemaphoreKind,
    SemaphoreSnapshot,
    TargetMatchResult,
    TelemetrySnapshot,
    TimingEstimate,
    TrafficLightState,
)
from ets2_greenlight.voice_pack import VoicePackManager


def _moving_tel(
    speed_kmh: float = 40.0,
    limit_kmh: float = 50.0,
    *,
    ts: float = 10.0,
    paused: bool = False,
    reversing: bool = False,
    pitch_turns: float = 0.0,
) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=ts,
        status=ChannelStatus.ONLINE,
        sdk_active=True,
        heartbeat_alive=True,
        game_running=True,
        paused=paused,
        speed_mps=(-speed_kmh if reversing else speed_kmh) / 3.6,
        speed_kmh=-speed_kmh if reversing else speed_kmh,
        gear=-1 if reversing else 4,
        pitch_turns=pitch_turns,
        speed_limit_mps=limit_kmh / 3.6,
    )


def _slot_with_verified_cycles(
    role: str,
    ix_id: str,
    dist_m: float,
    state: int,
    rem_sec: float,
    *,
    green_dur: float = 15.0,
    red_dur: float = 23.0,
    otr_dur: float = 2.0,
    cycles: int = 2,
    err_m: float = 0.0,
    lane_uncertain: bool = False,
    direction_label: str = "直行",
) -> PreviewSlot:
    ts = TimingEstimate(
        lamp_id=0,
        group_id=ix_id,
        state=state,
        raw_remaining_sec=rem_sec,
        eta_to_green_sec=rem_sec if state == TrafficLightState.RED else None,
        timing_trusted=True,
        transition_mode="direct_verified" if state == TrafficLightState.RED else "non_red",
        orange_to_green_sec=0.0,
        decrement_rate=1.0,
        cycle_verified_count=cycles,
        green_duration_sec=green_dur,
        orange_to_red_sec=otr_dur,
        red_duration_sec=red_dur,
        cycle_consistent=(cycles >= 1),
    )
    return PreviewSlot(
        role=role,
        intersection_id=ix_id,
        direction_label=direction_label,
        distance_m=dist_m,
        distance_ref="停止线估算",
        distance_error_m=err_m,
        state=state,
        state_text=TrafficLightState.label_zh(state),
        raw_remaining_sec=rem_sec,
        eta_to_green_sec=ts.eta_to_green_sec,
        timing_trusted=True,
        available=True,
        lane_uncertain=lane_uncertain,
        timing_snapshot=ts,
    )


def _write_wav(path: Path, freq: float = 520.0, dur_sec: float = 0.20) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 22050
    n = int(sr * dur_sec)
    pcm = bytearray()
    for i in range(n):
        v = int(10000 * math.sin(2.0 * math.pi * freq * i / sr))
        pcm.extend(struct.pack("<h", v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return path


class TestGreenWaveVectors(unittest.TestCase):
    """Retained baseline regression vectors updated cleanly for V2 semantics."""

    def test_vector_1_single_a_300m_24_30(self) -> None:
        iv = compute_uniform_speed_interval(
            distance_m=300.0,
            distance_error_m=0.0,
            window=GreenWindow(24.0, 30.0, "next"),
            min_speed_kmh=20.0,
            max_speed_kmh=50.0,
        )
        self.assertEqual(iv, (36.0, 45.0))

    def test_vector_2_single_b_600m_50_60(self) -> None:
        iv = compute_uniform_speed_interval(
            distance_m=600.0,
            distance_error_m=0.0,
            window=GreenWindow(50.0, 60.0, "next"),
            min_speed_kmh=20.0,
            max_speed_kmh=50.0,
        )
        self.assertEqual(iv, (36.0, 43.2))

    def test_vector_3_ab_both_valid_intersection_and_hold_40(self) -> None:
        # Holding 40 km/h passes both A and B cleanly
        adv_hold = evaluate_green_wave_math(
            dist_a_m=300.0,
            windows_a=[GreenWindow(24.0, 30.0, "next")],
            dist_b_m=600.0,
            windows_b=[GreenWindow(50.0, 60.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=40.0,
        )
        self.assertTrue(adv_hold.active)
        self.assertEqual(adv_hold.scope, "ab")
        self.assertEqual(adv_hold.intersection_count, 2)
        self.assertEqual(adv_hold.display_min_kmh, 36)
        self.assertEqual(adv_hold.display_max_kmh, 43)
        self.assertEqual(adv_hold.action, "hold_speed")
        self.assertEqual(adv_hold.direction_arrow, "→")
        self.assertEqual(adv_hold.voice_event, "hold_speed")
        self.assertIsNone(adv_hold.voice_kmh)
        self.assertIn("连续 2 个路口 · → 36–43 km/h · 保持车速", adv_hold.display_text)

        # V2 change reason: at 48 km/h, V2 emits continuous interval + action-only decel cue (never numeric 40/45)
        adv_dec = evaluate_green_wave_math(
            dist_a_m=300.0,
            windows_a=[GreenWindow(24.0, 30.0, "next")],
            dist_b_m=600.0,
            windows_b=[GreenWindow(50.0, 60.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=48.0,
        )
        self.assertTrue(adv_dec.active)
        self.assertEqual(adv_dec.scope, "ab")
        self.assertEqual(adv_dec.action, "decelerate")
        self.assertEqual(adv_dec.direction_arrow, "↓")
        self.assertEqual(adv_dec.voice_event, "greenwave_decelerate")
        self.assertIsNone(adv_dec.recommended_kmh)
        self.assertIsNone(adv_dec.voice_kmh)
        self.assertGreaterEqual(adv_dec.display_min_kmh, 38)  # 48 - min(9.6, 10) = 38.4 -> >= 39
        self.assertLessEqual(adv_dec.display_max_kmh, 43)

    def test_vector_4_ab_disjoint_falls_back_to_a_only(self) -> None:
        adv = evaluate_green_wave_math(
            dist_a_m=300.0,
            windows_a=[GreenWindow(24.0, 30.0, "next")],
            dist_b_m=600.0,
            windows_b=[GreenWindow(70.0, 80.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=40.0,
        )
        self.assertTrue(adv.active)
        self.assertEqual(adv.scope, "a_only")
        self.assertEqual(adv.intersection_count, 1)
        self.assertIn("仅前方路口", adv.display_text)
        self.assertEqual(adv.display_min_kmh, 36)
        self.assertEqual(adv.display_max_kmh, 45)

    def test_vector_5_current_green_a_zero_capped_by_speed_limit_no_div_zero(self) -> None:
        iv = compute_uniform_speed_interval(
            distance_m=100.0,
            distance_error_m=0.0,
            window=GreenWindow(0.0, 10.0, "cur", is_current_green=True),
            min_speed_kmh=20.0,
            max_speed_kmh=50.0,
        )
        self.assertEqual(iv, (36.0, 50.0))

        adv = evaluate_green_wave_math(
            dist_a_m=100.0,
            windows_a=[GreenWindow(0.0, 10.0, "cur", is_current_green=True)],
            speed_limit_kmh=50.0,
            current_speed_kmh=45.0,
        )
        self.assertTrue(adv.active)
        self.assertEqual(adv.display_min_kmh, 36)
        self.assertEqual(adv.display_max_kmh, 50)
        self.assertEqual(adv.action, "hold_speed")

    def test_vector_6_voice_tiers_never_affect_interval_and_reaction_rejects_narrow_window(self) -> None:
        # V2 change reason: voice-pack tiers no longer participate in math; reaction delay filters tight decel windows.
        win = GreenWindow(36.0, 3.6 * 440.0 / 41.0, "next")
        # At 42 km/h (holding inside [41, 44]): valid 3 km/h interval, hold_speed regardless of voice tiers
        adv_hold_a = evaluate_green_wave_math(
            dist_a_m=440.0,
            windows_a=[win],
            speed_limit_kmh=50.0,
            current_speed_kmh=42.0,
            discrete_voice_tiers=[30, 35, 40, 45, 50],
            supports_exact_integer_voice=False,
        )
        adv_hold_b = evaluate_green_wave_math(
            dist_a_m=440.0,
            windows_a=[win],
            speed_limit_kmh=50.0,
            current_speed_kmh=42.0,
            discrete_voice_tiers=None,
            supports_exact_integer_voice=True,
        )
        self.assertTrue(adv_hold_a.active)
        self.assertEqual(
            (adv_hold_a.display_min_kmh, adv_hold_a.display_max_kmh, adv_hold_a.action),
            (adv_hold_b.display_min_kmh, adv_hold_b.display_max_kmh, adv_hold_b.action),
        )
        self.assertEqual(adv_hold_a.voice_event, "hold_speed")
        self.assertIsNone(adv_hold_a.voice_kmh)

        # At 48 km/h with 1.5s reaction delay, slowing to 41-44 arrives too early -> safely rejected!
        adv_tight = evaluate_green_wave_math(
            dist_a_m=440.0,
            windows_a=[win],
            speed_limit_kmh=50.0,
            current_speed_kmh=48.0,
            reaction_sec=1.5,
        )
        self.assertFalse(adv_tight.active)

    def test_vector_7_revocations_parallel_display_voice_confirm_and_boost_cap(self) -> None:
        cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route_ok = RouteSnapshot(timestamp_mono=10.0, status=ChannelStatus.ONLINE, route_hash="r1")

        slot_a = _slot_with_verified_cycles("current", "PF_1", 300.0, TrafficLightState.RED, 23.0, green_dur=15.0)
        prev = PreviewState(current=slot_a, route_mode="route_indexed")

        # V2 change reason: 0.5s display confirmation + 2.0s voice confirmation run IN PARALLEL (not 0.5 + 2.0 = 2.5s)
        first_active_t = None
        spoken_times = []
        for i in range(25):
            t = 10.0 + i * 0.1
            adv = ctrl.step(t, _moving_tel(40.0, 50.0, ts=t), prev, route_ok)
            if adv.active and first_active_t is None:
                first_active_t = t
            if adv.should_speak:
                spoken_times.append(t)
        self.assertIsNotNone(first_active_t)
        self.assertAlmostEqual(first_active_t - 10.0, 0.5, places=1)
        self.assertEqual(len(spoken_times), 1)
        self.assertAlmostEqual(spoken_times[0] - 10.0, 2.0, places=1)

        # Reroute revokes immediately and cancels pending audio
        route_re = RouteSnapshot(timestamp_mono=13.0, status=ChannelStatus.ONLINE, route_hash="r2", rerouted=True)
        adv_re = ctrl.step(13.0, _moving_tel(40.0, 50.0, ts=13.0), prev, route_re)
        self.assertFalse(adv_re.active)
        self.assertTrue(adv_re.cancel_pending_audio)
        self.assertEqual(adv_re.reject_reason, "route_rerouted")

        # Unknown speed limit suppresses advice
        adv_nolim = ctrl.step(13.5, _moving_tel(40.0, 0.0, ts=13.5), prev, route_ok)
        self.assertFalse(adv_nolim.active)
        self.assertEqual(adv_nolim.reject_reason, "speed_limit_unknown")

        # Lane uncertain / direction uncertain / stopped suppress advice
        prev_unc = PreviewState(
            current=_slot_with_verified_cycles("current", "PF_1", 300.0, TrafficLightState.RED, 23.0, lane_uncertain=True)
        )
        self.assertFalse(ctrl.step(14.0, _moving_tel(40.0, 50.0, ts=14.0), prev_unc, route_ok).active)

        slot_unk = _slot_with_verified_cycles(
            "current", "PF_1", 300.0, TrafficLightState.RED, 23.0, direction_label="方向待确认"
        )
        self.assertFalse(ctrl.step(14.2, _moving_tel(40.0, 50.0, ts=14.2), PreviewState(current=slot_unk), route_ok).active)

        adv_stop = ctrl.step(14.5, _moving_tel(0.0, 50.0, ts=14.5), prev, route_ok, is_stopped=True)
        self.assertFalse(adv_stop.active)
        self.assertEqual(adv_stop.reject_reason, "stopped_or_low_speed")

        # Boost > +10 km/h (25 -> 36..45) is still rejected
        adv_big_boost = evaluate_green_wave_math(
            dist_a_m=300.0,
            windows_a=[GreenWindow(24.0, 30.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=25.0,
        )
        self.assertFalse(adv_big_boost.active)

        # Distance error >= distance & integer inward rounding
        self.assertIsNone(
            compute_uniform_speed_interval(
                distance_m=15.0,
                distance_error_m=15.0,
                window=GreenWindow(2.0, 10.0, "next"),
                min_speed_kmh=20.0,
                max_speed_kmh=50.0,
            )
        )
        self.assertEqual(format_integer_bounds(40.2, 40.8), (None, None))
        self.assertEqual(format_integer_bounds(36.0, 43.2), (36, 43))


class TestGreenWaveV2AcceptanceCases(unittest.TestCase):
    """Exact verification of Cases 01-13 + Reproducible Acceleration Benchmark + Queue/Uphill/Debug tests."""

    def test_case_01_reject_slow_crawl_20_to_26_on_50kmh_road(self) -> None:
        """Case 01: limit=50, current=50, only 20-26 feasible -> hidden & silent."""
        # d=200m, window [28, 36]s -> uniform speed 20..25.7 km/h
        adv = evaluate_green_wave_math(
            dist_a_m=200.0,
            windows_a=[GreenWindow(28.0, 36.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=50.0,
        )
        self.assertFalse(adv.active)
        self.assertFalse(adv.should_speak)
        self.assertEqual(adv.voice_event, "")
        self.assertEqual(adv.reject_reason, "crawl_or_comfort_floor_rejected")

    def test_case_02_continuous_card_when_speed_dips_below_interval_and_recovers(self) -> None:
        """Case 02: Verified [40, 48], speed 44 -> 38 -> 35 -> 39 -> 42 stays continuous, hold->accel->hold, max 1 voice."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r1")

        # Start far enough (700m, window [52, 63]s -> uniform ~40..48.5 km/h) so smoothly dipping to 35 stays reachable!
        dist = 700.0
        red_rem = 51.0  # green window [52, 63]s (margin_start=1, green_dur=14, margin_end=2)
        speed_profile = (
            [44.0] * 25
            + [44.0 - 0.6 * k for k in range(1, 11)]  # smooth coast 44 -> 38 over 1.0s
            + [38.0 - 0.3 * k for k in range(1, 11)]  # smooth dip 38 -> 35 over 1.0s
            + [35.0 + 0.4 * k for k in range(1, 11)]  # gentle accel 35 -> 39 over 1.0s
            + [39.0 + 0.3 * k for k in range(1, 11)]  # gentle accel 39 -> 42 over 1.0s
            + [42.0] * 10
        )

        actions_after_confirm = []
        active_flags_after_confirm = []
        spoken_events = []
        opp_keys = set()

        for i, spd in enumerate(speed_profile):
            t = 10.0 + i * 0.1
            slot_a = _slot_with_verified_cycles("current", "PF_C2", dist, TrafficLightState.RED, red_rem, green_dur=14.0, err_m=3.0)
            adv = ctrl.step(t, _moving_tel(spd, 50.0, ts=t), PreviewState(current=slot_a), route)
            if i >= 6:
                active_flags_after_confirm.append(adv.active)
                actions_after_confirm.append(adv.action)
                if adv.opportunity_key:
                    opp_keys.add(adv.opportunity_key)
            if adv.should_speak:
                spoken_events.append((t, adv.voice_event))
            dist -= (spd / 3.6) * 0.1
            red_rem -= 0.1

        self.assertTrue(all(active_flags_after_confirm), "Card must never disappear while still reachable!")
        self.assertEqual(len(opp_keys), 1, "Must remain the same continuous passing opportunity")
        self.assertEqual(len(spoken_events), 1, "Must speak at most once for this passing opportunity")
        self.assertEqual(spoken_events[0][1], "hold_speed")
        self.assertIn("hold_speed", actions_after_confirm[:15])
        self.assertIn("accelerate", actions_after_confirm[25:55])
        self.assertEqual(actions_after_confirm[-1], "hold_speed")

    def test_case_03_and_reproducible_acceleration_benchmark(self) -> None:
        """Case 03 + Spec Section 6 Reproducible Acceleration Benchmark (exact 27.77s / 28.38s / 24.26s & 0.1s replay)."""
        d0 = 300.0
        err = 4.5
        win = GreenWindow(20.0, 28.0, "next", raw_end_sec=30.0, green_duration_sec=11.0)
        v0_kmh = 35.0
        v0_mps = v0_kmh / 3.6

        # 1. Exact arrival-time checks matching Section 6 benchmark
        _, t_far_40 = arrival_times_1d(
            distance_m=d0,
            distance_error_m=err,
            v0_mps=v0_mps,
            u_mps=40.0 / 3.6,
            reaction_sec=1.5,
            comfort_accel_mps2=0.5,
            comfort_decel_mps2=1.2,
        )
        self.assertAlmostEqual(t_far_40, 27.77, places=2)

        _, t_far_39 = arrival_times_1d(
            distance_m=d0,
            distance_error_m=err,
            v0_mps=v0_mps,
            u_mps=39.0 / 3.6,
            reaction_sec=1.5,
            comfort_accel_mps2=0.5,
            comfort_decel_mps2=1.2,
        )
        self.assertAlmostEqual(t_far_39, 28.38, places=2)

        t_near_45_imm, _ = arrival_times_1d(
            distance_m=d0,
            distance_error_m=err,
            v0_mps=v0_mps,
            u_mps=45.0 / 3.6,
            reaction_sec=0.0,
            comfort_accel_mps2=0.5,
            comfort_decel_mps2=1.2,
        )
        self.assertAlmostEqual(t_near_45_imm, 24.26, places=2)

        # 2. Static V2 evaluation displays ↑ 40–45 km/h
        adv0 = evaluate_green_wave_math(
            dist_a_m=d0,
            err_a_m=err,
            windows_a=[win],
            speed_limit_kmh=50.0,
            current_speed_kmh=v0_kmh,
            reaction_sec=1.5,
            comfort_accel_mps2=0.5,
            max_decel_mps2=1.2,
            max_boost_kmh=10.0,
        )
        self.assertTrue(adv0.active)
        self.assertEqual((adv0.display_min_kmh, adv0.display_max_kmh), (40, 45))
        self.assertEqual(adv0.action, "accelerate")
        self.assertEqual(adv0.direction_arrow, "↑")
        self.assertEqual(adv0.hud_text, "↑ 40–45 km/h")

        # 3. 0.1s step replay: 1.5s hold at 35 km/h, then accelerate at 0.5 m/s^2 to 42 km/h and maintain
        cfg = AppConfig(
            greenwave_display_confirm_sec=0.5,
            greenwave_stable_sec=2.0,
            greenwave_reaction_sec=1.5,
            greenwave_comfort_accel_mps2=0.5,
            greenwave_max_boost_kmh=10.0,
        )
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="bench")

        dist = 300.0
        red_rem = 19.0  # margin_start=1.0 -> a=20.0; green_dur=11.0, margin_end=2.0 -> b=28.0
        v_mps = 35.0 / 3.6
        target_mps = 42.0 / 3.6

        saw_first_active = False
        empty_frames_before_entering_interval = 0
        entered_hold = False
        first_active_action = None

        for step in range(120):  # 12.0 seconds
            t = step * 0.1
            v_kmh = v_mps * 3.6
            if red_rem > 0.0:
                state = TrafficLightState.RED
                rem = red_rem
            else:
                state = TrafficLightState.GREEN
                rem = 11.0 + red_rem

            slot_a = _slot_with_verified_cycles("current", "PF_BENCH", dist, state, rem, green_dur=11.0, err_m=4.5)
            adv = ctrl.step(t, _moving_tel(v_kmh, 50.0, ts=t), PreviewState(current=slot_a), route)

            if adv.active and not saw_first_active:
                saw_first_active = True
                first_active_action = adv.action

            if saw_first_active and not entered_hold:
                if not adv.active:
                    empty_frames_before_entering_interval += 1
                elif adv.action == "hold_speed":
                    entered_hold = True

            # Advance vehicle kinematics
            if t >= 1.5 and v_mps < target_mps:
                v_next = min(target_mps, v_mps + 0.5 * 0.1)
            else:
                v_next = v_mps
            dist -= 0.5 * (v_mps + v_next) * 0.1
            v_mps = v_next
            red_rem -= 0.1

        self.assertTrue(saw_first_active, "Must activate acceleration guidance on first approach")
        self.assertEqual(first_active_action, "accelerate")
        self.assertEqual(empty_frames_before_entering_interval, 0, "Zero empty frames allowed before entering interval")
        self.assertTrue(entered_hold, "Must transition seamlessly to hold_speed upon entering interval")

    def test_case_04_decelerate_constrained_interval_and_action_voice_no_numbers(self) -> None:
        """Case 04: limit=60, current=52, raw 40-48 constrained to 42-48 -> ↓ 42–48 km/h, action voice only."""
        # d=400m, window [30.0, 36.0]s -> uniform [40.0, 48.0] km/h; limit 60*0.7=42, ref 52-10=42 -> floor=42!
        cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r4")

        spoken = []
        last_adv = None
        for i in range(25):
            t = 10.0 + i * 0.1
            # Keep distance/window synchronized at steady 52? Wait: use static snapshot test for math + controller stability
            slot_a = _slot_with_verified_cycles("current", "PF_C4", 500.0, TrafficLightState.RED, 37.5, green_dur=10.5, err_m=0.0)
            # a=38.5, b=46.0; uniform = [39.13, 46.75]; let's pick exact 40..48 at d=480m: a=36, b=43.2 -> red=35, gdur=10.2
            slot_a = _slot_with_verified_cycles("current", "PF_C4", 480.0, TrafficLightState.RED, 35.0, green_dur=10.2, err_m=0.0)
            adv = ctrl.step(t, _moving_tel(52.0, 60.0, ts=t), PreviewState(current=slot_a), route)
            last_adv = adv
            if adv.should_speak:
                spoken.append(adv)

        self.assertIsNotNone(last_adv)
        self.assertTrue(last_adv.active)
        self.assertEqual(last_adv.display_min_kmh, 42)
        self.assertLessEqual(last_adv.display_max_kmh, 48)
        self.assertEqual(last_adv.action, "decelerate")
        self.assertEqual(last_adv.direction_arrow, "↓")
        self.assertEqual(len(spoken), 1)
        self.assertEqual(spoken[0].voice_event, "greenwave_decelerate")
        self.assertIsNone(spoken[0].voice_kmh)

    def test_case_05_closing_window_requiring_speeding_or_hard_accel_hidden(self) -> None:
        """Case 05: Window closing soon; only speeding (>50) or hard accel (>0.5 m/s^2) can make it -> hidden & cancel."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.0, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r5")

        # Initially reachable at 35 km/h (300m, window [20, 28]s)
        slot_ok = _slot_with_verified_cycles("current", "PF_C5", 300.0, TrafficLightState.RED, 19.0, green_dur=11.0, err_m=4.5)
        adv1 = ctrl.step(1.0, _moving_tel(35.0, 50.0, ts=1.0), PreviewState(current=slot_ok), route)
        self.assertTrue(adv1.active)

        # Suddenly window closes to [10, 17]s at 300m -> requires > 63 km/h (speeding & huge accel) -> revoked!
        slot_late = _slot_with_verified_cycles("current", "PF_C5", 300.0, TrafficLightState.GREEN, 19.0, green_dur=11.0, err_m=4.5)
        adv2 = ctrl.step(1.1, _moving_tel(35.0, 50.0, ts=1.1), PreviewState(current=slot_late), route)
        self.assertFalse(adv2.active)
        self.assertTrue(adv2.cancel_pending_audio)

    def test_case_06_uniform_feasible_but_kinematic_reaction_fails(self) -> None:
        """Case 06: Uniform speed is feasible, but with reaction + speed-change distance arrives too early/late -> rejected."""
        # d=100m, current=50 km/h, window=[8.5, 9.5]s -> uniform [37.9, 42.4] km/h looks feasible,
        # but with r=1.5s at 50 km/h (20.8m used) + decel distance (~18m) -> arrives before 8.5s or fails kinematic check!
        win = GreenWindow(8.5, 9.5, "next")
        self.assertIsNotNone(
            compute_uniform_speed_interval(distance_m=100.0, distance_error_m=0.0, window=win, min_speed_kmh=20.0, max_speed_kmh=50.0)
        )
        adv = evaluate_green_wave_math(
            dist_a_m=100.0,
            windows_a=[win],
            speed_limit_kmh=50.0,
            current_speed_kmh=50.0,
            reaction_sec=1.5,
            max_decel_mps2=1.2,
        )
        self.assertFalse(adv.active)

    def test_case_07_boundary_fluctuation_no_flash_empty_and_no_repeated_speech(self) -> None:
        """Case 07: Minor bound jitter & speed crossing lower edge repeatedly -> no flash empty, no opposite arrow, no re-speak."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.3, greenwave_stable_sec=1.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r7")

        # Steady window ~[40, 48] km/h; oscillate speed around 40: 40.5, 39.4, 40.3, 39.6, ...
        active_list = []
        arrows = []
        spoken_cnt = 0
        for i in range(40):
            t = 10.0 + i * 0.1
            spd = 40.4 if (i % 2 == 0) else 39.3
            jitter = 0.2 if (i % 3 == 0) else 0.0
            slot_a = _slot_with_verified_cycles("current", "PF_C7", 600.0, TrafficLightState.RED, 44.0 + jitter, green_dur=12.0, err_m=2.0)
            adv = ctrl.step(t, _moving_tel(spd, 50.0, ts=t), PreviewState(current=slot_a), route)
            if i >= 4:
                active_list.append(adv.active)
                arrows.append(adv.direction_arrow)
            if adv.should_speak:
                spoken_cnt += 1

        self.assertTrue(all(active_list), "Card must not flash empty during boundary jitter")
        self.assertNotIn("↓", arrows, "Must never show opposite deceleration arrow near lower bound")
        self.assertLessEqual(spoken_cnt, 1, "Must not speak repeatedly on boundary fluctuation")

    def test_case_08_a_hold_ignores_crawl_or_infeasible_b_same_frame(self) -> None:
        """Case 08: A can hold 45, B only allows crawl or fails kinematics -> same-frame A-only without losing advice."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.0, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r8")

        # Frame 1: A & B both allow holding 45 -> scope = ab
        slot_a = _slot_with_verified_cycles("current", "PF_A", 300.0, TrafficLightState.RED, 21.0, green_dur=12.0)  # [22, 31] -> [34.8, 49.1]
        slot_b_ok = _slot_with_verified_cycles("next", "PF_B", 600.0, TrafficLightState.RED, 44.0, green_dur=15.0)  # [45, 57] -> [37.9, 48.0]
        adv_ab = ctrl.step(1.0, _moving_tel(45.0, 50.0, ts=1.0), PreviewState(current=slot_a, next_intersection=slot_b_ok), route)
        self.assertTrue(adv_ab.active)
        self.assertEqual(adv_ab.scope, "ab")

        # Frame 2: B now only allows slow crawl (or forces slowdown to 38 while A can hold 45) -> same-frame fallback to a_only!
        slot_b_slow = _slot_with_verified_cycles("next", "PF_B", 600.0, TrafficLightState.RED, 54.0, green_dur=12.0)  # [55, 64] -> [33.8, 39.3]
        adv_fb = ctrl.step(1.1, _moving_tel(45.0, 50.0, ts=1.1), PreviewState(current=slot_a, next_intersection=slot_b_slow), route)
        self.assertTrue(adv_fb.active, "Must fallback to A on the SAME frame without clearing card")
        self.assertEqual(adv_fb.scope, "a_only")
        self.assertEqual(adv_fb.action, "hold_speed")

    def test_case_09_single_voice_across_b_toggle_next_to_cur_and_action_change_new_cycle_respeaks(self) -> None:
        """Case 09: Same opportunity sees B on/off, next->cur transition, action change -> <=1 voice; next true cycle can speak again."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=1.5)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r9")

        spoken_opp1 = []
        # Phase 1: RED counting down 3.0s -> 0.1s (window='next', green_end_mono stays ~10 + 3 + 15 = 28s)
        # B toggles on/off, speed changes slightly
        for i in range(30):
            t = 10.0 + i * 0.1
            rem_red = 3.0 - i * 0.1
            slot_a = _slot_with_verified_cycles("current", "PF_C9", 180.0 - i * 1.1, TrafficLightState.RED, rem_red, green_dur=15.0)
            slot_b = (
                _slot_with_verified_cycles("next", "PF_B9", 480.0 - i * 1.1, TrafficLightState.RED, rem_red + 24.0, green_dur=15.0)
                if (i // 5) % 2 == 0
                else PreviewSlot(role="next")
            )
            adv = ctrl.step(t, _moving_tel(42.0, 50.0, ts=t), PreviewState(current=slot_a, next_intersection=slot_b), route)
            if adv.should_speak:
                spoken_opp1.append((t, adv.voice_event, adv.opportunity_key))

        # Phase 2: Light turns GREEN! Same physical green window (next -> cur, remaining=15.0s down to 12.0s)
        for j in range(30):
            t = 13.0 + j * 0.1
            rem_g = 15.0 - j * 0.1
            spd = 36.0 if j < 10 else 44.0  # action changes
            slot_a = _slot_with_verified_cycles("current", "PF_C9", 145.0 - j * 1.1, TrafficLightState.GREEN, rem_g, green_dur=15.0)
            adv = ctrl.step(t, _moving_tel(spd, 50.0, ts=t), PreviewState(current=slot_a), route)
            if adv.should_speak:
                spoken_opp1.append((t, adv.voice_event, adv.opportunity_key))

        self.assertEqual(len(spoken_opp1), 1, f"Expected exactly 1 voice for same opportunity, got {spoken_opp1}")

        # Phase 3: Next true cycle (40s later at same intersection, green_end_mono shifted by +40s) -> CAN speak again!
        spoken_opp2 = []
        for k in range(25):
            t = 55.0 + k * 0.1
            rem_red = 23.0 - k * 0.1
            slot_a = _slot_with_verified_cycles("current", "PF_C9", 300.0 - k * 1.1, TrafficLightState.RED, rem_red, green_dur=15.0)
            adv = ctrl.step(t, _moving_tel(42.0, 50.0, ts=t), PreviewState(current=slot_a), route)
            if adv.should_speak:
                spoken_opp2.append((t, adv.voice_event, adv.opportunity_key))

        self.assertEqual(len(spoken_opp2), 1, "Next true green cycle must be allowed to speak again")
        self.assertNotEqual(spoken_opp1[0][2], spoken_opp2[0][2])

    def test_case_10_pending_voice_cancelled_on_stop_hard_brake_reroute_signal_loss_limit_drop(self) -> None:
        """Case 10: Stop, hard brake, reroute, signal loss, or speed-limit drop cancels stale audio and caps bounds."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.0, greenwave_stable_sec=2.0)
        route_ok = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r10")
        slot_ok = _slot_with_verified_cycles("current", "PF_10", 300.0, TrafficLightState.RED, 20.0, green_dur=14.0)

        # (a) Speed limit drops from 60 -> 45 while ref speed was 60 (60 - 10 = 50 > 45) -> conflict revokes!
        ctrl_lim = GreenWaveController(cfg)
        adv1 = ctrl_lim.step(1.0, _moving_tel(55.0, 60.0, ts=1.0), PreviewState(current=slot_ok), route_ok)
        # Ensure active first (at 300m, window [21, 32] -> [33.75, 51.4], wait 55 needs decel to <=51)
        self.assertTrue(adv1.active)
        adv_drop = ctrl_lim.step(1.1, _moving_tel(54.0, 40.0, ts=1.1), PreviewState(current=slot_ok), route_ok)
        self.assertFalse(adv_drop.active)
        self.assertTrue(adv_drop.cancel_pending_audio)
        self.assertEqual(adv_drop.reject_reason, "speed_limit_drop_conflict")

        # (b) Hard braking (>2.5 m/s^2) cancels pending audio immediately
        ctrl_hb = GreenWaveController(cfg)
        ctrl_hb.step(1.0, _moving_tel(45.0, 50.0, ts=1.0), PreviewState(current=slot_ok), route_ok)
        adv_hb = ctrl_hb.step(1.2, _moving_tel(40.0, 50.0, ts=1.2), PreviewState(current=slot_ok), route_ok)  # decel ~6.9 m/s^2
        self.assertFalse(adv_hb.active)
        self.assertTrue(adv_hb.cancel_pending_audio)
        self.assertEqual(adv_hb.reject_reason, "hard_braking_detected")

        # (c) Signal loss cancels pending audio
        ctrl_sl = GreenWaveController(cfg)
        ctrl_sl.step(1.0, _moving_tel(45.0, 50.0, ts=1.0), PreviewState(current=slot_ok), route_ok)
        adv_sl = ctrl_sl.step(1.1, _moving_tel(45.0, 50.0, ts=1.1), PreviewState(current=PreviewSlot(role="current")), route_ok)
        self.assertFalse(adv_sl.active)
        self.assertTrue(adv_sl.cancel_pending_audio)

        # (d) Real CoreEngine voice queue recheck blocks stale accel/decel if player already entered hold or stopped!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w_acc = _write_wav(root / "acc.wav", freq=600.0)
            w_ready = _write_wav(root / "ready.wav", freq=440.0)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            p = vm.create_pack("TestQ")
            vm.import_single_clip(p.pack_id, "ready", w_ready)
            vm.import_single_clip(p.pack_id, "greenwave_accelerate", w_acc)
            vm.switch_pack(p.pack_id)

            ann = VoiceAnnouncer(w_ready, dry_run=True)
            ecfg = AppConfig(recording_enabled=False, timing_cache_path=str(root / "t.json"))
            eng = CoreEngine(
                ecfg,
                voice_manager=vm,
                announcer=ann,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            try:
                # Simulate latest frame already transitioned to hold_speed -> recheck for stale accelerate MUST fail!
                adv_now = evaluate_green_wave_math(
                    dist_a_m=300.0,
                    windows_a=[GreenWindow(20.0, 28.0, "next")],
                    speed_limit_kmh=50.0,
                    current_speed_kmh=42.0,
                )
                adv_now.window_key = "PF_1:直行:ep1"
                adv_now.opportunity_key = "PF_1:直行:ep1"
                eng._latest_frame = EngineFrame(
                    timestamp_mono=10.0,
                    session_id="qtest",
                    frame_seq=1,
                    telemetry=_moving_tel(42.0, 50.0, ts=10.0),
                    semaphores=SemaphoreSnapshot(timestamp_mono=10.0, status=ChannelStatus.ONLINE),
                    route=route_ok,
                    match=TargetMatchResult(),
                    timing=None,
                    preview=PreviewState(current=slot_ok),
                    decision=AnnounceDecision(state_name="OBSERVING"),
                    green_wave=adv_now,
                )
                self.assertFalse(eng._can_still_play_greenwave_now("PF_1:直行:ep1", "greenwave_accelerate"))
                self.assertTrue(eng._can_still_play_greenwave_now("PF_1:直行:ep1", "hold_speed"))

                # Stop announcement preempts active greenwave cleanly
                ann._active_priority = PRIORITY_STOP
                results = []
                queued = ann.trigger_async(
                    clip=vm.resolve_event("greenwave_accelerate"),
                    priority=PRIORITY_GREENWAVE,
                    on_done=lambda r: results.append(r),
                )
                self.assertFalse(queued)
                self.assertEqual(results[0].reason, "suppressed_by_higher_priority_audio")
                ann._active_priority = 0
            finally:
                eng.stop()

    def test_case_11_voice_pack_switching_never_changes_hud_interval_and_never_speaks_numbers(self) -> None:
        """Case 11: Switching numeric pack / tier-only pack / no-new-clip pack / muted -> identical HUD, zero numeric voice."""
        slot_a = _slot_with_verified_cycles("current", "PF_11", 300.0, TrafficLightState.RED, 19.0, green_dur=11.0, err_m=4.5)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r11")

        hud_outputs = []
        for voice_en, tiers, exact in [
            (True, [30, 40, 45, 50], True),
            (True, [30, 40, 45, 50], False),
            (True, [], False),
            (False, None, False),
        ]:
            cfg = AppConfig(greenwave_voice_enabled=voice_en, greenwave_display_confirm_sec=0.0, greenwave_stable_sec=0.5)
            ctrl = GreenWaveController(cfg)
            adv = None
            for i in range(10):
                t = 1.0 + i * 0.1
                adv = ctrl.step(
                    t,
                    _moving_tel(35.0, 50.0, ts=t),
                    PreviewState(current=slot_a),
                    route,
                    discrete_voice_tiers=tiers,
                    supports_exact_integer_voice=exact,
                )
                self.assertNotEqual(adv.voice_event, "greenwave_speed")
                self.assertIsNone(adv.voice_kmh)
            fr = EngineFrame(
                timestamp_mono=2.0,
                session_id="v11",
                frame_seq=1,
                telemetry=_moving_tel(35.0, 50.0, ts=2.0),
                semaphores=SemaphoreSnapshot(timestamp_mono=2.0, status=ChannelStatus.ONLINE),
                route=route,
                match=TargetMatchResult(),
                timing=None,
                preview=PreviewState(current=slot_a),
                decision=AnnounceDecision(state_name="OBSERVING"),
                green_wave=adv,
            )
            hud_outputs.append((adv.display_min_kmh, adv.display_max_kmh, adv.hud_text, format_minimal_greenwave(fr)))

        self.assertEqual(len(set(hud_outputs)), 1, f"HUD must be identical across voice configs: {hud_outputs}")
        self.assertEqual(hud_outputs[0][3], "绿波 · ↑ 40–45 km/h")

    def test_case_12_disjoint_segments_never_bridge_infeasible_gap(self) -> None:
        """Case 12: Two feasible segments separated by infeasible gap -> displays only one continuous valid segment."""
        # d=400m, limit=60, current=46:
        # Window cur [0, 27.5] -> speed >= 52.36 (feasible ~53..56 km/h within +10 boost!)
        # Window next [31.5, 36.5] -> speed [39.45, 45.7] (feasible ~42..45 km/h within comfort drop!)
        # Gap in between: 46..52 km/h is RED (infeasible)!
        w_cur = GreenWindow(0.0, 27.5, "cur", is_current_green=True)
        w_next = GreenWindow(31.5, 36.5, "next", is_current_green=False)
        adv = evaluate_green_wave_math(
            dist_a_m=400.0,
            windows_a=[w_cur, w_next],
            speed_limit_kmh=60.0,
            current_speed_kmh=46.0,
            reaction_sec=0.5,
        )
        self.assertTrue(adv.active)
        self.assertGreaterEqual(len(adv.intervals_a), 2, f"Expected 2 disjoint segments, got {adv.intervals_a}")
        # Chosen segment MUST NOT bridge the gap (every integer inside [lo, hi] must pass one single window)
        d_lo, d_hi = adv.display_min_kmh, adv.display_max_kmh
        self.assertFalse(d_lo <= 45 and d_hi >= 53, f"Bridged infeasible gap: [{d_lo}, {d_hi}]")
        w_used = w_cur if "cur" in adv.window_key else w_next
        for k in range(d_lo, d_hi + 1):
            self.assertTrue(
                kinematic_arrival_within_window(
                    distance_m=400.0,
                    distance_error_m=0.0,
                    current_speed_kmh=46.0,
                    target_speed_kmh=float(k),
                    window=w_used,
                    reaction_sec=0.5,
                ),
                f"Integer speed {k} inside displayed [{d_lo}, {d_hi}] failed kinematic check!",
            )

    def test_case_13_locked_reference_speed_prevents_cascading_slowdown(self) -> None:
        """Case 13: Player slows 50 -> 45 -> 40 -> 35 while controller recalculates -> ref speed stays 50, floor stays >= 40."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.0, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="r13")

        # Start at 50 km/h on 50 km/h road -> locked ref = 50 -> floor = 40.0 km/h
        slot_init = _slot_with_verified_cycles("current", "PF_13", 600.0, TrafficLightState.RED, 44.0, green_dur=13.0)
        adv1 = ctrl.step(10.0, _moving_tel(50.0, 50.0, ts=10.0), PreviewState(current=slot_init), route)
        self.assertTrue(adv1.active)
        self.assertEqual(adv1.reference_speed_kmh, 50.0)
        self.assertGreaterEqual(adv1.display_min_kmh, 40)

        # Player progressively slows down while controller recalculates; window drifts slower -> MUST NOT cascade to 32/26!
        for idx, (spd, red_rem) in enumerate([(45.0, 48.0), (40.0, 52.0), (35.0, 58.0), (32.0, 62.0)]):
            t = 10.5 + idx * 0.5
            # Even with a 1-frame brief dropout between steps, ref speed must NOT reset to lower speed!
            slot_step = _slot_with_verified_cycles("current", "PF_13", 580.0 - idx * 10.0, TrafficLightState.RED, red_rem, green_dur=14.0)
            adv = ctrl.step(t, _moving_tel(spd, 50.0, ts=t), PreviewState(current=slot_step), route)
            if adv.active:
                self.assertEqual(adv.reference_speed_kmh, 50.0)
                self.assertGreaterEqual(adv.display_min_kmh, 40, f"Cascading slowdown leaked below 40: {adv.display_min_kmh}")

    def test_heavy_load_uphill_insufficient_accel_gives_up_quietly(self) -> None:
        """Section 3.2 item 6: Uphill truck failing to gain speed stops urging acceleration."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0, greenwave_reaction_sec=1.5)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="uphill")

        dist = 300.0
        red_rem = 19.0
        gave_up_reason = ""
        for i in range(60):  # 6.0 seconds struggling uphill at almost flat 35 km/h
            t = i * 0.1
            spd = 35.0 + 0.05 * i  # ~0.14 m/s^2 weak accel on steep uphill
            slot_a = _slot_with_verified_cycles("current", "PF_HILL", dist, TrafficLightState.RED, red_rem, green_dur=11.0, err_m=4.5)
            adv = ctrl.step(t, _moving_tel(spd, 50.0, ts=t, pitch_turns=0.015), PreviewState(current=slot_a), route)
            if i > 20 and not adv.active:
                gave_up_reason = adv.reject_reason
                break
            dist -= (spd / 3.6) * 0.1
            red_rem -= 0.1

        self.assertIn(gave_up_reason, ("insufficient_accel_capability", "kinematic_or_too_narrow_for_a"))

    def test_debug_logger_off_by_default_and_logs_state_changes_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td) / "gw_logs"
            # Disabled by default -> creates zero files
            off_logger = GreenWaveDebugLogger(log_dir, session_id="off", enabled=False)
            tel = _moving_tel(42.0, 50.0, ts=1.0)
            prev = PreviewState(current=_slot_with_verified_cycles("current", "PF_L", 300.0, TrafficLightState.RED, 20.0))
            adv = evaluate_green_wave_math(
                dist_a_m=300.0, windows_a=[GreenWindow(21.0, 30.0, "next")], speed_limit_kmh=50.0, current_speed_kmh=42.0
            )
            off_logger.observe_frame(1.0, tel, prev, adv)
            off_logger.close()
            self.assertFalse(log_dir.exists())

            # Enabled -> logs only on state change
            on_logger = GreenWaveDebugLogger(log_dir, session_id="on", enabled=True)
            on_logger.observe_frame(1.0, tel, prev, adv)
            on_logger.observe_frame(1.1, tel, prev, adv)  # identical state -> deduplicated
            adv_off = evaluate_green_wave_math(
                dist_a_m=200.0, windows_a=[GreenWindow(28.0, 36.0, "next")], speed_limit_kmh=50.0, current_speed_kmh=50.0
            )
            on_logger.observe_frame(1.2, tel, prev, adv_off)
            on_logger.close()

            lines = [json.loads(ln) for ln in on_logger.file_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0]["active"])
            self.assertFalse(lines[1]["active"])
            self.assertEqual(lines[1]["reject_reason"], "crawl_or_comfort_floor_rejected")

    def test_all_three_v2_voice_events_trigger_and_resolve_real_builtin_clips(self) -> None:
        """Verify accelerate, hold_speed, and decelerate each trigger and resolve real builtin_default PCM clips."""
        packs_root = Path(__file__).resolve().parents[1] / "data" / "voice_packs"
        if not (packs_root / "builtin_default" / "manifest.json").exists():
            self.skipTest("builtin_default pack not present")

        vm = VoicePackManager(packs_root, active_pack_id="builtin_default", auto_bootstrap_builtin=False)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="v2_3ev")
        scenarios = [
            # (name, speed_kmh, limit_kmh, dist_m, red_rem, green_dur, expected_event, expected_clip_id)
            ("accelerate", 35.0, 50.0, 300.0, 19.0, 11.0, "greenwave_accelerate", "greenwave_accelerate"),
            ("hold", 44.0, 50.0, 480.0, 35.0, 12.0, "hold_speed", "greenwave_hold"),
            ("decelerate", 52.0, 60.0, 480.0, 35.0, 10.2, "greenwave_decelerate", "greenwave_decelerate"),
        ]

        for name, spd, lim, dist_m, red_rem, gdur, exp_ev, exp_clip in scenarios:
            cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0)
            ctrl = GreenWaveController(cfg)
            triggered = []
            for i in range(25):
                t = 10.0 + i * 0.1
                slot = _slot_with_verified_cycles("current", f"PF_{name}", dist_m, TrafficLightState.RED, red_rem, green_dur=gdur, err_m=0.0)
                adv = ctrl.step(t, _moving_tel(spd, lim, ts=t), PreviewState(current=slot), route)
                if adv.should_speak:
                    triggered.append(adv)
            self.assertEqual(len(triggered), 1, f"{name} should trigger exactly once")
            self.assertEqual(triggered[0].voice_event, exp_ev)
            self.assertIsNone(triggered[0].voice_kmh)

            clip = vm.resolve_event(triggered[0].voice_event)
            self.assertIsNotNone(clip, f"builtin_default must resolve real clip for {exp_ev}")
            self.assertEqual(clip.clip_id, exp_clip)

            ann = VoiceAnnouncer(Path("nonexistent.wav"), dry_run=True)
            res = ann.play_blocking_test(clip=clip)
            self.assertTrue(res.played)
            self.assertEqual(res.reason, "dry_run_ok")

    def test_active_greenwave_audio_not_truncated_on_normal_exit_but_aborted_on_urgent_stop(self) -> None:
        """Real-drive regression: normal exit/action shift must not chop an active 2.1s clip; urgent abort still works."""
        with tempfile.TemporaryDirectory() as td:
            wav_p = _write_wav(Path(td) / "gw_hold.wav", freq=520.0, dur_sec=0.35)
            ann = VoiceAnnouncer(wav_p, dry_run=True, simulate_dry_run_duration=True)
            ann.start()
            try:
                # 1. Non-urgent cancel (abort_active=False) lets already-playing clip finish cleanly
                results_a = []
                started = []
                ann.trigger_async(
                    priority=PRIORITY_GREENWAVE,
                    on_start=lambda ts, lbl: started.append(ts),
                    on_done=lambda r: results_a.append(r),
                )
                deadline = time.monotonic() + 1.0
                while not started and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(started)
                ann.cancel_pending(max_priority=PRIORITY_GREENWAVE, abort_active=False)
                deadline = time.monotonic() + 1.5
                while not results_a and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(results_a), 1)
                self.assertTrue(results_a[0].played)
                self.assertFalse(results_a[0].preempted)
                self.assertEqual(results_a[0].reason, "dry_run_ok")

                # 2. Urgent cancel (abort_active=True, e.g. hard brake / stop / pause) still aborts immediately
                results_b = []
                started_b = []
                ann.trigger_async(
                    priority=PRIORITY_GREENWAVE,
                    on_start=lambda ts, lbl: started_b.append(ts),
                    on_done=lambda r: results_b.append(r),
                )
                deadline = time.monotonic() + 1.0
                while not started_b and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(started_b)
                ann.cancel_pending(max_priority=PRIORITY_GREENWAVE, abort_active=True)
                deadline = time.monotonic() + 1.0
                while not results_b and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(results_b), 1)
                self.assertTrue(results_b[0].preempted)
            finally:
                ann.stop()

        # 3. After already spoken in an opportunity, shifting accelerate -> hold must NOT emit cancel_pending_audio
        cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=1.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="no_chop")
        slot_acc = _slot_with_verified_cycles("current", "PF_NC", 300.0, TrafficLightState.RED, 19.0, green_dur=11.0, err_m=4.5)
        spoken_yet = False
        for i in range(15):
            t = 10.0 + i * 0.1
            adv = ctrl.step(t, _moving_tel(35.0, 50.0, ts=t), PreviewState(current=slot_acc), route)
            if adv.should_speak:
                spoken_yet = True
        self.assertTrue(spoken_yet)
        # Now player enters interval (42 km/h) -> must NOT emit cancel_pending_audio!
        adv_enter = ctrl.step(11.6, _moving_tel(42.0, 50.0, ts=11.6), PreviewState(current=slot_acc), route)
        self.assertTrue(adv_enter.active)
        self.assertEqual(adv_enter.action, "hold_speed")
        self.assertFalse(adv_enter.cancel_pending_audio)

    def test_left_turn_approach_remains_active_past_75m_and_only_suppresses_imminent_fast_turn(self) -> None:
        """Real-drive regression: urban left-turn green wave stays active at 74m/45kmh; suppresses only <35m & >42kmh."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.0, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="lturn")

        # 98m -> 74.3m -> 45m at 45 km/h with 15.5s green remaining: must stay active!
        for idx, dist_m in enumerate((98.4, 74.3, 45.0)):
            t = 10.0 + idx * 0.5
            slot_lt = _slot_with_verified_cycles(
                "current", "PF_LT", dist_m, TrafficLightState.GREEN, 16.0 - idx * 0.5, green_dur=20.0, err_m=4.5, direction_label="左转"
            )
            adv = ctrl.step(t, _moving_tel(45.0, 50.0, ts=t), PreviewState(current=slot_lt), route)
            self.assertTrue(adv.active, f"Left-turn green wave must remain active at {dist_m}m")

        # At 30m and 45 km/h (imminent high-speed turn): conservatively suppressed
        slot_imm_fast = _slot_with_verified_cycles(
            "current", "PF_LT", 30.0, TrafficLightState.GREEN, 14.0, green_dur=20.0, err_m=4.5, direction_label="左转"
        )
        adv_fast = ctrl.step(12.0, _moving_tel(45.0, 50.0, ts=12.0), PreviewState(current=slot_imm_fast), route)
        self.assertFalse(adv_fast.active)
        self.assertEqual(adv_fast.reject_reason, "sharp_turn_ahead")

        # If player smoothly slowed to 38 km/h for the turn at 30m (fresh gentle approach): remains smoothly active!
        ctrl_slow = GreenWaveController(cfg)
        adv_slow = ctrl_slow.step(12.5, _moving_tel(38.0, 50.0, ts=12.5), PreviewState(current=slot_imm_fast), route)
        self.assertTrue(adv_slow.active)

    def test_brief_speed_limit_dropout_holds_active_green_wave_without_flash(self) -> None:
        """Real-drive regression: brief ETS2 prefab speed_limit=0 (~3-5s) must not blank an active green wave."""
        cfg = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="sl_drop")

        # 1. Establish active continuous AB green wave at 48 km/h (limit 50)
        t = 10.0
        dist_a = 300.0
        dist_b = 570.0
        for _ in range(25):  # 2.5s -> display confirmed + voice triggered once
            slot_a = _slot_with_verified_cycles("current", "PF_A", dist_a, TrafficLightState.GREEN, 26.0 - (t - 10.0), green_dur=30.0, err_m=4.5)
            slot_b = _slot_with_verified_cycles("next", "PF_B", dist_b, TrafficLightState.RED, 34.0 - (t - 10.0), green_dur=22.0, err_m=4.5)
            adv = ctrl.step(t, _moving_tel(48.0, 50.0, ts=t), PreviewState(current=slot_a, next_intersection=slot_b), route)
            t += 0.1
            dist_a -= 48.0 / 3.6 * 0.1
            dist_b -= 48.0 / 3.6 * 0.1
        self.assertTrue(adv.active)
        self.assertEqual(adv.scope, "ab")
        orig_opp = adv.opportunity_key

        # 2. ETS2 prefab connector drops speed_limit to 0 for 4.0s -> must stay continuously active!
        respeak_count = 0
        for _ in range(40):
            slot_a = _slot_with_verified_cycles("current", "PF_A", dist_a, TrafficLightState.GREEN, 26.0 - (t - 10.0), green_dur=30.0, err_m=4.5)
            slot_b = _slot_with_verified_cycles("next", "PF_B", dist_b, TrafficLightState.RED, 34.0 - (t - 10.0), green_dur=22.0, err_m=4.5)
            adv = ctrl.step(t, _moving_tel(48.0, 0.0, ts=t), PreviewState(current=slot_a, next_intersection=slot_b), route)
            self.assertTrue(adv.active, f"Green wave must hold during brief speed_limit=0 at t={t:.1f}")
            self.assertEqual(adv.opportunity_key, orig_opp)
            self.assertIn("限速暂保", adv.basis_text)
            if adv.should_speak:
                respeak_count += 1
            t += 0.1
            dist_a -= 48.0 / 3.6 * 0.1
            dist_b -= 48.0 / 3.6 * 0.1
        self.assertEqual(respeak_count, 0)

        # 3. Speed limit recovers to 50 -> seamless continuation, no duplicate speech
        slot_a = _slot_with_verified_cycles("current", "PF_A", dist_a, TrafficLightState.GREEN, 26.0 - (t - 10.0), green_dur=30.0, err_m=4.5)
        slot_b = _slot_with_verified_cycles("next", "PF_B", dist_b, TrafficLightState.RED, 34.0 - (t - 10.0), green_dur=22.0, err_m=4.5)
        adv_rec = ctrl.step(t, _moving_tel(48.0, 50.0, ts=t), PreviewState(current=slot_a, next_intersection=slot_b), route)
        self.assertTrue(adv_rec.active)
        self.assertEqual(adv_rec.opportunity_key, orig_opp)
        self.assertNotIn("限速暂保", adv_rec.basis_text)
        self.assertFalse(adv_rec.should_speak)

        # 4. Different intersection with speed_limit=0 must NOT inherit previous road's speed limit
        slot_other = _slot_with_verified_cycles("current", "PF_OTHER", 220.0, TrafficLightState.GREEN, 20.0, green_dur=25.0, err_m=4.5)
        adv_other = ctrl.step(t + 0.2, _moving_tel(48.0, 0.0, ts=t + 0.2), PreviewState(current=slot_other), route)
        self.assertFalse(adv_other.active)
        self.assertEqual(adv_other.reject_reason, "speed_limit_unknown")

        # 5. Prolonged speed_limit=0 (> 6.0s) on same intersection revokes conservatively
        ctrl2 = GreenWaveController(AppConfig(greenwave_display_confirm_sec=0.0, greenwave_stable_sec=2.0))
        slot_hold = _slot_with_verified_cycles("current", "PF_H", 260.0, TrafficLightState.GREEN, 26.0, green_dur=30.0, err_m=4.5)
        self.assertTrue(ctrl2.step(20.0, _moving_tel(45.0, 50.0, ts=20.0), PreviewState(current=slot_hold), route).active)
        # At 25.5s (5.5s missing) -> still held
        self.assertTrue(ctrl2.step(25.5, _moving_tel(45.0, 0.0, ts=25.5), PreviewState(current=slot_hold), route).active)
        # At 26.2s (6.2s missing > 6.0s grace) -> revoked as speed_limit_unknown
        adv_exp = ctrl2.step(26.2, _moving_tel(45.0, 0.0, ts=26.2), PreviewState(current=slot_hold), route)
        self.assertFalse(adv_exp.active)
        self.assertEqual(adv_exp.reject_reason, "speed_limit_unknown")

    def test_near_junction_green_onset_mode_floor_18_toggle_crawl_and_smooth_green_handover(self) -> None:
        """Near-onset mode (<=150m & <=12s, 18 km/h floor): activates cleanly, keeps crawl guards, smooth RED->GREEN."""
        route = RouteSnapshot(timestamp_mono=0.0, status=ChannelStatus.ONLINE, route_hash="near_onset")

        # 1. User toggle OFF -> strict 70% limit floor (35 km/h on 50 road) rejects 95m/9s at 35 km/h
        cfg_off = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0, greenwave_near_onset_enabled=False)
        ctrl_off = GreenWaveController(cfg_off)
        slot_near = _slot_with_verified_cycles("current", "PF_NO", 95.0, TrafficLightState.RED, 9.0, green_dur=20.0, err_m=4.5, direction_label="左转")
        adv_off = None
        for i in range(10):
            t = 10.0 + i * 0.1
            adv_off = ctrl_off.step(t, _moving_tel(35.0, 50.0, ts=t), PreviewState(current=slot_near), route)
        self.assertFalse(adv_off.active)
        self.assertEqual(adv_off.reject_reason, "crawl_or_comfort_floor_rejected")

        # 2. User toggle ON (default 150m / 12s / 18 km/h floor) -> activates cleanly with locked drop cap
        cfg_on = AppConfig(greenwave_display_confirm_sec=0.5, greenwave_stable_sec=2.0, greenwave_near_onset_enabled=True)
        ctrl_on = GreenWaveController(cfg_on)
        adv_on = None
        for i in range(10):
            t = 10.0 + i * 0.1
            d = 95.0 - (35.0 / 3.6) * (i * 0.1)
            rem = 9.0 - i * 0.1
            sl = _slot_with_verified_cycles("current", "PF_NO", d, TrafficLightState.RED, rem, green_dur=20.0, err_m=4.5, direction_label="左转")
            adv_on = ctrl_on.step(t, _moving_tel(35.0, 50.0, ts=t), PreviewState(current=sl), route)
        self.assertTrue(adv_on.active)
        self.assertGreaterEqual(adv_on.display_min_kmh, 28)  # 35 * 0.8 = 28 (20% drop cap preserved)
        self.assertIn("近距启绿", adv_on.basis_text)

        # 3. 18 km/h floor blocks very slow startup (12 km/h at 140m / 10s red)
        ctrl_start = GreenWaveController(cfg_on)
        sl_start = _slot_with_verified_cycles("current", "PF_ST", 140.0, TrafficLightState.RED, 10.0, green_dur=20.0, err_m=4.5)
        adv_start = ctrl_start.step(20.0, _moving_tel(12.0, 50.0, ts=20.0), PreviewState(current=sl_start), route)
        self.assertFalse(adv_start.active)

        # 4. Long red crawl (300m/35s & 140m/18s) and fast approach (140m/10s @ 50km/h) still rejected
        for d0, rem0, spd0 in ((300.0, 35.0, 50.0), (140.0, 18.0, 50.0), (140.0, 10.0, 50.0)):
            c_reg = GreenWaveController(cfg_on)
            sl_reg = _slot_with_verified_cycles("current", "PF_CR", d0, TrafficLightState.RED, rem0, green_dur=20.0, err_m=4.5)
            adv_reg = c_reg.step(30.0, _moving_tel(spd0, 50.0, ts=30.0), PreviewState(current=sl_reg), route)
            self.assertFalse(adv_reg.active, f"Crawl/fast approach ({d0}m/{rem0}s@{spd0}kmh) must be rejected")

        # 5. Smooth RED -> ORANGE_TO_GREEN -> GREEN handover at 24 km/h (35m at green): no sudden drop or jump to accel!
        ctrl_ho = GreenWaveController(cfg_on)
        pre_adv = None
        post_adv = None
        speaks = 0
        for i in range(55):
            dt_s = i * 0.1
            t = 40.0 + dt_s
            t_to_g = 4.0 - dt_s
            d = 35.0 + (24.0 / 3.6) * t_to_g
            if t_to_g > 1.0:
                sl = _slot_with_verified_cycles("current", "PF_HO", d, TrafficLightState.RED, t_to_g - 1.0, green_dur=20.0, err_m=4.5, direction_label="左转")
            elif t_to_g > 0.0:
                sl = _slot_with_verified_cycles("current", "PF_HO", d, TrafficLightState.ORANGE_TO_GREEN, t_to_g, green_dur=20.0, err_m=4.5, direction_label="左转")
            else:
                sl = _slot_with_verified_cycles("current", "PF_HO", d, TrafficLightState.GREEN, 20.0 + t_to_g, green_dur=20.0, err_m=4.5, direction_label="左转")
            adv = ctrl_ho.step(t, _moving_tel(24.0, 50.0, ts=t), PreviewState(current=sl), route)
            if adv.should_speak:
                speaks += 1
            if i == 39:
                pre_adv = adv
            elif i == 41:
                post_adv = adv
        self.assertIsNotNone(pre_adv)
        self.assertIsNotNone(post_adv)
        self.assertTrue(pre_adv.active)
        self.assertTrue(post_adv.active, "Near-onset green wave must smoothly carry over on RED/OTG->GREEN")
        self.assertEqual(post_adv.opportunity_key, pre_adv.opportunity_key)
        self.assertEqual(post_adv.action, "hold_speed")
        self.assertIn("近距启绿延续", post_adv.basis_text)
        self.assertEqual(speaks, 1)


if __name__ == "__main__":
    unittest.main()
