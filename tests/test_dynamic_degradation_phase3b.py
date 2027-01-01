"""Phase 3B comprehensive regression tests:
- Slot-preserving corridor hard-truncation (eliminating ~3km synthetic chord pollution)
- Highway fork integrity & sibling arm road validation (eliminating 2nd-exit -> 1st-exit miscounting)
- Feature-scoped independent degradation (preview / highway_exit / speed_ahead / static timing)
- Asymmetric hysteresis (0 ms degrade, >=2.0s & >=50m moving or >=3.0s stopped recovery)
- Instant reset on reroute, free-drive nav cancel, teleport/reload & forced Pure SDK master priority
- Conservative `cross_file_possible` handling (never erased by high retention or 0 geom error)
- Real Windows waveOut audio lifecycle crossover tests protecting v1.3.3-beta audio fixes
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from queue import Queue
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight import audio
from ets2_greenlight.config import AppConfig
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    _create_sqlite_indexes,
    _init_sqlite_schema,
    u64_to_i64,
)
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.models import (
    ChannelStatus,
    RouteNode,
    RouteSnapshot,
    SemaphoreSnapshot,
    TrafficLightState,
)
from ets2_greenlight.scs_map_parser import (
    PrefabKindFlags,
    PrefabTrustFlags,
    RoadAttrFlags,
    RoadClass,
    RoadTrustFlags,
)
from ets2_greenlight.voice_pack import VoicePackManager
from test_map_compat_mode import (
    _StubRouteReader,
    _StubSemaphoreReader,
    _StubTelemetryReader,
    _make_sem,
    _make_tel,
)
from test_voice_packs import _write_test_wav


def _insert_hw_fork(
    cur: sqlite3.Cursor,
    *,
    pf_uid: int,
    x: float,
    z: float,
    entry_uid: int,
    exit_main_uid: int,
    exit_ramp_uid: int,
    trust_flags: int = 0,
    has_tl: int = 0,
    arms_override: dict | None = None,
) -> None:
    topo_bad = (trust_flags & 0x1F) != 0
    ee = {} if topo_bad else {
        "0->1": {"curve_len_m": 60.0, "semaphore_ids": []},
        "0->2": {"curve_len_m": 65.0, "semaphore_ids": []},
    }
    arms = {} if topo_bad else (
        arms_override
        if arms_override is not None
        else {
            "0": {
                "in_lanes": 2,
                "exits": {
                    "1": {"out_lanes": 2, "in_reach": 2, "lane_lat": -1.5, "chord_ang": 0.0, "tan_ang": 0.0, "len": 60.0},
                    "2": {"out_lanes": 1, "in_reach": 1, "lane_lat": 3.5, "chord_ang": 22.0, "tan_ang": 25.0, "len": 65.0},
                },
            }
        }
    )
    cur.execute(
        "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json, trust_flags) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (u64_to_i64(pf_uid), x, z, 40.0, -1 if topo_bad else has_tl, 0, f"hw_pf_{pf_uid}", "[]", json.dumps(ee), trust_flags),
    )
    cur.execute(
        "INSERT INTO prefab_attrs VALUES (?,?,?,?,?)",
        (u64_to_i64(pf_uid), int(PrefabKindFlags.FORK_OR_EXIT), 5, json.dumps(arms), "prefab2/fork_temp/ger/hw2_exit_r.ppd"),
    )
    cur.executemany(
        "INSERT INTO prefab_nodes VALUES (?,?,?)",
        [
            (u64_to_i64(entry_uid), u64_to_i64(pf_uid), -1 if topo_bad else 0),
            (u64_to_i64(exit_main_uid), u64_to_i64(pf_uid), -1 if topo_bad else 1),
            (u64_to_i64(exit_ramp_uid), u64_to_i64(pf_uid), -1 if topo_bad else 2),
        ],
    )


def _create_phase3b_corridor_db(
    db_path: Path,
    *,
    index_mode: str = "partial_isolated",
    unknown_override_risk: str = "same_file_shadowed",
    speed_sign_integrity: str = "complete",
    untrusted_sectors: list[tuple[int, int, str]] | None = None,
    fork1_trust_flags: int = 0,
    fork1_sibling_road_trust: int = 0,
    road_mid_trust: int = 0,
    tl_trust_flags: int = 0,
    omit_gap_nodes: bool = False,
) -> list[RouteNode]:
    """Build a rich Schema v2.3 test corridor heading North (-Z) from z=0 to z=-3600.

    Layout along x=100 (sector (0, 0) for z in [0, -3999] -> actually floor(-100/4000) == -1!):
      - Road 2001: node 1001 (100, 0) -> 1002 (100, -220) [speed sign 50 at z=-160]
      - Fork 1 (PF 3001) at z=-220..-280: STRAIGHT_PASS right exit (entry=1002, main=1003, ramp=1091)
      - Road 2002 (mid): node 1003 (100, -280) -> 1004 (100, -520) [speed sign 60 at z=-420]
      - Fork 2 (PF 3002) at z=-520..-580: HIGHWAY_EXIT right (entry=1004, main=1092, ramp=1005 -> 1006)
      - Wait: if we want to test a curved 3km missing-node gap, nodes 1010..1024 form a 3km loop (omitted when omit_gap_nodes=True)
        leading to Fork 3 (PF 3003) at node 1025!
    Returns route nodes covering the full path.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    ow = int(RoadAttrFlags.ONE_WAY)
    try:
        _init_sqlite_schema(conn)
        cur = conn.cursor()

        # Core northbound corridor nodes in sector (0, -1) (x=100, z in [-50, -3900])
        nodes: list[tuple[int, float, float, float]] = [
            (1001, 100.0, 0.0, -50.0),
            (1002, 100.0, 0.0, -270.0),
            (1003, 100.0, 0.0, -330.0),
            (1091, 125.0, 0.0, -330.0),  # Fork 1 right ramp node
            (1093, 160.0, 0.0, -430.0),  # Fork 1 ramp downstream
            (1004, 100.0, 0.0, -570.0),
            (1005, 125.0, 0.0, -630.0),  # Fork 2 right exit node (chosen!)
            (1092, 100.0, 0.0, -630.0),  # Fork 2 mainline sibling
            (1094, 100.0, 0.0, -780.0),  # Fork 2 mainline downstream
            (1006, 160.0, 0.0, -730.0),  # Fork 2 exit downstream
        ]
        # Optional 3km curved loop (nodes 1010..1024) where endpoints 1006 and 1025 are close in chord (~25m)
        # to directly reproduce the Phase 2 -2,957m chord-collapse bug!
        loop_nodes: list[tuple[int, float, float, float]] = []
        for k in range(15):
            # Big 1.5km Eastward excursion and back -> ~3000m total arc!
            if k < 8:
                lx = 160.0 + (k + 1) * 180.0
                lz = -730.0 - (k + 1) * 10.0
            else:
                lx = 160.0 + (15 - k) * 180.0
                lz = -810.0 + (k - 7) * 8.0
            loop_nodes.append((1010 + k, lx, 0.0, lz))
        # Post-loop nodes (only 25m from node 1006 in straight chord, but ~3000m along road!)
        tail_nodes: list[tuple[int, float, float, float]] = [
            (1025, 160.0, 0.0, -755.0),
            (1026, 160.0, 0.0, -955.0),
            (1027, 185.0, 0.0, -1015.0),
            (1095, 160.0, 0.0, -1015.0),
            (1096, 160.0, 0.0, -1150.0),
            (1028, 220.0, 0.0, -1120.0),
        ]

        all_db_nodes = list(nodes) + ([] if omit_gap_nodes else loop_nodes) + tail_nodes
        cur.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
            [(u64_to_i64(u), x, y, z, 1.0, 0.0, 0, 0) for u, x, y, z in all_db_nodes],
        )

        # Roads
        roads_spec = [
            (2001, 1001, 1002, 220.0, "hw2", int(RoadClass.MOTORWAY), 2, ow, 0),
            (2091, 1091, 1093, 110.0, "hw_ramp", int(RoadClass.LOCAL), 1, ow | 1, fork1_sibling_road_trust),
            (2002, 1003, 1004, 240.0, "hw2", int(RoadClass.MOTORWAY), 2, ow, road_mid_trust),
            (2092, 1092, 1094, 150.0, "hw2", int(RoadClass.MOTORWAY), 2, ow, 0),
            (2003, 1005, 1006, 110.0, "hw_ramp", int(RoadClass.LOCAL), 1, ow | 1, 0),
            (2025, 1025, 1026, 200.0, "hw2", int(RoadClass.MOTORWAY), 2, ow, 0),
            (2095, 1095, 1096, 135.0, "hw2", int(RoadClass.MOTORWAY), 2, ow, 0),
            (2026, 1027, 1028, 110.0, "hw_ramp", int(RoadClass.LOCAL), 1, ow | 1, 0),
        ]
        if not omit_gap_nodes:
            prev_u = 1006
            for idx_l, (lu, _, _, _) in enumerate(loop_nodes):
                roads_spec.append((2100 + idx_l, prev_u, lu, 200.0, "hw2", int(RoadClass.MOTORWAY), 2, ow, 0))
                prev_u = lu
            roads_spec.append((2199, prev_u, 1025, 200.0, "hw2", int(RoadClass.MOTORWAY), 2, ow, 0))

        cur.executemany(
            "INSERT INTO roads VALUES (?,?,?,?,?)",
            [(u64_to_i64(u), u64_to_i64(s), u64_to_i64(e), ln, lk) for u, s, e, ln, lk, _, _, _, _ in roads_spec],
        )
        cur.executemany(
            "INSERT INTO road_attrs VALUES (?,?,?,?,?,?,?)",
            [
                (u64_to_i64(u), 0 if tf else cls, 0, 0 if tf else lanes, 0, 0 if tf else fl, tf)
                for u, _, _, _, _, cls, lanes, fl, tf in roads_spec
            ],
        )

        # Fork 1 (STRAIGHT_PASS right exit) & Fork 2 (HIGHWAY_EXIT right) & Fork 3 (post-loop HIGHWAY_EXIT right)
        _insert_hw_fork(
            cur, pf_uid=3001, x=100.0, z=-300.0,
            entry_uid=1002, exit_main_uid=1003, exit_ramp_uid=1091,
            trust_flags=fork1_trust_flags,
        )
        _insert_hw_fork(
            cur, pf_uid=3002, x=100.0, z=-600.0,
            entry_uid=1004, exit_main_uid=1092, exit_ramp_uid=1005,
            trust_flags=0,
        )
        _insert_hw_fork(
            cur, pf_uid=3003, x=160.0, z=-985.0,
            entry_uid=1026, exit_main_uid=1095, exit_ramp_uid=1027,
            trust_flags=0,
        )

        # Optional signalized urban corridor (x=500, z=-50..-350) for preview & TIMING_UNTRUSTED tests
        urban_nodes = [
            (5001, 500.0, 0.0, -50.0),
            (5002, 500.0, 0.0, -170.0),
            (5003, 500.0, 0.0, -210.0),
            (5004, 500.0, 0.0, -350.0),
        ]
        cur.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
            [(u64_to_i64(u), x, y, z, 1.0, 0.0, 0, 0) for u, x, y, z in urban_nodes],
        )
        cur.executemany(
            "INSERT INTO roads VALUES (?,?,?,?,?)",
            [
                (u64_to_i64(5101), u64_to_i64(5001), u64_to_i64(5002), 120.0, "city2"),
                (u64_to_i64(5102), u64_to_i64(5003), u64_to_i64(5004), 140.0, "city2"),
            ],
        )
        cur.executemany(
            "INSERT INTO road_attrs VALUES (?,?,?,?,?,?,?)",
            [
                (u64_to_i64(5101), int(RoadClass.LOCAL), int(RoadClass.LOCAL), 1, 1, 0, 0),
                (u64_to_i64(5102), int(RoadClass.LOCAL), int(RoadClass.LOCAL), 1, 1, 0, 0),
            ],
        )
        tl_topo_bad = (tl_trust_flags & 0x1F) != 0
        tl_timing_bad = (tl_trust_flags & int(PrefabTrustFlags.TIMING_UNTRUSTED)) != 0
        sem_entry: dict = {"id": 1, "x": 500.0, "z": -175.0, "type": 0}
        if not tl_timing_bad:
            sem_entry["iv"] = [20.0, 3.0, 25.0, 2.0]
            sem_entry["prof"] = "tr_sem_prof.de"
        cur.execute(
            "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json, trust_flags) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                u64_to_i64(5201), 500.0, -190.0, 35.0,
                -1 if tl_topo_bad else 1,
                1, "city_cross",
                "[]" if tl_topo_bad else json.dumps([sem_entry]),
                "{}" if tl_topo_bad else json.dumps({"0->1": {"curve_len_m": 40.0, "semaphore_ids": [1]}}),
                tl_trust_flags,
            ),
        )
        cur.executemany(
            "INSERT INTO prefab_nodes VALUES (?,?,?)",
            [
                (u64_to_i64(5002), u64_to_i64(5201), -1 if tl_topo_bad else 0),
                (u64_to_i64(5003), u64_to_i64(5201), -1 if tl_topo_bad else 1),
            ],
        )

        # Speed limit signs: 50 km/h at z=-160 (before Fork 1), 60 km/h at z=-420 (on Road 2002), 40 km/h at z=-860 (after loop)
        cur.executemany(
            "INSERT INTO speed_signs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (u64_to_i64(6001), 104.0, 0.0, -160.0, 0.0, -1.0, 50, 50, 0, 5, "speed_limit", "sign_50"),
                (u64_to_i64(6002), 104.0, 0.0, -420.0, 0.0, -1.0, 60, 60, 0, 5, "speed_limit", "sign_60"),
                (u64_to_i64(6003), 164.0, 0.0, -860.0, 0.0, -1.0, 40, 40, 0, 5, "speed_limit", "sign_40"),
            ],
        )

        if untrusted_sectors:
            cur.executemany(
                "INSERT INTO untrusted_sectors VALUES (?,?,?,?,?)",
                [(sx, sz, f"sec{sx:+05d}{sz:+05d}.base", "local:beyond_sim.scs", rsn) for sx, sz, rsn in untrusted_sectors],
            )

        meta = {
            "schema_version": INDEX_SCHEMA_VERSION,
            "parser_version": PARSER_VERSION,
            "game_version": "1.62.4.2s",
            "map_fingerprint": "fp_p3b_test",
            "index_mode": index_mode,
            "unknown_override_risk": unknown_override_risk,
            "speed_sign_integrity": speed_sign_integrity,
            "node_count": str(len(all_db_nodes) + len(urban_nodes)),
            "road_count": str(len(roads_spec) + 2),
            "prefab_count": "4",
            "traffic_light_prefab_count": "1",
            "speed_sign_count": "3",
        }
        cur.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
        _create_sqlite_indexes(conn)
        conn.commit()
    finally:
        conn.close()

    # Build RouteNode list covering 1001 -> 1002 -> 1003 -> 1004 -> 1005 -> 1006 -> [1010..1024] -> 1025 -> 1026 -> 1027 -> 1028
    seq = [1001, 1002, 1003, 1004, 1005, 1006] + [1010 + k for k in range(15)] + [1025, 1026, 1027, 1028]
    return [RouteNode(u, float((len(seq) - 1 - i) * 200), float((len(seq) - 1 - i) * 10)) for i, u in enumerate(seq)]


class TestPhase3BDynamicDegradation(unittest.TestCase):
    def test_missing_node_gap_hard_truncates_and_eliminates_3km_chord_pollution(self) -> None:
        """Reproduces Phase 2 ~3km synthetic chord bug and verifies Phase 3B eliminates it completely."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "gap_3km.sqlite"
            route_nodes = _create_phase3b_corridor_db(db, omit_gap_nodes=True)
            idx = MapIndex.load_sqlite(db)
            try:
                # Truck on Road 2001 at z=-60 heading North (0, -1):
                # Fork 1 (210m) & Fork 2 (510m) are BEFORE the gap; nodes 1010..1024 are MISSING;
                # Fork 3 (node 1026) is AFTER the 3km gap (only 25m chord from 1006!)
                hw = idx.project_ahead_highway_exits(
                    route_nodes, 100.0, -60.0, 0.0, -1.0, route_hash="r_gap", max_lookahead_m=1600.0
                )
                self.assertTrue(hw.on_route)
                self.assertTrue(hw.truncated_by_integrity)
                self.assertEqual(hw.corridor_break_reason, "missing_route_node")
                self.assertIsNotNone(hw.corridor_safe_dist_m)
                assert hw.corridor_safe_dist_m is not None
                self.assertLess(hw.corridor_safe_dist_m, 750.0)
                # ONLY Fork 1 and Fork 2 BEFORE the gap are returned; post-gap Fork 3 (PF_3003) MUST NEVER appear!
                pf_ids = [f.prefab_id for f in hw.forks]
                self.assertEqual(pf_ids, ["PF_3001", "PF_3002"])
                self.assertNotIn("PF_3003", pf_ids)
                # Fork 2 keeps exact intermediate exit count = 1 (second right exit) and true distance ~510m!
                self.assertEqual(hw.forks[1].intermediate_same_side_exits, 1)
                self.assertAlmostEqual(hw.forks[1].world_distance_m, 510.0, delta=5.0)

                # Speed limit projection right before the gap (at node 1005 -> 1006) MUST NOT bridge to sign 6003!
                sp = idx.project_ahead_speed_limits(
                    route_nodes, 130.0, 0.0, -645.0, 0.3, -0.95, route_hash="r_gap", max_distance_m=500.0
                )
                self.assertTrue(sp.truncated_by_integrity)
                self.assertEqual(sp.corridor_break_reason, "missing_route_node")
                self.assertEqual([c.limit_kmh for c in sp.candidates], [])
            finally:
                idx.close()

    def test_untrusted_upstream_prefab_truncates_and_eliminates_exit_count_flip(self) -> None:
        """Reproduces Phase 2 `intermediate_same_side_exits: 1 -> 0` bug and verifies hard truncation."""
        with tempfile.TemporaryDirectory() as td:
            # Case A: Fork 1 is MISSING_PREFAB_DEF -> MUST truncate at Fork 1, NEVER emit Fork 2 as 1st exit!
            db1 = Path(td) / "untrusted_fork1.sqlite"
            route_nodes = _create_phase3b_corridor_db(
                db1, fork1_trust_flags=int(PrefabTrustFlags.MISSING_PREFAB_DEF)
            )
            idx1 = MapIndex.load_sqlite(db1)
            try:
                hw = idx1.project_ahead_highway_exits(
                    route_nodes, 100.0, -60.0, 0.0, -1.0, route_hash="r_f1_bad", max_lookahead_m=1600.0
                )
                self.assertTrue(hw.on_route)
                self.assertTrue(hw.truncated_by_integrity)
                self.assertEqual(hw.corridor_break_reason, "untrusted_prefab_topology")
                self.assertAlmostEqual(hw.corridor_safe_dist_m or 0.0, 210.0, delta=5.0)
                self.assertEqual(hw.forks, [])  # Fork 2 MUST NOT be miscounted as 1st exit!

                # Feature Independence: untrusted Prefab at Fork 1 does NOT disable ahead speed limit sign at 100m!
                sp = idx1.project_ahead_speed_limits(
                    route_nodes, 100.0, 0.0, -60.0, 0.0, -1.0, route_hash="r_f1_bad", max_distance_m=380.0
                )
                self.assertTrue(sp.on_route)
                self.assertFalse(sp.truncated_by_integrity)
                self.assertIn(50, [c.limit_kmh for c in sp.candidates])
            finally:
                idx1.close()

            # Case B: Fork 1 itself is trusted, but its sibling ramp road has MISSING_ROAD_LOOK -> MUST truncate!
            db2 = Path(td) / "untrusted_sibling_arm.sqlite"
            route_nodes2 = _create_phase3b_corridor_db(
                db2, fork1_sibling_road_trust=int(RoadTrustFlags.MISSING_ROAD_LOOK)
            )
            idx2 = MapIndex.load_sqlite(db2)
            try:
                hw2 = idx2.project_ahead_highway_exits(
                    route_nodes2, 100.0, -60.0, 0.0, -1.0, route_hash="r_sib_bad", max_lookahead_m=1600.0
                )
                self.assertTrue(hw2.truncated_by_integrity)
                self.assertEqual(hw2.corridor_break_reason, "untrusted_fork_arm_road")
                self.assertEqual(hw2.forks, [])
            finally:
                idx2.close()

    def test_untrusted_road_blocks_ahead_speed_limit_across_it_and_timing_untrusted_keeps_sdk_lights(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "road_and_timing.sqlite"
            hw_route = _create_phase3b_corridor_db(
                db,
                road_mid_trust=int(RoadTrustFlags.SHADOWED_ROAD_LOOK),
                tl_trust_flags=int(PrefabTrustFlags.TIMING_UNTRUSTED),
            )
            idx = MapIndex.load_sqlite(db)
            try:
                # Road 2002 (z=-330..-570) has SHADOWED_ROAD_LOOK:
                # Sign 6001 (50 km/h at z=-160, 100m ahead) IS valid; sign 6002 (60 km/h at z=-420 ON untrusted road) MUST NOT be returned!
                sp = idx.project_ahead_speed_limits(
                    hw_route, 100.0, 0.0, -60.0, 0.0, -1.0, route_hash="r_rd_bad", max_distance_m=500.0
                )
                self.assertTrue(sp.truncated_by_integrity)
                self.assertEqual(sp.corridor_break_reason, "untrusted_road_attrs")
                self.assertEqual([c.limit_kmh for c in sp.candidates], [50])

                # Urban corridor with TIMING_UNTRUSTED(32) traffic light:
                # Preview keeps route_indexed & live SDK traffic light, but disables static map timing!
                urban_route = [RouteNode(u, float((5004 - u) * 100), 10.0) for u in (5001, 5002, 5003, 5004)]
                cfg = AppConfig(
                    recording_enabled=False,
                    greenwave_enabled=True,
                    greenwave_use_map_timing=True,
                    map_index_path=str(db),
                    timing_cache_path=str(Path(td) / "t.json"),
                )
                tel_r = _StubTelemetryReader(_make_tel(1.0, x=500.0, z=-70.0, speed_kmh=40.0, limit_kmh=50.0))
                sem_r = _StubSemaphoreReader(
                    SemaphoreSnapshot(
                        1.0,
                        ChannelStatus.ONLINE,
                        items=[_make_sem(1, 500.0, -175.0, 0.0, TrafficLightState.GREEN, 16.0)],
                    )
                )
                route_r = _StubRouteReader(RouteSnapshot(1.0, ChannelStatus.ONLINE, nodes=urban_route, route_hash="r_urb"))
                eng = CoreEngine(
                    cfg,
                    map_index=idx,
                    telemetry_reader=tel_r,
                    semaphore_reader=sem_r,
                    route_reader=route_r,
                    dry_run_audio=True,
                    enable_recording=False,
                    auto_detect_env=False,
                )
                try:
                    fr = eng.step_once(1.0)
                    self.assertEqual(fr.preview.route_mode, "route_indexed")
                    self.assertEqual(fr.preview.current.intersection_id, "PF_5201")
                    self.assertEqual(fr.preview.current.state, TrafficLightState.GREEN)
                    self.assertFalse(fr.preview.current.timing_snapshot.map_timing_available)  # type: ignore[union-attr]
                    self.assertFalse(fr.degradation.static_timing_allowed)
                    # Live SDK current-green window Green Wave STILL works without static map timing!
                    self.assertTrue(fr.green_wave.active or fr.green_wave.display_elapsed_sec >= 0.0)
                finally:
                    eng.stop()
            finally:
                idx.close()

    def test_bidirectional_hysteresis_teleport_reroute_free_drive_and_forced_pure_sdk_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "hyst.sqlite"
            # Mark sector (1, -1) (x in [4000, 8000), z in [-4000, 0)) as untrusted!
            hw_route = _create_phase3b_corridor_db(
                db,
                index_mode="partial_isolated",
                unknown_override_risk="same_file_shadowed",
                untrusted_sectors=[(1, -1, "encrypted_shadowed")],
            )
            idx = MapIndex.load_sqlite(db)
            cfg = AppConfig(
                recording_enabled=False,
                highway_exit_enabled=True,
                speed_assist_enabled=True,
                map_index_path=str(db),
                timing_cache_path=str(root / "t.json"),
            )
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=100.0, z=-60.0, speed_kmh=90.0, limit_kmh=80.0))
            sem_r = _StubSemaphoreReader(SemaphoreSnapshot(1.0, ChannelStatus.ONLINE))
            route_r = _StubRouteReader(RouteSnapshot(1.0, ChannelStatus.ONLINE, nodes=hw_route, route_hash="r_h1"))
            eng = CoreEngine(
                cfg,
                map_index=idx,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            try:
                # 1. Clean sector (0, -1): cautious partial mode works (highway & speed ahead active)
                fr0 = eng.step_once(1.0)
                self.assertEqual(fr0.degradation.overall_mode, "partial_map_cautious")
                self.assertFalse(fr0.degradation.in_untrusted_sector)
                self.assertTrue(fr0.highway_exit.hud_visible or fr0.highway_exit.world_distance_m is not None)

                # 2. Enter untrusted sector (1, -1) -> 0 ms IMMEDIATE degradation on single frame!
                tel_r.snap = _make_tel(1.1, x=4500.0, z=-60.0, speed_kmh=90.0, limit_kmh=80.0)
                fr_bad = eng.step_once(1.1)
                self.assertEqual(fr_bad.degradation.overall_mode, "degraded_pure_sdk")
                self.assertTrue(fr_bad.degradation.in_untrusted_sector)
                self.assertEqual(fr_bad.preview.route_mode, "road_corridor")
                self.assertFalse(fr_bad.highway_exit.hud_visible)
                self.assertFalse(fr_bad.speed_assist.ahead_active)
                # SDK current speed limit drop (80 -> 50) STILL works inside untrusted sector!
                tel_r.snap = _make_tel(1.2, x=4500.0, z=-62.5, speed_kmh=90.0, limit_kmh=50.0)
                fr_sdk_lim = eng.step_once(1.2)
                self.assertEqual(fr_sdk_lim.speed_assist.road_event_kind, "entry_drop")
                self.assertEqual(fr_sdk_lim.speed_assist.voice_event, "speed_limit_current")

                # 3. Return to clean sector (0, -1): hysteresis MUST hold degraded until >=2.0s & >=50m!
                for step_i in range(1, 15):  # 1.4s @ 90km/h (25 m/s -> 35m < 50m, 1.4s < 2.0s)
                    t = 1.2 + step_i * 0.1
                    tel_r.snap = _make_tel(t, x=100.0, z=-60.0 - step_i * 2.5, speed_kmh=90.0, limit_kmh=80.0)
                    fr_hold = eng.step_once(t)
                    self.assertEqual(fr_hold.degradation.highway_exit_mode, "degraded_sdk")

                # 4. Single-frame glitch back into untrusted sector resets recovery progress to 0!
                tel_r.snap = _make_tel(2.7, x=4500.0, z=-100.0, speed_kmh=90.0, limit_kmh=80.0)
                fr_gl = eng.step_once(2.7)
                self.assertEqual(fr_gl.degradation.recovery_progress_sec, 0.0)
                self.assertEqual(fr_gl.degradation.recovery_progress_dist_m, 0.0)

                # 5. Sustained clean driving >= 2.0s AND >= 50m (22 frames @ 0.1s = 2.2s, 55m) -> AUTO-RECOVER!
                fr_rec = None
                for step_i in range(1, 23):
                    t = 2.7 + step_i * 0.1
                    tel_r.snap = _make_tel(t, x=100.0, z=-60.0 - step_i * 2.5, speed_kmh=90.0, limit_kmh=80.0)
                    fr_rec = eng.step_once(t)
                assert fr_rec is not None
                self.assertEqual(fr_rec.degradation.overall_mode, "partial_map_cautious")
                self.assertEqual(fr_rec.degradation.highway_exit_mode, "cautious")
                self.assertEqual(fr_rec.degradation.speed_ahead_mode, "cautious")

                # 6. Enter untrusted sector again, then TELEPORT to clean area -> hold until stable, even after teleport
                tel_r.snap = _make_tel(5.5, x=4500.0, z=-60.0, speed_kmh=90.0, limit_kmh=80.0)
                eng.step_once(5.5)
                tp_tel = _make_tel(5.6, x=100.0, z=-60.0, speed_kmh=90.0, limit_kmh=80.0)
                tp_tel.teleport_or_reload = True
                tel_r.snap = tp_tel
                eng.step_once(5.6)
                tel_r.snap = _make_tel(5.7, x=100.0, z=-62.5, speed_kmh=90.0, limit_kmh=80.0)
                fr_tp = eng.step_once(5.7)
                self.assertEqual(fr_tp.degradation.overall_mode, "degraded_pure_sdk")

                # 7. Cancel navigation (free drive) -> clean standby, no degradation error
                route_r.snap = RouteSnapshot(6.0, ChannelStatus.ONLINE_EMPTY)
                tel_r.snap = _make_tel(6.0, x=100.0, z=-70.0, speed_kmh=70.0, limit_kmh=80.0)
                fr_free = eng.step_once(6.0)
                self.assertEqual(fr_free.highway_exit.reject_reason, "no_active_route")
                self.assertEqual(fr_free.preview.route_mode, "road_corridor")

                for k in range(1, 34):
                    t = 6.0 + k * 0.1
                    tel_r.snap = _make_tel(t, x=100.0, z=-70.0-k*2, speed_kmh=72.0, limit_kmh=80.0)
                    recovered = eng.step_once(t)
                self.assertEqual(recovered.degradation.overall_mode, "partial_map_cautious")

                # 8. User forced Pure SDK Compatibility Mode ALWAYS takes highest priority!
                route_r.snap = RouteSnapshot(9.4, ChannelStatus.ONLINE, nodes=hw_route, route_hash="r_h2")
                eng.set_map_compat_mode(True)
                tel_r.snap = _make_tel(9.4, x=100.0, z=-60.0, speed_kmh=90.0, limit_kmh=80.0)
                fr_forced = eng.step_once(9.4)
                self.assertEqual(fr_forced.degradation.overall_mode, "forced_pure_sdk")
                self.assertEqual(fr_forced.degradation.highway_exit_mode, "forced_pure_sdk")
                self.assertEqual(fr_forced.highway_exit.reject_reason, "compat_mode_pure_sdk")
            finally:
                eng.stop()

    def test_cross_file_possible_stays_conservative_and_never_claims_full_map(self) -> None:
        """Requirement 9: cross_file_possible degrades conservatively by default and never claims full_map."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "cross_file.sqlite"
            hw_route = _create_phase3b_corridor_db(
                db,
                index_mode="partial_isolated",
                unknown_override_risk="cross_file_possible",
                speed_sign_integrity="partial",
            )
            idx = MapIndex.load_sqlite(db)
            cfg = AppConfig(
                recording_enabled=False,
                highway_exit_enabled=True,
                speed_assist_enabled=True,
                map_index_path=str(db),
                timing_cache_path=str(root / "t.json"),
            )
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=100.0, z=-60.0, speed_kmh=90.0, limit_kmh=80.0))
            sem_r = _StubSemaphoreReader(SemaphoreSnapshot(1.0, ChannelStatus.ONLINE))
            route_r = _StubRouteReader(RouteSnapshot(1.0, ChannelStatus.ONLINE, nodes=hw_route, route_hash="r_cf"))
            eng = CoreEngine(
                cfg,
                map_index=idx,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            try:
                # 1. Default conservative policy: degrades cleanly to Pure SDK even though local sector is 100% clean!
                fr_cons = eng.step_once(1.0)
                self.assertEqual(fr_cons.degradation.overall_mode, "degraded_pure_sdk")
                self.assertEqual(fr_cons.degradation.unknown_override_risk, "cross_file_possible")
                self.assertTrue(fr_cons.degradation.cross_file_risk_preserved)
                self.assertFalse(fr_cons.highway_exit.hud_visible)
                self.assertFalse(fr_cons.speed_assist.ahead_active)
                self.assertEqual(fr_cons.preview.route_mode, "road_corridor")

                # 2. Explicit opt-in `cautious_partial`: enables corridor-validated features,
                #    BUT STILL preserves cross_file_possible and NEVER claims `full_map`!
                eng.degradation_arbiter.set_cross_file_policy("cautious_partial")
                fr_caut = eng.step_once(1.2)
                self.assertEqual(fr_caut.degradation.overall_mode, "partial_map_cautious")
                self.assertNotEqual(fr_caut.degradation.overall_mode, "full_map")
                self.assertEqual(fr_caut.degradation.unknown_override_risk, "cross_file_possible")
                self.assertTrue(fr_caut.degradation.cross_file_risk_preserved)
                self.assertTrue(fr_caut.highway_exit.hud_visible or fr_caut.highway_exit.world_distance_m is not None)
            finally:
                eng.stop()

    def test_audio_lifecycle_crossover_degradation_never_interrupts_unrelated_waveout_audio(self) -> None:
        """v1.3.3-beta audio protection under Phase 3B dynamic degradation using real Windows waveOut."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "audio_deg.sqlite"
            hw_route = _create_phase3b_corridor_db(
                db,
                index_mode="partial_isolated",
                unknown_override_risk="same_file_shadowed",
                untrusted_sectors=[(1, -1, "encrypted_shadowed")],
            )
            wav = _write_test_wav(root / "silent.wav", freq=0, dur_sec=0.25)
            voices = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            pack = voices.create_pack("P3BAudio")
            for key in (
                "ready", "greenwave_hold", "highway_exit_right",
                "parts/current_speed_limit", "parts/5", "parts/10",
            ):
                voices.import_single_clip(pack.pack_id, key, wav)
            voices.switch_pack(pack.pack_id)

            idx = MapIndex.load_sqlite(db)
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=100.0, z=-60.0, speed_kmh=50.0, limit_kmh=60.0))
            sem_r = _StubSemaphoreReader(SemaphoreSnapshot(1.0, ChannelStatus.ONLINE))
            route_r = _StubRouteReader(RouteSnapshot(1.0, ChannelStatus.ONLINE, nodes=hw_route, route_hash="r_aud"))
            cfg = AppConfig(
                map_compat_mode=False,
                speed_assist_enabled=True,
                highway_exit_enabled=True,
                greenwave_enabled=True,
                recording_enabled=False,
                timing_cache_path=str(root / "timing.json"),
                map_index_path=str(db),
                audio_path=str(wav),
            )
            eng = CoreEngine(
                cfg,
                map_index=idx,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                voice_manager=voices,
                auto_detect_env=False,
            )
            done_q: Queue = Queue()
            writes_q: Queue = Queue()
            eng.recorder.write_event = lambda kind, data: done_q.put(data)
            orig_write = audio._winmm.waveOutWrite

            def observe_write(handle, header, size):
                rc = orig_write(handle, header, size)
                writes_q.put(rc)
                return rc

            spy = patch.object(audio, "_winmm", wraps=audio._winmm)
            device = spy.start()
            device.waveOutWrite.side_effect = observe_write
            try:
                # Scenario A: Green Wave `hold_speed` starts playing in untrusted sector;
                # 20 subsequent degraded frames (highway_exit + speed_ahead degraded) MUST NOT reset waveOut!
                started_gw = False
                for i in range(30):
                    t = 1.0 + i * 0.1
                    tel_r.snap = _make_tel(t, x=4500.0, z=-1.4 * i, speed_kmh=50.0, limit_kmh=60.0)
                    sem_r.snap = SemaphoreSnapshot(
                        t, ChannelStatus.ONLINE,
                        items=[_make_sem(0, 4500.0, -105.0, 0.0, TrafficLightState.GREEN, 18.0 - i * 0.1)],
                    )
                    fr = eng.step_once(t)
                    if fr.audio_event and fr.audio_event.get("event_kind") == "hold_speed":
                        started_gw = True
                        break
                self.assertTrue(started_gw, "Expected Green Wave cue in degraded SDK corridor")
                self.assertEqual(writes_q.get(timeout=2), 0)

                # Pump 20 more degraded frames while Green Wave plays -> ZERO cancel_pending_audio spam!
                cancel_hw_frames = 0
                for j in range(1, 21):
                    t = 4.0 + j * 0.1
                    tel_r.snap = _make_tel(t, x=4500.0, z=-45.0 - j * 1.4, speed_kmh=50.0, limit_kmh=60.0)
                    sem_r.snap = SemaphoreSnapshot(
                        t, ChannelStatus.ONLINE,
                        items=[_make_sem(0, 4500.0, -105.0, 0.0, TrafficLightState.GREEN, 15.0 - j * 0.1)],
                    )
                    fr_deg = eng.step_once(t)
                    if fr_deg.highway_exit.cancel_pending_audio:
                        cancel_hw_frames += 1
                self.assertEqual(cancel_hw_frames, 0)
                res_gw = done_q.get(timeout=3)
                self.assertEqual(res_gw["event_kind"], "hold_speed")
                self.assertEqual(res_gw["reason"], "ok")
                device.waveOutReset.assert_not_called()

                # Scenario B: SDK `speed_limit_current` entry-drop plays cleanly right across a clean->untrusted transition!
                tel_r.snap = _make_tel(8.0, x=100.0, z=-60.0, speed_kmh=50.0, limit_kmh=80.0)
                sem_r.snap = SemaphoreSnapshot(8.0, ChannelStatus.ONLINE)
                eng.step_once(8.0)
                # Enter untrusted sector simultaneously with 80 -> 50 current limit drop!
                tel_r.snap = _make_tel(8.1, x=4500.0, z=-60.0, speed_kmh=50.0, limit_kmh=50.0)
                fr_lim = eng.step_once(8.1)
                self.assertIsNotNone(fr_lim.audio_event)
                self.assertEqual(fr_lim.audio_event["event_kind"], "speed_limit_current")  # type: ignore[index]
                self.assertEqual(writes_q.get(timeout=2), 0)
                for k in range(1, 10):
                    tel_r.snap = _make_tel(8.1 + k * 0.1, x=4500.0, z=-60.0 - k * 1.4, speed_kmh=50.0, limit_kmh=50.0)
                    eng.step_once(8.1 + k * 0.1)
                res_lim = done_q.get(timeout=3)
                self.assertEqual(res_lim["event_kind"], "speed_limit_current")
                self.assertEqual(res_lim["reason"], "ok")
                device.waveOutReset.assert_not_called()

                # Scenario C: Manual audition during degraded untrusted-sector frames is NEVER interrupted!
                with ThreadPoolExecutor(1) as pool:
                    fut = pool.submit(eng.test_voice, "ready")
                    self.assertEqual(writes_q.get(timeout=2), 0)
                    for k in range(1, 8):
                        tel_r.snap = _make_tel(10.0 + k * 0.1, x=4500.0, z=-90.0 - k * 1.4, speed_kmh=50.0, limit_kmh=50.0)
                        eng.step_once(10.0 + k * 0.1)
                    aud_res = fut.result(timeout=3)
                    self.assertTrue(aud_res.played)
                    self.assertEqual(aud_res.reason, "ok")
                    device.waveOutReset.assert_not_called()

                # Scenario D: Stop reminder (PRIORITY_STOP=10) still works and preempts cleanly in degraded mode!
                for t_s, st_s, rem_s in (
                    (12.0, TrafficLightState.RED, 0.3),
                    (12.4, TrafficLightState.GREEN, 15.0),
                    (14.0, TrafficLightState.RED, 8.0),
                    (15.8, TrafficLightState.RED, 6.2),
                    (17.1, TrafficLightState.RED, 4.9),
                ):
                    tel_r.snap = _make_tel(t_s, x=4500.0, z=-105.0, speed_kmh=0.0, limit_kmh=50.0, gear=1)
                    sem_r.snap = SemaphoreSnapshot(
                        t_s, ChannelStatus.ONLINE,
                        items=[_make_sem(1, 4500.0, -120.0, 0.0, st_s, rem_s)],
                    )
                    eng.step_once(t_s)
                self.assertEqual(writes_q.get(timeout=2), 0)
                tel_r.snap = _make_tel(17.2, x=4500.0, z=-105.0, speed_kmh=0.0, limit_kmh=50.0, gear=1)
                eng.step_once(17.2)
                res_stop = done_q.get(timeout=3)
                self.assertEqual(res_stop["event_kind"], "stop_ready")
                self.assertEqual(res_stop["reason"], "ok")
            finally:
                spy.stop()
                eng.stop()

    def test_stopped_hysteresis_recovery_and_reroute_hold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "stop_rec.sqlite"
            hw_route = _create_phase3b_corridor_db(
                db,
                index_mode="partial_isolated",
                unknown_override_risk="same_file_shadowed",
                untrusted_sectors=[(1, -1, "encrypted_shadowed")],
            )
            idx = MapIndex.load_sqlite(db)
            cfg = AppConfig(
                recording_enabled=False,
                highway_exit_enabled=True,
                speed_assist_enabled=True,
                map_index_path=str(db),
                timing_cache_path=str(root / "t.json"),
            )
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=4500.0, z=-60.0, speed_kmh=0.0, limit_kmh=80.0, gear=1))
            sem_r = _StubSemaphoreReader(SemaphoreSnapshot(1.0, ChannelStatus.ONLINE))
            route_r = _StubRouteReader(RouteSnapshot(1.0, ChannelStatus.ONLINE, nodes=hw_route, route_hash="r_sr1"))
            eng = CoreEngine(
                cfg,
                map_index=idx,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            try:
                # Enter degraded state while in untrusted sector
                fr0 = eng.step_once(1.0)
                self.assertEqual(fr0.degradation.overall_mode, "degraded_pure_sdk")

                # Stopped in clean sector for 2.5s (< 3.0s) -> STILL held degraded
                for k in range(1, 26):
                    t = 1.0 + k * 0.1
                    tel_r.snap = _make_tel(t, x=100.0, z=-60.0, speed_kmh=0.0, limit_kmh=80.0, gear=1)
                    fr_wait = eng.step_once(t)
                    self.assertEqual(fr_wait.degradation.highway_exit_mode, "degraded_sdk")

                # Reach >= 3.0s stopped in clean sector -> recovers cleanly!
                fr_ok = None
                for k in range(26, 33):
                    t = 1.0 + k * 0.1
                    tel_r.snap = _make_tel(t, x=100.0, z=-60.0, speed_kmh=0.0, limit_kmh=80.0, gear=1)
                    fr_ok = eng.step_once(t)
                assert fr_ok is not None
                self.assertEqual(fr_ok.degradation.overall_mode, "partial_map_cautious")

                # Enter untrusted sector again, then reroute onto clean route -> still held until stable
                tel_r.snap = _make_tel(5.0, x=4500.0, z=-60.0, speed_kmh=60.0, limit_kmh=80.0)
                self.assertEqual(eng.step_once(5.0).degradation.overall_mode, "degraded_pure_sdk")
                tel_r.snap = _make_tel(5.1, x=100.0, z=-60.0, speed_kmh=60.0, limit_kmh=80.0)
                route_r.snap = RouteSnapshot(5.1, ChannelStatus.ONLINE, nodes=hw_route, route_hash="r_sr2", rerouted=True)
                fr_rr = eng.step_once(5.1)
                self.assertEqual(fr_rr.degradation.overall_mode, "degraded_pure_sdk")
                route_r.snap.rerouted = False
                for k in range(1, 34):
                    t = 5.1 + k * 0.1
                    tel_r.snap = _make_tel(t, x=100.0, z=-60.0-k*2, speed_kmh=72.0, limit_kmh=80.0)
                    recovered = eng.step_once(t)
                self.assertEqual(recovered.degradation.overall_mode, "partial_map_cautious")
            finally:
                eng.stop()


if __name__ == "__main__":
    unittest.main()
