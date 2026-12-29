"""Unit tests for independent two-line ahead-intersection live preview (Section 6 & 7.1)."""

from __future__ import annotations

import unittest

from ets2_greenlight.config import AppConfig
from ets2_greenlight.geometry import yaw_quat_from_heading_turns
from ets2_greenlight.map_index import MapIndex, MapIntersection
from ets2_greenlight.matcher import LaneTrafficLightMatcher
from ets2_greenlight.models import (
    ChannelStatus,
    DirectionHint,
    RouteNode,
    RouteSnapshot,
    SemaphoreItem,
    SemaphoreKind,
    TelemetrySnapshot,
    TrafficLightState,
)
from ets2_greenlight.preview import IntersectionPreviewEngine
from ets2_greenlight.state_machine import AnnouncementStateMachine
from ets2_greenlight.timing import TimingEstimator


def make_tel(ts: float, x: float, z: float, heading: float = 0.0, speed_kmh: float = 40.0) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=ts,
        status=ChannelStatus.ONLINE,
        backend="test",
        game_running=True,
        sdk_active=True,
        paused=False,
        heartbeat_alive=True,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=4 if speed_kmh > 0 else 1,
        world_x=x,
        world_y=0.0,
        world_z=z,
        heading_turns=heading,
    )


def make_lamp(lamp_id: int, x: float, z: float, heading: float, state: int, remaining: float) -> SemaphoreItem:
    qw, qx, qy, qz = yaw_quat_from_heading_turns(heading)
    return SemaphoreItem(
        slot_index=0,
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


class TestPreviewEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = AppConfig(voice_enabled=True, preview_enabled=True)

    def test_ab_red_green_b_changes_while_stopped_at_a_and_promotes_on_exit(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        sm = AnnouncementStateMachine(self.cfg, session_id="p1")
        preview = IntersectionPreviewEngine(self.cfg)
        no_route = RouteSnapshot(timestamp_mono=1.0, status=ChannelStatus.ONLINE_EMPTY)

        # Stopped at A (z=-30, RED 12s), B is ahead at z=-280 (GREEN 9s), C is at z=-520 (RED 15s)
        # Parallel road lamp at x=45, z=-120 MUST be ignored!
        tel_stop = make_tel(1.0, x=0.0, z=0.0, heading=0.0, speed_kmh=0.0)
        lamp_a = make_lamp(1, 0.0, -30.0, 0.0, TrafficLightState.RED, 12.0)
        lamp_b = make_lamp(2, 0.0, -280.0, 0.0, TrafficLightState.GREEN, 9.0)
        lamp_c = make_lamp(3, 0.0, -520.0, 0.0, TrafficLightState.RED, 15.0)
        lamp_parallel = make_lamp(99, 45.0, -120.0, 0.0, TrafficLightState.GREEN, 3.0)

        m = matcher.match(tel_stop, [lamp_a, lamp_b, lamp_c, lamp_parallel], is_stopped=True)
        p1 = preview.update(1.0, tel_stop, [lamp_a, lamp_b, lamp_c, lamp_parallel], no_route, m, timing, is_stopped=True)

        self.assertTrue(p1.both_live_visible)
        self.assertEqual(p1.current.state, TrafficLightState.RED)
        self.assertEqual(p1.next_intersection.state, TrafficLightState.GREEN)
        self.assertAlmostEqual(p1.next_intersection.distance_m, 280.0, delta=5.0)
        self.assertEqual(p1.current.mode_tag, "按当前道路")

        # While still stopped at A, B turns RED -> Line 2 updates live, Line 1 stays A, voice NEVER triggered by B!
        lamp_b2 = make_lamp(2, 0.0, -280.0, 0.0, TrafficLightState.RED, 20.0)
        m2 = matcher.match(tel_stop, [lamp_a, lamp_b2, lamp_c], is_stopped=True)
        p2 = preview.update(2.0, tel_stop, [lamp_a, lamp_b2, lamp_c], no_route, m2, timing, is_stopped=True)
        self.assertEqual(p2.current.intersection_id, p1.current.intersection_id)
        self.assertEqual(p2.next_intersection.state, TrafficLightState.RED)

        # Toggling voice OFF must NOT affect preview!
        self.cfg.voice_enabled = False
        p_voice_off = preview.update(2.5, tel_stop, [lamp_a, lamp_b2, lamp_c], no_route, m2, timing, is_stopped=True)
        self.assertTrue(p_voice_off.both_live_visible)
        self.assertEqual(p_voice_off.next_intersection.state, TrafficLightState.RED)

        # Vehicle drives past A (now at z=-45, so A at z=-30 is 15m behind) -> B promotes to Line 1, C loads into Line 2!
        tel_after_a = make_tel(5.0, x=0.0, z=-45.0, heading=0.0, speed_kmh=45.0)
        m3 = matcher.match(tel_after_a, [lamp_a, lamp_b2, lamp_c], is_stopped=False)
        p3 = preview.update(5.0, tel_after_a, [lamp_a, lamp_b2, lamp_c], no_route, m3, timing, is_stopped=False)
        self.assertEqual(p3.current.intersection_id, p1.next_intersection.intersection_id)
        self.assertEqual(p3.next_intersection.intersection_id, "IX_0_-525")

    def test_turning_route_matches_b_around_corner_and_missing_live_b_never_copies_a(self) -> None:
        # Build route: North along x=0 from z=0 to A(0, -100), then LEFT turn West to B(-200, -100), then (-350, -100)
        idx = MapIndex(
            game_version="1.62.4.2",
            nodes={
                1: (0.0, 0.0),
                2: (0.0, -100.0),      # Intersection A (left turn!)
                3: (-200.0, -100.0),   # Intersection B (around the corner, facing West heading=0.25!)
                4: (-350.0, -100.0),
            },
            intersections=[
                MapIntersection("IX_A", (2,), 0.0, -100.0, radius_m=30.0, has_traffic_light=True),
                MapIntersection("IX_B", (3,), -200.0, -100.0, radius_m=30.0, has_traffic_light=True),
            ],
        )
        route = RouteSnapshot(
            timestamp_mono=1.0,
            status=ChannelStatus.ONLINE,
            route_hash="route_turn_1",
            nodes=[
                RouteNode(1, 450.0, 35.0),
                RouteNode(2, 350.0, 28.0),
                RouteNode(3, 150.0, 12.0),
                RouteNode(4, 0.0, 0.0),
            ],
        )

        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        preview = IntersectionPreviewEngine(self.cfg, map_index=idx)

        tel = make_tel(1.0, x=0.0, z=-20.0, heading=0.0, speed_kmh=30.0)
        lamp_a = make_lamp(10, 0.0, -100.0, heading=0.0, state=TrafficLightState.RED, remaining=14.0)
        # Lamp B faces West (heading=0.25), perpendicular to truck's current North heading!
        lamp_b = make_lamp(11, -200.0, -100.0, heading=0.25, state=TrafficLightState.GREEN, remaining=11.0)
        # Distractor lamp straight ahead of A (NOT on route!)
        lamp_straight_distractor = make_lamp(12, 0.0, -250.0, heading=0.0, state=TrafficLightState.RED, remaining=5.0)

        m = matcher.match(tel, [lamp_a, lamp_b, lamp_straight_distractor], is_stopped=False)
        p = preview.update(1.0, tel, [lamp_a, lamp_b, lamp_straight_distractor], route, m, timing, is_stopped=False)

        self.assertEqual(p.route_mode, "route_indexed")
        self.assertEqual(p.current.intersection_id, "IX_A")
        self.assertEqual(p.current.direction_label, DirectionHint.LEFT.value)
        self.assertEqual(p.current.state, TrafficLightState.RED)
        # B around the left turn is matched cleanly (GREEN), ignoring straight distractor!
        self.assertEqual(p.next_intersection.intersection_id, "IX_B")
        self.assertEqual(p.next_intersection.state, TrafficLightState.GREEN)
        self.assertAlmostEqual(p.next_intersection.distance_m, 280.0, delta=5.0)

        # Now B disappears from live semaphores -> MUST show distance + "暂无实时灯色", NEVER copy A's RED or old GREEN!
        p_missing_b = preview.update(2.0, tel, [lamp_a], route, m, timing, is_stopped=False)
        self.assertEqual(p_missing_b.next_intersection.intersection_id, "IX_B")
        self.assertIsNone(p_missing_b.next_intersection.state)
        self.assertEqual(p_missing_b.next_intersection.state_text, "暂无实时灯色")
        self.assertAlmostEqual(p_missing_b.next_intersection.distance_m, 280.0, delta=5.0)

    def test_non_signalized_prefabs_skipped_from_display_while_preserving_route_distance(self) -> None:
        idx = MapIndex(
            game_version="1.62.4.2",
            nodes={
                1: (0.0, 0.0),
                2: (0.0, -60.0),
                3: (0.0, -220.0),
                4: (0.0, -400.0),
                5: (0.0, -500.0),
            },
            road_lengths={
                (1, 2): 60.0,
                (2, 3): 175.0,  # curved segment through non-signalized prefab (longer than 160m chord)
                (3, 4): 190.0,
                (4, 5): 100.0,
            },
            intersections=[
                MapIntersection("IX_A", (2,), 0.0, -60.0, has_traffic_light=True),
                MapIntersection("IX_B_NOLIGHT", (3,), 0.0, -220.0, has_traffic_light=False),
                MapIntersection("IX_C", (4,), 0.0, -400.0, has_traffic_light=True),
            ],
        )
        route = RouteSnapshot(
            timestamp_mono=1.0,
            status=ChannelStatus.ONLINE,
            route_hash="r_nolight",
            nodes=[
                RouteNode(1, 500.0, 35.0),
                RouteNode(2, 440.0, 30.0),
                RouteNode(3, 280.0, 18.0),
                RouteNode(4, 100.0, 8.0),
                RouteNode(5, 0.0, 0.0),
            ],
        )
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        preview = IntersectionPreviewEngine(self.cfg, map_index=idx)
        tel = make_tel(1.0, 0.0, -10.0, heading=0.0)
        lamp_a = make_lamp(10, 0.0, -60.0, 0.0, TrafficLightState.RED, 10.0)
        lamp_c = make_lamp(12, 0.0, -400.0, 0.0, TrafficLightState.GREEN, 15.0)

        m = matcher.match(tel, [lamp_a, lamp_c], is_stopped=False)
        p = preview.update(1.0, tel, [lamp_a, lamp_c], route, m, timing, is_stopped=False)

        # IX_B_NOLIGHT is skipped from display candidates so IX_C promotes cleanly into Slot B,
        # while IX_C's along-route distance still sums the full arc through IX_B_NOLIGHT:
        # 50m (to IX_A) + 175m (A->B_NOLIGHT) + 190m (B_NOLIGHT->C) = 415m!
        self.assertEqual(p.current.intersection_id, "IX_A")
        self.assertEqual(p.next_intersection.intersection_id, "IX_C")
        self.assertEqual(p.next_intersection.state, TrafficLightState.GREEN)
        self.assertAlmostEqual(p.next_intersection.distance_m or 0.0, 415.0, delta=2.0)

        # Leading non-signalized prefab ahead of truck MUST NOT block Slot A either
        tel_past_a = make_tel(2.0, 0.0, -120.0, heading=0.0)
        m2 = matcher.match(tel_past_a, [lamp_c], is_stopped=False)
        p2 = preview.update(2.0, tel_past_a, [lamp_c], route, m2, timing, is_stopped=False)
        self.assertEqual(p2.current.intersection_id, "IX_C")
        self.assertEqual(p2.current.state, TrafficLightState.GREEN)
        self.assertTrue(p2.current.available)

        # Direct MapIndex query with signalized_only=False still retains non-signalized prefab metadata
        raw_diag = idx.project_ahead_intersections_detailed(
            route.nodes, 0.0, -10.0, 0.0, -1.0, max_count=3, signalized_only=False
        )
        self.assertEqual([x.intersection_id for x in raw_diag.projections], ["IX_A", "IX_B_NOLIGHT", "IX_C"])

    def test_road_corridor_cautious_curve_widening_rejects_adjacent_parallel_streets(self) -> None:
        matcher = LaneTrafficLightMatcher(self.cfg)
        timing = TimingEstimator(self.cfg)
        preview = IntersectionPreviewEngine(self.cfg)
        no_route = RouteSnapshot(timestamp_mono=1.0, status=ChannelStatus.ONLINE_EMPTY)
        tel = make_tel(1.0, x=0.0, z=0.0, heading=0.0, speed_kmh=50.0)

        # 1. Gentle mid/far curve ahead=300m, lateral=25m (bearing 4.8 deg), heading diff 14 deg -> ACCEPTED
        lamp_curve = make_lamp(1, 25.0, -300.0, heading=-14.0 / 360.0, state=TrafficLightState.RED, remaining=12.0)
        m1 = matcher.match(tel, [lamp_curve], is_stopped=False)
        p1 = preview.update(1.0, tel, [lamp_curve], no_route, m1, timing, is_stopped=False)
        self.assertTrue(p1.current.available)
        self.assertEqual(p1.current.state, TrafficLightState.RED)

        # 2. Adjacent parallel city street at ahead=120m, lateral=45m, heading 0 deg -> STRICTLY REJECTED
        lamp_par_near = make_lamp(2, 45.0, -120.0, heading=0.0, state=TrafficLightState.GREEN, remaining=10.0)
        # 3. Adjacent parallel road at ahead=250m, lateral=35m (bearing 8 deg > 6.8 deg) -> STRICTLY REJECTED
        lamp_par_mid = make_lamp(3, 35.0, -250.0, heading=0.0, state=TrafficLightState.GREEN, remaining=10.0)
        # 4. Angled side road at ahead=300m, lateral=26m, heading diff 40 deg (> 35 deg) -> STRICTLY REJECTED
        lamp_side = make_lamp(4, 26.0, -300.0, heading=-40.0 / 360.0, state=TrafficLightState.GREEN, remaining=10.0)
        m2 = matcher.match(tel, [lamp_par_near, lamp_par_mid, lamp_side], is_stopped=False)
        p2 = preview.update(2.0, tel, [lamp_par_near, lamp_par_mid, lamp_side], no_route, m2, timing, is_stopped=False)
        self.assertFalse(p2.current.available)


if __name__ == "__main__":
    unittest.main()
