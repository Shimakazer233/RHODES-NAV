"""Dedicated regression tests for the long-haul (>400 nodes) route projection fix (Section 7).

Covers all 10 required scenarios independently from highway-exit business logic:
1. Short/normal routes (<= 400 nodes).
2. Long-haul routes (> 400 nodes) seamless boundary crossing without reroute.
3. Ultra-long-haul routes (1,200 .. 6,000 nodes).
4. Mid-route cold start (assistant launched halfway through a long haul).
5. Stacked multi-level interchange overpass overlap sharing identical world (x, z).
6. Parallel roads & opposite-direction divided carriageways.
7. Hairpin switchbacks (180-deg U-bends) & consecutive duplicate node_uids.
8. Route recalculation / reroute (`route_hash` change).
9. Cross-border / ferry / scene-switch large coordinate jump.
10. Re-acquisition after off-route tracking loss + strict isolation between `preview` and `highway_exit` tracks.
"""

from __future__ import annotations

import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.map_index import MapIndex, MapIntersection
from ets2_greenlight.models import RouteNode


class TestLongHaulRouteProjection(unittest.TestCase):
    def _build_linear_long_route(
        self,
        total_nodes: int = 1200,
        step_m: float = 80.0,
        ix_indices: tuple[int, ...] = (450, 760, 1180),
    ):
        nodes = {10000 + i: (0.0, -i * step_m) for i in range(total_nodes)}
        road_lengths = {(10000 + i, 10000 + i + 1): step_m for i in range(total_nodes - 1)}
        intersections = [
            MapIntersection(
                intersection_id=f"IX_{idx}",
                node_uids=(10000 + idx, 10000 + idx + 1),
                world_x=0.0,
                world_z=-(idx + 0.5) * step_m,
                has_traffic_light=True,
                name=f"ix_{idx}",
            )
            for idx in ix_indices
            if idx + 1 < total_nodes
        ]
        idx = MapIndex(nodes=nodes, intersections=intersections, road_lengths=road_lengths)
        route_nodes = [
            RouteNode(node_uid=10000 + i, distance_to_end_m=(total_nodes - 1 - i) * step_m * 19.0, time_to_end_sec=0.0)
            for i in range(total_nodes)
        ]
        return idx, route_nodes

    def test_short_route_under_400_nodes(self) -> None:
        idx, route_nodes = self._build_linear_long_route(total_nodes=240, step_m=80.0, ix_indices=(120, 220))
        diag = idx.project_ahead_intersections_detailed(
            route_nodes,
            truck_x=0.0,
            truck_z=-115.5 * 80.0,
            forward_x=0.0,
            forward_z=-1.0,
            route_hash="short_240",
            max_lookahead_m=1500.0,
            signalized_only=True,
        )
        self.assertTrue(diag.on_route)
        self.assertEqual(diag.matched_segment_index, 115)
        self.assertEqual(diag.projections[0].intersection_id, "IX_120")
        self.assertAlmostEqual(diag.projections[0].distance_along_route_m, 4.5 * 80.0, delta=1.0)

    def test_mid_route_cold_load_beyond_400_and_up_to_6000_nodes(self) -> None:
        idx, route_nodes = self._build_linear_long_route(
            total_nodes=6000, step_m=80.0, ix_indices=(450, 2950, 5980)
        )

        # Cold load halfway through a 6000-node route (node 2945)
        diag_mid = idx.project_ahead_intersections_detailed(
            route_nodes,
            truck_x=0.0,
            truck_z=-2945.5 * 80.0,
            forward_x=0.0,
            forward_z=-1.0,
            route_hash="ultra_6000",
            max_lookahead_m=1500.0,
            signalized_only=True,
        )
        self.assertTrue(diag_mid.on_route)
        self.assertEqual(diag_mid.matched_segment_index, 2945)
        self.assertEqual(diag_mid.projections[0].intersection_id, "IX_2950")
        self.assertAlmostEqual(diag_mid.projections[0].distance_along_route_m, 4.5 * 80.0, delta=1.0)

        # Cold load near the very end of the 6000-node route (node 5975)
        idx.reset_tracking()
        diag_end = idx.project_ahead_intersections_detailed(
            route_nodes,
            truck_x=0.0,
            truck_z=-5975.0 * 80.0,
            forward_x=0.0,
            forward_z=-1.0,
            route_hash="ultra_6000",
            max_lookahead_m=1500.0,
            signalized_only=True,
        )
        self.assertTrue(diag_end.on_route)
        self.assertIn(diag_end.matched_segment_index, (5974, 5975))
        self.assertEqual(diag_end.projections[0].intersection_id, "IX_5980")
        self.assertAlmostEqual(diag_end.projections[0].distance_along_route_m, 5.0 * 80.0, delta=1.0)

    def test_continuous_drive_across_400_boundary_and_ferry_scene_jump(self) -> None:
        idx, route_nodes = self._build_linear_long_route(total_nodes=1600, step_m=80.0, ix_indices=(450, 760, 1580))

        for seg in range(380, 446, 5):
            diag = idx.project_ahead_intersections_detailed(
                route_nodes,
                truck_x=0.0,
                truck_z=-(seg + 0.25) * 80.0,
                forward_x=0.0,
                forward_z=-1.0,
                route_hash="continuous_h1",
                max_lookahead_m=1500.0,
                signalized_only=True,
            )
            self.assertTrue(diag.on_route, msg=f"Lost route at seg={seg}")
            self.assertEqual(diag.matched_segment_index, seg)
        self.assertEqual(diag.projections[0].intersection_id, "IX_450")

        # Simulate ferry / cross-border scene jump from node 445 straight to node 1574 on same route_hash
        diag_ferry = idx.project_ahead_intersections_detailed(
            route_nodes,
            truck_x=0.0,
            truck_z=-1574.0 * 80.0,
            forward_x=0.0,
            forward_z=-1.0,
            route_hash="continuous_h1",
            max_lookahead_m=1500.0,
            signalized_only=True,
        )
        self.assertTrue(diag_ferry.on_route)
        self.assertIn(diag_ferry.matched_segment_index, (1573, 1574))
        self.assertEqual(diag_ferry.projections[0].intersection_id, "IX_1580")

    def test_off_route_reacquire_and_reroute_on_long_haul(self) -> None:
        idx, route_nodes = self._build_linear_long_route(total_nodes=1200, step_m=80.0)

        diag_ok = idx.project_ahead_intersections_detailed(
            route_nodes, truck_x=0.0, truck_z=-600.0 * 80.0, forward_x=0.0, forward_z=-1.0,
            route_hash="rh_old", signalized_only=True,
        )
        self.assertTrue(diag_ok.on_route)

        # Drift 120m off-route laterally -> tracking loss
        diag_off = idx.project_ahead_intersections_detailed(
            route_nodes, truck_x=120.0, truck_z=-600.0 * 80.0, forward_x=0.0, forward_z=-1.0,
            route_hash="rh_old", signalized_only=True,
        )
        self.assertFalse(diag_off.on_route)
        self.assertEqual(diag_off.discard_reason, "off_route_or_opposite_heading")

        # Return to route far downstream (node 1175) on SAME route_hash -> re-acquires cleanly!
        diag_reacq = idx.project_ahead_intersections_detailed(
            route_nodes, truck_x=0.0, truck_z=-1175.5 * 80.0, forward_x=0.0, forward_z=-1.0,
            route_hash="rh_old", max_lookahead_m=1500.0, signalized_only=True,
        )
        self.assertTrue(diag_reacq.on_route)
        self.assertEqual(diag_reacq.matched_segment_index, 1175)
        self.assertEqual(diag_reacq.projections[0].intersection_id, "IX_1180")

        # Reroute (new route_hash) starting around node 740 -> immediately re-acquires!
        rerouted_nodes = route_nodes[740:]
        diag_re = idx.project_ahead_intersections_detailed(
            rerouted_nodes, truck_x=0.0, truck_z=-755.0 * 80.0, forward_x=0.0, forward_z=-1.0,
            route_hash="rh_new", max_lookahead_m=1500.0, signalized_only=True,
        )
        self.assertTrue(diag_re.on_route)
        self.assertIn(diag_re.matched_segment_index, (14, 15))
        self.assertEqual(diag_re.projections[0].intersection_id, "IX_760")

    def test_parallel_opposite_carriageway_and_hairpin_switchback(self) -> None:
        """Route runs North along x=0 (0..500), makes a tight hairpin U-turn, and returns South along x=14 (501..1000)."""
        nodes: dict[int, tuple[float, float]] = {}
        road_lengths: dict[tuple[int, int], float] = {}
        route_uids: list[int] = []

        # Outbound North along x=0
        for i in range(501):
            uid = 30000 + i
            nodes[uid] = (0.0, -i * 60.0)
            route_uids.append(uid)
        # Tight hairpin apex at z = -500*60 - 20, crossing to x = +14.0
        nodes[30501] = (7.0, -500 * 60.0 - 20.0)
        route_uids.append(30501)
        # Return South along parallel opposite carriageway x=+14.0 (only 14m from outbound!)
        for i in range(501):
            uid = 30600 + i
            nodes[uid] = (14.0, -(500 - i) * 60.0)
            route_uids.append(uid)

        for i in range(len(route_uids) - 1):
            u1, u2 = route_uids[i], route_uids[i + 1]
            x1, z1 = nodes[u1]
            x2, z2 = nodes[u2]
            road_lengths[(u1, u2)] = math.hypot(x2 - x1, z2 - z1)

        intersections = [
            MapIntersection("IX_NORTH", (route_uids[255], route_uids[256]), 0.0, -255.5 * 60.0, has_traffic_light=True),
            MapIntersection("IX_SOUTH", (route_uids[758], route_uids[759]), 14.0, -243.5 * 60.0, has_traffic_light=True),
        ]
        idx = MapIndex(nodes=nodes, intersections=intersections, road_lengths=road_lengths)
        # Inject duplicate nodes at multiple positions
        raw_rnodes = [RouteNode(u, float((len(route_uids) - i) * 1000), 0.0) for i, u in enumerate(route_uids)]
        route_nodes = [raw_rnodes[0], raw_rnodes[0]] + raw_rnodes[1:250] + [raw_rnodes[250], raw_rnodes[250]] + raw_rnodes[251:]

        # Heading North at x=1.0, z=-250*60 -> MUST match outbound Northbound (NOT parallel Southbound 13m away!)
        diag_n = idx.project_ahead_intersections_detailed(
            route_nodes, truck_x=1.0, truck_z=-250.5 * 60.0, forward_x=0.0, forward_z=-1.0,
            route_hash="hairpin_h1", max_lookahead_m=1500.0, signalized_only=True,
        )
        self.assertTrue(diag_n.on_route)
        self.assertLess(diag_n.matched_segment_index, 300)
        self.assertEqual(diag_n.projections[0].intersection_id, "IX_NORTH")

        # Heading South at x=13.0, z=-250*60 -> MUST match return Southbound carriageway!
        idx.reset_tracking()
        diag_s = idx.project_ahead_intersections_detailed(
            route_nodes, truck_x=13.0, truck_z=-250.5 * 60.0, forward_x=0.0, forward_z=1.0,
            route_hash="hairpin_h1", max_lookahead_m=1500.0, signalized_only=True,
        )
        self.assertTrue(diag_s.on_route)
        self.assertGreater(diag_s.matched_segment_index, 700)
        self.assertEqual(diag_s.projections[0].intersection_id, "IX_SOUTH")

    def test_overlapping_interchange_overpass_and_duplicate_uids(self) -> None:
        """Route crosses (0, -20000) twice: Northbound at node 250 and Eastbound overpass at node 849."""
        nodes: dict[int, tuple[float, float]] = {}
        road_lengths: dict[tuple[int, int], float] = {}
        route_uids: list[int] = []

        for i in range(500):
            uid = 20000 + i
            nodes[uid] = (0.0, -i * 80.0)
            route_uids.append(uid)
        for i in range(50):
            uid = 20500 + i
            nodes[uid] = (-(i + 1) * 80.0, -499 * 80.0)
            route_uids.append(uid)
        for i in range(249):
            uid = 20550 + i
            nodes[uid] = (-4000.0, -499 * 80.0 + (i + 1) * 80.0)
            route_uids.append(uid)
        for i in range(101):
            uid = 20800 + i
            nodes[uid] = (-4000.0 + i * 80.0, -20000.0)
            route_uids.append(uid)

        for i in range(len(route_uids) - 1):
            u1, u2 = route_uids[i], route_uids[i + 1]
            x1, z1 = nodes[u1]
            x2, z2 = nodes[u2]
            road_lengths[(u1, u2)] = math.hypot(x2 - x1, z2 - z1)

        intersections = [
            MapIntersection("IX_NORTH_AFTER", (route_uids[255], route_uids[256]), 0.0, -255.5 * 80.0, has_traffic_light=True),
            MapIntersection("IX_EAST_AFTER", (route_uids[855], route_uids[856]), 440.0, -20000.0, has_traffic_light=True),
        ]
        idx = MapIndex(nodes=nodes, intersections=intersections, road_lengths=road_lengths)
        route_nodes = [RouteNode(route_uids[0], 999999.0, 0.0)] + [
            RouteNode(u, float((len(route_uids) - i) * 1500), 0.0) for i, u in enumerate(route_uids)
        ]

        diag_n = idx.project_ahead_intersections_detailed(
            route_nodes, truck_x=0.0, truck_z=-20000.0, forward_x=0.0, forward_z=-1.0,
            route_hash="overlap_h1", max_lookahead_m=1500.0, signalized_only=True,
        )
        self.assertTrue(diag_n.on_route)
        self.assertIn(diag_n.matched_segment_index, (250, 251))
        self.assertEqual(diag_n.projections[0].intersection_id, "IX_NORTH_AFTER")

        idx.reset_tracking()
        diag_e = idx.project_ahead_intersections_detailed(
            route_nodes, truck_x=0.0, truck_z=-20000.0, forward_x=1.0, forward_z=0.0,
            route_hash="overlap_h1", max_lookahead_m=1500.0, signalized_only=True,
        )
        self.assertTrue(diag_e.on_route)
        self.assertIn(diag_e.matched_segment_index, (849, 850))
        self.assertEqual(diag_e.projections[0].intersection_id, "IX_EAST_AFTER")

    def test_preview_and_highway_exit_track_isolation(self) -> None:
        """Resetting or advancing `highway_exit` track must NEVER contaminate `preview` track (and vice versa)."""
        idx, route_nodes = self._build_linear_long_route(total_nodes=1200, step_m=80.0)

        # Advance `preview` track to node 440
        idx._project_truck_route_window(
            route_nodes, 0.0, -440.5 * 80.0, 0.0, -1.0, route_hash="iso_h1", track_key="preview"
        )
        # Advance `highway_exit` track to node 900
        idx._project_truck_route_window(
            route_nodes, 0.0, -900.5 * 80.0, 0.0, -1.0, route_hash="iso_h1", track_key="highway_exit"
        )

        self.assertEqual(idx._route_tracks["preview"][1], 440)
        self.assertEqual(idx._route_tracks["highway_exit"][1], 900)

        # Resetting `highway_exit` MUST leave `preview` anchor completely intact!
        idx.reset_tracking("highway_exit")
        self.assertNotIn("highway_exit", idx._route_tracks)
        self.assertEqual(idx._route_tracks["preview"][1], 440)


if __name__ == "__main__":
    unittest.main()
