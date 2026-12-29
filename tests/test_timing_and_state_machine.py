"""Unit tests for lane matching, timing semantics, and announcement state machine (Section 5 & 7.1)."""

from __future__ import annotations

import unittest

from ets2_greenlight.config import AppConfig
from ets2_greenlight.geometry import yaw_quat_from_heading_turns
from ets2_greenlight.matcher import LaneTrafficLightMatcher
from ets2_greenlight.models import ChannelStatus, SemaphoreItem, SemaphoreKind, TelemetrySnapshot, TrafficLightState
from ets2_greenlight.state_machine import AnnouncementStateMachine
from ets2_greenlight.timing import TimingEstimator


def make_tel(
    ts: float,
    *,
    speed_kmh: float = 0.0,
    x: float = 0.0,
    z: float = 0.0,
    heading: float = 0.0,  # North (-Z)
    paused: bool = False,
    gear: int = 1,
    lights_reverse: bool = False,
    blinker_left: bool = False,
) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=ts,
        status=ChannelStatus.ONLINE,
        backend="test",
        game_running=True,
        sdk_active=True,
        paused=paused,
        heartbeat_alive=True,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=gear,
        lights_reverse=lights_reverse,
        blinker_left=blinker_left,
        world_x=x,
        world_y=0.0,
        world_z=z,
        heading_turns=heading,
    )


def make_lamp(
    lamp_id: int,
    *,
    x: float = 0.0,
    z: float = -25.0,
    heading: float = 0.0,
    state: int = TrafficLightState.RED,
    remaining: float = 10.0,
    slot: int = 0,
) -> SemaphoreItem:
    qw, qx, qy, qz = yaw_quat_from_heading_turns(heading)
    return SemaphoreItem(
        slot_index=slot,
        lamp_id=lamp_id,
        kind=SemaphoreKind.TRAFFIC_LIGHT,
        state=state,
        time_remaining=remaining,
        local_x=x,
        local_y=4.0,
        local_z=z,
        cx=0,
        cz=0,
        world_x=x,
        world_y=4.0,
        world_z=z,
        qw=qw,
        qx=qx,
        qy=qy,
        qz=qz,
    )


class TestTimingAndStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = AppConfig(lead_time_sec=5.0, audio_latency_sec=0.12, stop_hold_sec=1.5)

    def test_direct_red_to_green_triggers_once_at_5_12s_crossing(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        timing.register_verified_timing("IX_0_-25", mode="direct_verified")
        sm = AnnouncementStateMachine(self.cfg, session_id="s1")

        triggers = []
        # Stopped from t=0.0 to t=10.0 while remaining counts down from 9.0 to 0.0
        for step in range(95):
            t = step * 0.1
            rem = max(0.0, 9.0 - t)
            state = TrafficLightState.GREEN if t >= 9.0 else TrafficLightState.RED
            tel = make_tel(t, speed_kmh=0.0)
            lamp = make_lamp(10, z=-25.0, state=state, remaining=rem if state == TrafficLightState.RED else 15.0)
            m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
            est = timing.observe(m.target_group_id, lamp, t)
            dec = sm.step(t, tel, m, est)
            if dec.should_speak:
                triggers.append((round(t, 2), round(dec.eta_to_green_sec, 2)))

        self.assertEqual(len(triggers), 1)
        # Should trigger right around remaining crossing 5.12s (t ~= 3.9s, eta ~= 5.1s -> lead ~= 5.1s)
        trig_t, trig_eta = triggers[0]
        self.assertGreaterEqual(trig_eta, 4.9)
        self.assertLessEqual(trig_eta, 5.15)
        self.assertAlmostEqual(9.0 - (trig_t + self.cfg.audio_latency_sec), 5.0, delta=0.15)

    def test_red_yellow_transition_learning_and_no_double_add(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        sm = AnnouncementStateMachine(self.cfg, session_id="s2")

        # Cycle 1: Unknown intersection -> observes RED(2) -> ORANGE_TO_GREEN(4, 2.0s) -> GREEN(8)
        # First visit stays silent during RED because transition is unverified!
        cycle1_triggers = 0
        for step in range(120):
            t = step * 0.1
            if t < 6.0:
                st, rem = TrafficLightState.RED, 6.0 - t
            elif t < 8.0:
                st, rem = TrafficLightState.ORANGE_TO_GREEN, 8.0 - t
            else:
                st, rem = TrafficLightState.GREEN, 12.0 - t
            tel = make_tel(t, speed_kmh=0.0)
            lamp = make_lamp(20, z=-25.0, state=st, remaining=rem)
            m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
            est = timing.observe(m.target_group_id, lamp, t)
            dec = sm.step(t, tel, m, est)
            if dec.should_speak:
                cycle1_triggers += 1

        self.assertEqual(cycle1_triggers, 0)
        prof = timing.get_verified_profile("IX_0_-25")
        self.assertIsNotNone(prof)
        self.assertEqual(prof.mode, "red_yellow_verified")
        self.assertAlmostEqual(prof.orange_to_green_sec, 2.0, delta=0.15)

        # Cycle 2 at same intersection: RED(8s -> 0) + OTG(2s -> 0) -> GREEN at t=22.0s
        # Trigger should fire when RED remaining ~= 3.12s (since 3.12 + 2.0 = 5.12s)!
        cycle2_triggers = []
        for step in range(120, 240):
            t = step * 0.1
            dt = t - 12.0
            if dt < 8.0:
                st, rem = TrafficLightState.RED, 8.0 - dt
            elif dt < 10.0:
                st, rem = TrafficLightState.ORANGE_TO_GREEN, 10.0 - dt
            else:
                st, rem = TrafficLightState.GREEN, 15.0
            tel = make_tel(t, speed_kmh=0.0)
            lamp = make_lamp(20, z=-25.0, state=st, remaining=rem)
            m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
            est = timing.observe(m.target_group_id, lamp, t)
            # Inside OTG phase, verify ETA does NOT double-add +2.0s!
            if st == TrafficLightState.ORANGE_TO_GREEN and est.eta_to_green_sec is not None:
                self.assertAlmostEqual(est.eta_to_green_sec, rem, delta=0.05)
            dec = sm.step(t, tel, m, est)
            if dec.should_speak:
                cycle2_triggers.append((round(t, 2), round(rem, 2), round(dec.eta_to_green_sec, 2)))

        self.assertEqual(len(cycle2_triggers), 1)
        trig_t, raw_rem, eta = cycle2_triggers[0]
        self.assertAlmostEqual(raw_rem, 3.1, delta=0.2)
        self.assertAlmostEqual(eta, 5.1, delta=0.2)
        # Actual green at t=22.0s => lead time ~= 5.0s!
        self.assertAlmostEqual(22.0 - (trig_t + self.cfg.audio_latency_sec), 5.0, delta=0.2)

    def test_two_full_cycles_waiting_in_place_triggers_twice_and_creeping_never_duplicates(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        timing.register_verified_timing("IX_0_-25", mode="direct_verified")
        sm = AnnouncementStateMachine(self.cfg, session_id="s3")

        triggers = []
        # Cycle 1: t=0..8 RED, t=8..10 GREEN; Cycle 2: t=10..18 RED, t=18..20 GREEN
        # During Cycle 1 at t=4.5..5.5 truck creeps forward at 2.5 km/h then stops again -> MUST NOT re-trigger!
        for step in range(200):
            t = step * 0.1
            if t < 8.0:
                st, rem = TrafficLightState.RED, 8.0 - t
            elif t < 10.0:
                st, rem = TrafficLightState.GREEN, 10.0 - t
            elif t < 18.0:
                st, rem = TrafficLightState.RED, 18.0 - t
            else:
                st, rem = TrafficLightState.GREEN, 20.0 - t

            speed = 2.5 if (4.5 <= t <= 5.5) else 0.0
            tel = make_tel(t, speed_kmh=speed)
            lamp = make_lamp(30, z=-25.0, state=st, remaining=rem)
            m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
            est = timing.observe(m.target_group_id, lamp, t)
            dec = sm.step(t, tel, m, est)
            if dec.should_speak:
                triggers.append((round(t, 2), dec.cycle_key))

        self.assertEqual(len(triggers), 2)
        self.assertNotEqual(triggers[0][1], triggers[1][1])

    def test_skip_jump_6_to_2_and_late_stop_and_short_stop_and_reverse(self) -> None:
        # 1. Jump 6.0 -> 2.0 must skip
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        timing.register_verified_timing("IX_0_-25", mode="direct_verified")
        sm = AnnouncementStateMachine(self.cfg, session_id="s_jump")

        # Hold stop for 2.0s while remaining goes 7.5 -> 6.0
        for step in range(20):
            t = step * 0.1
            rem = 7.9 - t
            tel = make_tel(t, speed_kmh=0.0)
            lamp = make_lamp(40, z=-25.0, state=TrafficLightState.RED, remaining=rem)
            m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
            est = timing.observe(m.target_group_id, lamp, t)
            dec = sm.step(t, tel, m, est)
            self.assertFalse(dec.should_speak)

        # Abrupt jump from 6.0 to 2.0
        tel = make_tel(2.0, speed_kmh=0.0)
        lamp = make_lamp(40, z=-25.0, state=TrafficLightState.RED, remaining=2.0)
        m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
        est = timing.observe(m.target_group_id, lamp, 2.0)
        dec = sm.step(2.0, tel, m, est)
        self.assertFalse(dec.should_speak)

        # 2. Late stop (becomes stopped when only 3.5s left -> late_stop, silent)
        sm2 = AnnouncementStateMachine(self.cfg, session_id="s_late")
        timing2 = TimingEstimator(self.cfg)
        timing2.register_verified_timing("IX_0_-25", mode="direct_verified")
        saw_late_stop = False
        for step in range(20):
            t = step * 0.1
            rem = 5.0 - t  # At t=1.5s when stop completes, rem=3.5s (< 4.5s)
            tel = make_tel(t, speed_kmh=0.0)
            lamp = make_lamp(41, z=-25.0, state=TrafficLightState.RED, remaining=rem)
            m = matcher.match(tel, [lamp], is_stopped=sm2.is_stopped_locked)
            est = timing2.observe(m.target_group_id, lamp, t)
            dec = sm2.step(t, tel, m, est)
            self.assertFalse(dec.should_speak)
            if dec.event_tag == "late_stop":
                saw_late_stop = True
        self.assertTrue(saw_late_stop)

        # 3. Reverse gear never triggers
        sm3 = AnnouncementStateMachine(self.cfg, session_id="s_rev")
        timing3 = TimingEstimator(self.cfg)
        timing3.register_verified_timing("IX_0_-25", mode="direct_verified")
        for step in range(40):
            t = step * 0.1
            tel = make_tel(t, speed_kmh=0.0, gear=-1, lights_reverse=True)
            lamp = make_lamp(42, z=-25.0, state=TrafficLightState.RED, remaining=8.0 - t)
            m = matcher.match(tel, [lamp], is_stopped=sm3.is_stopped_locked)
            est = timing3.observe(m.target_group_id, lamp, t)
            dec = sm3.step(t, tel, m, est)
            self.assertFalse(dec.should_speak)

    def test_pause_cancels_audio_and_preserves_dedup_on_resume(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        timing.register_verified_timing("IX_0_-25", mode="direct_verified")
        sm = AnnouncementStateMachine(self.cfg, session_id="s_pause")

        triggers = 0
        cancel_seen = False
        for step in range(60):
            t = step * 0.1
            paused = 3.5 <= t <= 4.2
            rem = 7.0 - (t if t < 3.5 else (3.5 if paused else t - 0.7))
            tel = make_tel(t, speed_kmh=0.0, paused=paused)
            lamp = make_lamp(50, z=-25.0, state=TrafficLightState.RED, remaining=max(0.1, rem))
            m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
            est = timing.observe(m.target_group_id, lamp, t, paused=paused)
            dec = sm.step(t, tel, m, est)
            if dec.should_speak:
                triggers += 1
            if paused and dec.cancel_pending_audio:
                cancel_seen = True

        self.assertTrue(cancel_seen)
        self.assertEqual(triggers, 1)

    def test_multi_phase_straight_red_left_green_stays_silent(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        tel = make_tel(1.0, speed_kmh=0.0, blinker_left=False)
        straight_red = make_lamp(60, x=2.0, z=-25.0, state=TrafficLightState.RED, remaining=12.0)
        left_green = make_lamp(61, x=-3.5, z=-25.0, state=TrafficLightState.GREEN, remaining=8.0)

        m = matcher.match(tel, [straight_red, left_green], is_stopped=True)
        self.assertTrue(m.lane_uncertain)
        self.assertIsNone(m.target_lamp_id)
        self.assertEqual(len(m.phase_breakdown), 2)

    def test_queue_over_30m_matches_and_slot_reordering_stable(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        tel = make_tel(1.0, speed_kmh=0.0)
        # Queue 55m back + duplicate lamp head + side-facing lamp + behind lamp
        l_main = make_lamp(70, x=1.5, z=-55.0, heading=0.0, state=TrafficLightState.RED, remaining=9.0, slot=0)
        l_dup = make_lamp(71, x=-4.0, z=-55.0, heading=0.0, state=TrafficLightState.RED, remaining=9.0, slot=1)
        l_side = make_lamp(72, x=8.0, z=-55.0, heading=0.25, state=TrafficLightState.GREEN, remaining=4.0, slot=2)
        l_back = make_lamp(73, x=0.0, z=20.0, heading=0.0, state=TrafficLightState.GREEN, remaining=4.0, slot=3)

        m1 = matcher.match(tel, [l_main, l_dup, l_side, l_back], is_stopped=True)
        self.assertEqual(m1.target_lamp_id, 70)
        self.assertFalse(m1.lane_uncertain)

        # Reorder array completely -> lock keeps exact same lamp 70!
        m2 = matcher.match(tel, [l_back, l_dup, l_side, l_main], is_stopped=True)
        self.assertEqual(m2.target_lamp_id, 70)
        self.assertTrue(m2.locked_while_stopped)

    def test_prefab_local_lamp_id_collision_across_intersections(self) -> None:
        """Real ETS2 1.62 assigns lamp_id 0/1 locally per prefab; must never collide across junctions."""
        matcher = LaneTrafficLightMatcher(self.cfg)
        tel = make_tel(1.0, speed_kmh=0.0)
        # Junction A at z=-25 has lamp_id=1 (RED); Junction B at z=-220 ALSO has lamp_id=1 (GREEN)
        a_lamp = make_lamp(1, x=0.0, z=-25.0, heading=0.0, state=TrafficLightState.RED, remaining=14.0, slot=0)
        b_lamp = make_lamp(1, x=0.0, z=-220.0, heading=0.0, state=TrafficLightState.GREEN, remaining=8.0, slot=1)

        m = matcher.match(tel, [a_lamp, b_lamp], is_stopped=True)
        self.assertEqual(m.target_group_id, "IX_0_-25")
        self.assertEqual(m.target_state, TrafficLightState.RED)
        self.assertEqual(m.target_physical_key, a_lamp.physical_key)
        self.assertFalse(m.lane_uncertain)

    def test_simple_automatic_stationary_brake_reverse_light_does_not_block(self) -> None:
        """ETS2 Simple Automatic leaves gear=0, lights_reverse=True while holding brake at 0 km/h."""
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        timing.register_verified_timing("IX_0_-25", mode="direct_verified")
        sm = AnnouncementStateMachine(self.cfg, session_id="s_auto")

        triggers = 0
        for step in range(90):
            t = step * 0.1
            rem = max(0.0, 9.0 - t)
            st = TrafficLightState.GREEN if t >= 9.0 else TrafficLightState.RED
            # Single-frame gear=-1 glitch at step 5, then gear=0 with lights_reverse=True at 0 km/h
            gear = -1 if step == 5 else 0
            tel = make_tel(t, speed_kmh=0.0, gear=gear, lights_reverse=True)
            lamp = make_lamp(88, z=-25.0, state=st, remaining=rem if st == TrafficLightState.RED else 15.0)
            m = matcher.match(tel, [lamp], is_stopped=sm.is_stopped_locked)
            est = timing.observe(m.target_group_id, lamp, t)
            dec = sm.step(t, tel, m, est)
            if dec.should_speak:
                triggers += 1
        self.assertEqual(triggers, 1)


if __name__ == "__main__":
    unittest.main()
