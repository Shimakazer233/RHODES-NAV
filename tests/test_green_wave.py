"""P2 tests: Green Wave speed advisory fixed test vectors (Section 2.2) & dynamic controller."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.config import AppConfig
from ets2_greenlight.green_wave import (
    GreenWaveController,
    GreenWindow,
    compute_uniform_speed_interval,
    evaluate_green_wave_math,
    format_integer_bounds,
)
from ets2_greenlight.models import (
    ChannelStatus,
    PreviewSlot,
    PreviewState,
    RouteSnapshot,
    TelemetrySnapshot,
    TimingEstimate,
    TrafficLightState,
)


def _moving_tel(speed_kmh: float = 40.0, limit_kmh: float = 50.0, *, paused: bool = False) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=10.0,
        status=ChannelStatus.ONLINE,
        sdk_active=True,
        heartbeat_alive=True,
        game_running=True,
        paused=paused,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=4,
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
        direction_label="直行",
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


class TestGreenWaveVectors(unittest.TestCase):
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
        # When current speed is 40 -> hold_speed!
        adv_hold = evaluate_green_wave_math(
            dist_a_m=300.0,
            windows_a=[GreenWindow(24.0, 30.0, "next")],
            dist_b_m=600.0,
            windows_b=[GreenWindow(50.0, 60.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=40.0,
            discrete_voice_tiers=[30, 35, 40, 45, 50],
            supports_exact_integer_voice=False,
        )
        self.assertTrue(adv_hold.active)
        self.assertEqual(adv_hold.scope, "ab")
        self.assertEqual(adv_hold.intersection_count, 2)
        self.assertAlmostEqual(adv_hold.speed_min_kmh, 36.0, places=2)
        self.assertAlmostEqual(adv_hold.speed_max_kmh, 43.2, places=2)
        self.assertEqual(adv_hold.display_min_kmh, 36)
        self.assertEqual(adv_hold.display_max_kmh, 43)
        self.assertEqual(adv_hold.action, "hold_speed")
        self.assertEqual(adv_hold.voice_event, "hold_speed")
        self.assertIn("连续 2 个路口 · 36–43 km/h · 保持车速", adv_hold.display_text)

        # When current speed is 48 (needs decel): can pick 40, MUST NOT pick 45!
        adv_dec = evaluate_green_wave_math(
            dist_a_m=300.0,
            windows_a=[GreenWindow(24.0, 30.0, "next")],
            dist_b_m=600.0,
            windows_b=[GreenWindow(50.0, 60.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=48.0,
            discrete_voice_tiers=[30, 35, 40, 45, 50],
            supports_exact_integer_voice=False,
        )
        self.assertTrue(adv_dec.active)
        self.assertEqual(adv_dec.scope, "ab")
        self.assertEqual(adv_dec.recommended_kmh, 40)
        self.assertNotEqual(adv_dec.recommended_kmh, 45)
        self.assertEqual(adv_dec.voice_event, "greenwave_speed")
        self.assertEqual(adv_dec.voice_kmh, 40)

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

    def test_vector_6_interval_41_44_with_only_5kmh_tiers_never_speaks_40_or_45(self) -> None:
        # Construct exact [41, 44] km/h interval: d=440m -> 3.6*440/44 = 36s, 3.6*440/41 = 38.634146s
        win = GreenWindow(36.0, 3.6 * 440.0 / 41.0, "next")
        # Case A: current speed 48 -> must NOT speak 40 or 45; range_only visual!
        adv_range = evaluate_green_wave_math(
            dist_a_m=440.0,
            windows_a=[win],
            speed_limit_kmh=50.0,
            current_speed_kmh=48.0,
            discrete_voice_tiers=[30, 35, 40, 45, 50],
            supports_exact_integer_voice=False,
        )
        self.assertTrue(adv_range.active)
        self.assertEqual(adv_range.display_min_kmh, 41)
        self.assertEqual(adv_range.display_max_kmh, 44)
        self.assertIsNone(adv_range.recommended_kmh)
        self.assertEqual(adv_range.voice_event, "")
        self.assertIsNone(adv_range.voice_kmh)
        self.assertEqual(adv_range.action, "range_only")

        # Case B: current speed 42 -> CAN hold_speed!
        adv_hold = evaluate_green_wave_math(
            dist_a_m=440.0,
            windows_a=[win],
            speed_limit_kmh=50.0,
            current_speed_kmh=42.0,
            discrete_voice_tiers=[30, 35, 40, 45, 50],
            supports_exact_integer_voice=False,
        )
        self.assertTrue(adv_hold.active)
        self.assertEqual(adv_hold.action, "hold_speed")
        self.assertEqual(adv_hold.voice_event, "hold_speed")

    def test_vector_7_revocations_and_stability_and_no_proactive_acceleration(self) -> None:
        cfg = AppConfig(greenwave_stable_sec=2.0)
        ctrl = GreenWaveController(cfg)
        route_ok = RouteSnapshot(timestamp_mono=10.0, status=ChannelStatus.ONLINE, route_hash="r1")

        # Slot A: RED with 23s remaining + 15s green -> adjusted window [24, 36]s; at 300m -> [30, 45] km/h
        slot_a = _slot_with_verified_cycles("current", "PF_1", 300.0, TrafficLightState.RED, 23.0, green_dur=15.0)
        prev = PreviewState(current=slot_a, route_mode="route_indexed")

        # 1. Stability gating: active immediately visually, voice triggers only after 2.0s stable & only once!
        spoken_times = []
        for i in range(25):
            t = 10.0 + i * 0.1
            adv = ctrl.step(t, _moving_tel(40.0, 50.0), prev, route_ok)
            self.assertTrue(adv.active)
            if adv.should_speak:
                spoken_times.append(t)
        self.assertEqual(len(spoken_times), 1)
        self.assertGreaterEqual(spoken_times[0] - 10.0, 2.0)

        # 2. Reroute revokes immediately and cancels pending audio
        route_re = RouteSnapshot(timestamp_mono=13.0, status=ChannelStatus.ONLINE, route_hash="r2", rerouted=True)
        adv_re = ctrl.step(13.0, _moving_tel(40.0, 50.0), prev, route_re)
        self.assertFalse(adv_re.active)
        self.assertTrue(adv_re.cancel_pending_audio)
        self.assertEqual(adv_re.reject_reason, "route_rerouted")

        # 3. Unknown speed limit suppresses advice
        adv_nolim = ctrl.step(13.5, _moving_tel(40.0, 0.0), prev, route_ok)
        self.assertFalse(adv_nolim.active)
        self.assertEqual(adv_nolim.reject_reason, "speed_limit_unknown")

        # 4. Lane uncertain suppresses advice
        prev_unc = PreviewState(
            current=_slot_with_verified_cycles("current", "PF_1", 300.0, TrafficLightState.RED, 23.0, lane_uncertain=True)
        )
        adv_unc = ctrl.step(14.0, _moving_tel(40.0, 50.0), prev_unc, route_ok)
        self.assertFalse(adv_unc.active)
        self.assertIn("lane_uncertain", adv_unc.reject_reason)

        # 4b. Unconfirmed direction (or multi-phase label) strictly suppresses Green Wave advice
        slot_unk_dir = _slot_with_verified_cycles("current", "PF_1", 300.0, TrafficLightState.RED, 23.0)
        slot_unk_dir.direction_label = "方向待确认"
        adv_unk = ctrl.step(14.2, _moving_tel(40.0, 50.0), PreviewState(current=slot_unk_dir), route_ok)
        self.assertFalse(adv_unk.active)
        self.assertIn("direction_uncertain", adv_unk.reject_reason)

        # 5. Stopped yields to stop reminder
        adv_stop = ctrl.step(14.5, _moving_tel(0.0, 50.0), prev, route_ok, is_stopped=True)
        self.assertFalse(adv_stop.active)
        self.assertEqual(adv_stop.reject_reason, "stopped_or_low_speed")

        # 6. No proactive acceleration in v1: current speed 25 km/h when window requires 36..45 -> hidden!
        adv_no_acc = evaluate_green_wave_math(
            dist_a_m=300.0,
            windows_a=[GreenWindow(24.0, 30.0, "next")],
            speed_limit_kmh=50.0,
            current_speed_kmh=25.0,
        )
        self.assertFalse(adv_no_acc.active)

        # 7. Distance error >= distance -> rejected!
        self.assertIsNone(
            compute_uniform_speed_interval(
                distance_m=15.0,
                distance_error_m=15.0,
                window=GreenWindow(2.0, 10.0, "next"),
                min_speed_kmh=20.0,
                max_speed_kmh=50.0,
            )
        )

        # 8. Integer bounds without forced rounding when no integer exists inside [40.2, 40.8]
        self.assertEqual(format_integer_bounds(40.2, 40.8), (None, None))
        self.assertEqual(format_integer_bounds(36.0, 43.2), (36, 43))


if __name__ == "__main__":
    unittest.main()
