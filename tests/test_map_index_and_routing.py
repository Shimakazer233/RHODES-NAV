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
        "INSERT INTO prefabs VALUES (?,?,?,?,?,?,?,?,?)",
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


if __name__ == "__main__":
    unittest.main()
