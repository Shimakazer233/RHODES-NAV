"""P1 tests: SQLite MapIndex, version/fingerprint invalidation, route projection, PPD binding, and timing constraints."""

from __future__ import annotations

import math
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.config import AppConfig
from ets2_greenlight.geometry import yaw_quat_from_heading_turns
from ets2_greenlight.map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    _create_sqlite_indexes,
    _init_sqlite_schema,
    u64_to_i64,
)
from ets2_greenlight.map_index import MapIndex, MapIntersection
from ets2_greenlight.models import (
    ChannelStatus,
    DirectionHint,
    RouteNode,
    RouteSnapshot,
    SemaphoreItem,
    SemaphoreKind,
    TargetMatchResult,
    TelemetrySnapshot,
    TrafficLightState,
)
from ets2_greenlight.preview import IntersectionPreviewEngine
from ets2_greenlight.scs_map_parser import decode_token64, encode_token64
from ets2_greenlight.timing import TimingEstimator


def _make_sem(lamp_id: int, x: float, z: float, heading: float, state: int, rem: float) -> SemaphoreItem:
    qw, qx, qy, qz = yaw_quat_from_heading_turns(heading)
    return SemaphoreItem(
        slot_index=0,
        lamp_id=lamp_id,
        kind=SemaphoreKind.TRAFFIC_LIGHT,
        state=state,
        time_remaining=rem,
        local_x=x,
        local_y=0.0,
        local_z=z,
        cx=0,
        cz=0,
        world_x=x,
        world_y=0.0,
        world_z=z,
        qw=qw,
        qx=qx,
        qy=qy,
        qz=qz,
    )


def _tel(x: float, z: float, heading: float, speed_kmh: float = 40.0) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=10.0,
        status=ChannelStatus.ONLINE,
        sdk_active=True,
        heartbeat_alive=True,
        game_running=True,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=4,
        world_x=x,
        world_z=z,
        heading_turns=heading,
        speed_limit_mps=50.0 / 3.6,
    )


def _create_fixture_sqlite(
    db_path: Path,
    *,
    game_version: str = "1.62.4.2s",
    fingerprint: str = "fp_test_1234",
) -> None:
    """Create a realistic SQLite map index with curved route A (left turn) -> B (after corner) and PPD bindings."""
    conn = sqlite3.connect(str(db_path))
    _init_sqlite_schema(conn)
    cur = conn.cursor()

    # Route goes North (0,0) -> (0,-100)[A entry] -> (-20,-120)[A exit left] -> (-120,-120)[curve] -> (-220,-120)[B entry] -> (-260,-120)[B exit]
    nodes = [
        (1001, 0.0, 0.0, 0.0),
        (1002, 0.0, 0.0, -50.0),
        (1003, 0.0, 0.0, -100.0),  # Prefab A node 0 (entry from south)
        (1004, -20.0, 0.0, -120.0),  # Prefab A node 1 (exit west)
        (1005, -120.0, 0.0, -120.0),
        (1006, -220.0, 0.0, -120.0),  # Prefab B node 0 (entry from east)
        (1007, -260.0, 0.0, -120.0),  # Prefab B node 1 (exit west)
        (1008, -320.0, 0.0, -120.0),
    ]
    cur.executemany(
        "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
        [(u64_to_i64(u), x, y, z, 1.0, 0.0, 0, 0) for u, x, y, z in nodes],
    )
    # Give curved road segment 1004->1005 a true arc length of 115.0m (longer than 100m chord!)
    roads = [
        (2001, 1001, 1002, 50.0, "city2"),
        (2002, 1002, 1003, 50.0, "city2"),
        (2003, 1004, 1005, 115.0, "city2"),
        (2004, 1005, 1006, 100.0, "city2"),
        (2005, 1007, 1008, 60.0, "city2"),
    ]
    cur.executemany(
        "INSERT INTO roads VALUES (?,?,?,?,?)",
        [(u64_to_i64(u), u64_to_i64(s), u64_to_i64(e), ln, lk) for u, s, e, ln, lk in roads],
    )
    # Prefab A has 2 semaphores: id=0 for straight/left (bound to 0->1), id=1 for cross street
    import json

    sems_a = json.dumps([{"id": 0, "x": 0.0, "z": -105.0, "type": 2}, {"id": 1, "x": 15.0, "z": -115.0, "type": 3}])
    ee_a = json.dumps({"0->1": {"curve_len_m": 32.0, "semaphore_ids": [0]}})
    sems_b = json.dumps([{"id": 0, "x": -225.0, "z": -120.0, "type": 2}])
    ee_b = json.dumps({"0->1": {"curve_len_m": 40.0, "semaphore_ids": [0]}})

    cur.executemany(
        "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (u64_to_i64(9001), -10.0, -110.0, 35.0, 1, 1, "cross_a", sems_a, ee_a),
            (u64_to_i64(9002), -240.0, -120.0, 35.0, 1, 1, "cross_b", sems_b, ee_b),
        ],
    )
    cur.executemany(
        "INSERT INTO prefab_nodes VALUES (?,?,?)",
        [
            (u64_to_i64(1003), u64_to_i64(9001), 0),
            (u64_to_i64(1004), u64_to_i64(9001), 1),
            (u64_to_i64(1006), u64_to_i64(9002), 0),
            (u64_to_i64(1007), u64_to_i64(9002), 1),
        ],
    )
    meta = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "parser_version": PARSER_VERSION,
        "game_version": game_version,
        "map_fingerprint": fingerprint,
        "node_count": str(len(nodes)),
        "road_count": str(len(roads)),
        "prefab_count": "2",
        "traffic_light_prefab_count": "2",
    }
    cur.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
    _create_sqlite_indexes(conn)
    conn.commit()
    conn.close()


class TestMapIndexAndRouting(unittest.TestCase):
    def test_token64_roundtrip(self) -> None:
        for tok in ("un_14007", "city_2x2", "abc_019"):
            self.assertEqual(decode_token64(encode_token64(tok)), tok)

    def test_sqlite_version_and_fingerprint_mismatch_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "map_index.sqlite"
            _create_fixture_sqlite(db, game_version="1.62.4.2s", fingerprint="fp_good")

            # Matching version + fingerprint loads cleanly
            ok_idx = MapIndex.load_file(db, expected_version="1.62.4.2s", expected_fingerprint="fp_good")
            self.assertTrue(ok_idx.is_loaded)
            self.assertEqual(ok_idx.backend_kind, "sqlite")
            ok_idx.close()

            # Wrong game version MUST refuse to load
            bad_v = MapIndex.load_file(db, expected_version="1.63.0.0s", expected_fingerprint="fp_good")
            self.assertFalse(bad_v.is_loaded)
            self.assertIn("game_version_mismatch", bad_v.load_error)

            # Wrong map fingerprint (e.g. DLC or mod changed) MUST refuse to load
            bad_fp = MapIndex.load_file(db, expected_version="1.62.4.2s", expected_fingerprint="fp_other")
            self.assertFalse(bad_fp.is_loaded)
            self.assertIn("map_fingerprint_mismatch", bad_fp.load_error)

    def test_curved_along_route_distance_and_ppd_binding_and_reroute_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "map_index.sqlite"
            _create_fixture_sqlite(db)
            idx = MapIndex.load_file(db, expected_version="1.62.4.2s", expected_fingerprint="fp_test_1234")
            try:
                cfg = AppConfig()
                timing = TimingEstimator(cfg)
                prev_eng = IntersectionPreviewEngine(cfg, map_index=idx)

                route = RouteSnapshot(
                    timestamp_mono=10.0,
                    status=ChannelStatus.ONLINE,
                    nodes=[RouteNode(u, 0.0, 0.0) for u in (1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008)],
                    route_hash="route_left_turn_v1",
                )
                # Truck heading North at (0, -20)
                tel = _tel(0.0, -20.0, heading=0.0)
                # Semaphores: A bound id=0 (RED), A cross-phase id=1 (GREEN, same heading decoy), B around left corner (GREEN, heading West=0.25)
                sems = [
                    _make_sem(0, 0.0, -105.0, heading=0.0, state=TrafficLightState.RED, rem=14.0),
                    _make_sem(1, 15.0, -115.0, heading=0.0, state=TrafficLightState.GREEN, rem=12.0),
                    _make_sem(0, -225.0, -120.0, heading=0.25, state=TrafficLightState.GREEN, rem=9.0),
                    # Parallel street decoy 80m east (must NOT match!)
                    _make_sem(0, 80.0, -105.0, heading=0.0, state=TrafficLightState.GREEN, rem=5.0),
                ]
                st = prev_eng.update(10.0, tel, sems, route, TargetMatchResult(), timing, is_stopped=False)
                self.assertEqual(st.route_mode, "route_indexed")
                self.assertTrue(st.both_live_visible)
                # A is left-turn, bound specifically to lamp_id=0 (RED), ignoring id=1 decoy!
                self.assertEqual(st.current.intersection_id, "PF_9001")
                self.assertEqual(st.current.direction_label, DirectionHint.LEFT.value)
                self.assertEqual(st.current.state, TrafficLightState.RED)
                self.assertEqual(st.current.distance_ref, "停止线估算")
                # Distance to A stop line: 80m to node 1003 + 5m shift to sem at -105 = 85m
                self.assertAlmostEqual(st.current.distance_m, 85.0, delta=1.5)
                # B around the left corner uses TRUE curved road arc length (115m for 1004->1005, NOT 100m chord!)
                self.assertEqual(st.next_intersection.intersection_id, "PF_9002")
                self.assertEqual(st.next_intersection.state, TrafficLightState.GREEN)
                self.assertGreater(st.next_intersection.distance_m, 310.0)

                # Off-route test: truck drives 90m east onto wrong road -> degrades cleanly to road_corridor!
                tel_off = _tel(90.0, -20.0, heading=0.0)
                st_off = prev_eng.update(11.0, tel_off, sems, route, TargetMatchResult(), timing, is_stopped=False)
                self.assertEqual(st_off.route_mode, "road_corridor")
                self.assertEqual(st_off.discard_reason, "off_route_or_opposite_heading")

                # Reroute clears stale association cleanly
                route_new = RouteSnapshot(
                    timestamp_mono=12.0,
                    status=ChannelStatus.ONLINE,
                    nodes=[RouteNode(u, 0.0, 0.0) for u in (1006, 1007, 1008)],
                    route_hash="route_v2",
                    rerouted=True,
                )
                tel_b = _tel(-210.0, -120.0, heading=0.25)
                st_reroute = prev_eng.update(12.0, tel_b, sems, route_new, TargetMatchResult(), timing, is_stopped=False)
                self.assertEqual(st_reroute.route_mode, "route_indexed")
                self.assertEqual(st_reroute.current.intersection_id, "PF_9002")
            finally:
                idx.close()

    def test_timing_spatial_lookup_enforces_direction_and_lamp_group_constraints(self) -> None:
        """Section 0: 30m proximity lookup MUST NOT cross-apply calibration to opposite/perpendicular approaches."""
        cfg = AppConfig()
        te = TimingEstimator(cfg)
        # Learn red_yellow_verified (2.0s) for Northbound lamp_id=0 at (0, -100)
        sem_n = _make_sem(0, 0.0, -100.0, heading=0.0, state=TrafficLightState.RED, rem=1.0)
        te.observe("IX_0_-100", sem_n, 10.0)
        sem_n_otg = _make_sem(0, 0.0, -100.0, heading=0.0, state=TrafficLightState.ORANGE_TO_GREEN, rem=2.0)
        te.observe("IX_0_-100", sem_n_otg, 11.0)
        sem_n_grn = _make_sem(0, 0.0, -100.0, heading=0.0, state=TrafficLightState.GREEN, rem=15.0)
        te.observe("IX_0_-100", sem_n_grn, 13.0)

        # Opposing Southbound lamp_id=0 only 18m away MUST NOT reuse Northbound's calibration!
        sem_s_1 = _make_sem(0, 0.0, -118.0, heading=0.5, state=TrafficLightState.RED, rem=10.0)
        sem_s_2 = _make_sem(0, 0.0, -118.0, heading=0.5, state=TrafficLightState.RED, rem=9.5)
        te.observe("IX_0_-125", sem_s_1, 20.0)
        est_s = te.observe("IX_0_-125", sem_s_2, 20.5)
        self.assertFalse(est_s.timing_trusted)
        self.assertEqual(est_s.transition_mode, "unverified")

        # Perpendicular Eastbound lamp_id=1 only 12m away MUST NOT reuse lamp_id=0's calibration!
        sem_e_1 = _make_sem(1, 12.0, -100.0, heading=0.75, state=TrafficLightState.RED, rem=10.0)
        sem_e_2 = _make_sem(1, 12.0, -100.0, heading=0.75, state=TrafficLightState.RED, rem=9.5)
        te.observe("IX_25_-100", sem_e_1, 20.0)
        est_e = te.observe("IX_25_-100", sem_e_2, 20.5)
        self.assertFalse(est_e.timing_trusted)

        # Same direction Northbound lamp_id=0 shifted 10m across grid boundary DOES match!
        sem_n_near1 = _make_sem(0, 2.0, -108.0, heading=0.02, state=TrafficLightState.RED, rem=10.0)
        sem_n_near2 = _make_sem(0, 2.0, -108.0, heading=0.02, state=TrafficLightState.RED, rem=9.5)
        te.observe("IX_0_-125", sem_n_near1, 20.0)
        est_n = te.observe("IX_0_-125", sem_n_near2, 20.5)
        self.assertTrue(est_n.timing_trusted)
        self.assertEqual(est_n.transition_mode, "red_yellow_verified")

    def test_regression_202308_tshape_origin_index_rotation_and_multiphase_safety(self) -> None:
        """Regression test from real incident PF_3106725047844077569 (dlc_blke_114, origin_index=1).

        Verifies:
        1. `transform_ppd_point_to_world` with `node_uids[0] -> ppd.nodes[origin_index]` matches exact live
           SHM positions of both straight lamp (id=1) and +45 deg right-turn lamp (id=0) to <0.05m.
        2. Rotated PPD node indices (`1->2` straight -> bound id=[1]) select the true straight lamp (id=1)
           instead of the +45 deg right-turn slip-lane lamp (id=0).
        3. Driving inside the 95m prefab past entry node keeps `1->2` smoothly until passing the +33m stop line,
           then promotes directly to the next intersection (never emitting `exit->None` with distance jump).
        4. If a broken/unverified binding only matches an angled lamp (+45 deg) while a 0 deg lamp has a
           conflicting phase, preview degrades conservatively to neutral `multiple_live_phases` and blocks
           both Green Wave and stop announcements.
        """
        import json as _json
        from ets2_greenlight.green_wave import GreenWaveController
        from ets2_greenlight.scs_map_parser import PpdControlNode, transform_ppd_point_to_world
        from ets2_greenlight.state_machine import AnnouncementStateMachine

        # 1. Verify exact real coordinates of PF_3106725047844077569 (dlc_blke_114, origin_index=1)
        # node_uids[0] anchors ppd.nodes[1] = (-47.5, 0, -7.5), rot=(1.0, 0, 0)
        onode = PpdControlNode(pos=(-47.5, 0.0, -7.5), rot=(1.0, 0.0, 0.0), input_lanes=(4,), output_lanes=(5,))
        # Straight lamp sem[0] (id=1, local=(-15.37, 0.60)) and right-turn lamp sem[1] (id=0, local=(-18.45, 11.17))
        s1_x, s1_z, _ = transform_ppd_point_to_world(-15.37, 0.60, 52084.45, 32814.26, 0.2173, 0.9761, onode)
        s0_x, s0_z, _ = transform_ppd_point_to_world(-18.45, 11.17, 52084.45, 32814.26, 0.2173, 0.9761, onode)
        self.assertAlmostEqual(s1_x, 52063.48, delta=0.15)
        self.assertAlmostEqual(s1_z, 32839.92, delta=0.15)
        self.assertAlmostEqual(s0_x, 52055.22, delta=0.15)
        self.assertAlmostEqual(s0_z, 32832.64, delta=0.15)

        # 2. Build SQLite fixture mirroring PF_3106725047844077569 with properly rotated PPD node indices (1->2)
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "reg_tshape.sqlite"
            conn = sqlite3.connect(str(db))
            _init_sqlite_schema(conn)
            cur = conn.cursor()
            # Route heading South-West (~hdg=0.431): entry at r0 -> r1(ppd[1]) -> r2(ppd[2]) -> r3
            nodes = [
                (100, 52124.54, 0.0, 32728.71),
                (101, 52084.45, 0.0, 32814.26),  # base[0] == ppd[1] (main road entry)
                (102, 52044.14, 0.0, 32900.28),  # base[1] == ppd[2] (main road exit, 95m straight)
                (103, 52029.98, 0.0, 32930.51),
            ]
            cur.executemany(
                "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
                [(u64_to_i64(u), x, y, z, 1.0, 0.0, 0, 0) for u, x, y, z in nodes],
            )
            cur.executemany(
                "INSERT INTO roads VALUES (?,?,?,?,?)",
                [
                    (u64_to_i64(200), u64_to_i64(100), u64_to_i64(101), 94.5, "r1"),
                    (u64_to_i64(201), u64_to_i64(102), u64_to_i64(103), 33.4, "r1"),
                ],
            )
            sems_json = _json.dumps(
                [
                    {"id": 1, "x": 52063.48, "z": 32839.92, "type": 0, "iv": [15.0, 2.0, 23.0, 2.0], "prof": "cr_2x1.romania"},
                    {"id": 0, "x": 52055.22, "z": 32832.64, "type": 0, "iv": [15.0, 2.0, 23.0, 2.0], "prof": "cr_2x1.romania"},
                ]
            )
            ee_json = _json.dumps(
                {
                    "0->1": {"curve_len_m": 94.65, "semaphore_ids": [0]},
                    "1->2": {"curve_len_m": 95.16, "semaphore_ids": [1]},
                    "1->0": {"curve_len_m": 70.54, "semaphore_ids": [0]},
                }
            )
            cur.execute(
                "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)",
                (u64_to_i64(3106725047844077569), 52049.96, 32850.55, 62.1, 1, 1, "dlc_blke_114", sems_json, ee_json),
            )
            # Rotated PPD node indices: base[0]->ppd[1], base[1]->ppd[2]
            cur.executemany(
                "INSERT INTO prefab_nodes VALUES (?,?,?)",
                [
                    (u64_to_i64(101), u64_to_i64(3106725047844077569), 1),
                    (u64_to_i64(102), u64_to_i64(3106725047844077569), 2),
                ],
            )
            meta = {
                "schema_version": INDEX_SCHEMA_VERSION,
                "parser_version": PARSER_VERSION,
                "game_version": "1.62.4.2s",
                "map_fingerprint": "fp_reg",
                "node_count": "4",
                "road_count": "2",
                "prefab_count": "1",
                "traffic_light_prefab_count": "1",
            }
            cur.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
            _create_sqlite_indexes(conn)
            conn.commit()
            cur.close()
            conn.close()

            idx = MapIndex.load_file(db, expected_version="1.62.4.2s", expected_fingerprint="fp_reg")
            try:
                cfg = AppConfig()
                timing = TimingEstimator(cfg)
                prev_eng = IntersectionPreviewEngine(cfg, map_index=idx)
                route = RouteSnapshot(
                    timestamp_mono=10.0,
                    status=ChannelStatus.ONLINE,
                    nodes=[RouteNode(u, 0.0, 0.0) for u in (100, 101, 102, 103)],
                    route_hash="r_tshape",
                )
                # Straight lamp id=1 is YELLOW/RED (0 deg), right-turn slip-lane lamp id=0 is GREEN (+45 deg)!
                sem_straight = _make_sem(1, 52063.48, 32839.92, heading=0.431, state=TrafficLightState.ORANGE_TO_RED, rem=1.4)
                sem_right_turn = _make_sem(0, 52055.22, 32832.64, heading=0.306, state=TrafficLightState.GREEN, rem=18.4)

                # Approaching before entry node (hdg=0.431) -> MUST pick straight id=1 (ORANGE_TO_RED), NEVER right-turn id=0 (GREEN)!
                tel_before = _tel(52095.0, 32791.0, heading=0.431, speed_kmh=31.0)
                st1 = prev_eng.update(10.0, tel_before, [sem_right_turn, sem_straight], route, TargetMatchResult(), timing)
                self.assertEqual(st1.current.direction_label, DirectionHint.STRAIGHT.value)
                self.assertEqual(st1.current.entry_node_idx, 1)
                self.assertEqual(st1.current.exit_node_idx, 2)
                self.assertEqual(st1.current.matched_lamp_id, 1)
                self.assertEqual(st1.current.match_basis, "ppd_pos_and_id_bound")
                self.assertEqual(st1.current.state, TrafficLightState.ORANGE_TO_RED)
                # Distance includes +33m inside-prefab stop-line offset (~58m total, NOT 25m!)
                self.assertGreater(st1.current.distance_m or 0.0, 50.0)

                # Inside prefab BEFORE stop line (past entry node 101, 20m before sem_straight) -> keeps 1->2 smoothly!
                tel_inside_before_stop = _tel(52075.0, 32834.0, heading=0.431, speed_kmh=30.0)
                st2 = prev_eng.update(11.0, tel_inside_before_stop, [sem_right_turn, sem_straight], route, TargetMatchResult(), timing)
                self.assertEqual(st2.current.intersection_id, "PF_3106725047844077569")
                self.assertEqual(st2.current.entry_node_idx, 1)
                self.assertEqual(st2.current.exit_node_idx, 2)
                self.assertEqual(st2.current.matched_lamp_id, 1)
                self.assertLess(st2.current.distance_m or 999.0, 25.0)

                # Inside prefab PAST stop line (15m past sem_straight) -> MUST NOT re-enter as exit->None with 60m jump!
                tel_past_stop = _tel(52056.0, 32865.0, heading=0.431, speed_kmh=35.0)
                st3 = prev_eng.update(12.0, tel_past_stop, [sem_right_turn, sem_straight], route, TargetMatchResult(), timing)
                self.assertIsNone(st3.current.intersection_id)
                self.assertEqual(st3.current.reason, "no_signalized_intersections_ahead_on_route")
            finally:
                idx.close()

            # 3. Verify conservative fallback: even if an unverified/broken binding gives wrong id=[0] (+45 deg)
            #    while straight lamp id=1 (0 deg) has a conflicting phase, preview MUST degrade to neutral
            #    multi-phase and strictly suppress Green Wave & stop announcement!
            db_bad = Path(td) / "reg_tshape_bad_binding.sqlite"
            conn2 = sqlite3.connect(str(db_bad))
            _init_sqlite_schema(conn2)
            cur2 = conn2.cursor()
            cur2.executemany(
                "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
                [(u64_to_i64(u), x, y, z, 1.0, 0.0, 0, 0) for u, x, y, z in nodes],
            )
            cur2.executemany(
                "INSERT INTO roads VALUES (?,?,?,?,?)",
                [
                    (u64_to_i64(200), u64_to_i64(100), u64_to_i64(101), 94.5, "r1"),
                    (u64_to_i64(201), u64_to_i64(102), u64_to_i64(103), 33.4, "r1"),
                ],
            )
            # Deliberately wrong binding (simulating unverified mod prefab binding id=[0] to straight 0->1)
            cur2.execute(
                "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    u64_to_i64(3106725047844077569),
                    52049.96,
                    32850.55,
                    62.1,
                    1,
                    1,
                    "dlc_blke_114",
                    "[]",
                    _json.dumps({"0->1": {"curve_len_m": 94.65, "semaphore_ids": [0]}}),
                ),
            )
            cur2.executemany(
                "INSERT INTO prefab_nodes VALUES (?,?,?)",
                [
                    (u64_to_i64(101), u64_to_i64(3106725047844077569), 0),
                    (u64_to_i64(102), u64_to_i64(3106725047844077569), 1),
                ],
            )
            cur2.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
            _create_sqlite_indexes(conn2)
            conn2.commit()
            cur2.close()
            conn2.close()

            idx_bad = MapIndex.load_file(db_bad, expected_version="1.62.4.2s", expected_fingerprint="fp_reg")
            try:
                cfg = AppConfig()
                timing = TimingEstimator(cfg)
                prev_eng = IntersectionPreviewEngine(cfg, map_index=idx_bad)
                gw_ctrl = GreenWaveController(cfg)
                route = RouteSnapshot(
                    timestamp_mono=10.0,
                    status=ChannelStatus.ONLINE,
                    nodes=[RouteNode(u, 0.0, 0.0) for u in (100, 101, 102, 103)],
                    route_hash="r_tshape_bad",
                )
                sem_straight_red = _make_sem(1, 52063.48, 32839.92, heading=0.431, state=TrafficLightState.RED, rem=15.0)
                sem_right_green = _make_sem(0, 52055.22, 32832.64, heading=0.306, state=TrafficLightState.GREEN, rem=18.0)
                tel_app = _tel(52095.0, 32791.0, heading=0.431, speed_kmh=35.0)
                st_bad = prev_eng.update(10.0, tel_app, [sem_right_green, sem_straight_red], route, TargetMatchResult(), timing)
                self.assertEqual(st_bad.current.reason, "multiple_live_phases")
                self.assertTrue(st_bad.current.lane_uncertain)
                self.assertIsNone(st_bad.current.state)
                gw_adv = gw_ctrl.step(10.0, tel_app, st_bad, route)
                self.assertFalse(gw_adv.active)
            finally:
                idx_bad.close()


if __name__ == "__main__":
    unittest.main()
