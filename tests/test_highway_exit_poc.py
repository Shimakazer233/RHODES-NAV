"""Phase 2 comprehensive unit & state-machine tests for Highway Exit & Interchange Advance Announcements.

Covers:
1. Default dynamic formula `clamp(speed_mps * 18 + 40, 250, 600)` + custom `lead_sec` ceiling scaling +
   fixed distance (200..1000 m) + `< 80 m` late-skip cutoff.
2. Independent left/right mirrored announcements strictly from PPD topology; direction-conflict
   conservative silence; reliable `recommended_lane_count` (never inferred from `out_lanes` alone);
   service area silent; single-lane ramp silent.
3. Consecutive exits: normal exits/splits counted; intermediate same-side service turnouts tracked
   separately and safely deferred; custom pack lacking `second` clip safely deferred; `>= 2` deferred.
4. Loop-back / re-pass deduplication by `(route_hash, exit_key, fork_route_node_idx)`.
5. Custom voice pack import/fallback + NEVER substituting right clip when left clip is missing.
6. Active-playback preemption verification (`PRIORITY_STOP=10` aborts actively playing `NAV_EXIT=7`
   within milliseconds without waiting for `NAV_EXIT` to finish; `GREENWAVE=5` never interrupts `NAV_EXIT`).
7. End-to-end SQLite v2.1 fixtures: UK monolithic diamond (`lane_lat`), Case #90 degraded equal-lane split,
   Case #94 urban EXPRESSWAY dense-TL sharp divide suppression, Case #138 `un03` bounded motorway context
   compensation (preserving raw vs inferred road class & reason), and `HighwayExitDiagLogger` lifecycle.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import wave
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.audio import (
    PRIORITY_GREENWAVE,
    PRIORITY_NAV_EXIT,
    PRIORITY_STOP,
    AudioPlaybackResult,
    VoiceAnnouncer,
)
from ets2_greenlight.config import AppConfig
from ets2_greenlight.highway_exit import HighwayExitController
from ets2_greenlight.highway_exit_logger import HighwayExitDiagLogger
from ets2_greenlight.map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    _create_sqlite_indexes,
    _init_sqlite_schema,
    u64_to_i64,
)
from ets2_greenlight.map_index import HighwayForkProjection, MapIndex
from ets2_greenlight.models import (
    ChannelStatus,
    HighwayExitKind,
    HighwayExitSide,
    RouteNode,
    RouteSnapshot,
    TelemetrySnapshot,
)
from ets2_greenlight.scs_map_parser import PrefabKindFlags, RoadAttrFlags, RoadClass
from ets2_greenlight.voice_pack import VoicePackManager


def _tel(
    *,
    speed_kmh: float = 80.0,
    x: float = 0.0,
    z: float = 0.0,
    heading: float = 0.0,
    paused: bool = False,
    gear: int = 10,
    teleport: bool = False,
    world_scale: float = 19.0,
    speed_limit_kmh: float = 80.0,
) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=10.0,
        status=ChannelStatus.ONLINE,
        sdk_active=True,
        heartbeat_alive=True,
        game_running=True,
        paused=paused,
        teleport_or_reload=teleport,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=gear,
        world_x=x,
        world_z=z,
        heading_turns=heading,
        world_scale=world_scale,
        speed_limit_mps=speed_limit_kmh / 3.6,
    )


def _fork(
    *,
    prefab_id: str = "PF_5001",
    dist_w: float = 420.0,
    dist_gps: float = 7980.0,
    kind: str = HighwayExitKind.HIGHWAY_EXIT.value,
    side: str = HighwayExitSide.RIGHT.value,
    inter: int = 0,
    inter_svc: int = 0,
    country_id: int = 1,
    in_road_class: int = int(RoadClass.MOTORWAY),
    chosen_road_class: int = int(RoadClass.MOTORWAY),
    sibling_road_class: int = int(RoadClass.MOTORWAY),
    rec_lanes: int = 0,
    nearby_tl: int = 0,
    fork_route_idx: int = 42,
    reason: str = "fewer_lanes_exit_ramp",
) -> HighwayForkProjection:
    return HighwayForkProjection(
        prefab_id=prefab_id,
        model_token="mod_ger_17",
        ppd_path="prefab2/fork_temp/ger/ger_hw2_exit_joint_mirrored_tmpl.ppd",
        world_x=0.0,
        world_z=-dist_w,
        world_distance_m=dist_w,
        gps_distance_m=dist_gps,
        kind=kind,
        side=side,
        entry_node_idx=0,
        exit_node_idx=2,
        in_road_class=in_road_class,
        in_lanes=3,
        chosen_road_class=chosen_road_class,
        chosen_lanes=1,
        chosen_local_ang=17.2 if side == "right" else -17.2,
        sibling_road_class=sibling_road_class,
        sibling_lanes=2,
        sibling_local_ang=0.0,
        country_id=country_id,
        intermediate_same_side_exits=inter,
        intermediate_same_side_services=inter_svc,
        reason=reason,
        raw_in_road_class=in_road_class,
        recommended_lane_count=rec_lanes,
        nearby_tl_300m=nearby_tl,
        fork_route_node_idx=fork_route_idx,
    )


def _write_wav(path: Path, freq: float = 550.0, dur_sec: float = 0.2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 16000
    n = int(sr * dur_sec)
    pcm = bytearray()
    for i in range(n):
        pcm.extend(struct.pack("<h", int(12000 * math.sin(2.0 * math.pi * freq * i / sr))))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return path


class TestHighwayExitStateMachineAndVoice(unittest.TestCase):
    def test_dynamic_clamp_350_900_custom_lead_scaling_fixed_and_late_skip(self) -> None:
        cfg = AppConfig()
        ctrl = HighwayExitController(cfg)

        # Phase 3 default dynamic: clamp(speed_mps * 28 + 40, 350, 900)
        self.assertAlmostEqual(ctrl.compute_trigger_distance_m(35.0 / 3.6), 350.0, delta=0.5)
        self.assertAlmostEqual(ctrl.compute_trigger_distance_m(60.0 / 3.6), 506.7, delta=0.5)
        self.assertAlmostEqual(ctrl.compute_trigger_distance_m(80.0 / 3.6), 662.2, delta=0.5)
        self.assertAlmostEqual(ctrl.compute_trigger_distance_m(90.0 / 3.6), 740.0, delta=0.5)
        self.assertAlmostEqual(ctrl.compute_trigger_distance_m(100.0 / 3.6), 817.8, delta=0.5)
        self.assertAlmostEqual(ctrl.compute_trigger_distance_m(120.0 / 3.6), 900.0, delta=0.5)

        # Custom large lead_sec (45 s at 80 km/h -> 1000 + 40 = 1040 m) MUST NOT be clipped at 900 m!
        cfg_long = AppConfig(highway_exit_lead_sec=45.0)
        ctrl_long = HighwayExitController(cfg_long)
        self.assertAlmostEqual(ctrl_long.compute_trigger_distance_m(80.0 / 3.6), 1040.0, delta=1.0)

        # Custom short lead_sec (8 s at 80 km/h -> 177.8 + 40 = 217.8 m) MUST NOT be forced up to 350 m!
        cfg_short = AppConfig(highway_exit_lead_sec=8.0)
        ctrl_short = HighwayExitController(cfg_short)
        self.assertAlmostEqual(ctrl_short.compute_trigger_distance_m(80.0 / 3.6), 217.8, delta=1.0)

        # Beyond 662m at 80 km/h -> does NOT speak even though GPS distance is 13000m
        tel80 = _tel(speed_kmh=80.0)
        for i in range(6):
            adv = ctrl.evaluate_fork(10.0 + i * 0.1, tel80, "r1", _fork(dist_w=700.0 - i * 2.0, dist_gps=13300.0))
            self.assertFalse(adv.should_speak)
            self.assertEqual(adv.reject_reason, "beyond_trigger_distance")

        # Enters <= 662m (already stable >= 0.4s) -> triggers ONCE!
        adv_fire = ctrl.evaluate_fork(10.6, tel80, "r1", _fork(dist_w=650.0, dist_gps=12350.0))
        self.assertTrue(adv_fire.should_speak)
        self.assertEqual(adv_fire.voice_event, "highway_exit_right")
        self.assertIsNotNone(adv_fire.decision_mono)

        # Subsequent frame on same exit instance -> deduplicated!
        adv_dup = ctrl.evaluate_fork(10.7, tel80, "r1", _fork(dist_w=645.0, dist_gps=12255.0))
        self.assertFalse(adv_dup.should_speak)
        self.assertEqual(adv_dup.reject_reason, "already_announced")

        # Loop-back / re-pass of the SAME prefab at a later fork_route_node_idx -> fires cleanly again!
        for i in range(5):
            adv_loop = ctrl.evaluate_fork(
                80.0 + i * 0.1, tel80, "r1", _fork(dist_w=620.0 - i * 2.0, fork_route_idx=240)
            )
        self.assertTrue(adv_loop.should_speak)

        # < 80 m late skip!
        ctrl_late = HighwayExitController(cfg)
        for i in range(6):
            adv_late = ctrl_late.evaluate_fork(10.0 + i * 0.1, tel80, "r_late", _fork(dist_w=75.0 - i * 1.0))
            self.assertFalse(adv_late.should_speak)
            self.assertEqual(adv_late.reject_reason, "too_close_late_skip")

        # Fixed mode (1000m world)
        cfg_fix = AppConfig(highway_exit_lead_mode="fixed", highway_exit_fixed_distance_m=1000.0)
        ctrl_fix = HighwayExitController(cfg_fix)
        self.assertAlmostEqual(ctrl_fix.compute_trigger_distance_m(80.0 / 3.6), 1000.0, delta=0.1)
        for i in range(5):
            adv_f = ctrl_fix.evaluate_fork(20.0 + i * 0.1, tel80, "r2", _fork(dist_w=980.0 - i * 2.0))
        self.assertTrue(adv_f.should_speak)

    def test_left_right_mirror_split_vs_exit_service_conflict_and_urban_gate(self) -> None:
        cfg = AppConfig()
        tel = _tel(speed_kmh=80.0)

        # 1. Left exit on continental EU country_id=1 -> MUST speak highway_exit_left
        ctrl = HighwayExitController(cfg)
        for i in range(5):
            adv = ctrl.evaluate_fork(
                10.0 + i * 0.1, tel, "r_left", _fork(prefab_id="PF_L1", dist_w=410.0 - i * 2.0, side="left", country_id=1)
            )
        self.assertTrue(adv.should_speak)
        self.assertEqual(adv.voice_event, "highway_exit_left")

        # 2. Highway interchange split (right & left) + reliable 2-lane recommendation text
        ctrl_sl = HighwayExitController(cfg)
        for i in range(5):
            adv_sl = ctrl_sl.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r_split_l",
                _fork(
                    prefab_id="PF_S2",
                    dist_w=400.0 - i * 2.0,
                    kind=HighwayExitKind.HIGHWAY_SPLIT.value,
                    side="left",
                    rec_lanes=2,
                ),
            )
        self.assertTrue(adv_sl.should_speak)
        self.assertEqual(adv_sl.voice_event, "highway_split_left")
        self.assertIn("左侧两条车道", adv_sl.display_text)

        # 3. Service area default silent
        ctrl_svc = HighwayExitController(cfg)
        for i in range(6):
            adv_svc = ctrl_svc.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r_svc",
                _fork(prefab_id="PF_GAS", dist_w=350.0 - i * 2.0, kind=HighwayExitKind.SERVICE_AREA.value, side="right"),
            )
            self.assertFalse(adv_svc.should_speak)
            self.assertEqual(adv_svc.reject_reason, "service_area_silent")

        # 4. Direction geometry conflict -> conservatively silent (never guess!)
        ctrl_conf = HighwayExitController(cfg)
        for i in range(6):
            adv_c = ctrl_conf.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r_conf",
                _fork(prefab_id="PF_CONF", dist_w=350.0 - i * 2.0, side="unknown", reason="side_geometry_conflict_silent"),
            )
            self.assertFalse(adv_c.should_speak)
            self.assertEqual(adv_c.reject_reason, "side_geometry_conflict_silent")

        # 5. Composite live urban EXPRESSWAY low-speed safeguard (does NOT block MOTORWAY!)
        tel_urban = _tel(speed_kmh=45.0, world_scale=3.0, speed_limit_kmh=50.0)
        ctrl_u = HighwayExitController(cfg)
        adv_u = ctrl_u.evaluate_fork(
            10.0,
            tel_urban,
            "r_urb",
            _fork(
                prefab_id="PF_URB",
                dist_w=240.0,
                kind=HighwayExitKind.HIGHWAY_SPLIT.value,
                in_road_class=int(RoadClass.EXPRESSWAY),
                chosen_road_class=int(RoadClass.EXPRESSWAY),
                sibling_road_class=int(RoadClass.EXPRESSWAY),
                nearby_tl=3,
            ),
        )
        self.assertFalse(adv_u.should_speak)
        self.assertEqual(adv_u.reject_reason, "urban_expressway_low_speed_silent")

        # Same urban telemetry on a low-speed MOTORWAY construction zone MUST STILL WORK!
        ctrl_mw = HighwayExitController(cfg)
        for i in range(5):
            adv_mw = ctrl_mw.evaluate_fork(
                10.0 + i * 0.1,
                tel_urban,
                "r_mw_low",
                _fork(
                    prefab_id="PF_MW_CONST",
                    dist_w=240.0 - i * 1.0,
                    in_road_class=int(RoadClass.MOTORWAY),
                    nearby_tl=3,
                ),
            )
        self.assertTrue(adv_mw.should_speak)

    def test_consecutive_exits_and_intermediate_service_turnout_defer(self) -> None:
        cfg = AppConfig()
        tel = _tel(speed_kmh=80.0)

        # Case A: 1 intermediate normal exit + clip available -> speaks "second exit"
        ctrl_a = HighwayExitController(cfg)
        for i in range(5):
            adv_a = ctrl_a.evaluate_fork(
                10.0 + i * 0.1, tel, "r_a", _fork(prefab_id="PF_E2", dist_w=420.0 - i * 2.0, side="right", inter=1),
                voice_available_fn=lambda ev: True,
            )
        self.assertTrue(adv_a.should_speak)
        self.assertEqual(adv_a.voice_event, "highway_exit_second_right")

        # Case B: Intermediate same-side service area -> NEVER miscounted as "exit #1"; defers when far,
        # and fires safely when passed (or when approaching critical floor so exit is never starved!)
        ctrl_svc = HighwayExitController(cfg)
        for i in range(5):
            adv_s1 = ctrl_svc.evaluate_fork(
                10.0 + i * 0.1, tel, "r_s", _fork(prefab_id="PF_E2", dist_w=560.0 - i * 2.0, side="right", inter=0, inter_svc=1),
                voice_available_fn=lambda ev: True,
            )
            self.assertFalse(adv_s1.should_speak)
            self.assertEqual(adv_s1.deferred_reason, "intermediate_service_turnout_deferred")
        # Passed service turnout (inter_svc drops to 0 at 420m) -> speaks primary clip cleanly!
        adv_s2 = ctrl_svc.evaluate_fork(
            18.0, tel, "r_s", _fork(prefab_id="PF_E2", dist_w=420.0, side="right", inter=0, inter_svc=0),
            voice_available_fn=lambda ev: True,
        )
        self.assertTrue(adv_s2.should_speak)
        self.assertEqual(adv_s2.voice_event, "highway_exit_right")

        # Case C: Custom pack missing second clip -> safe defer when far until passing exit #1
        ctrl_b = HighwayExitController(cfg)
        only_primary = lambda ev: ev == "highway_exit_right"
        for i in range(5):
            adv_b1 = ctrl_b.evaluate_fork(
                10.0 + i * 0.1, tel, "r_b", _fork(prefab_id="PF_E2", dist_w=560.0 - i * 2.0, side="right", inter=1),
                voice_available_fn=only_primary,
            )
            self.assertFalse(adv_b1.should_speak)
            self.assertEqual(adv_b1.deferred_reason, "awaiting_pass_first_exit_no_second_clip")
        adv_b2 = ctrl_b.evaluate_fork(
            18.0, tel, "r_b", _fork(prefab_id="PF_E2", dist_w=420.0, side="right", inter=0),
            voice_available_fn=only_primary,
        )
        self.assertTrue(adv_b2.should_speak)
        self.assertEqual(adv_b2.voice_event, "highway_exit_right")

    def test_custom_voice_pack_never_substitutes_right_for_missing_left(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            w_exit_r = _write_wav(root / "highway_exit_right.wav", freq=500.0)
            w_split_r = _write_wav(root / "highway_split_right.wav", freq=700.0)

            zpath = root / "right_only.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.write(w_exit_r, arcname="pack/highway_exit_right.wav")
                zf.write(w_split_r, arcname="pack/highway_split_right.wav")
            vm.import_pack_from_path(zpath, pack_name="RightOnly", switch_after=True)

            self.assertTrue(vm.has_event_clip("highway_exit_right"))
            self.assertTrue(vm.has_event_clip("highway_split_right"))

            # Under ALL fallback modes, missing left clips MUST NEVER resolve to right clips!
            for policy in ("default_voice", "same_pack_generic", "mute"):
                vm.missing_fallback = policy
                self.assertIsNone(vm.resolve_event("highway_exit_left"))
                self.assertIsNone(vm.resolve_event("highway_split_left"))
                self.assertIsNone(vm.resolve_event("highway_exit_second_left"))

    def test_active_playback_preemption_stop_interrupts_nav_exit_immediately(self) -> None:
        """Section 6: Verify STOP (10) aborts an ACTIVELY PLAYING NAV_EXIT (7) clip without delaying stop alert."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 0.7s NAV_EXIT clip and 0.12s STOP clip
            w_nav = _write_wav(root / "nav.wav", freq=500.0, dur_sec=0.70)
            w_stop = _write_wav(root / "stop.wav", freq=880.0, dur_sec=0.12)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            p = vm.create_pack("PreemptTest")
            vm.import_single_clip(p.pack_id, "highway_exit_right", w_nav)
            vm.import_single_clip(p.pack_id, "ready", w_stop)
            clip_nav = vm.resolve_event("highway_exit_right", pack_id=p.pack_id)
            clip_stop = vm.resolve_event("ready", pack_id=p.pack_id)

            ann = VoiceAnnouncer(w_stop, dry_run=True, simulate_dry_run_duration=True)
            ann.start()
            nav_started = threading.Event()
            nav_done_res: list[AudioPlaybackResult] = []
            stop_done_evt = threading.Event()
            stop_done_res: list[AudioPlaybackResult] = []

            ann.trigger_async(
                clip=clip_nav,
                priority=PRIORITY_NAV_EXIT,
                on_start=lambda _t, _lbl: nav_started.set(),
                on_done=lambda r: nav_done_res.append(r),
            )
            self.assertTrue(nav_started.wait(timeout=1.0), "NAV_EXIT did not start")

            # While NAV_EXIT is actively playing, GREENWAVE (5) must be suppressed without interrupting NAV_EXIT!
            gw_res: list[AudioPlaybackResult] = []
            ok_gw = ann.trigger_async(clip=clip_stop, priority=PRIORITY_GREENWAVE, on_done=lambda r: gw_res.append(r))
            self.assertFalse(ok_gw)
            self.assertEqual(gw_res[0].reason, "suppressed_by_higher_priority_audio")

            # Now trigger STOP (10) mid-playback -> MUST preempt active NAV_EXIT and start STOP quickly!
            t_stop_req = time.monotonic()
            ok_stop = ann.trigger_async(
                request_mono=t_stop_req,
                clip=clip_stop,
                priority=PRIORITY_STOP,
                on_done=lambda r: (stop_done_res.append(r), stop_done_evt.set()),
            )
            self.assertTrue(ok_stop)
            self.assertTrue(stop_done_evt.wait(timeout=1.0), "STOP did not complete")
            ann.stop()

            self.assertEqual(len(nav_done_res), 1)
            self.assertTrue(nav_done_res[0].preempted, f"Expected NAV_EXIT preempted, got {nav_done_res[0]}")
            self.assertEqual(nav_done_res[0].reason, "preempted")

            self.assertEqual(len(stop_done_res), 1)
            self.assertTrue(stop_done_res[0].played)
            self.assertFalse(stop_done_res[0].preempted)
            # STOP must start well before the 700ms NAV_EXIT would have finished (< 150ms dispatch latency)
            self.assertIsNotNone(stop_done_res[0].dispatch_latency_ms)
            self.assertLess(stop_done_res[0].dispatch_latency_ms, 150.0)

    def test_v21_sqlite_classifier_uk_case90_case94_case138_and_diag_logger(self) -> None:
        """End-to-end v2.1 SQLite verification of UK diamond + #90 + #94 + #138 + HighwayExitDiagLogger."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "v21_phase2.sqlite"
            conn = sqlite3.connect(str(db))
            _init_sqlite_schema(conn)
            cur = conn.cursor()

            # Build 4 independent test prefabs in one SQLite DB:
            # 1) PF_8001: UK monolithic diamond (cid=10, lane_lat=-8.75 < -6.50 despite +90 deg overpass) -> EXIT LEFT
            # 2) PF_8002: Case #90 (EXPRESSWAY 3-lane -> 2+2 both C2 LOCAL, chosen +15 deg right, 0 nearby TL) -> SPLIT RIGHT
            # 3) PF_8003: Case #94 (EXPRESSWAY 2-lane -> 2+2 sharp -25/+50 deg surrounded by 5 signalized prefabs) -> IGNORED
            # 4) PF_8004: Case #138 (`un03` LOCAL 3-lane one-way -> straight C4/L3 sibling + 1-lane +15 deg right ramp) -> EXIT RIGHT (inferred MOTORWAY!)
            nodes = [
                # PF_8001 (x=0)
                (100, 0.0, 0.0, 0.0), (101, 0.0, 0.0, -500.0), (102, 40.0, 0.0, -540.0),
                (103, 0.0, 0.0, -600.0), (104, 150.0, 0.0, -540.0), (105, 0.0, 0.0, -700.0),
                # PF_8002 (#90, x=2000)
                (200, 2000.0, 0.0, 0.0), (201, 2000.0, 0.0, -200.0), (202, 2000.0, 0.0, -260.0),
                (203, 2015.0, 0.0, -260.0), (204, 2000.0, 0.0, -400.0), (205, 2040.0, 0.0, -400.0),
                # PF_8003 (#94, x=4000)
                (300, 4000.0, 0.0, 0.0), (301, 4000.0, 0.0, -100.0), (302, 3980.0, 0.0, -150.0),
                (303, 4030.0, 0.0, -150.0), (304, 3960.0, 0.0, -250.0), (305, 4080.0, 0.0, -250.0),
                # PF_8004 (#138, x=6000)
                (400, 6000.0, 0.0, 0.0), (401, 6000.0, 0.0, -200.0), (402, 6000.0, 0.0, -260.0),
                (403, 6015.0, 0.0, -260.0), (404, 6000.0, 0.0, -400.0), (405, 6040.0, 0.0, -400.0),
            ]
            cur.executemany(
                "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
                [(u64_to_i64(u), x, y, z, 1.0, 0.0, 0, 0) for u, x, y, z in nodes],
            )
            roads = [
                (1200, 100, 101, 500.0, "look1"), (1201, 102, 104, 110.0, "look0"), (1202, 103, 105, 100.0, "look1"),
                (2200, 200, 201, 200.0, "blke29"), (2201, 202, 204, 140.0, "blke_loc"), (2202, 203, 205, 140.0, "blke_loc"),
                (3200, 300, 301, 10.0, "ger9"), (3201, 302, 304, 100.0, "ger9"), (3202, 303, 305, 100.0, "ger9"),
                (4200, 400, 401, 156.0, "un03"), (4201, 402, 404, 140.0, "un03"), (4202, 403, 405, 140.0, "un01"),
            ]
            cur.executemany(
                "INSERT INTO roads VALUES (?,?,?,?,?)",
                [(u64_to_i64(u), u64_to_i64(s), u64_to_i64(e), ln, lk) for u, s, e, ln, lk in roads],
            )
            ow = int(RoadAttrFlags.ONE_WAY)
            cur.executemany(
                "INSERT INTO road_attrs (road_uid, right_class, left_class, right_lanes, left_lanes, flags) VALUES (?,?,?,?,?,?)",
                [
                    (u64_to_i64(1200), int(RoadClass.MOTORWAY), int(RoadClass.MOTORWAY), 2, 2, 0),
                    (u64_to_i64(1201), int(RoadClass.LOCAL), int(RoadClass.LOCAL), 1, 1, 0),
                    (u64_to_i64(1202), int(RoadClass.MOTORWAY), int(RoadClass.MOTORWAY), 2, 2, 0),
                    # #90
                    (u64_to_i64(2200), int(RoadClass.EXPRESSWAY), 0, 3, 0, ow),
                    (u64_to_i64(2201), int(RoadClass.LOCAL), 0, 2, 0, ow),
                    (u64_to_i64(2202), int(RoadClass.LOCAL), 0, 2, 0, ow),
                    # #94
                    (u64_to_i64(3200), int(RoadClass.EXPRESSWAY), 0, 2, 0, ow),
                    (u64_to_i64(3201), int(RoadClass.EXPRESSWAY), 0, 2, 0, ow),
                    (u64_to_i64(3202), int(RoadClass.EXPRESSWAY), 0, 2, 0, ow),
                    # #138
                    (u64_to_i64(4200), int(RoadClass.LOCAL), 0, 3, 0, ow),
                    (u64_to_i64(4201), int(RoadClass.MOTORWAY), 0, 3, 0, ow),
                    (u64_to_i64(4202), int(RoadClass.LOCAL), 0, 1, 0, ow),
                ],
            )

            # Prefab definitions
            pf_defs = [
                (
                    8001, 0.0, -540.0, 0, "60uk",
                    {"1->2": {"curve_len_m": 120.0, "semaphore_ids": []}, "1->3": {"curve_len_m": 100.0, "semaphore_ids": []}},
                    int(PrefabKindFlags.CROSS_OR_JUNCTION), 10,
                    {"1": {"in_lanes": 2, "exits": {
                        "2": {"out_lanes": 1, "in_reach": 1, "lane_lat": -8.75, "chord_ang": 35.0, "tan_ang": 90.0, "len": 120.0},
                        "3": {"out_lanes": 2, "in_reach": 2, "lane_lat": -6.50, "chord_ang": 0.0, "tan_ang": 0.0, "len": 100.0},
                    }}},
                    "prefab/cross/hw2_x_r2_uk.ppd",
                    [(101, 1), (102, 2), (103, 3)],
                ),
                (
                    8002, 2000.0, -230.0, 0, "dlc_blke_199",
                    {"0->1": {"curve_len_m": 60.0, "semaphore_ids": []}, "0->2": {"curve_len_m": 60.0, "semaphore_ids": []}},
                    int(PrefabKindFlags.FORK_OR_EXIT), 18,
                    {"0": {"in_lanes": 3, "exits": {
                        "1": {"out_lanes": 2, "in_reach": 2, "lane_lat": -4.5, "chord_ang": -4.3, "tan_ang": 0.0, "len": 60.0},
                        "2": {"out_lanes": 2, "in_reach": 2, "lane_lat": 0.0, "chord_ang": 8.8, "tan_ang": 15.0, "len": 60.0},
                    }}},
                    "prefab2/fork_temp/blke/blke_r2_exit_double.ppd",
                    [(201, 0), (202, 1), (203, 2)],
                ),
                (
                    8003, 4000.0, -125.0, 0, "14bvd",
                    {"0->1": {"curve_len_m": 50.0, "semaphore_ids": []}, "0->2": {"curve_len_m": 50.0, "semaphore_ids": []}},
                    int(PrefabKindFlags.FORK_OR_EXIT), 5,
                    {"0": {"in_lanes": 2, "exits": {
                        "1": {"out_lanes": 2, "in_reach": 2, "lane_lat": 0.0, "chord_ang": -12.7, "tan_ang": -25.0, "len": 50.0},
                        "2": {"out_lanes": 2, "in_reach": 1, "lane_lat": 2.25, "chord_ang": 23.2, "tan_ang": 50.0, "len": 50.0},
                    }}},
                    "prefab2/fork_temp/ger/ger_2lane_road_divide_short_tmpl_v03.ppd",
                    [(301, 0), (302, 1), (303, 2)],
                ),
                (
                    8004, 6000.0, -230.0, 0, "un_14043",
                    {"0->1": {"curve_len_m": 60.0, "semaphore_ids": []}, "0->2": {"curve_len_m": 60.0, "semaphore_ids": []}},
                    int(PrefabKindFlags.FORK_OR_EXIT), 43,
                    {"0": {"in_lanes": 3, "exits": {
                        "1": {"out_lanes": 3, "in_reach": 3, "lane_lat": -2.25, "chord_ang": 0.0, "tan_ang": 0.0, "len": 60.0},
                        "2": {"out_lanes": 1, "in_reach": 1, "lane_lat": 2.25, "chord_ang": 13.7, "tan_ang": 15.0, "len": 60.0},
                    }}},
                    "prefab2/fork_temp/un/un_fork_1m-4m_0-3_divide_0-1_60m.ppd",
                    [(401, 0), (402, 1), (403, 2)],
                ),
            ]
            for pf_id, x, z, htl, tok, ee, kf, cid, arms, ppd, mems in pf_defs:
                cur.execute(
                    "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)",
                    (u64_to_i64(pf_id), x, z, 40.0, htl, 0, tok, "[]", json.dumps(ee)),
                )
                cur.execute(
                    "INSERT INTO prefab_attrs VALUES (?,?,?,?,?)",
                    (u64_to_i64(pf_id), kf, cid, json.dumps(arms), ppd),
                )
                cur.executemany(
                    "INSERT INTO prefab_nodes VALUES (?,?,?)",
                    [(u64_to_i64(nu), u64_to_i64(pf_id), ni) for nu, ni in mems],
                )
            # Place 5 urban signalized intersections around PF_8003 (#94) within 200m
            for k in range(5):
                cur.execute(
                    "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)",
                    (u64_to_i64(9000 + k), 4000.0 + (k - 2) * 50.0, -125.0 + 60.0, 20.0, 1, 1, f"tl_{k}", "[]", "{}"),
                )

            _create_sqlite_indexes(conn)
            cur.executemany(
                "INSERT INTO meta VALUES (?,?)",
                [
                    ("schema_version", INDEX_SCHEMA_VERSION),
                    ("parser_version", PARSER_VERSION),
                    ("game_version", "1.62.4.2s"),
                    ("map_fingerprint", "testfp"),
                    ("node_count", str(len(nodes))),
                ],
            )
            conn.commit()
            cur.close()
            conn.close()

            idx = MapIndex.load_sqlite(db)
            try:
                self.assertTrue(idx.is_loaded and idx.has_highway_topology)

                # 1) UK diamond -> HIGHWAY_EXIT LEFT
                route_uk = [RouteNode(100, 12000.0, 0.0), RouteNode(101, 2500.0, 0.0), RouteNode(102, 1000.0, 0.0), RouteNode(104, 0.0, 0.0)]
                d_uk = idx.project_ahead_highway_exits(route_uk, 0.0, -120.0, 0.0, -1.0, route_hash="uk_1")
                self.assertEqual(len(d_uk.forks), 1)
                self.assertEqual(d_uk.forks[0].kind, HighwayExitKind.HIGHWAY_EXIT.value)
                self.assertEqual(d_uk.forks[0].side, HighwayExitSide.LEFT.value)

                # 2) Case #90 -> HIGHWAY_SPLIT RIGHT + reliable recommended_lane_count=2
                route_90 = [RouteNode(200, 6000.0, 0.0), RouteNode(201, 3000.0, 0.0), RouteNode(203, 1500.0, 0.0), RouteNode(205, 0.0, 0.0)]
                d_90 = idx.project_ahead_highway_exits(route_90, 2000.0, -10.0, 0.0, -1.0, route_hash="r90")
                self.assertEqual(len(d_90.forks), 1)
                self.assertEqual(d_90.forks[0].kind, HighwayExitKind.HIGHWAY_SPLIT.value)
                self.assertEqual(d_90.forks[0].side, HighwayExitSide.RIGHT.value)
                self.assertEqual(d_90.forks[0].recommended_lane_count, 2)

                # 3) Case #94 -> urban dense-TL sharp divide -> IGNORED (0 forks!)
                route_94 = [RouteNode(300, 4000.0, 0.0), RouteNode(301, 2000.0, 0.0), RouteNode(303, 1000.0, 0.0), RouteNode(305, 0.0, 0.0)]
                d_94 = idx.project_ahead_highway_exits(route_94, 4000.0, -10.0, 0.0, -1.0, route_hash="r94")
                self.assertEqual(len(d_94.forks), 0)

                # 4) Case #138 -> un03 LOCAL with straight MOTORWAY sibling -> HIGHWAY_EXIT RIGHT with provenance!
                route_138 = [RouteNode(400, 6000.0, 0.0), RouteNode(401, 3000.0, 0.0), RouteNode(403, 1500.0, 0.0), RouteNode(405, 0.0, 0.0)]
                d_138 = idx.project_ahead_highway_exits(route_138, 6000.0, -10.0, 0.0, -1.0, route_hash="r138")
                self.assertEqual(len(d_138.forks), 1)
                self.assertEqual(d_138.forks[0].kind, HighwayExitKind.HIGHWAY_EXIT.value)
                self.assertEqual(d_138.forks[0].side, HighwayExitSide.RIGHT.value)
                self.assertEqual(d_138.forks[0].raw_in_road_class, int(RoadClass.LOCAL))
                self.assertEqual(d_138.forks[0].in_road_class, int(RoadClass.MOTORWAY))
                self.assertEqual(d_138.forks[0].road_class_inference_reason, "straight_sibling_motorway_context")

                # 5) HighwayExitDiagLogger writes candidate topology ONCE (not per-frame), then confirmed/audio_start/done
                diag_log = HighwayExitDiagLogger(Path(td) / "hw_logs", session_id="t01", enabled=True)
                ctrl = HighwayExitController(AppConfig(), map_index=idx)
                rs_uk = RouteSnapshot(timestamp_mono=10.0, status=ChannelStatus.ONLINE, nodes=route_uk, route_hash="uk_1")
                for i in range(8):
                    tel = _tel(speed_kmh=80.0, x=0.0, z=-120.0 - i * 2.0, heading=0.0)
                    adv = ctrl.step(10.0 + i * 0.1, tel, rs_uk)
                    diag_log.observe_frame(10.0 + i * 0.1, tel, rs_uk, adv)
                    if adv.should_speak:
                        diag_log.log_audio_event(
                            "audio_start",
                            exit_key=adv.exit_key,
                            voice_event=adv.voice_event,
                            decision_mono=10.0 + i * 0.1,
                            event_mono=10.0 + i * 0.1 + 0.012,
                        )
                log_p = diag_log.file_path
                diag_log.close()

                ev_lines = [json.loads(ln) for ln in log_p.read_text(encoding="utf-8").splitlines()]
                ev_types = [e["event"] for e in ev_lines]
                self.assertEqual(ev_types.count("candidate"), 1, "Static topology must NOT be spammed per frame!")
                self.assertEqual(ev_types.count("confirmed"), 1)
                self.assertEqual(ev_types.count("audio_start"), 1)
                audio_ev = [e for e in ev_lines if e["event"] == "audio_start"][0]
                self.assertAlmostEqual(audio_ev["delta_from_decision_ms"], 12.0, delta=0.5)
            finally:
                idx.close()


if __name__ == "__main__":
    unittest.main()
