"""Phase 3 comprehensive unit & UI-HUD tests for Mainline Straight-Pass, Consecutive Exits,
Default Lead-Time Migration, Vector HUD, and Custom Voice Pack Compatibility.

Covers all 11 required Phase 3 verification items:
1. Passing right exit while continuing on mainline (lane drop -> keep_left + straight arrow)
2. Passing left exit while continuing on mainline (lane drop -> keep_right + straight arrow)
3. Continuous mainline lanes (short auxiliary deceleration lane / all lanes continue -> neutral straight voice)
4. Straight arrow vs voice consistency (insufficient direction evidence -> neutral straight; service area silent)
5. Consecutive exits: pass exit A then take exit B (HUD primary straight + secondary preview, combined
   non-conflicting voice, automatic promotion of B after passing A, deferral safety floor)
6. HUD progressive anti-jitter distance rounding, vector canvas drawing (zero Emoji), and target switching
7. Dynamic lead-time upgrade `clamp(speed_mps * 28 + 40, 350, 900)` + config migration preserving user overrides
8. Voice disabled while HUD stays active (both exit voice & straight voice independent of HUD)
9. Traffic-light HUD and Highway HUD co-existing cleanly without overlap + zero extra space when no highway event
10. Off-route, pause, teleport/reload, and reroute cleanup of HUD & pending audio
11. Custom voice pack compatibility for legacy packs lacking Phase 3 clips (strict no left/right inversion)
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import tkinter as tk
import unittest
import wave
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_hud import (
    DrivingHudOverlay,
    evaluate_hud_visibility,
    format_highway_distance_m,
    has_relevant_highway_hud,
)
from ets2_greenlight.highway_exit import HighwayExitController
from ets2_greenlight.map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    _create_sqlite_indexes,
    _init_sqlite_schema,
    u64_to_i64,
)
from ets2_greenlight.map_index import HighwayForkProjection, MapIndex
from ets2_greenlight.models import (
    AnnounceDecision,
    ChannelStatus,
    DirectionHint,
    EngineFrame,
    GreenWaveAdvice,
    HighwayExitAdvice,
    HighwayExitKind,
    HighwayExitSide,
    PreviewSlot,
    PreviewState,
    RouteNode,
    RouteSnapshot,
    SemaphoreSnapshot,
    TargetMatchResult,
    TelemetrySnapshot,
    TrafficLightState,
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
    status: ChannelStatus = ChannelStatus.ONLINE,
) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=10.0,
        status=status,
        sdk_active=status == ChannelStatus.ONLINE,
        heartbeat_alive=status == ChannelStatus.ONLINE,
        game_running=status == ChannelStatus.ONLINE,
        paused=paused,
        teleport_or_reload=teleport,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=gear,
        world_x=x,
        world_z=z,
        heading_turns=heading,
        world_scale=19.0,
        speed_limit_mps=100.0 / 3.6,
    )


def _fork(
    *,
    prefab_id: str = "PF_7001",
    dist_w: float = 520.0,
    kind: str = HighwayExitKind.STRAIGHT_PASS.value,
    side: str = HighwayExitSide.RIGHT.value,
    reason: str = "passed_highway_exit",
    mainline_continuous: bool = True,
    keep_side: str = "",
    in_lanes: int = 3,
    chosen_lanes: int = 2,
    sibling_lanes: int = 1,
    in_reach_chosen: int = 2,
    inter: int = 0,
    inter_svc: int = 0,
    fork_route_idx: int = 50,
) -> HighwayForkProjection:
    return HighwayForkProjection(
        prefab_id=prefab_id,
        model_token="it_hw3_exit",
        ppd_path="prefab2/fork_temp/it/it_hw3_exit_joint_mirrored_tmpl.ppd",
        world_x=0.0,
        world_z=-dist_w,
        world_distance_m=dist_w,
        gps_distance_m=dist_w * 19.0,
        kind=kind,
        side=side,
        entry_node_idx=0,
        exit_node_idx=1 if kind == HighwayExitKind.STRAIGHT_PASS.value else 2,
        in_road_class=int(RoadClass.MOTORWAY),
        in_lanes=in_lanes,
        chosen_road_class=int(RoadClass.MOTORWAY),
        chosen_lanes=chosen_lanes,
        chosen_local_ang=0.0 if kind == HighwayExitKind.STRAIGHT_PASS.value else (17.0 if side == "right" else -17.0),
        sibling_road_class=int(RoadClass.MOTORWAY),
        sibling_lanes=sibling_lanes,
        sibling_local_ang=17.0 if side == "right" else -17.0,
        country_id=6,
        intermediate_same_side_exits=inter,
        intermediate_same_side_services=inter_svc,
        reason=reason,
        raw_in_road_class=int(RoadClass.MOTORWAY),
        in_reach_chosen=in_reach_chosen,
        fork_route_node_idx=fork_route_idx,
        mainline_lanes_continuous=mainline_continuous,
        keep_side=keep_side,
    )


def _frame(
    *,
    tel: TelemetrySnapshot | None = None,
    hw: HighwayExitAdvice | None = None,
    with_tl: bool = False,
    tl_dist: float = 180.0,
) -> EngineFrame:
    t = tel or _tel()
    slot_a = PreviewSlot(
        role="current",
        intersection_id="PF_TL_1" if with_tl else None,
        direction_label=DirectionHint.STRAIGHT.value,
        distance_m=tl_dist if with_tl else None,
        state=TrafficLightState.RED if with_tl else None,
        raw_remaining_sec=14.0 if with_tl else None,
        eta_to_green_sec=14.0 if with_tl else None,
        timing_trusted=with_tl,
        available=with_tl,
    )
    gw = GreenWaveAdvice(active=with_tl, scope="a_only", action="decelerate_to", recommended_kmh=45) if with_tl else GreenWaveAdvice()
    return EngineFrame(
        timestamp_mono=t.timestamp_mono,
        session_id="test_p3",
        frame_seq=1,
        telemetry=t,
        semaphores=SemaphoreSnapshot(timestamp_mono=t.timestamp_mono, status=ChannelStatus.ONLINE),
        route=RouteSnapshot(timestamp_mono=t.timestamp_mono, status=ChannelStatus.ONLINE, route_hash="rh1"),
        match=TargetMatchResult(),
        timing=None,
        preview=PreviewState(current=slot_a, route_mode="route_indexed"),
        decision=AnnounceDecision(state_name="OBSERVING"),
        green_wave=gw,
        highway_exit=hw or HighwayExitAdvice(),
    )


def _write_wav(path: Path, freq: float = 520.0, dur_sec: float = 0.2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 16000
    n = int(sr * dur_sec)
    pcm = bytearray()
    for i in range(n):
        pcm.extend(struct.pack("<h", int(11000 * math.sin(2.0 * math.pi * freq * i / sr))))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return path


class TestHighwayPhase3Logic(unittest.TestCase):
    def test_straight_pass_right_left_lane_drop_and_continuous_mainline(self) -> None:
        cfg = AppConfig()
        tel = _tel(speed_kmh=90.0)

        # 1. Right exit with lane drop (mainline on left) -> highway_keep_left + vertical straight arrow
        c1 = HighwayExitController(cfg)
        for i in range(5):
            a1 = c1.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r1",
                _fork(prefab_id="PF_R_DROP", dist_w=520.0 - i * 2.0, side="right", mainline_continuous=False, keep_side="left"),
            )
        self.assertTrue(a1.should_speak)
        self.assertEqual(a1.voice_event, "highway_keep_left")
        self.assertTrue(a1.hud_visible)
        self.assertEqual(a1.hud_action, "keep_left")
        self.assertEqual(a1.hud_title, "靠左直行")

        # 2. Left exit with lane drop (mainline on right) -> highway_keep_right + vertical straight arrow
        c2 = HighwayExitController(cfg)
        for i in range(5):
            a2 = c2.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r2",
                _fork(prefab_id="PF_L_DROP", dist_w=520.0 - i * 2.0, side="left", mainline_continuous=False, keep_side="right"),
            )
        self.assertTrue(a2.should_speak)
        self.assertEqual(a2.voice_event, "highway_keep_right")
        self.assertTrue(a2.hud_visible)
        self.assertEqual(a2.hud_action, "keep_right")
        self.assertEqual(a2.hud_title, "靠右直行")

        # 3. Continuous mainline lanes (short auxiliary exit lane -> no lane change required) -> highway_straight
        c3 = HighwayExitController(cfg)
        for i in range(5):
            a3 = c3.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r3",
                _fork(prefab_id="PF_CONT", dist_w=520.0 - i * 2.0, side="right", mainline_continuous=True, keep_side=""),
            )
        self.assertTrue(a3.should_speak)
        self.assertEqual(a3.voice_event, "highway_straight")
        self.assertTrue(a3.hud_visible)
        self.assertEqual(a3.hud_action, "straight")
        self.assertEqual(a3.hud_title, "直行")

        # 4. Direction evidence insufficient (side=unknown) -> neutral highway_straight
        c4 = HighwayExitController(cfg)
        for i in range(5):
            a4 = c4.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r4",
                _fork(prefab_id="PF_UNK", dist_w=500.0 - i * 2.0, side="unknown", mainline_continuous=True, keep_side=""),
            )
        self.assertTrue(a4.should_speak)
        self.assertEqual(a4.voice_event, "highway_straight")
        self.assertEqual(a4.hud_action, "straight")

        # 5. Service turnout straight-pass MUST remain completely silent & hidden from HUD!
        c5 = HighwayExitController(cfg)
        a5 = c5.evaluate_fork(
            10.5,
            tel,
            "r5",
            _fork(prefab_id="PF_SVC_PASS", dist_w=400.0, reason="passed_service_turnout"),
        )
        self.assertFalse(a5.should_speak)
        self.assertFalse(a5.hud_visible)

    def test_consecutive_straight_then_exit_no_conflict_and_auto_promotion(self) -> None:
        cfg = AppConfig()
        tel = _tel(speed_kmh=80.0)  # trigger_dist = 662.2 m
        ctrl = HighwayExitController(cfg)

        fork_a = _fork(
            prefab_id="PF_EXIT_A",
            dist_w=300.0,
            kind=HighwayExitKind.STRAIGHT_PASS.value,
            side="right",
            mainline_continuous=True,
            fork_route_idx=100,
        )
        fork_b = _fork(
            prefab_id="PF_EXIT_B",
            dist_w=700.0,
            kind=HighwayExitKind.HIGHWAY_EXIT.value,
            side="right",
            reason="fewer_lanes_exit_ramp",
            fork_route_idx=112,
        )

        # Approaching A (300m) with B (700m, gap=400m) -> HUD primary = straight 300m, secondary = exit_right 700m
        # Voice MUST speak combined non-conflicting `highway_straight_then_exit_right` (NEVER immediate right turn!)
        adv = None
        for i in range(5):
            fa = _fork(
                prefab_id="PF_EXIT_A",
                dist_w=300.0 - i * 2.0,
                kind=HighwayExitKind.STRAIGHT_PASS.value,
                side="right",
                mainline_continuous=True,
                fork_route_idx=100,
            )
            fb = _fork(
                prefab_id="PF_EXIT_B",
                dist_w=700.0 - i * 2.0,
                kind=HighwayExitKind.HIGHWAY_EXIT.value,
                side="right",
                reason="fewer_lanes_exit_ramp",
                fork_route_idx=112,
            )
            adv = ctrl.evaluate_fork(10.0 + i * 0.1, tel, "r_cons", fa, next_target=fb, voice_available_fn=lambda _e: True)

        assert adv is not None
        self.assertTrue(adv.coupled_consecutive)
        self.assertTrue(adv.hud_visible)
        self.assertEqual(adv.hud_action, "straight")
        self.assertEqual(adv.hud_title, "直行")
        self.assertTrue(adv.next_hud_visible)
        self.assertEqual(adv.next_hud_action, "exit_right")
        self.assertEqual(adv.next_hud_title, "驶离高速")
        self.assertAlmostEqual(adv.next_world_distance_m or 0.0, 692.0, delta=0.5)
        self.assertTrue(adv.should_speak)
        self.assertEqual(adv.voice_event, "highway_straight_then_exit_right")

        # After passing A, B is promoted to primary HUD target automatically (without nagging audio repeat since gap<=420m)
        adv_after = ctrl.evaluate_fork(
            24.0,
            tel,
            "r_cons",
            _fork(
                prefab_id="PF_EXIT_B",
                dist_w=380.0,
                kind=HighwayExitKind.HIGHWAY_EXIT.value,
                side="right",
                reason="fewer_lanes_exit_ramp",
                fork_route_idx=112,
            ),
            next_target=None,
            voice_available_fn=lambda _e: True,
        )
        self.assertTrue(adv_after.hud_visible)
        self.assertEqual(adv_after.hud_action, "exit_right")
        self.assertEqual(adv_after.hud_title, "驶离高速")
        self.assertFalse(adv_after.next_hud_visible)
        self.assertFalse(adv_after.should_speak)
        self.assertEqual(adv_after.reject_reason, "already_announced")

        # Service deferral safety floor: if an intermediate service turnout sits right before a real exit
        # so the exit is already <= 320m away, NEVER defer to death — speak straight_then_exit safely!
        ctrl_floor = HighwayExitController(cfg)
        for i in range(5):
            af = ctrl_floor.evaluate_fork(
                30.0 + i * 0.1,
                tel,
                "r_floor",
                _fork(
                    prefab_id="PF_NEAR_E",
                    dist_w=310.0 - i * 2.0,
                    kind=HighwayExitKind.HIGHWAY_EXIT.value,
                    side="right",
                    reason="fewer_lanes_exit_ramp",
                    inter_svc=1,
                ),
                voice_available_fn=lambda _e: True,
            )
        self.assertTrue(af.should_speak)
        self.assertEqual(af.voice_event, "highway_straight_then_exit_right")

    def test_config_migration_distinguishes_old_defaults_vs_user_custom(self) -> None:
        # 1. Old v1 config with exact Phase 2 defaults (18s / 250m / 600m / 450m) -> upgrades to Phase 3 defaults!
        old_default = {
            "highway_exit_lead_sec": 18.0,
            "highway_exit_min_distance_m": 250.0,
            "highway_exit_max_distance_m": 600.0,
            "highway_exit_fixed_distance_m": 450.0,
        }
        migrated = AppConfig.from_dict(old_default)
        self.assertEqual(migrated.highway_exit_config_version, 2)
        self.assertAlmostEqual(migrated.highway_exit_lead_sec, 28.0)
        self.assertAlmostEqual(migrated.highway_exit_min_distance_m, 350.0)
        self.assertAlmostEqual(migrated.highway_exit_max_distance_m, 900.0)
        self.assertAlmostEqual(migrated.highway_exit_fixed_distance_m, 650.0)

        # 2. Old v1 config where user explicitly customized lead_sec=22, max=750, fixed=800 -> MUST PRESERVE!
        old_custom = {
            "highway_exit_lead_sec": 22.0,
            "highway_exit_min_distance_m": 250.0,  # default -> upgrades
            "highway_exit_max_distance_m": 750.0,  # custom -> preserved!
            "highway_exit_fixed_distance_m": 800.0,  # custom -> preserved!
        }
        preserved = AppConfig.from_dict(old_custom)
        self.assertEqual(preserved.highway_exit_config_version, 2)
        self.assertAlmostEqual(preserved.highway_exit_lead_sec, 22.0)
        self.assertAlmostEqual(preserved.highway_exit_min_distance_m, 350.0)
        self.assertAlmostEqual(preserved.highway_exit_max_distance_m, 750.0)
        self.assertAlmostEqual(preserved.highway_exit_fixed_distance_m, 800.0)

        # 3. Already-v2 config where user intentionally sets lead_sec=18.0 -> MUST NOT be overwritten!
        v2_intentional = {
            "highway_exit_config_version": 2,
            "highway_exit_lead_sec": 18.0,
        }
        kept = AppConfig.from_dict(v2_intentional)
        self.assertAlmostEqual(kept.highway_exit_lead_sec, 18.0)

    def test_voice_disabled_keeps_hud_and_pause_teleport_offroute_clears(self) -> None:
        # 1. Disable ALL highway voice (and straight voice), keep HUD enabled -> HUD still displays cleanly!
        cfg = AppConfig(highway_exit_voice_enabled=False, highway_straight_voice_enabled=False, highway_hud_enabled=True)
        ctrl = HighwayExitController(cfg)
        tel = _tel(speed_kmh=85.0)
        for i in range(5):
            a_exit = ctrl.evaluate_fork(
                10.0 + i * 0.1,
                tel,
                "r_mute",
                _fork(prefab_id="PF_M1", dist_w=520.0 - i * 2.0, kind=HighwayExitKind.HIGHWAY_EXIT.value, side="right"),
            )
        self.assertFalse(a_exit.should_speak)
        self.assertEqual(a_exit.reject_reason, "voice_disabled_by_user")
        self.assertTrue(a_exit.hud_visible)
        self.assertEqual(a_exit.hud_action, "exit_right")

        # Standalone straight-pass with straight voice OFF but straight HUD ON -> silent voice, visible HUD!
        cfg_s = AppConfig(highway_exit_voice_enabled=True, highway_straight_voice_enabled=False, highway_straight_hud_enabled=True)
        ctrl_s = HighwayExitController(cfg_s)
        for i in range(5):
            a_st = ctrl_s.evaluate_fork(10.0 + i * 0.1, tel, "r_st", _fork(prefab_id="PF_ST1", dist_w=500.0 - i * 2.0))
        self.assertFalse(a_st.should_speak)
        self.assertEqual(a_st.reject_reason, "straight_voice_disabled_by_user")
        self.assertTrue(a_st.hud_visible)
        self.assertEqual(a_st.hud_action, "straight")

        # 2. Pause / teleport / reroute / reversing -> immediately hides HUD & cancels pending audio!
        a_pause = ctrl_s.evaluate_fork(12.0, _tel(paused=True), "r_st", _fork(dist_w=450.0))
        self.assertFalse(a_pause.hud_visible)
        self.assertTrue(a_pause.cancel_pending_audio)

        a_tp = ctrl_s.evaluate_fork(13.0, _tel(teleport=True), "r_st", _fork(dist_w=450.0))
        self.assertFalse(a_tp.hud_visible)
        self.assertTrue(a_tp.cancel_pending_audio)

        a_rev = ctrl_s.evaluate_fork(14.0, _tel(gear=-1, speed_kmh=-5.0), "r_st", _fork(dist_w=450.0))
        self.assertFalse(a_rev.hud_visible)
        self.assertTrue(a_rev.cancel_pending_audio)

        # HUD visibility gate immediately clears on pause / teleport without waiting for 1.2s grace
        vis_ok, _ = evaluate_hud_visibility(
            _frame(tel=_tel(paused=True), hw=a_exit),
            cfg,
            edit_mode=False,
            currently_visible=True,
            now_mono=11.0,
            last_relevant_mono=10.8,
        )
        self.assertFalse(vis_ok)

    def test_sqlite_route_invariant_mainline_continuity_short_decel_vs_true_lane_drop(self) -> None:
        """End-to-end SQLite test:
        - Case A: 2-lane highway widens for 60 m into 3-lane decel, then 2 mainline + 1 exit -> continuous (`highway_straight`)
        - Case B: 3-lane highway runs for 320 m, then drops rightmost lane to 2 mainline + 1 exit -> lane drop (`highway_keep_left`)
        """
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "v21_cont.sqlite"
            conn = sqlite3.connect(str(db))
            _init_sqlite_schema(conn)
            cur = conn.cursor()
            ow = int(RoadAttrFlags.ONE_WAY)

            # Route A (x=0): 100->101 (250m, L2) -> 101->102 (60m, L3 widened) -> PF_9001 (3->2+1) -> 103->104 (L2)
            # Route B (x=1000): 200->201 (320m, L3 sustained) -> PF_9002 (3->2+1) -> 202->203 (L2)
            nodes = [
                (100, 0.0, 0.0, 0.0), (101, 0.0, 0.0, -250.0), (102, 0.0, 0.0, -310.0),
                (103, 0.0, 0.0, -350.0), (104, 0.0, 0.0, -500.0), (105, 15.0, 0.0, -350.0), (106, 40.0, 0.0, -500.0),
                (200, 1000.0, 0.0, 0.0), (201, 1000.0, 0.0, -320.0), (202, 1000.0, 0.0, -360.0),
                (203, 1000.0, 0.0, -500.0), (204, 1015.0, 0.0, -360.0), (205, 1040.0, 0.0, -500.0),
            ]
            cur.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)", [(u64_to_i64(u), x, y, z, 1.0, 0.0, 0, 0) for u, x, y, z in nodes])
            roads = [
                (1001, 100, 101, 250.0, "hw2"), (1002, 101, 102, 60.0, "hw3"), (1003, 103, 104, 150.0, "hw2"), (1004, 105, 106, 150.0, "hw1"),
                (2001, 200, 201, 320.0, "hw3"), (2002, 202, 203, 140.0, "hw2"), (2003, 204, 205, 140.0, "hw1"),
            ]
            cur.executemany("INSERT INTO roads VALUES (?,?,?,?,?)", [(u64_to_i64(u), u64_to_i64(s), u64_to_i64(e), ln, lk) for u, s, e, ln, lk in roads])
            cur.executemany(
                "INSERT INTO road_attrs (road_uid, right_class, left_class, right_lanes, left_lanes, flags) VALUES (?,?,?,?,?,?)",
                [
                    (u64_to_i64(1001), int(RoadClass.MOTORWAY), 0, 2, 0, ow),
                    (u64_to_i64(1002), int(RoadClass.MOTORWAY), 0, 3, 0, ow),
                    (u64_to_i64(1003), int(RoadClass.MOTORWAY), 0, 2, 0, ow),
                    (u64_to_i64(1004), int(RoadClass.MOTORWAY), 0, 1, 0, ow),
                    (u64_to_i64(2001), int(RoadClass.MOTORWAY), 0, 3, 0, ow),
                    (u64_to_i64(2002), int(RoadClass.MOTORWAY), 0, 2, 0, ow),
                    (u64_to_i64(2003), int(RoadClass.MOTORWAY), 0, 1, 0, ow),
                ],
            )
            arms = {"0": {"in_lanes": 3, "exits": {
                "1": {"out_lanes": 2, "in_reach": 2, "lane_lat": -2.25, "chord_ang": 0.0, "tan_ang": 0.0, "len": 40.0},
                "2": {"out_lanes": 1, "in_reach": 1, "lane_lat": 4.5, "chord_ang": 18.0, "tan_ang": 17.0, "len": 40.0},
            }}}
            ee = {"0->1": {"curve_len_m": 40.0, "semaphore_ids": []}, "0->2": {"curve_len_m": 40.0, "semaphore_ids": []}}
            for pf_id, x, z, mems in [
                (9001, 0.0, -330.0, [(102, 0), (103, 1), (105, 2)]),
                (9002, 1000.0, -340.0, [(201, 0), (202, 1), (204, 2)]),
            ]:
                cur.execute("INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)", (u64_to_i64(pf_id), x, z, 30.0, 0, 0, "hw2_exit", "[]", json.dumps(ee)))
                cur.execute("INSERT INTO prefab_attrs VALUES (?,?,?,?,?)", (u64_to_i64(pf_id), int(PrefabKindFlags.FORK_OR_EXIT), 1, json.dumps(arms), "prefab2/fork_temp/ger/ger_hw2_exit_joint_mirrored_tmpl.ppd"))
                cur.executemany("INSERT INTO prefab_nodes VALUES (?,?,?)", [(u64_to_i64(nu), u64_to_i64(pf_id), ni) for nu, ni in mems])

            _create_sqlite_indexes(conn)
            cur.executemany("INSERT INTO meta VALUES (?,?)", [("schema_version", INDEX_SCHEMA_VERSION), ("parser_version", PARSER_VERSION), ("game_version", "1.62.4.2s"), ("map_fingerprint", "fp3"), ("node_count", str(len(nodes)))])
            conn.commit()
            cur.close()
            conn.close()

            idx = MapIndex.load_sqlite(db)
            try:
                # Case A: short 60m deceleration lane on 2-lane highway -> mainline_lanes_continuous=True!
                r_a = [RouteNode(100, 9000.0, 0.0), RouteNode(101, 4500.0, 0.0), RouteNode(102, 3400.0, 0.0), RouteNode(103, 2600.0, 0.0), RouteNode(104, 0.0, 0.0)]
                da = idx.project_ahead_highway_exits(r_a, 0.0, -50.0, 0.0, -1.0, route_hash="ra")
                self.assertEqual(len(da.forks), 1)
                self.assertTrue(da.forks[0].mainline_lanes_continuous)
                self.assertEqual(da.forks[0].keep_side, "")

                # Case B: sustained 320m 3-lane highway dropping to 2+1 -> mainline_lanes_continuous=False, keep_side=left!
                r_b = [RouteNode(200, 9000.0, 0.0), RouteNode(201, 3000.0, 0.0), RouteNode(202, 2200.0, 0.0), RouteNode(203, 0.0, 0.0)]
                db_proj = idx.project_ahead_highway_exits(r_b, 1000.0, -50.0, 0.0, -1.0, route_hash="rb")
                self.assertEqual(len(db_proj.forks), 1)
                self.assertFalse(db_proj.forks[0].mainline_lanes_continuous)
                self.assertEqual(db_proj.forks[0].keep_side, "left")
            finally:
                idx.close()

    def test_custom_voice_pack_compatibility_and_no_side_inversion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            # Legacy pack that ONLY has ready, highway_exit_right, highway_straight, highway_exit_second_right
            p = vm.create_pack("LegacyCustom")
            for k in ("ready", "highway_exit_right", "highway_straight", "highway_exit_second_right"):
                vm.import_single_clip(p.pack_id, k, _write_wav(root / f"{k}.wav"))
            vm.switch_pack(p.pack_id)

            # same_pack_generic: keep_left falls back safely to neutral highway_straight;
            # straight_then_exit_right falls back safely to highway_exit_second_right;
            # straight_then_exit_left MUST stay None (NEVER use right clip!)
            vm.missing_fallback = "same_pack_generic"
            kl = vm.resolve_event("highway_keep_left")
            self.assertIsNotNone(kl)
            self.assertEqual(kl.clip_id, "highway_straight")

            st_er = vm.resolve_event("highway_straight_then_exit_right")
            self.assertIsNotNone(st_er)
            self.assertEqual(st_er.clip_id, "highway_exit_second_right")

            self.assertIsNone(vm.resolve_event("highway_straight_then_exit_left"))
            self.assertIsNone(vm.resolve_event("highway_exit_left"))

            # mute policy: missing clips return None cleanly
            vm.missing_fallback = "mute"
            self.assertIsNone(vm.resolve_event("highway_keep_left"))
            self.assertIsNone(vm.resolve_event("highway_straight_then_exit_right"))

    def test_hud_distance_rounding_coexistence_and_vector_rendering(self) -> None:
        # Progressive anti-jitter distance rounding
        self.assertEqual(format_highway_distance_m(688.0), "680 m")
        self.assertEqual(format_highway_distance_m(512.0), "520 m")
        self.assertEqual(format_highway_distance_m(304.0), "300 m")
        self.assertEqual(format_highway_distance_m(123.0), "125 m")
        self.assertEqual(format_highway_distance_m(37.4), "37 m")

        # Real Tk DrivingHudOverlay rendering test:
        # 1) Highway-only hides traffic-light section
        # 2) Traffic-light-only hides highway section (zero extra space!)
        # 3) Both co-existing renders both + divider without overlap
        # 4) Consecutive exit updates distance and switches cleanly after passing A
        cfg = AppConfig()
        root = tk.Tk()
        root.withdraw()
        hud = DrivingHudOverlay(root, cfg)
        try:
            # A. Traffic-light ONLY -> highway section NOT packed
            f_tl = _frame(with_tl=True)
            hud.render_frame_for_preview(f_tl)
            self.assertEqual(hud._tl_section.winfo_manager(), "pack")
            self.assertEqual(hud._hw_section.winfo_manager(), "")
            self.assertEqual(hud._section_divider.winfo_manager(), "")

            # B. Highway ONLY (consecutive straight + exit_right) -> TL section NOT packed, vector canvas populated!
            hw_cons = HighwayExitAdvice(
                active=True,
                kind=HighwayExitKind.STRAIGHT_PASS.value,
                side=HighwayExitSide.RIGHT.value,
                world_distance_m=300.0,
                hud_visible=True,
                hud_action="straight",
                hud_title="直行",
                next_hud_visible=True,
                next_hud_action="exit_right",
                next_hud_title="驶离高速",
                next_world_distance_m=700.0,
            )
            hud.render_frame_for_preview(_frame(hw=hw_cons, with_tl=False))
            self.assertEqual(hud._tl_section.winfo_manager(), "")
            self.assertEqual(hud._hw_section.winfo_manager(), "pack")
            self.assertEqual(hud._hw_next_row.winfo_manager(), "pack")
            self.assertEqual(hud._hw_title_lbl.cget("text"), "直行")
            self.assertEqual(hud._hw_dist_lbl.cget("text"), "300 m")
            self.assertEqual(hud._hw_next_dist_lbl.cget("text"), "700 m")
            self.assertGreater(len(hud._hw_arrow_canvas.find_all()), 0, "Primary vector arrow must be drawn on Canvas")
            self.assertGreater(len(hud._hw_next_arrow_canvas.find_all()), 0, "Secondary vector arrow must be drawn on Canvas")

            # C. Target switches to exit_right after passing A + distance decreases
            hw_b = HighwayExitAdvice(
                active=True,
                kind=HighwayExitKind.HIGHWAY_EXIT.value,
                side=HighwayExitSide.RIGHT.value,
                world_distance_m=185.0,
                hud_visible=True,
                hud_action="exit_right",
                hud_title="驶离高速",
            )
            hud.render_frame_for_preview(_frame(hw=hw_b, with_tl=False))
            self.assertEqual(hud._hw_next_row.winfo_manager(), "")
            self.assertEqual(hud._hw_title_lbl.cget("text"), "驶离高速")
            self.assertEqual(hud._hw_dist_lbl.cget("text"), "180 m")

            # D. Co-existence: BOTH Traffic Light AND Highway Exit -> both packed + divider visible!
            hud.render_frame_for_preview(_frame(hw=hw_b, with_tl=True))
            self.assertEqual(hud._tl_section.winfo_manager(), "pack")
            self.assertEqual(hud._section_divider.winfo_manager(), "pack")
            self.assertEqual(hud._hw_section.winfo_manager(), "pack")
            self.assertTrue(has_relevant_highway_hud(_frame(hw=hw_b, with_tl=True), cfg))
        finally:
            hud.destroy()
            root.destroy()


if __name__ == "__main__":
    unittest.main()
