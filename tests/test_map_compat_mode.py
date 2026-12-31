"""Comprehensive tests for v1.3.2-beta Map Compatibility Mode (Pure SDK Mode)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight import __version__
from ets2_greenlight import cli
from ets2_greenlight.config import AppConfig
from ets2_greenlight.diagnostics import export_diagnostics_bundle
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.geometry import yaw_quat_from_heading_turns
from ets2_greenlight.map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    DetectedEts2Env,
    MapIndexBuilder,
    _create_sqlite_indexes,
    _init_sqlite_schema,
    u64_to_i64,
)
from ets2_greenlight.models import (
    ChannelStatus,
    RouteNode,
    RouteSnapshot,
    SemaphoreItem,
    SemaphoreKind,
    SemaphoreSnapshot,
    TelemetrySnapshot,
    TrafficLightState,
)
from ets2_greenlight.readers.route_reader import RouteReader
from ets2_greenlight.readers.semaphore_reader import SemaphoreReader
from ets2_greenlight.readers.telemetry_reader import TelemetryReader
from ets2_greenlight.scs_map_parser import RoadClass
from ets2_greenlight.setup_wizard import FirstRunWizardDialog
from ets2_greenlight.ui import GreenLightWindow, VoiceAndMapSettingsDialog


class _StubTelemetryReader(TelemetryReader):
    def __init__(self, snap: TelemetrySnapshot) -> None:
        self.snap = snap

    def read(self, now_mono: float | None = None) -> TelemetrySnapshot:
        return self.snap

    def close(self) -> None:
        pass


class _StubSemaphoreReader(SemaphoreReader):
    def __init__(self, snap: SemaphoreSnapshot) -> None:
        self.snap = snap

    def read(self, now_mono: float | None = None, producer_confirmed_online: bool = False) -> SemaphoreSnapshot:
        return self.snap

    def close(self) -> None:
        pass


class _StubRouteReader(RouteReader):
    def __init__(self, snap: RouteSnapshot) -> None:
        self.snap = snap

    def read(self, now_mono: float | None = None) -> RouteSnapshot:
        return self.snap

    def close(self) -> None:
        pass


def _make_sem(
    lamp_id: int,
    x: float,
    z: float,
    heading: float,
    state: int,
    rem: float,
    slot_index: int = 0,
) -> SemaphoreItem:
    qw, qx, qy, qz = yaw_quat_from_heading_turns(heading)
    return SemaphoreItem(
        slot_index=slot_index,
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


def _make_tel(
    t: float,
    *,
    x: float = 0.0,
    z: float = 0.0,
    heading: float = 0.0,
    speed_kmh: float = 50.0,
    limit_kmh: float = 60.0,
    gear: int = 4,
) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=t,
        status=ChannelStatus.ONLINE,
        sdk_active=True,
        heartbeat_alive=True,
        game_running=True,
        speed_mps=speed_kmh / 3.6,
        speed_kmh=speed_kmh,
        gear=gear,
        gear_dashboard=gear,
        world_x=x,
        world_y=0.0,
        world_z=z,
        heading_turns=heading,
        speed_limit_mps=limit_kmh / 3.6,
        reason="ok",
    )


def _create_full_v22_fixture_db(
    db_path: Path,
    *,
    game_version: str = "1.62.4.2s",
    fingerprint: str = "fp_compat_test_01",
) -> None:
    """Create a complete valid Schema v2.2 SQLite DB with highway fork, traffic light map timing, and speed sign."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        _init_sqlite_schema(conn)
        cur = conn.cursor()
        # Straight Northbound route: (0,0) -> (0,-200) -> (0,-600)[fork entry] -> (20,-660)[right exit]
        nodes = [
            (1001, 0.0, 0.0, 0.0, 1.0, 0.0, 0, 2001),
            (1002, 0.0, 0.0, -200.0, 1.0, 0.0, 2001, 2002),
            (1003, 0.0, 0.0, -600.0, 1.0, 0.0, 2002, 3001),
            (1004, 25.0, 0.0, -660.0, 1.0, 0.0, 3001, 2003),
            (1005, 0.0, 0.0, -660.0, 1.0, 0.0, 3001, 2004),
            (1006, 60.0, 0.0, -760.0, 1.0, 0.0, 2003, 0),
        ]
        cur.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
            [(u64_to_i64(u), x, y, z, qw, qy, u64_to_i64(b), u64_to_i64(f)) for u, x, y, z, qw, qy, b, f in nodes],
        )
        roads = [
            (2001, 1001, 1002, 200.0, "hw2"),
            (2002, 1002, 1003, 400.0, "hw2"),
            (2003, 1004, 1006, 110.0, "hw_exit"),
            (2004, 1005, 1005, 100.0, "hw2"),
        ]
        cur.executemany(
            "INSERT INTO roads VALUES (?,?,?,?,?)",
            [(u64_to_i64(u), u64_to_i64(s), u64_to_i64(e), ln, lk) for u, s, e, ln, lk in roads],
        )
        road_attrs = [
            (2001, int(RoadClass.MOTORWAY), int(RoadClass.MOTORWAY), 2, 2, 0),
            (2002, int(RoadClass.MOTORWAY), int(RoadClass.MOTORWAY), 2, 2, 0),
            (2003, int(RoadClass.MOTORWAY), 0, 1, 0, 1 | 4 | 8),
            (2004, int(RoadClass.MOTORWAY), int(RoadClass.MOTORWAY), 2, 2, 0),
        ]
        cur.executemany(
            "INSERT INTO road_attrs (road_uid, right_class, left_class, right_lanes, left_lanes, flags) VALUES (?,?,?,?,?,?)",
            [(u64_to_i64(u), rc, lc, rl, ll, fl) for u, rc, lc, rl, ll, fl in road_attrs],
        )
        # Signalized prefab 3002 at z=-120 with map timing iv=[20,3,25,2] (for map-timing isolation test)
        sems_json = json.dumps(
            [{"id": 1, "x": 0.0, "z": -120.0, "type": 0, "iv": [20.0, 3.0, 25.0, 2.0], "prof": "tr_sem_prof.de"}]
        )
        cur.execute(
            "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (u64_to_i64(3002), 0.0, -120.0, 35.0, 1, 1, "city_cross", sems_json, "{}"),
        )
        # Highway fork prefab 3001 at z=-630 (no traffic light!)
        ee_json = json.dumps({"0->1": {"curve_len_m": 65.0, "semaphore_ids": []}, "0->2": {"curve_len_m": 60.0, "semaphore_ids": []}})
        cur.execute(
            "INSERT INTO prefabs (uid, x, z, radius_m, has_traffic_light, show_semaphores, model_token, semaphores_json, entry_exit_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (u64_to_i64(3001), 0.0, -630.0, 45.0, 0, 0, "hw_fork_r", "[]", ee_json),
        )
        arms_json = json.dumps(
            {
                "0": {
                    "in_lanes": 2,
                    "exits": {
                        "1": {"out_lanes": 1, "in_reach": 1, "lane_lat": 3.5, "chord_ang": 22.0, "tan_ang": 28.0, "len": 65.0},
                        "2": {"out_lanes": 2, "in_reach": 2, "lane_lat": -1.5, "chord_ang": 0.0, "tan_ang": 0.0, "len": 60.0},
                    },
                }
            }
        )
        cur.execute(
            "INSERT INTO prefab_attrs VALUES (?,?,?,?,?)",
            (u64_to_i64(3001), 8, 1, arms_json, "/prefab/fork_temp/hw2_exit_right.ppd"),
        )
        cur.execute(
            "INSERT INTO prefab_attrs VALUES (?,?,?,?,?)",
            (u64_to_i64(3002), 16, 1, "{}", "/prefab/cross/city_cross.ppd"),
        )
        cur.executemany(
            "INSERT INTO prefab_nodes VALUES (?,?,?)",
            [(u64_to_i64(1003), u64_to_i64(3001), 0), (u64_to_i64(1004), u64_to_i64(3001), 1), (u64_to_i64(1005), u64_to_i64(3001), 2)],
        )
        # Directional speed limit sign at z=-180 (limit 50 km/h facing Northbound traffic: fx=0, fz=-1)
        cur.execute(
            "INSERT INTO speed_signs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (u64_to_i64(4001), 4.0, 0.0, -180.0, 0.0, -1.0, 50, 50, 0, 1, "speed_limit", "sign_50"),
        )
        meta = {
            "schema_version": INDEX_SCHEMA_VERSION,
            "parser_version": PARSER_VERSION,
            "game_version": game_version,
            "map_fingerprint": fingerprint,
            "node_count": "6",
            "road_count": "4",
            "prefab_count": "1",
            "traffic_light_prefab_count": "1",
            "speed_sign_count": "1",
        }
        cur.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
        _create_sqlite_indexes(conn)
        conn.commit()
    finally:
        conn.close()


class TestMapCompatMode(unittest.TestCase):
    def tearDown(self) -> None:
        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if getattr(h, "_rhodes_managed", False):
                try:
                    root_logger.removeHandler(h)
                    h.close()
                except Exception:
                    pass

    def test_config_persistence_and_legacy_default_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            # Legacy v1.3.1 config without map_compat_mode -> defaults False, preserves other settings
            p.write_text(
                json.dumps(
                    {
                        "lead_time_sec": 6.5,
                        "active_voice_pack": "my_custom_pack",
                        "speed_assist_enabled": True,
                        "first_run_completed": True,
                    }
                ),
                encoding="utf-8",
            )
            cfg_old = AppConfig.load(p)
            self.assertFalse(cfg_old.map_compat_mode)
            self.assertEqual(cfg_old.lead_time_sec, 6.5)
            self.assertEqual(cfg_old.active_voice_pack, "my_custom_pack")
            self.assertTrue(cfg_old.speed_assist_enabled)

            # Persist compat mode True -> survives reload
            cfg_old.map_compat_mode = True
            cfg_old.save(p)
            cfg_reloaded = AppConfig.load(p)
            self.assertTrue(cfg_reloaded.map_compat_mode)
            self.assertEqual(cfg_reloaded.lead_time_sec, 6.5)
            self.assertEqual(cfg_reloaded.active_voice_pack, "my_custom_pack")

    def test_no_index_compat_mode_retains_sdk_features_and_silences_map_dependent_features(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = AppConfig(
                map_compat_mode=True,
                recording_enabled=False,
                speed_assist_enabled=True,
                road_limit_notice_enabled=True,
                road_limit_voice_enabled=True,
                overspeed_visual_enabled=True,
                highway_exit_enabled=True,
                greenwave_enabled=True,
                greenwave_use_map_timing=True,
                map_index_path=str(root / "missing_index.sqlite"),
                timing_cache_path=str(root / "timings.json"),
            )
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=0.0, z=0.0, speed_kmh=50.0, limit_kmh=80.0))
            sem_r = _StubSemaphoreReader(
                SemaphoreSnapshot(
                    timestamp_mono=1.0,
                    status=ChannelStatus.ONLINE,
                    items=[
                        _make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.GREEN, 16.0, slot_index=0),
                        _make_sem(2, 0.0, -350.0, 0.0, TrafficLightState.RED, 12.0, slot_index=1),
                    ],
                )
            )
            route_r = _StubRouteReader(
                RouteSnapshot(
                    timestamp_mono=1.0,
                    status=ChannelStatus.ONLINE,
                    nodes=[RouteNode(1001, 700.0, 35.0), RouteNode(1002, 500.0, 25.0)],
                    route_hash="r_compat_1",
                )
            )
            eng = CoreEngine(
                cfg,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            try:
                # 1. No auto-rebuild allowed in compat mode
                self.assertFalse(eng.map_index.is_loaded)
                self.assertEqual(eng.map_index.load_error, "compat_mode_pure_sdk")
                self.assertEqual(eng.needs_map_index_rebuild(), (False, "compat_mode_pure_sdk"))
                self.assertFalse(eng.maybe_auto_rebuild_map_index())
                self.assertFalse(eng.rebuild_map_index_async())

                # 2. Step driving frames: dual-line corridor preview + current-green Green Wave V2 + baseline speed limit
                fr = None
                for step_i in range(8):
                    t = 1.0 + step_i * 0.1
                    tel_r.snap = _make_tel(t, x=0.0, z=-step_i * 1.4, speed_kmh=50.0, limit_kmh=80.0)
                    sem_r.snap = SemaphoreSnapshot(
                        timestamp_mono=t,
                        status=ChannelStatus.ONLINE,
                        items=[
                            _make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.GREEN, 16.0 - step_i * 0.1, slot_index=0),
                            _make_sem(2, 0.0, -350.0, 0.0, TrafficLightState.RED, 12.0 - step_i * 0.1, slot_index=1),
                        ],
                    )
                    fr = eng.step_once(now_mono=t)
                assert fr is not None

                # Dual-line A/B preview works in Pure SDK corridor mode
                self.assertEqual(fr.preview.route_mode, "road_corridor")
                self.assertTrue(fr.preview.both_live_visible)
                self.assertEqual(fr.preview.current.mode_tag, "纯SDK兼容模式")
                self.assertEqual(fr.preview.next_intersection.mode_tag, "纯SDK兼容模式")

                # Current green window Green Wave works without static map timing!
                self.assertTrue(fr.green_wave.active)
                self.assertFalse(fr.preview.current.timing_snapshot.map_timing_available)  # type: ignore[union-attr]

                # Restricted: Highway exit & ahead lower speed limit are strictly silent
                self.assertFalse(fr.highway_exit.active)
                self.assertFalse(fr.highway_exit.hud_visible)
                self.assertFalse(fr.highway_exit.should_speak)
                self.assertEqual(fr.highway_exit.reject_reason, "compat_mode_pure_sdk")
                self.assertFalse(fr.speed_assist.ahead_active)
                self.assertFalse(fr.speed_assist.ahead_available_capability)
                self.assertEqual(fr.speed_assist.ahead_source, "unavailable")

                # 3. Current speed limit drop (80 -> 50) triggers entry notice & voice in Pure SDK mode
                tel_r.snap = _make_tel(2.0, x=0.0, z=-15.0, speed_kmh=50.0, limit_kmh=50.0)
                fr_drop = eng.step_once(now_mono=2.0)
                self.assertEqual(fr_drop.speed_assist.road_event_kind, "entry_drop")
                self.assertTrue(fr_drop.speed_assist.should_speak)
                self.assertEqual(fr_drop.speed_assist.voice_event, "speed_limit_current")
                self.assertEqual(fr_drop.speed_assist.voice_limit_kmh, 50)

                # 4. Overspeed visual reminder works silently (62 km/h in 50 km/h zone for >1.0s)
                fr_os = None
                for k in range(14):
                    t = 2.2 + k * 0.1
                    tel_r.snap = _make_tel(t, x=0.0, z=-20.0 - k * 1.7, speed_kmh=62.0, limit_kmh=50.0)
                    fr_os = eng.step_once(now_mono=t)
                assert fr_os is not None
                self.assertTrue(fr_os.speed_assist.overspeed_visual_active)
                self.assertFalse(fr_os.speed_assist.should_speak)

                # 5. Stop-at-red-light early green announcement works in Pure SDK mode
                #    First observe a real RED -> GREEN transition (live SDK learning, zero static map!),
                #    then hold stopped for >1.5s at red light and cross the 5.12s trigger threshold.
                tel_r.snap = _make_tel(4.0, x=0.0, z=-105.0, speed_kmh=0.0, limit_kmh=50.0, gear=1)
                sem_r.snap = SemaphoreSnapshot(
                    timestamp_mono=4.0,
                    status=ChannelStatus.ONLINE,
                    items=[_make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.RED, 0.3, slot_index=0)],
                )
                eng.step_once(now_mono=4.0)
                tel_r.snap = _make_tel(4.4, x=0.0, z=-105.0, speed_kmh=0.0, limit_kmh=50.0, gear=1)
                sem_r.snap = SemaphoreSnapshot(
                    timestamp_mono=4.4,
                    status=ChannelStatus.ONLINE,
                    items=[_make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.GREEN, 15.0, slot_index=0)],
                )
                eng.step_once(now_mono=4.4)
                # Next red phase: hold stopped > 1.5s and cross 5.12s threshold
                tel_r.snap = _make_tel(6.0, x=0.0, z=-105.0, speed_kmh=0.0, limit_kmh=50.0, gear=1)
                sem_r.snap = SemaphoreSnapshot(
                    timestamp_mono=6.0,
                    status=ChannelStatus.ONLINE,
                    items=[_make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.RED, 8.0, slot_index=0)],
                )
                eng.step_once(now_mono=6.0)
                tel_r.snap = _make_tel(7.8, x=0.0, z=-105.0, speed_kmh=0.0, limit_kmh=50.0, gear=1)
                sem_r.snap = SemaphoreSnapshot(
                    timestamp_mono=7.8,
                    status=ChannelStatus.ONLINE,
                    items=[_make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.RED, 6.2, slot_index=0)],
                )
                eng.step_once(now_mono=7.8)
                tel_r.snap = _make_tel(9.1, x=0.0, z=-105.0, speed_kmh=0.0, limit_kmh=50.0, gear=1)
                sem_r.snap = SemaphoreSnapshot(
                    timestamp_mono=9.1,
                    status=ChannelStatus.ONLINE,
                    items=[_make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.RED, 4.9, slot_index=0)],
                )
                fr_stop = eng.step_once(now_mono=9.1)
                self.assertTrue(fr_stop.decision.should_speak)

                # 6. Complex multi-phase conflict stays silent (no green wave, no false stop trigger)
                tel_r.snap = _make_tel(12.0, x=0.0, z=-250.0, speed_kmh=40.0, limit_kmh=60.0)
                sem_r.snap = SemaphoreSnapshot(
                    timestamp_mono=12.0,
                    status=ChannelStatus.ONLINE,
                    items=[
                        _make_sem(10, -2.0, -340.0, 0.0, TrafficLightState.RED, 15.0, slot_index=0),
                        _make_sem(11, 2.0, -340.0, 0.0, TrafficLightState.GREEN, 12.0, slot_index=1),
                    ],
                )
                fr_mp = eng.step_once(now_mono=12.0)
                self.assertTrue(fr_mp.preview.current.lane_uncertain)
                self.assertFalse(fr_mp.green_wave.active)
                self.assertFalse(fr_mp.decision.should_speak)
            finally:
                eng.stop()

    def test_existing_old_index_is_strictly_isolated_preserved_and_revalidated_on_switch_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "data" / "map_index_v2.sqlite"
            _create_full_v22_fixture_db(db_path, game_version="1.62.4.2s", fingerprint="fp_v22_match")
            orig_bytes = db_path.read_bytes()

            route_nodes = [
                RouteNode(1001, 760.0, 40.0),
                RouteNode(1002, 560.0, 30.0),
                RouteNode(1003, 160.0, 10.0),
                RouteNode(1004, 100.0, 6.0),
                RouteNode(1006, 0.0, 0.0),
            ]
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=0.0, z=-50.0, speed_kmh=80.0, limit_kmh=80.0))
            sem_r = _StubSemaphoreReader(
                SemaphoreSnapshot(
                    timestamp_mono=1.0,
                    status=ChannelStatus.ONLINE,
                    items=[_make_sem(1, 0.0, -120.0, 0.0, TrafficLightState.RED, 15.0, slot_index=0)],
                )
            )
            route_r = _StubRouteReader(
                RouteSnapshot(timestamp_mono=1.0, status=ChannelStatus.ONLINE, nodes=route_nodes, route_hash="r_hw")
            )

            # A. Start directly in Compat Mode with an existing valid SQLite DB on disk -> MUST stay completely isolated!
            cfg = AppConfig(
                map_compat_mode=True,
                recording_enabled=False,
                highway_exit_enabled=True,
                speed_assist_enabled=True,
                map_index_path=str(db_path),
                timing_cache_path=str(root / "timings.json"),
            )
            eng = CoreEngine(
                cfg,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            eng.detected_env = DetectedEts2Env(
                game_dir=root, game_version="1.62.4.2s", map_fingerprint="fp_v22_match"
            )
            try:
                self.assertFalse(eng.map_index.is_loaded)
                self.assertTrue(db_path.exists())
                fr_compat = eng.step_once(now_mono=1.0)
                self.assertEqual(fr_compat.preview.route_mode, "road_corridor")
                self.assertEqual(fr_compat.highway_exit.reject_reason, "compat_mode_pure_sdk")
                self.assertFalse(fr_compat.speed_assist.ahead_available_capability)
                # Static map timing from SQLite (iv=[20,3,25,2]) MUST NOT leak in compat mode!
                self.assertFalse(fr_compat.preview.current.timing_snapshot.map_timing_available)  # type: ignore[union-attr]

                # B. Switch back to Normal Mode -> validates preserved SQLite DB and reloads cleanly!
                loaded_ok, reason = eng.set_map_compat_mode(False)
                self.assertTrue(loaded_ok, reason)
                self.assertTrue(eng.map_index.is_loaded)
                self.assertTrue(eng.map_index.has_highway_topology)
                self.assertTrue(eng.map_index.has_speed_signs)

                # Confirm Normal Mode now uses the validated index (highway exit & ahead speed limit active!)
                fr_norm = None
                for i in range(6):
                    t = 2.0 + i * 0.1
                    tel_r.snap = _make_tel(t, x=0.0, z=-50.0 - i * 2.0, speed_kmh=80.0, limit_kmh=80.0)
                    fr_norm = eng.step_once(now_mono=t)
                assert fr_norm is not None
                self.assertEqual(fr_norm.preview.route_mode, "route_indexed")
                self.assertTrue(fr_norm.highway_exit.hud_visible or fr_norm.highway_exit.active)
                self.assertTrue(fr_norm.speed_assist.ahead_available_capability)

                # C. Switch Normal -> Compat -> preserves DB file intact, immediately isolates!
                eng.set_map_compat_mode(True)
                self.assertFalse(eng.map_index.is_loaded)
                self.assertEqual(db_path.read_bytes(), orig_bytes)
                fr_iso = eng.step_once(now_mono=3.0)
                self.assertFalse(fr_iso.highway_exit.hud_visible)
                self.assertFalse(fr_iso.highway_exit.active)
                self.assertFalse(fr_iso.speed_assist.ahead_available_capability)

                # D. Simulate Mod/DLC change (fingerprint mismatch) -> switching back to Normal MUST reject stale index!
                eng.detected_env = DetectedEts2Env(
                    game_dir=root, game_version="1.62.4.2s", map_fingerprint="fp_changed_by_promods"
                )
                loaded_stale, stale_reason = eng.set_map_compat_mode(False)
                self.assertFalse(loaded_stale)
                self.assertTrue(stale_reason.startswith("map_fingerprint_mismatch"))
                self.assertFalse(eng.map_index.is_loaded)
                self.assertTrue(db_path.exists())
            finally:
                eng.stop()

    def test_encrypted_mod_failure_and_wizard_settings_compat_switch_and_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            log_dir = root / "logs"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)

            # Build base + encrypted prefab.base.sii mod -> must fail with MapTopologyCompatibilityError
            with zipfile.ZipFile(gdir / "base_map.scs", "w") as zf:
                zf.writestr("map/europe/sec+0000+0000.base", b"X")
            with zipfile.ZipFile(gdir / "def.scs", "w") as zf:
                zf.writestr("def/world/prefab.base.sii", b"SiiNunit {}\n")
            mod_path = mod_dir / "promods_locked.scs"
            with zipfile.ZipFile(mod_path, "w") as zf:
                zf.writestr("def/world/prefab.base.sii", b"ENCRYPTED")
            raw = bytearray(mod_path.read_bytes())
            # Set PKWARE encryption bit on LFH and CDH
            i1 = raw.find(b"PK\x03\x04")
            struct.pack_into("<H", raw, i1 + 6, struct.unpack_from("<H", raw, i1 + 6)[0] | 0x0001)
            i2 = raw.find(b"PK\x01\x02")
            struct.pack_into("<H", raw, i2 + 8, struct.unpack_from("<H", raw, i2 + 8)[0] | 0x0001)
            mod_path.write_bytes(bytes(raw))

            db_path = root / "data" / "map_index_v2.sqlite"
            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[gdir / "base_map.scs", gdir / "def.scs", mod_path],
                active_mods=["local:promods_locked.scs"],
                map_fingerprint="fp_enc_ui",
            )
            st = MapIndexBuilder(db_path, diag_log_dir=log_dir).build_sync(env=env)
            self.assertEqual(st.state, "failed")
            self.assertFalse(db_path.exists())
            self.assertTrue((log_dir / "map_build_failure_latest.json").exists())

            # Test Wizard UI "使用兼容模式" + failure prompt + Settings UI toggle + Main Window badge
            cfg_path = root / "cfg.json"
            cfg = AppConfig(
                recording_enabled=False,
                first_run_completed=False,
                map_index_path=str(db_path),
                timing_cache_path=str(root / "t.json"),
            )
            orig_save = cfg.save
            cfg.save = lambda path=None: orig_save(cfg_path)  # type: ignore[method-assign]
            eng = CoreEngine(cfg, dry_run_audio=True, enable_recording=False, auto_detect_env=False)
            win = GreenLightWindow(eng, cfg, allow_first_run_wizard=False)
            try:
                self.assertEqual(win._mode_badge.cget("text"), "正常模式")
                wiz = FirstRunWizardDialog(win.root, eng, cfg, auto_build_map=False)
                win.root.update()
                self.assertEqual(wiz._compat_mode_btn.cget("text"), "使用兼容模式")
                self.assertEqual(wiz._export_diag_btn.cget("text"), "导出诊断报告")

                # Trigger build failure prompt -> user accepts switching to compat mode
                with patch("tkinter.messagebox.askyesno", return_value=True):
                    wiz._prompt_compat_mode_on_failure(st.error)
                win.root.update()
                self.assertTrue(cfg.map_compat_mode)
                self.assertTrue(AppConfig.load(cfg_path).map_compat_mode)
                wiz._finish(enter_driving_mode=False)
                win._refresh_mode_indicators()
                self.assertEqual(win._mode_badge.cget("text"), "纯SDK兼容模式")

                # Settings dialog reflects compat mode, disables rebuild btn, and toggles back cleanly
                dlg = VoiceAndMapSettingsDialog(
                    win.root, eng, cfg, win._set_footer, on_mode_changed=win._refresh_mode_indicators
                )
                win.root.update()
                self.assertTrue(dlg._compat_mode_var.get())
                self.assertEqual(str(dlg._rebuild_map_btn.cget("state")), "disabled")

                with patch("tkinter.messagebox.showwarning"):
                    dlg._compat_mode_var.set(False)
                    dlg._on_toggle_compat_mode()
                win.root.update()
                self.assertFalse(cfg.map_compat_mode)
                self.assertEqual(str(dlg._rebuild_map_btn.cget("state")), "normal")
                self.assertEqual(win._mode_badge.cget("text"), "正常模式")
                dlg.win.destroy()

                # Switch back to compat mode and verify v1.3.1 diagnostics bundle & selfcheck still work!
                eng.set_map_compat_mode(True)
                cfg.save()
                out_zip = root / "compat_diag.zip"
                ok, zpath, _ = export_diagnostics_bundle(out_zip, cfg=cfg, engine=eng, app_root=root, log_dir=log_dir)
                self.assertTrue(ok and zpath == out_zip)
                with zipfile.ZipFile(out_zip, "r") as zf:
                    summary = json.loads(zf.read("diagnostics_summary.json").decode("utf-8"))
                    self.assertEqual(summary["app_version"], __version__)
                    self.assertEqual(summary["runtime_mode"], "compat_pure_sdk")
                    self.assertFalse(summary["map_index"]["is_loaded"])
                    self.assertIn("logs/map_build_failure_latest.json", zf.namelist())

                sc_file = root / "selfcheck.txt"
                rc = cli.main(["--mode", "selfcheck", "--config", str(cfg_path), "--report-file", str(sc_file)])
                self.assertEqual(rc, 0)
                sc_txt = sc_file.read_text(encoding="utf-8")
                self.assertIn("地图兼容模式（纯 SDK", sc_txt)
            finally:
                win._on_close()


if __name__ == "__main__":
    unittest.main()
