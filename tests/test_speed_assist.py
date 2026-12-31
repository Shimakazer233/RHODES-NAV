"""Comprehensive automated verification suite covering all 20 acceptance scenarios for Speed Limit Assist."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import tempfile
import time
import tkinter as tk
import unittest
import wave

from ets2_greenlight.audio import (
    PRIORITY_GREENWAVE,
    PRIORITY_NAV_EXIT,
    PRIORITY_SPEED_LIMIT,
    PRIORITY_STOP,
    VoiceAnnouncer,
)
from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_hud import (
    DrivingHudOverlay,
    SpeedLimitHudOverlay,
    format_speed_ahead_distance_zh,
)
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.geometry import heading_turns_to_forward_xz
from ets2_greenlight.map_index import MapIndex, MapSpeedSign, SpeedLimitProjection
from ets2_greenlight.models import (
    ChannelStatus,
    RouteNode,
    RouteSnapshot,
    SemaphoreSnapshot,
    SpeedAssistSnapshot,
    TelemetrySnapshot,
)
from ets2_greenlight.scs_map_parser import (
    ParsedCountrySpeedInfo,
    parse_country_sui_info,
    parse_country_truck_speed_limits_sii,
    parse_sign_models_sii,
    parse_traffic_rules_sii,
    resolve_truck_speed_rule,
)
from ets2_greenlight.speed_assist import (
    SpeedAssistController,
    compute_ahead_trigger_distance_m,
    sanitize_speed_limit_kmh,
)
from ets2_greenlight.voice_pack import (
    BUILTIN_PACK_ID,
    CLIP_SCRIPTS_ZH,
    SPEED_LIMIT_AHEAD_CLIP_KEYS,
    SPEED_LIMIT_CLIP_KEYS,
    VoicePackManager,
    mandarin_speed_limit_tokens,
)


def _mk_tel(
    ts: float,
    *,
    speed_kmh: float = 60.0,
    limit_kmh: float | None = 80.0,
    limit_mps_raw: float | None = None,
    x: float = 0.0,
    y: float = 10.0,
    z: float = 0.0,
    heading_turns: float = 0.0,
    paused: bool = False,
    teleport: bool = False,
    status: ChannelStatus = ChannelStatus.ONLINE,
    gear: int = 5,
) -> TelemetrySnapshot:
    if limit_mps_raw is not None:
        lmps = limit_mps_raw
    elif limit_kmh is None:
        lmps = 0.0
    else:
        lmps = limit_kmh / 3.6
    return TelemetrySnapshot(
        timestamp_mono=ts,
        status=status,
        backend="test",
        game_running=(status == ChannelStatus.ONLINE),
        sdk_active=(status == ChannelStatus.ONLINE),
        paused=paused,
        heartbeat_alive=(status == ChannelStatus.ONLINE),
        teleport_or_reload=teleport,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=gear,
        world_x=x,
        world_y=y,
        world_z=z,
        heading_turns=heading_turns,
        speed_limit_mps=lmps,
    )


def _mk_route(ts: float, uids: list[int] | None = None, *, rhash: str = "r1", rerouted: bool = False) -> RouteSnapshot:
    if not uids:
        return RouteSnapshot(timestamp_mono=ts, status=ChannelStatus.ONLINE_EMPTY, nodes=[], route_hash="")
    nodes = [RouteNode(node_uid=u, distance_to_end_m=float((len(uids) - i) * 100), time_to_end_sec=10.0) for i, u in enumerate(uids)]
    return RouteSnapshot(timestamp_mono=ts, status=ChannelStatus.ONLINE, nodes=nodes, route_hash=rhash, rerouted=rerouted)


def _mk_proj(
    limit_kmh: int,
    dist_m: float,
    *,
    zone_key: str = "sign:10:20:d0:l60",
    source: str = "map_speed_sign",
) -> SpeedLimitProjection:
    return SpeedLimitProjection(
        zone_key=zone_key,
        limit_kmh=limit_kmh,
        raw_limit=limit_kmh,
        is_imperial=False,
        country_id=5,
        distance_along_route_m=dist_m,
        world_x=0.0,
        world_y=10.0,
        world_z=-dist_m,
        lateral_m=5.0,
        heading_diff_deg=1.0,
        rule_kind="speed_sign",
        model_token="de_16",
        source=source,
    )


def _write_wav(path: Path, freq: float = 520.0, dur_sec: float = 0.25) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 22050
    n = int(sr * dur_sec)
    pcm = b"".join(struct.pack("<h", int(10000 * math.sin(2 * math.pi * freq * i / sr))) for i in range(n))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return path


class TestSpeedAssistAcceptance(unittest.TestCase):
    # Scenario 01: All toggle combinations, persistence, legacy config compatibility
    def test_01_toggle_matrix_persistence_and_legacy_config(self) -> None:
        # Legacy config without any speed_assist keys loads cleanly with master OFF
        legacy_dict = {"lead_time_sec": 5.0, "voice_enabled": True, "greenwave_enabled": True}
        cfg_leg = AppConfig.from_dict(legacy_dict)
        self.assertFalse(cfg_leg.speed_assist_enabled)
        self.assertTrue(cfg_leg.road_limit_notice_enabled)
        self.assertTrue(cfg_leg.road_limit_voice_enabled)
        self.assertTrue(cfg_leg.overspeed_visual_enabled)
        self.assertEqual(cfg_leg.overspeed_tolerance_kmh, 5.0)
        self.assertEqual(cfg_leg.road_limit_display_sec, 5.0)
        self.assertEqual(cfg_leg.overspeed_display_sec, 8.0)

        # Save & reload roundtrip across combinations
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            for master in (False, True):
                for road in (False, True):
                    for road_voice in (False, True):
                        for os_vis in (False, True):
                            c = AppConfig(
                                speed_assist_enabled=master,
                                road_limit_notice_enabled=road,
                                road_limit_voice_enabled=road_voice,
                                overspeed_visual_enabled=os_vis,
                                overspeed_tolerance_kmh=7.0,
                                road_limit_display_sec=4.0,
                                overspeed_display_sec=9.0,
                            )
                            c.save(p)
                            loaded = AppConfig.load(p)
                            self.assertEqual(loaded.speed_assist_enabled, master)
                            self.assertEqual(loaded.road_limit_notice_enabled, road)
                            self.assertEqual(loaded.road_limit_voice_enabled, road_voice)
                            self.assertEqual(loaded.overspeed_visual_enabled, os_vis)
                            self.assertEqual(loaded.overspeed_tolerance_kmh, 7.0)
                            self.assertEqual(loaded.road_limit_display_sec, 4.0)
                            self.assertEqual(loaded.overspeed_display_sec, 9.0)

        # Master OFF -> no ahead query, no display, no speech
        called = [0]

        class _SpyMap(MapIndex):
            @property
            def has_speed_signs(self) -> bool:
                return True

            def project_ahead_speed_limits(self, *args, **kwargs):
                called[0] += 1
                return super().project_ahead_speed_limits(*args, **kwargs)

        cfg = AppConfig(speed_assist_enabled=False, road_limit_notice_enabled=True, overspeed_visual_enabled=True)
        ctrl = SpeedAssistController(cfg, map_index=_SpyMap())
        s = ctrl.step(1.0, _mk_tel(1.0, speed_kmh=100.0, limit_kmh=60.0), _mk_route(1.0, [1, 2]))
        self.assertEqual(s.hud_mode, "hidden")
        self.assertFalse(s.should_speak)
        self.assertEqual(called[0], 0)

        # Master ON + both sub-toggles OFF -> silent, no ahead query
        cfg2 = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=False, overspeed_visual_enabled=False)
        ctrl2 = SpeedAssistController(cfg2, map_index=_SpyMap())
        s2 = ctrl2.step(1.0, _mk_tel(1.0, speed_kmh=100.0, limit_kmh=60.0), _mk_route(1.0, [1, 2]))
        self.assertEqual(s2.hud_mode, "hidden")
        self.assertFalse(s2.should_speak)
        self.assertEqual(called[0], 0)

    # Scenario 02: Confirmed ahead 80 -> 60 drop, live distance update, single ahead speech, silent entry display
    def test_02_ahead_drop_80_to_60_single_voice_and_silent_entry(self) -> None:
        cfg = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True, overspeed_visual_enabled=True)
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0, [1, 2])

        # Establish baseline 80 km/h
        t = 10.0
        for _ in range(3):
            s = ctrl.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[])
            self.assertFalse(s.should_speak)
            t += 0.1

        # Approach 60 km/h sign from 260m down to 10m (trigger dist at 78km/h = 260m)
        speeches = []
        ahead_modes = []
        dist = 250.0
        for step_i in range(30):
            s = ctrl.step(
                t,
                _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0),
                route,
                ahead_override=[_mk_proj(60, dist)],
            )
            if s.should_speak:
                speeches.append((s.voice_event, s.voice_limit_kmh, s.voice_approach_id))
                # Simulate announcer actually starting & completing playback!
                ctrl.on_audio_lifecycle(s.voice_approach_id, "started", limit_kmh=s.voice_limit_kmh, now_mono=t)
                ctrl.on_audio_lifecycle(s.voice_approach_id, "completed", limit_kmh=s.voice_limit_kmh, now_mono=t + 1.4)
            if s.hud_mode == "ahead":
                ahead_modes.append((s.hud_primary_limit_kmh, s.hud_ahead_limit_kmh, s.hud_ahead_distance_m))
            dist = max(5.0, dist - 8.0)
            t += 0.1

        # Spoken ONCE only: ahead 60
        self.assertEqual(len(speeches), 1)
        self.assertEqual(speeches[0][0], "speed_limit_ahead")
        self.assertEqual(speeches[0][1], 60)
        self.assertGreater(len(ahead_modes), 10)
        self.assertEqual(ahead_modes[0][0], 80)
        self.assertEqual(ahead_modes[0][1], 60)
        self.assertGreater(ahead_modes[0][2], ahead_modes[-1][2])

        # Enter 60 km/h zone at 58 km/h (not overspeeding): switches to single 60 card, NO repeat voice!
        s_enter = ctrl.step(t, _mk_tel(t, speed_kmh=58.0, limit_kmh=60.0), route, ahead_override=[])
        self.assertEqual(s_enter.hud_mode, "current")
        self.assertEqual(s_enter.hud_primary_limit_kmh, 60)
        self.assertIsNone(s_enter.hud_ahead_limit_kmh)
        self.assertFalse(s_enter.should_speak)

    # Scenario 03: No ahead data, real 80 -> 60 drop speaks current limit once without fake distance
    def test_03_unannounced_entry_drop_speaks_current_once(self) -> None:
        cfg = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True, overspeed_visual_enabled=False)
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0)
        t = 1.0
        for _ in range(3):
            ctrl.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=80.0), route)
            t += 0.1
        s = ctrl.step(t, _mk_tel(t, speed_kmh=70.0, limit_kmh=60.0), route)
        self.assertEqual(s.hud_mode, "current")
        self.assertEqual(s.hud_primary_limit_kmh, 60)
        self.assertIsNone(s.hud_ahead_distance_m)
        self.assertTrue(s.should_speak)
        self.assertEqual(s.voice_event, "speed_limit_current")
        self.assertEqual(s.voice_limit_kmh, 60)
        # Next frame does NOT repeat voice
        s2 = ctrl.step(t + 0.1, _mk_tel(t + 0.1, speed_kmh=60.0, limit_kmh=60.0), route)
        self.assertFalse(s2.should_speak)

    # Scenario 04: 60 -> 80 raise displays once briefly with zero voice; consecutive 80 slices stay silent
    def test_04_limit_raise_silent_display_and_same_limit_segments_quiet(self) -> None:
        cfg = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True, road_limit_display_sec=3.0)
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0)
        t = 1.0
        for _ in range(40):
            ctrl.step(t, _mk_tel(t, speed_kmh=55.0, limit_kmh=60.0), route)
            t += 0.1
        # Raise 60 -> 80
        s = ctrl.step(t, _mk_tel(t, speed_kmh=60.0, limit_kmh=80.0), route)
        self.assertEqual(s.hud_mode, "current")
        self.assertEqual(s.hud_primary_limit_kmh, 80)
        self.assertFalse(s.should_speak)
        # After 3.2s fades to hidden and stays hidden across consecutive 80 segments
        for _ in range(40):
            t += 0.1
            s = ctrl.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route)
            self.assertFalse(s.should_speak)
        self.assertEqual(s.hud_mode, "hidden")

    # Scenario 05 & 17: 50 -> 0 -> 50 missing 3.86s gap (and during overspeed suppression lock)
    def test_05_and_17_transient_zero_gap_3_86s_never_fabricates_or_resets_lock(self) -> None:
        cfg = AppConfig(
            speed_assist_enabled=True,
            road_limit_notice_enabled=True,
            overspeed_visual_enabled=True,
            overspeed_tolerance_kmh=5.0,
            overspeed_display_sec=4.0,
            road_limit_display_sec=3.0,
        )
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0)
        t = 0.0
        # Establish baseline 50 while driving 62 (overspeeding > 55) until alert finishes & locks
        for _ in range(60):  # 6.0s -> 1s confirm + 4s alert -> suppressed_locked!
            s = ctrl.step(t, _mk_tel(t, speed_kmh=62.0, limit_kmh=50.0), route)
            self.assertFalse(s.should_speak)
            t += 0.1
        self.assertEqual(s.overspeed_state, "suppressed_locked")
        self.assertEqual(s.hud_mode, "hidden")

        # 3.86s gap where speed_limit_mps == 0.0
        gap_end = t + 3.86
        while t < gap_end:
            sg = ctrl.step(t, _mk_tel(t, speed_kmh=62.0, limit_mps_raw=0.0), route)
            self.assertEqual(sg.hud_mode, "hidden")
            self.assertIsNone(sg.current_limit_kmh)
            self.assertFalse(sg.should_speak)
            t += 0.1

        # Recover back to 50 km/h while still driving 62 km/h: NO entry card, NO speech, NO overspeed re-popup!
        for _ in range(20):
            sr = ctrl.step(t, _mk_tel(t, speed_kmh=62.0, limit_kmh=50.0), route)
            self.assertEqual(sr.hud_mode, "hidden")
            self.assertEqual(sr.overspeed_state, "suppressed_locked")
            self.assertFalse(sr.should_speak)
            t += 0.1

    # Scenario 06: Current 80, ahead 60, actual 75 -> NEVER overspeed before crossing into 60
    def test_06_never_judge_overspeed_by_ahead_limit(self) -> None:
        cfg = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True, overspeed_visual_enabled=True)
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0, [1, 2])
        t = 0.0
        for _ in range(30):
            s = ctrl.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=80.0), route, ahead_override=[_mk_proj(60, 180.0)])
            self.assertEqual(s.overspeed_state, "normal")
            self.assertFalse(s.overspeed_visual_active)
            self.assertFalse(s.hud_overspeed_emphasis)
            t += 0.1

    # Scenario 07, 08, 09, 10: Overspeed boundary (65 exact, brief 66->64), 60s continuous 72, recovery 58 for 2s, 63-67 wobble
    def test_07_08_09_10_overspeed_state_machine_exact_rules(self) -> None:
        cfg = AppConfig(
            speed_assist_enabled=True,
            road_limit_notice_enabled=False,
            overspeed_visual_enabled=True,
            overspeed_tolerance_kmh=5.0,
            overspeed_display_sec=8.0,
        )
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0)
        t = 0.0

        # Scenario 07a: Exact 65.0 km/h (limit 60 + tol 5) for 5s -> NEVER triggers
        for _ in range(50):
            s = ctrl.step(t, _mk_tel(t, speed_kmh=65.0, limit_kmh=60.0), route)
            self.assertEqual(s.hud_mode, "hidden")
            self.assertEqual(s.overspeed_state, "normal")
            t += 0.1

        # Scenario 07b: Brief 66.0 for 0.6s then back to 64.0 -> cancelled, never shows
        for _ in range(6):
            s = ctrl.step(t, _mk_tel(t, speed_kmh=66.0, limit_kmh=60.0), route)
            self.assertEqual(s.hud_mode, "hidden")
            t += 0.1
        s_back = ctrl.step(t, _mk_tel(t, speed_kmh=64.0, limit_kmh=60.0), route)
        self.assertEqual(s_back.overspeed_state, "normal")
        self.assertEqual(s_back.hud_mode, "hidden")

        # Scenario 08: Continuous 72 km/h for 60s -> appears ONCE, hides after ~8s, ZERO audio
        visible_runs = 0
        was_vis = False
        vis_dur = 0.0
        for _ in range(600):
            t += 0.1
            s = ctrl.step(t, _mk_tel(t, speed_kmh=72.0, limit_kmh=60.0), route)
            self.assertFalse(s.should_speak)
            is_vis = s.hud_mode == "overspeed"
            if is_vis:
                self.assertEqual(s.hud_primary_limit_kmh, 60)
                vis_dur += 0.1
            if is_vis and not was_vis:
                visible_runs += 1
            was_vis = is_vis
        self.assertEqual(visible_runs, 1)
        self.assertAlmostEqual(vis_dur, 8.0, delta=0.25)
        self.assertEqual(s.overspeed_state, "suppressed_locked")
        self.assertEqual(s.hud_mode, "hidden")

        # Scenario 10: Wobble between 63 and 67 -> stays locked, NEVER re-appears!
        for i in range(60):
            t += 0.1
            spd = 63.0 if (i % 6 < 3) else 67.0
            s = ctrl.step(t, _mk_tel(t, speed_kmh=spd, limit_kmh=60.0), route)
            self.assertEqual(s.hud_mode, "hidden")
            self.assertEqual(s.overspeed_state, "suppressed_locked")

        # Scenario 09: Drop to 58 for 2.0s -> unlocks back to normal; next overspeed triggers once again!
        for _ in range(21):
            t += 0.1
            s = ctrl.step(t, _mk_tel(t, speed_kmh=58.0, limit_kmh=60.0), route)
        self.assertEqual(s.overspeed_state, "normal")

        # Trigger again at 72 -> shows during alerting, then drop to 58 early -> fades out early!
        for _ in range(12):
            t += 0.1
            s = ctrl.step(t, _mk_tel(t, speed_kmh=72.0, limit_kmh=60.0), route)
        self.assertEqual(s.hud_mode, "overspeed")
        t += 0.1
        s_early = ctrl.step(t, _mk_tel(t, speed_kmh=58.0, limit_kmh=60.0), route)
        self.assertEqual(s_early.hud_mode, "hidden")

    # Scenario 11 & 12: Independent sub-switches (overspeed-only vs road-only)
    def test_11_and_12_sub_toggles_strictly_independent(self) -> None:
        route = _mk_route(0.0, [1, 2])
        # 11: Overspeed ONLY -> drop 80->60 & overspeed -> NO ahead/entry card, ZERO audio, ONLY overspeed card
        cfg_os = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=False, overspeed_visual_enabled=True)
        c_os = SpeedAssistController(cfg_os)
        t = 0.0
        for _ in range(5):
            s = c_os.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=80.0), route, ahead_override=[_mk_proj(60, 150.0)])
            self.assertEqual(s.hud_mode, "hidden")
            self.assertFalse(s.should_speak)
            t += 0.1
        for _ in range(15):
            s = c_os.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=60.0), route)
            self.assertNotEqual(s.hud_mode, "ahead")
            self.assertNotEqual(s.hud_mode, "current")
            self.assertFalse(s.should_speak)
            t += 0.1
        self.assertEqual(s.hud_mode, "overspeed")

        # 12: Road notice ONLY -> continuous 90 in 60 zone -> NEVER triggers overspeed card
        cfg_rd = AppConfig(
            speed_assist_enabled=True,
            road_limit_notice_enabled=True,
            overspeed_visual_enabled=False,
            road_limit_display_sec=2.0,
        )
        c_rd = SpeedAssistController(cfg_rd)
        t = 0.0
        for _ in range(35):
            s = c_rd.step(t, _mk_tel(t, speed_kmh=90.0, limit_kmh=60.0), route)
            self.assertNotEqual(s.hud_mode, "overspeed")
            self.assertFalse(s.overspeed_visual_active)
            t += 0.1
        self.assertEqual(s.hud_mode, "hidden")

    # Scenario 13: Spatial filtering (parallel ramp, opposite lane, overpass height, reroute cancellation)
    def test_13_spatial_filtering_parallel_opposite_overpass_and_reroute(self) -> None:
        # Straight North route along x=0, y=10, z=0 -> -500
        nodes = {1: (0.0, 0.0), 2: (0.0, -250.0), 3: (0.0, -500.0)}
        node_ys = {1: 10.0, 2: 10.0, 3: 10.0}
        signs = [
            # 1. Parallel ramp 24m right (>15m) -> MUST EXCLUDE
            MapSpeedSign(uid=101, x=24.0, y=10.0, z=-180.0, fx=0.0, fz=-1.0, limit_kmh=40),
            # 2. Opposite lane (+z facing) -> MUST EXCLUDE
            MapSpeedSign(uid=102, x=-5.0, y=10.0, z=-160.0, fx=0.0, fz=1.0, limit_kmh=50),
            # 3. Overpass 8m higher -> MUST EXCLUDE
            MapSpeedSign(uid=103, x=4.0, y=18.0, z=-140.0, fx=0.0, fz=-1.0, limit_kmh=30),
            # 4. Valid sign on main route (5m right, same heading, same height) -> MUST INCLUDE
            MapSpeedSign(uid=104, x=5.0, y=10.2, z=-200.0, fx=0.0, fz=-1.0, limit_kmh=60),
        ]
        idx = MapIndex(nodes=nodes, node_ys=node_ys, speed_signs=signs)
        route = _mk_route(0.0, [1, 2, 3], rhash="north1")
        fx, fz = heading_turns_to_forward_xz(0.0)
        diag = idx.project_ahead_speed_limits(route.nodes, 0.0, 10.0, -10.0, fx, fz, route_hash="north1")
        self.assertTrue(diag.on_route)
        self.assertEqual(len(diag.candidates), 1)
        self.assertEqual(diag.candidates[0].limit_kmh, 60)
        self.assertAlmostEqual(diag.candidates[0].distance_along_route_m, 190.0, delta=2.0)

        # Reroute cancels active ahead preview and requests audio cancel
        cfg = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True)
        ctrl = SpeedAssistController(cfg, map_index=idx)
        t = 0.0
        for _ in range(8):
            s = ctrl.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0, x=0.0, y=10.0, z=-10.0), route)
            t += 0.1
        self.assertEqual(s.hud_mode, "ahead")
        route_new = _mk_route(t, [1, 2, 3], rhash="rerouted2", rerouted=True)
        s_re = ctrl.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0, x=0.0, y=10.0, z=-10.0), route_new)
        self.assertTrue(s_re.cancel_pending_audio)

    # Scenario 14 & 15: Overlap arbitration, audio priority/tag isolation, pause freeze, teleport clear
    def test_14_and_15_overlap_audio_isolation_pause_and_teleport(self) -> None:
        cfg = AppConfig(
            speed_assist_enabled=True,
            road_limit_notice_enabled=True,
            overspeed_visual_enabled=True,
            overspeed_tolerance_kmh=5.0,
            road_limit_display_sec=5.0,
            overspeed_display_sec=8.0,
        )
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0, [1, 2])
        t = 0.0
        # Establish baseline 80, then enter 60 while going 72 -> entry 60 seamlessly becomes overspeed 60 (no 5+8=13s chaining!)
        for _ in range(3):
            ctrl.step(t, _mk_tel(t, speed_kmh=72.0, limit_kmh=80.0), route)
            t += 0.1
        # Enter 60 at 72: road entry displays immediately, after 1s overspeed takes over and lasts 8s total (not 13s)
        vis_sec = 0.0
        for _ in range(120):
            s = ctrl.step(t, _mk_tel(t, speed_kmh=72.0, limit_kmh=60.0), route)
            if s.hud_mode != "hidden":
                vis_sec += 0.1
            t += 0.1
        self.assertLess(vis_sec, 10.0)  # ~9.0s (1s confirm + 8s overspeed), NOT 13s!

        # Pause freezes overspeed countdown
        ctrl2 = SpeedAssistController(cfg)
        t = 0.0
        for _ in range(15):  # 1.5s -> baseline + 1s confirm -> alerting with ~7.5s left
            s = ctrl2.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=60.0), route)
            t += 0.1
        rem_before_pause = s.overspeed_display_remaining_sec
        self.assertGreater(rem_before_pause, 5.0)
        for _ in range(30):  # paused 3s
            sp = ctrl2.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=60.0, paused=True), route)
            self.assertTrue(sp.cancel_pending_audio)
            t += 0.1
        s_res = ctrl2.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=60.0, paused=False), route)
        self.assertAlmostEqual(s_res.overspeed_display_remaining_sec, rem_before_pause, delta=0.25)

        # Teleport clears everything
        s_tp = ctrl2.step(t + 0.1, _mk_tel(t + 0.1, speed_kmh=75.0, limit_kmh=60.0, teleport=True), route)
        self.assertEqual(s_tp.hud_mode, "hidden")
        self.assertEqual(s_tp.overspeed_state, "normal")

        # Tag-isolated audio cancellation NEVER drops other modules' queued events!
        with tempfile.TemporaryDirectory() as td:
            w = _write_wav(Path(td) / "a.wav", dur_sec=0.4)
            ann = VoiceAnnouncer(w, dry_run=True, simulate_dry_run_duration=True)
            # Check strict priority ordering
            self.assertGreater(PRIORITY_STOP, PRIORITY_NAV_EXIT)
            self.assertGreater(PRIORITY_NAV_EXIT, PRIORITY_SPEED_LIMIT)
            self.assertGreater(PRIORITY_SPEED_LIMIT, PRIORITY_GREENWAVE)

            # Put a NAV_EXIT item and a speed_assist item in queue without worker popping immediately
            done_tags: list[tuple[str, str]] = []
            ann._active_priority = 0
            # Manually enqueue two requests to test cancel_by_tag isolation deterministically
            from ets2_greenlight.audio import _PlayRequest
            req_hw = _PlayRequest(0.0, ann._wav, PRIORITY_NAV_EXIT, None, lambda r: done_tags.append(("hw", r.reason)), tag="highway_exit")
            req_sa = _PlayRequest(0.0, ann._wav, PRIORITY_SPEED_LIMIT, None, lambda r: done_tags.append(("sa", r.reason)), tag="speed_assist")
            ann._queue.put(req_hw)
            ann._queue.put(req_sa)
            dropped = ann.cancel_by_tag("speed_assist", reason="speed_assist_disabled")
            self.assertEqual(dropped, 1)
            self.assertEqual(done_tags, [("sa", "speed_assist_disabled")])
            self.assertEqual(ann._queue.qsize(), 1)
            rem = ann._queue.get_nowait()
            self.assertEqual(rem.tag, "highway_exit")
            ann.stop()

    # Scenario 16: Imperial UK conversion, non-round-10 stitching, missing/old voice pack graceful silence
    def test_16_imperial_uk_and_missing_voice_pack_resilience(self) -> None:
        # UK imperial_units parsing & mph->km/h conversion
        uk_sui = "country_data : country.data.uk { country_id: 10\n imperial_units: true }"
        cid, is_imp = parse_country_sui_info(uk_sui)
        self.assertEqual((cid, is_imp), (10, True))
        uk_sl = """
        country_speed_limit : .speed_limit.truck {
            vehicle_speed_class: truck
            lane_speed_class[]: local_road
            limit[]: 50
            urban_limit[]: 30
            lane_speed_class[]: motorway
            limit[]: 60
        }
        """
        lims = parse_country_truck_speed_limits_sii(uk_sl)
        self.assertEqual(lims["local_urban"], 30)
        self.assertEqual(lims["motorway_limit"], 60)

        trules = parse_traffic_rules_sii("""
        traffic_rule_data: traffic_rule.limit_30 { rule: "speed_limit" num_params[]: 30 }
        traffic_rule_data: traffic_rule.limit_80_60 { rule: "speed_limit" num_params[]: 80 additional_rules[]: traffic_rule.limit_60_t }
        traffic_rule_data: traffic_rule.limit_60_t { rule: "speed_limit" num_params[]: 60 str_params[]: "truck_all" }
        traffic_rule_data: traffic_rule.city_start { additional_rules[]: traffic_rule.urban_start }
        """)
        uk_info = ParsedCountrySpeedInfo(country_id=10, slug="uk", imperial_units=True, truck_local_urban=30)
        de_info = ParsedCountrySpeedInfo(country_id=5, slug="germany", imperial_units=False, truck_local_urban=50)

        # UK 30 mph -> 48 km/h (matches telemetry 13.4112 m/s * 3.6 = 48.28 -> 48!)
        res_uk = resolve_truck_speed_rule("limit_30", trules, country_info=uk_info)
        self.assertEqual(res_uk, (48, 30, True, "speed_sign"))
        self.assertEqual(sanitize_speed_limit_kmh(30.0 * 0.44704), 48)
        self.assertEqual(sanitize_speed_limit_kmh(60.0 * 0.44704), 97)

        # Combined car/truck sign (80/60) resolves truck-specific 60 km/h
        res_truck = resolve_truck_speed_rule("limit_80_60", trules, country_info=de_info)
        self.assertEqual(res_truck, (60, 60, False, "speed_sign_truck"))

        # City start resolves country urban truck limit (DE 50, UK 30mph->48km/h)
        self.assertEqual(resolve_truck_speed_rule("city_start", trules, country_info=de_info)[0], 50)
        self.assertEqual(resolve_truck_speed_rule("city_start", trules, country_info=uk_info)[0], 48)

        # Mandarin 1..199 token rules (35, 100, 105, 110, 120, 130; out of range -> None)
        self.assertEqual(mandarin_speed_limit_tokens(35), ["3", "10", "5"])
        self.assertEqual(mandarin_speed_limit_tokens(100), ["1", "100"])
        self.assertEqual(mandarin_speed_limit_tokens(105), ["1", "100", "0", "5"])
        self.assertEqual(mandarin_speed_limit_tokens(110), ["1", "100", "1", "10"])
        self.assertEqual(mandarin_speed_limit_tokens(130), ["1", "100", "3", "10"])
        self.assertIsNone(mandarin_speed_limit_tokens(0))
        self.assertIsNone(mandarin_speed_limit_tokens(200))

        # Incomplete custom voice pack with mute fallback NEVER speaks partial prefix alone!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False, missing_fallback="mute")
            p = vm.create_pack("PrefixOnly")
            w = _write_wav(root / "p.wav")
            vm.import_single_clip(p.pack_id, "parts/ahead_speed_limit", w)
            vm.switch_pack(p.pack_id)
            self.assertIsNone(vm.resolve_event("speed_limit_ahead", kmh=35))
            self.assertIsNone(vm.resolve_event("speed_limit_current", kmh=60))

    # Scenario 19: HUD rendering for 120->80, 80->60, entry 60, overspeed 60, hidden cleanup
    def test_19_speed_limit_hud_circular_rendering_and_centering(self) -> None:
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display unavailable")
        root.withdraw()
        try:
            cfg = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True, overspeed_visual_enabled=True)
            hud = SpeedLimitHudOverlay(root, cfg)

            # 120 -> 80 ahead preview (3-digit centering check)
            sa_120_80 = SpeedAssistSnapshot(
                enabled=True,
                road_notice_enabled=True,
                hud_mode="ahead",
                hud_primary_limit_kmh=120,
                hud_ahead_limit_kmh=80,
                hud_ahead_distance_m=300.0,
            )
            hud.render_snapshot(sa_120_80)
            root.update_idletasks()
            self.assertEqual(hud._dist_lbl.cget("text"), "前方 300 米")
            # Canvas must hold 2 circular sign images + 2 digit texts + 1 arrow (line + polygon) = 6 items
            items = hud._canvas.find_all()
            self.assertGreaterEqual(len(items), 6)
            texts = [hud._canvas.itemcget(i, "text") for i in items if hud._canvas.type(i) == "text"]
            self.assertEqual(texts, ["120", "80"])

            # Verify 120 text bbox fits cleanly inside left circular sign without touching red ring!
            text_ids = [i for i in items if hud._canvas.type(i) == "text"]
            b120 = hud._canvas.bbox(text_ids[0])
            self.assertIsNotNone(b120)
            self.assertLess(b120[2] - b120[0], 56 * 0.78)  # inside white circle

            # Distance updates smoothly without resetting
            sa_120_80_near = SpeedAssistSnapshot(
                enabled=True,
                road_notice_enabled=True,
                hud_mode="ahead",
                hud_primary_limit_kmh=120,
                hud_ahead_limit_kmh=80,
                hud_ahead_distance_m=120.0,
            )
            hud.render_snapshot(sa_120_80_near)
            self.assertEqual(hud._dist_lbl.cget("text"), "前方 120 米")

            # Arrival: single 80 sign, distance label removed
            sa_entry_80 = SpeedAssistSnapshot(
                enabled=True,
                road_notice_enabled=True,
                hud_mode="current",
                hud_primary_limit_kmh=80,
            )
            hud.render_snapshot(sa_entry_80)
            texts_after = [hud._canvas.itemcget(i, "text") for i in hud._canvas.find_all() if hud._canvas.type(i) == "text"]
            self.assertEqual(texts_after, ["80"])

            # Hidden: canvas completely cleared
            hud.render_snapshot(SpeedAssistSnapshot(enabled=True, hud_mode="hidden"))
            self.assertEqual(len(hud._canvas.find_all()), 0)
            hud.destroy()
        finally:
            root.destroy()

    # Scenario 20: Builtin default pack has all 12 full ahead WAVs + 3 stitch parts (51 total) & resolves 35/130/current
    def test_20_builtin_pack_51_clips_and_speed_limit_audition_resolution(self) -> None:
        packs_root = Path(__file__).resolve().parents[1] / "data" / "voice_packs"
        if not (packs_root / BUILTIN_PACK_ID).exists():
            self.skipTest("builtin_default pack absent")
        vm = VoicePackManager(packs_root, active_pack_id=BUILTIN_PACK_ID, auto_bootstrap_builtin=False)
        info = vm.get_pack(BUILTIN_PACK_ID)
        self.assertIsNotNone(info)
        self.assertEqual(info.missing_speed_limit_keys(), [])
        self.assertEqual(len(info.clips), len(CLIP_SCRIPTS_ZH))

        for tier in (10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120):
            clip = vm.resolve_event("speed_limit_ahead", kmh=tier)
            self.assertIsNotNone(clip, f"Missing ahead tier {tier}")
            self.assertEqual(clip.source_kind, "full")
            self.assertEqual(clip.clip_id, f"speed_limit_ahead_{tier}")
            self.assertGreater(clip.duration_ms, 800.0)
            self.assertLess(clip.duration_ms, 2500.0)

        for non_round in (35, 55, 65, 130):
            clip = vm.resolve_event("speed_limit_ahead", kmh=non_round)
            self.assertIsNotNone(clip, f"Failed stitch ahead {non_round}")
            self.assertEqual(clip.source_kind, "stitched")
            self.assertGreater(clip.duration_ms, 1200.0)

        for cur_v in (50, 60, 35, 130):
            clip = vm.resolve_event("speed_limit_current", kmh=cur_v)
            self.assertIsNotNone(clip, f"Failed stitch current {cur_v}")
            self.assertEqual(clip.source_kind, "stitched")

    # Scenario 21: Road limit voice switch OFF keeps ALL visuals & disables ONLY speed-limit speech
    def test_21_road_voice_off_preserves_all_visuals_and_mutes_only_speed_speech(self) -> None:
        cfg = AppConfig(
            speed_assist_enabled=True,
            road_limit_notice_enabled=True,
            road_limit_voice_enabled=False,
            overspeed_visual_enabled=True,
            overspeed_tolerance_kmh=5.0,
        )
        ctrl = SpeedAssistController(cfg)
        route = _mk_route(0.0, [1, 2])
        t = 10.0

        # Establish baseline 80 km/h
        for _ in range(3):
            s = ctrl.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[])
            self.assertFalse(s.should_speak)
            self.assertFalse(s.road_voice_enabled)
            t += 0.1

        # Approach ahead 80 -> 60 drop: dual sign + dynamic distance MUST remain active, ZERO speech, ZERO GW cancel!
        ahead_distances: list[float] = []
        dist = 240.0
        for _ in range(25):
            s = ctrl.step(
                t,
                _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0),
                route,
                ahead_override=[_mk_proj(60, dist)],
            )
            self.assertFalse(s.should_speak)
            self.assertFalse(s.cancel_conflicting_greenwave)
            if s.hud_mode == "ahead":
                self.assertEqual(s.hud_primary_limit_kmh, 80)
                self.assertEqual(s.hud_ahead_limit_kmh, 60)
                self.assertIsNotNone(s.hud_ahead_distance_m)
                ahead_distances.append(float(s.hud_ahead_distance_m))
            dist = max(10.0, dist - 9.0)
            t += 0.1
        self.assertGreater(len(ahead_distances), 10)
        self.assertGreater(ahead_distances[0], ahead_distances[-1])

        # Enter 60 zone: entry sign 60 MUST appear visually, ZERO speech!
        s_enter = ctrl.step(t, _mk_tel(t, speed_kmh=58.0, limit_kmh=60.0), route, ahead_override=[])
        self.assertEqual(s_enter.hud_mode, "current")
        self.assertEqual(s_enter.hud_primary_limit_kmh, 60)
        self.assertFalse(s_enter.should_speak)
        self.assertFalse(s_enter.cancel_conflicting_greenwave)

        # Unannounced drop 60 -> 50 (no ahead preview): entry sign 50 MUST appear visually, ZERO speech!
        t += 0.5
        s_drop = ctrl.step(t, _mk_tel(t, speed_kmh=50.0, limit_kmh=50.0), route, ahead_override=[])
        self.assertEqual(s_drop.hud_mode, "current")
        self.assertEqual(s_drop.hud_primary_limit_kmh, 50)
        self.assertEqual(s_drop.road_event_reason, "entry_drop_voice_muted")
        self.assertFalse(s_drop.should_speak)
        self.assertFalse(s_drop.cancel_conflicting_greenwave)

        # Overspeed visual still works cleanly while road voice is OFF
        for _ in range(15):
            t += 0.1
            s_os = ctrl.step(t, _mk_tel(t, speed_kmh=62.0, limit_kmh=50.0), route, ahead_override=[])
            self.assertFalse(s_os.should_speak)
        self.assertEqual(s_os.hud_mode, "overspeed")
        self.assertEqual(s_os.hud_primary_limit_kmh, 50)

    # Scenario 22: Runtime voice OFF cancels queued speed-limit audio immediately without touching other modules,
    # and turning voice back ON never replays historical/cancelled events (while future new drops still speak!)
    def test_22_runtime_voice_toggle_cancels_queued_only_speed_and_no_history_replay(self) -> None:
        # Part A: Engine-level immediate cancellation of queued speed_assist audio without touching other modules
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w = _write_wav(root / "test.wav", dur_sec=0.3)
            cfg = AppConfig(
                speed_assist_enabled=True,
                road_limit_notice_enabled=True,
                road_limit_voice_enabled=True,
                audio_path=str(w),
                recording_enabled=False,
            )
            ann = VoiceAnnouncer(w, dry_run=True, simulate_dry_run_duration=True)
            engine = CoreEngine(
                cfg,
                map_index=MapIndex(),
                announcer=ann,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            from ets2_greenlight.audio import _PlayRequest

            done_events: list[tuple[str, bool, str]] = []
            req_hw = _PlayRequest(
                0.0,
                ann._wav,
                PRIORITY_NAV_EXIT,
                None,
                lambda r: done_events.append(("highway_exit", r.played, r.reason)),
                tag="highway_exit",
            )
            req_gw = _PlayRequest(
                0.0,
                ann._wav,
                PRIORITY_GREENWAVE,
                None,
                lambda r: done_events.append(("green_wave", r.played, r.reason)),
                tag="",
            )
            req_sa = _PlayRequest(
                0.0,
                ann._wav,
                PRIORITY_SPEED_LIMIT,
                None,
                lambda r: done_events.append(("speed_assist", r.played, r.reason)),
                tag="speed_assist",
            )
            ann._queue.put(req_hw)
            ann._queue.put(req_gw)
            ann._queue.put(req_sa)

            # Toggle ONLY road_limit_voice_enabled OFF at runtime
            engine.update_settings(road_limit_voice_enabled=False)

            # ONLY speed_assist was cancelled immediately; highway_exit & green_wave remain queued!
            self.assertEqual(done_events, [("speed_assist", False, "road_limit_voice_disabled")])
            self.assertEqual(ann._queue.qsize(), 2)
            remaining_tags = [ann._queue.get_nowait().tag for _ in range(2)]
            self.assertEqual(remaining_tags, ["highway_exit", ""])
            # Recheck predicate also returns False immediately
            self.assertFalse(engine._can_still_play_speed_limit_now("speed_limit_ahead", 60, "ahead:1:z"))
            engine.stop()

        # Part B: Re-enabling voice mid-approach after voice was OFF NEVER replays historical ahead or entry event
        cfg_b = AppConfig(
            speed_assist_enabled=True,
            road_limit_notice_enabled=True,
            road_limit_voice_enabled=False,
        )
        ctrl_b = SpeedAssistController(cfg_b)
        route = _mk_route(0.0, [1, 2])
        t = 1.0
        for _ in range(3):
            ctrl_b.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[])
            t += 0.1
        # Confirmed ahead 80 -> 60 while voice is OFF
        for i in range(10):
            s = ctrl_b.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[_mk_proj(60, 220.0 - i * 8.0)])
            self.assertFalse(s.should_speak)
            t += 0.1
        self.assertEqual(s.hud_mode, "ahead")

        # Turn voice ON mid-approach -> MUST NOT retroactively speak 60!
        cfg_b.road_limit_voice_enabled = True
        for i in range(10):
            s = ctrl_b.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[_mk_proj(60, 140.0 - i * 8.0)])
            self.assertEqual(s.hud_mode, "ahead")
            self.assertFalse(s.should_speak)
            t += 0.1

        # Crossing into 60 -> MUST NOT retroactively speak 60 either
        s_ent = ctrl_b.step(t, _mk_tel(t, speed_kmh=58.0, limit_kmh=60.0), route, ahead_override=[])
        self.assertEqual(s_ent.hud_mode, "current")
        self.assertFalse(s_ent.should_speak)

        # New future drop (60 -> 40) AFTER voice is ON -> MUST speak normally!
        t += 1.0
        speeches_new: list[tuple[str, int | None]] = []
        for i in range(10):
            s_new = ctrl_b.step(
                t,
                _mk_tel(t, speed_kmh=58.0, limit_kmh=60.0),
                route,
                ahead_override=[_mk_proj(40, 150.0 - i * 5.0, zone_key="sign:99:88:d0:l40")],
            )
            if s_new.should_speak:
                speeches_new.append((s_new.voice_event, s_new.voice_limit_kmh))
                ctrl_b.on_audio_lifecycle(s_new.voice_approach_id, "started", limit_kmh=s_new.voice_limit_kmh, now_mono=t)
            t += 0.1
        self.assertEqual(speeches_new, [("speed_limit_ahead", 40)])

        # Part C: Queued (pending) ahead audio cancelled by fast OFF->ON toggle between frames NEVER replays!
        cfg_c = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True, road_limit_voice_enabled=True)
        ctrl_c = SpeedAssistController(cfg_c)
        t = 1.0
        for _ in range(3):
            ctrl_c.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[])
            t += 0.1
        triggered_aid = ""
        for i in range(8):
            s = ctrl_c.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[_mk_proj(60, 220.0 - i * 6.0)])
            if s.should_speak:
                triggered_aid = s.voice_approach_id
                ctrl_c.on_audio_lifecycle(triggered_aid, "pending", limit_kmh=60, now_mono=t)
                break
            t += 0.1
        self.assertTrue(triggered_aid.startswith("ahead:"))
        # Fast OFF -> cancelled -> ON before next frame (simulating rapid toggle via update_settings)
        cfg_c.road_limit_voice_enabled = False
        ctrl_c.notify_voice_disabled()
        ctrl_c.on_audio_lifecycle(triggered_aid, "cancelled", limit_kmh=60, now_mono=t)
        cfg_c.road_limit_voice_enabled = True
        # Next frames MUST NOT replay the cancelled historical approach!
        for i in range(6):
            t += 0.1
            s_after = ctrl_c.step(t, _mk_tel(t, speed_kmh=78.0, limit_kmh=80.0), route, ahead_override=[_mk_proj(60, 150.0 - i * 6.0)])
            self.assertEqual(s_after.hud_mode, "ahead")
            self.assertFalse(s_after.should_speak)

        # Part D: Unannounced entry drop occurred while voice OFF -> turning voice ON later NEVER replays!
        cfg_d = AppConfig(speed_assist_enabled=True, road_limit_notice_enabled=True, road_limit_voice_enabled=False)
        ctrl_d = SpeedAssistController(cfg_d)
        t = 1.0
        for _ in range(3):
            ctrl_d.step(t, _mk_tel(t, speed_kmh=75.0, limit_kmh=80.0), route)
            t += 0.1
        s_d1 = ctrl_d.step(t, _mk_tel(t, speed_kmh=60.0, limit_kmh=60.0), route)
        self.assertEqual(s_d1.hud_mode, "current")
        self.assertFalse(s_d1.should_speak)
        t += 0.5
        cfg_d.road_limit_voice_enabled = True
        s_d2 = ctrl_d.step(t, _mk_tel(t, speed_kmh=58.0, limit_kmh=60.0), route)
        self.assertFalse(s_d2.should_speak)

    # Scenario 23: UI gray-out & selection memory retention for 「限速语音播报」 under 「道路限速提示」 & master switch
    def test_23_ui_road_voice_grayout_and_memory_retention(self) -> None:
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except tk.TclError:
            self.skipTest("Tk display unavailable")

        from ets2_greenlight.ui import GreenLightWindow

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            w = _write_wav(Path(td) / "a.wav", dur_sec=0.1)
            cfg = AppConfig(
                speed_assist_enabled=False,
                road_limit_notice_enabled=True,
                road_limit_voice_enabled=True,
                overspeed_visual_enabled=True,
                audio_path=str(w),
                recording_enabled=False,
                first_run_completed=True,
            )
            cfg.save(cfg_path)
            # Redirect cfg.save() to temp file so test never mutates repo config
            orig_save = cfg.save
            cfg.save = lambda path=None: orig_save(cfg_path if path is None else path)  # type: ignore[method-assign]

            engine = CoreEngine(
                cfg,
                map_index=MapIndex(),
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            app = GreenLightWindow(engine, cfg, allow_first_run_wizard=False)
            app.root.withdraw()
            try:
                app.root.update_idletasks()
                # 1. Master OFF -> road, road_voice, overspeed all disabled, values preserved
                self.assertEqual(str(app._sa_road_cb.cget("state")), "disabled")
                self.assertEqual(str(app._sa_road_voice_cb.cget("state")), "disabled")
                self.assertEqual(str(app._sa_overspeed_cb.cget("state")), "disabled")
                self.assertTrue(app._sa_road_voice_var.get())

                # 2. Turn Master ON -> all 3 enabled
                app._sa_enabled_var.set(True)
                app._on_sa_setting_change()
                self.assertEqual(str(app._sa_road_cb.cget("state")), "normal")
                self.assertEqual(str(app._sa_road_voice_cb.cget("state")), "normal")
                self.assertEqual(str(app._sa_overspeed_cb.cget("state")), "normal")

                # 3. Turn road_limit_notice OFF while road_voice is True -> road_voice grays out & retains True
                app._sa_road_var.set(False)
                app._on_sa_setting_change()
                self.assertEqual(str(app._sa_road_voice_cb.cget("state")), "disabled")
                self.assertTrue(app._sa_road_voice_var.get())
                self.assertTrue(cfg.road_limit_voice_enabled)

                # 4. Turn road_limit_notice back ON -> road_voice re-enables with True retained
                app._sa_road_var.set(True)
                app._on_sa_setting_change()
                self.assertEqual(str(app._sa_road_voice_cb.cget("state")), "normal")
                self.assertTrue(app._sa_road_voice_var.get())

                # 5. Uncheck road_voice (False), then turn road_limit_notice OFF -> grayed out & retains False!
                app._sa_road_voice_var.set(False)
                app._on_sa_setting_change()
                self.assertFalse(cfg.road_limit_voice_enabled)
                app._sa_road_var.set(False)
                app._on_sa_setting_change()
                self.assertEqual(str(app._sa_road_voice_cb.cget("state")), "disabled")
                self.assertFalse(app._sa_road_voice_var.get())
                self.assertFalse(cfg.road_limit_voice_enabled)

                # 6. Turn road_limit_notice back ON -> road_voice restores False & persisted to disk!
                app._sa_road_var.set(True)
                app._on_sa_setting_change()
                self.assertEqual(str(app._sa_road_voice_cb.cget("state")), "normal")
                self.assertFalse(app._sa_road_voice_var.get())
                reloaded = AppConfig.load(cfg_path)
                self.assertFalse(reloaded.road_limit_voice_enabled)
                self.assertTrue(reloaded.road_limit_notice_enabled)
                self.assertTrue(reloaded.speed_assist_enabled)
            finally:
                app._on_close()


if __name__ == "__main__":
    unittest.main()
