"""Phase 3C comprehensive regression tests:
- Three user map modes (standard / smart_compat / pure_sdk) & legacy config upgrade
- Conservative default preservation & explicit first-use experimental notice acknowledgment
- Main UI runtime badge never mislabeling partial map mode as full map mode
- Developer diagnostics: truck actual position vs free-camera position (goto without F9 detection),
  sector ID/trust status, isolated sector count, per-feature availability & recovery status
- Diagnostics ZIP export Schema v2.3 & degradation metadata
- Audio lifecycle protection: sustained degradation never repeatedly clears audio queue (real WinMM)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight import __version__
from ets2_greenlight import cli
from ets2_greenlight.audio import VoiceAnnouncer
from ets2_greenlight.voice_pack import PcmClip
from ets2_greenlight.config import AppConfig
from ets2_greenlight.diagnostics import export_diagnostics_bundle
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    DetectedEts2Env,
    _create_sqlite_indexes,
    _init_sqlite_schema,
    u64_to_i64,
)
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.models import (
    ChannelStatus,
    DynamicDegradationSnapshot,
    RouteNode,
    RouteSnapshot,
    SemaphoreSnapshot,
    TelemetrySnapshot,
    TrafficLightState,
)
from ets2_greenlight.readers.camera_reader import CameraReader, CameraTruckPose
from ets2_greenlight.scs_map_parser import RoadClass
from ets2_greenlight.setup_wizard import FirstRunWizardDialog
from ets2_greenlight.ui import (
    GreenLightWindow,
    VoiceAndMapSettingsDialog,
    format_runtime_mode_badge,
)

from test_map_compat_mode import (
    _StubRouteReader,
    _StubSemaphoreReader,
    _StubTelemetryReader,
    _make_sem,
    _make_tel,
)


class _StubCameraReader(CameraReader):
    def __init__(self, pose: CameraTruckPose) -> None:
        self.pose = pose

    def read(self) -> CameraTruckPose:
        return self.pose

    def close(self) -> None:
        pass


def _make_silent_pcm(duration_sec: float = 0.45, label: str = "silent_3c") -> PcmClip:
    sr = 22050
    n_samples = int(sr * duration_sec)
    return PcmClip(
        clip_id=label,
        pack_id="test_pack",
        pcm_bytes=b"\x00\x00" * n_samples,
        sample_rate=sr,
        channels=1,
        sample_width=2,
        duration_ms=duration_sec * 1000.0,
        resolved_label=label,
        source_kind="test_silent",
    )


def _create_partial_v23_fixture_db(
    db_path: Path,
    *,
    game_version: str = "1.62.4.2s",
    fingerprint: str = "fp_p3c_beyond",
    unknown_override_risk: str = "cross_file_possible",
    untrusted_sectors: list[tuple[int, int, str]] | None = None,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        _init_sqlite_schema(conn)
        cur = conn.cursor()
        # Trusted Berlin corridor around x=10000, z=-10000 (sector sec+0002-0003)
        nodes = [
            (1001, 10000.0, 40.0, -10000.0, 1.0, 0.0, 0, 2001),
            (1002, 10000.0, 40.0, -10200.0, 1.0, 0.0, 2001, 2002),
            (1003, 10000.0, 40.0, -10600.0, 1.0, 0.0, 2002, 0),
        ]
        cur.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)",
            [(u64_to_i64(u), x, y, z, qw, qy, u64_to_i64(b), u64_to_i64(f)) for u, x, y, z, qw, qy, b, f in nodes],
        )
        roads = [
            (2001, 1001, 1002, 200.0, "hw2"),
            (2002, 1002, 1003, 400.0, "hw2"),
        ]
        cur.executemany(
            "INSERT INTO roads VALUES (?,?,?,?,?)",
            [(u64_to_i64(u), u64_to_i64(s), u64_to_i64(e), ln, lk) for u, s, e, ln, lk in roads],
        )
        cur.executemany(
            "INSERT INTO road_attrs VALUES (?,?,?,?,?,?,?)",
            [
                (u64_to_i64(2001), int(RoadClass.MOTORWAY), int(RoadClass.MOTORWAY), 2, 2, 0, 0),
                (u64_to_i64(2002), int(RoadClass.MOTORWAY), int(RoadClass.MOTORWAY), 2, 2, 0, 0),
            ],
        )
        # Untrusted Beyond sectors (including Greece/Albania sec+0009+0014)
        for sx, sz, rsn in (untrusted_sectors or [(9, 14, "encrypted_shadowed_sector"), (78, -5, "encrypted_new_sector")]):
            cur.execute(
                "INSERT INTO untrusted_sectors (sec_x, sec_z, fname, mod_name, reason) VALUES (?,?,?,?,?)",
                (sx, sz, f"sec{sx:+05d}{sz:+05d}.base", "local:Beyond_by_TerraMaps_1.scs", rsn),
            )
        meta = {
            "schema_version": INDEX_SCHEMA_VERSION,
            "parser_version": PARSER_VERSION,
            "game_version": game_version,
            "map_fingerprint": fingerprint,
            "index_mode": "partial_isolated",
            "unknown_override_risk": unknown_override_risk,
            "speed_sign_integrity": "complete",
            "node_count": "3",
            "road_count": "2",
            "prefab_count": "0",
            "traffic_light_prefab_count": "0",
            "speed_sign_count": "0",
            "integrity_summary_json": json.dumps(
                {
                    "index_mode": "partial_isolated",
                    "unknown_override_risk": unknown_override_risk,
                    "untrusted_sectors_count": len(untrusted_sectors or [(9, 14, "x"), (78, -5, "y")]),
                }
            ),
        }
        cur.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
        _create_sqlite_indexes(conn)
        conn.commit()
    finally:
        conn.close()


class TestPhase3CModesAndUI(unittest.TestCase):
    def tearDown(self) -> None:
        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if getattr(h, "_rhodes_managed", False):
                try:
                    root_logger.removeHandler(h)
                    h.close()
                except Exception:
                    pass

    def test_three_modes_config_persistence_and_legacy_upgrade(self) -> None:
        # Default preserves conservative standard mode
        cfg_def = AppConfig()
        self.assertEqual(cfg_def.map_runtime_mode, "standard")
        self.assertEqual(cfg_def.effective_map_runtime_mode, "standard")
        self.assertFalse(cfg_def.map_compat_mode)
        self.assertFalse(cfg_def.allow_partial_map_index)
        self.assertEqual(cfg_def.cross_file_policy, "conservative")
        self.assertFalse(cfg_def.smart_compat_notice_ack)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"

            # Legacy v1.3.1 config (no map_compat_mode / no map_runtime_mode) -> standard + conservative
            p.write_text(json.dumps({"lead_time_sec": 5.5, "speed_assist_enabled": True}), encoding="utf-8")
            c1 = AppConfig.load(p)
            self.assertEqual(c1.map_runtime_mode, "standard")
            self.assertFalse(c1.map_compat_mode)
            self.assertEqual(c1.cross_file_policy, "conservative")
            self.assertEqual(c1.lead_time_sec, 5.5)
            self.assertTrue(c1.speed_assist_enabled)

            # Legacy v1.3.2/v1.3.3 config with map_compat_mode=True -> pure_sdk
            p.write_text(json.dumps({"map_compat_mode": True, "lead_time_sec": 6.0}), encoding="utf-8")
            c2 = AppConfig.load(p)
            self.assertEqual(c2.map_runtime_mode, "pure_sdk")
            self.assertTrue(c2.map_compat_mode)
            self.assertEqual(c2.cross_file_policy, "conservative")

            # Legacy v1.3.2/v1.3.3 config with map_compat_mode=False -> standard
            p.write_text(json.dumps({"map_compat_mode": False}), encoding="utf-8")
            c3 = AppConfig.load(p)
            self.assertEqual(c3.map_runtime_mode, "standard")
            self.assertFalse(c3.map_compat_mode)

            # Smart compat persistence round-trip
            c3.map_runtime_mode = "smart_compat"
            c3.smart_compat_notice_ack = True
            c3.save(p)
            c4 = AppConfig.load(p)
            self.assertEqual(c4.map_runtime_mode, "smart_compat")
            self.assertFalse(c4.map_compat_mode)
            self.assertTrue(c4.allow_partial_map_index)
            self.assertEqual(c4.cross_file_policy, "cautious_partial")
            self.assertTrue(c4.smart_compat_notice_ack)

            # Highest-priority safety invariant: map_compat_mode=True ALWAYS overrides smart_compat!
            p.write_text(
                json.dumps({"map_runtime_mode": "smart_compat", "map_compat_mode": True}),
                encoding="utf-8",
            )
            c5 = AppConfig.load(p)
            self.assertEqual(c5.map_runtime_mode, "pure_sdk")
            self.assertEqual(c5.effective_map_runtime_mode, "pure_sdk")
            self.assertTrue(c5.map_compat_mode)
            self.assertEqual(c5.cross_file_policy, "conservative")

    def test_three_mode_switching_engine_and_cross_file_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "data" / "map_index_v2.sqlite"
            _create_partial_v23_fixture_db(db_path)
            orig_db_bytes = db_path.read_bytes()

            route_r = _StubRouteReader(
                RouteSnapshot(
                    timestamp_mono=1.0,
                    status=ChannelStatus.ONLINE,
                    nodes=[RouteNode(1001, 600.0, 30.0), RouteNode(1002, 400.0, 20.0), RouteNode(1003, 0.0, 0.0)],
                    route_hash="r_berlin",
                )
            )
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=10000.0, z=-10050.0, speed_kmh=80.0, limit_kmh=80.0))
            sem_r = _StubSemaphoreReader(SemaphoreSnapshot(timestamp_mono=1.0, status=ChannelStatus.ONLINE_EMPTY, items=[]))

            cfg = AppConfig(
                map_runtime_mode="standard",
                recording_enabled=False,
                map_index_path=str(db_path),
                timing_cache_path=str(root / "t.json"),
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
            eng.detected_env = DetectedEts2Env(game_dir=root, game_version="1.62.4.2s", map_fingerprint="fp_p3c_beyond")
            try:
                # 1. Standard mode with cross_file_possible index -> conservative degrade (NEVER auto-relaxed!)
                fr_std = eng.step_once(now_mono=1.0)
                self.assertEqual(fr_std.degradation.configured_mode, "standard")
                self.assertEqual(fr_std.degradation.cross_file_policy, "conservative")
                self.assertEqual(fr_std.degradation.overall_mode, "degraded_pure_sdk")
                self.assertTrue(fr_std.degradation.cross_file_risk_preserved)
                self.assertEqual(fr_std.degradation.isolated_sector_count, 2)

                # 2. Switch to smart_compat -> cautious_partial, NEVER claims full_map!
                ok, reason = eng.set_map_runtime_mode("smart_compat")
                self.assertTrue(ok, reason)
                self.assertEqual(cfg.effective_map_runtime_mode, "smart_compat")
                fr_smart = eng.step_once(now_mono=2.0)
                self.assertEqual(fr_smart.degradation.configured_mode, "smart_compat")
                self.assertEqual(fr_smart.degradation.cross_file_policy, "cautious_partial")
                self.assertEqual(fr_smart.degradation.overall_mode, "partial_map_cautious")
                self.assertNotEqual(fr_smart.degradation.overall_mode, "full_map")
                self.assertTrue(fr_smart.degradation.cross_file_risk_preserved)

                # Verify rebuild_map_index_async passes allow_partial=True in smart_compat
                with patch.object(eng.map_builder, "build_async", return_value=True) as m_build:
                    with patch("ets2_greenlight.engine.detect_ets2_environment", return_value=eng.detected_env):
                        eng.rebuild_map_index_async()
                    self.assertTrue(m_build.call_args.kwargs["allow_partial"])

                # 3. Switch to pure_sdk -> strict isolation, DB file untouched, rebuild blocked
                ok_p, _ = eng.set_map_runtime_mode("pure_sdk")
                self.assertTrue(ok_p)
                self.assertFalse(eng.map_index.is_loaded)
                self.assertEqual(db_path.read_bytes(), orig_db_bytes)
                self.assertFalse(eng.rebuild_map_index_async())
                fr_sdk = eng.step_once(now_mono=3.0)
                self.assertEqual(fr_sdk.degradation.overall_mode, "forced_pure_sdk")

                # 4. Switch back to standard -> restores conservative policy & allow_partial=False
                ok_b, _ = eng.set_map_runtime_mode("standard")
                self.assertTrue(ok_b)
                self.assertEqual(cfg.cross_file_policy, "conservative")
                fr_back = eng.step_once(now_mono=4.0)
                self.assertEqual(fr_back.degradation.overall_mode, "degraded_pure_sdk")
                with patch.object(eng.map_builder, "build_async", return_value=True) as m_build2:
                    with patch("ets2_greenlight.engine.detect_ets2_environment", return_value=eng.detected_env):
                        eng.rebuild_map_index_async()
                    self.assertFalse(m_build2.call_args.kwargs["allow_partial"])
            finally:
                eng.stop()

    def test_format_runtime_mode_badge_never_mislabels_partial_as_full(self) -> None:
        cfg_std = AppConfig(map_runtime_mode="standard")
        cfg_smart = AppConfig(map_runtime_mode="smart_compat")
        cfg_sdk = AppConfig(map_runtime_mode="pure_sdk")

        idx_complete = MapIndex(
            nodes={1: (0.0, 0.0)},
            meta={"index_mode": "complete", "unknown_override_risk": "none", "node_count": "1"},
        )
        idx_partial = MapIndex(
            nodes={1: (0.0, 0.0)},
            meta={"index_mode": "partial_isolated", "unknown_override_risk": "cross_file_possible", "node_count": "1"},
        )

        self.assertEqual(format_runtime_mode_badge(cfg_sdk, idx_complete, DynamicDegradationSnapshot(overall_mode="forced_pure_sdk"))[0], "纯SDK兼容模式")
        self.assertEqual(format_runtime_mode_badge(cfg_std, idx_complete, DynamicDegradationSnapshot(overall_mode="full_map", index_mode="complete", unknown_override_risk="none"))[0], "完整地图")

        # Partial cautious MUST NOT say 完整地图
        b_cautious = format_runtime_mode_badge(
            cfg_smart,
            idx_partial,
            DynamicDegradationSnapshot(overall_mode="partial_map_cautious", index_mode="partial_isolated", unknown_override_risk="cross_file_possible"),
        )[0]
        self.assertEqual(b_cautious, "部分地图(谨慎)")
        self.assertNotIn("完整", b_cautious)

        # Even if a bad/corrupted snapshot claimed full_map on a partial index, guard refuses 完整地图!
        b_guard = format_runtime_mode_badge(
            cfg_smart,
            idx_partial,
            DynamicDegradationSnapshot(overall_mode="full_map", index_mode="partial_isolated", unknown_override_risk="cross_file_possible"),
        )[0]
        self.assertEqual(b_guard, "部分地图(谨慎)")
        self.assertNotIn("完整", b_guard)

        self.assertEqual(format_runtime_mode_badge(cfg_smart, idx_partial, DynamicDegradationSnapshot(overall_mode="partial_degraded"))[0], "局部降级")
        self.assertEqual(format_runtime_mode_badge(cfg_smart, idx_partial, DynamicDegradationSnapshot(overall_mode="degraded_pure_sdk"))[0], "自动降级(纯SDK)")

    def test_camera_vs_truck_position_and_sector_diagnostics_ui(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "data" / "map_index_v2.sqlite"
            _create_partial_v23_fixture_db(db_path)

            tel_r = _StubTelemetryReader(_make_tel(1.0, x=10000.0, z=-10050.0, speed_kmh=0.0, limit_kmh=80.0))
            sem_r = _StubSemaphoreReader(SemaphoreSnapshot(timestamp_mono=1.0, status=ChannelStatus.ONLINE_EMPTY, items=[]))
            route_r = _StubRouteReader(RouteSnapshot(timestamp_mono=1.0, status=ChannelStatus.ONLINE_EMPTY, nodes=[]))
            # Camera initially follows truck at Berlin (10005, 45, -10045)
            cam_r = _StubCameraReader(
                CameraTruckPose(
                    available=True,
                    truck_x=10000.0,
                    truck_y=40.0,
                    truck_z=-10050.0,
                    cam_world_x=10005.0,
                    cam_world_y=45.0,
                    cam_world_z=-10045.0,
                    reason="ok",
                )
            )

            cfg = AppConfig(
                map_runtime_mode="smart_compat",
                smart_compat_notice_ack=True,
                recording_enabled=False,
                map_index_path=str(db_path),
                timing_cache_path=str(root / "t.json"),
            )
            eng = CoreEngine(
                cfg,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                camera_reader=cam_r,
                dry_run_audio=True,
                enable_recording=False,
                auto_detect_env=False,
            )
            win = GreenLightWindow(eng, cfg, allow_first_run_wizard=False)
            try:
                win._toggle_diag()

                # A. Truck & camera both at Berlin (trusted sector sec+0002-0003)
                fr_a = eng.step_once(now_mono=1.0)
                self.assertEqual(fr_a.degradation.truck_sector_id, "sec+0002-0003")
                self.assertTrue(fr_a.degradation.truck_sector_trusted)
                self.assertFalse(fr_a.degradation.free_cam_detached)
                self.assertEqual(fr_a.degradation.overall_mode, "partial_map_cautious")

                # B. Console `goto` moves free camera to Greece/Albania sec+0009+0014 WITHOUT F9 truck teleport!
                cam_r.pose = CameraTruckPose(
                    available=True,
                    truck_x=10000.0,
                    truck_y=40.0,
                    truck_z=-10050.0,
                    cam_world_x=38000.0,
                    cam_world_y=80.0,
                    cam_world_z=58000.0,
                    reason="ok",
                )
                fr_b = eng.step_once(now_mono=2.0)
                self.assertEqual(fr_b.degradation.truck_sector_id, "sec+0002-0003")
                self.assertTrue(fr_b.degradation.truck_sector_trusted)
                self.assertEqual(fr_b.degradation.camera_sector_id, "sec+0009+0014")
                self.assertTrue(fr_b.degradation.free_cam_detached)
                self.assertGreater(fr_b.degradation.camera_truck_distance_m or 0.0, 70000.0)
                # Must NOT falsely degrade while truck is still in Berlin!
                self.assertEqual(fr_b.degradation.overall_mode, "partial_map_cautious")

                win._render_frame(fr_b)
                win.root.update()
                diag_txt_b = win._diag_text.get("1.0", "end")
                self.assertIn("sec+0002-0003", diag_txt_b)
                self.assertIn("可信扇区", diag_txt_b)
                self.assertIn("sec+0009+0014", diag_txt_b)
                self.assertIn("摄像机已脱离车辆", diag_txt_b)
                self.assertEqual(win._mode_badge.cget("text"), "部分地图(谨慎)")

                # C. User presses F9: truck actually teleports into untrusted sec+0009+0014!
                tel_tp = _make_tel(3.0, x=38000.0, z=58000.0, speed_kmh=0.0, limit_kmh=80.0)
                tel_tp.teleport_or_reload = True
                tel_r.snap = tel_tp
                fr_c = eng.step_once(now_mono=3.0)
                self.assertEqual(fr_c.degradation.truck_sector_id, "sec+0009+0014")
                self.assertFalse(fr_c.degradation.truck_sector_trusted)
                self.assertTrue(fr_c.degradation.in_untrusted_sector)
                self.assertFalse(fr_c.degradation.free_cam_detached)
                self.assertEqual(fr_c.degradation.overall_mode, "degraded_pure_sdk")

                win._render_frame(fr_c)
                win.root.update()
                diag_txt_c = win._diag_text.get("1.0", "end")
                self.assertIn("不可信隔离", diag_txt_c)
                self.assertIn("隔离扇区数=2", diag_txt_c)
                self.assertEqual(win._mode_badge.cget("text"), "自动降级(纯SDK)")
            finally:
                win._on_close()

    def test_wizard_settings_first_use_notice_failure_choice_and_diag_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "cfg.json"
            db_path = root / "data" / "map_index_v2.sqlite"
            _create_partial_v23_fixture_db(db_path)

            cfg = AppConfig(
                map_runtime_mode="standard",
                smart_compat_notice_ack=False,
                recording_enabled=False,
                map_index_path=str(db_path),
                timing_cache_path=str(root / "t.json"),
            )
            orig_save = cfg.save
            cfg.save = lambda path=None: orig_save(cfg_path)  # type: ignore[method-assign]
            eng = CoreEngine(cfg, dry_run_audio=True, enable_recording=False, auto_detect_env=False)
            eng.detected_env = DetectedEts2Env(game_dir=root, game_version="1.62.4.2s", map_fingerprint="fp_p3c_beyond")
            win = GreenLightWindow(eng, cfg, allow_first_run_wizard=False)
            try:
                dlg = VoiceAndMapSettingsDialog(
                    win.root, eng, cfg, win._set_footer, on_mode_changed=win._refresh_mode_indicators
                )
                win.root.update()

                # 1. Declining first-use risk notice aborts switch to smart_compat
                with patch("tkinter.messagebox.askyesno", return_value=False) as m_ask:
                    dlg._map_mode_var.set("smart_compat")
                    dlg._on_select_map_mode()
                self.assertEqual(m_ask.call_count, 1)
                self.assertEqual(cfg.effective_map_runtime_mode, "standard")
                self.assertFalse(cfg.smart_compat_notice_ack)

                # 2. Accepting first-use risk notice enables smart_compat and persists ack
                with patch("tkinter.messagebox.askyesno", return_value=True) as m_ask2:
                    dlg._map_mode_var.set("smart_compat")
                    dlg._on_select_map_mode()
                self.assertEqual(m_ask2.call_count, 1)
                self.assertEqual(cfg.effective_map_runtime_mode, "smart_compat")
                self.assertTrue(cfg.smart_compat_notice_ack)
                reloaded = AppConfig.load(cfg_path)
                self.assertEqual(reloaded.map_runtime_mode, "smart_compat")
                self.assertTrue(reloaded.smart_compat_notice_ack)

                # 3. Switching away and back does NOT re-prompt first-use notice
                with patch("tkinter.messagebox.showinfo"):
                    dlg._map_mode_var.set("pure_sdk")
                    dlg._on_select_map_mode()
                self.assertEqual(cfg.effective_map_runtime_mode, "pure_sdk")
                with patch("tkinter.messagebox.askyesno", return_value=False) as m_ask3:
                    dlg._map_mode_var.set("smart_compat")
                    dlg._on_select_map_mode()
                self.assertEqual(m_ask3.call_count, 0)
                self.assertEqual(cfg.effective_map_runtime_mode, "smart_compat")

                # 4. Diagnostics bundle exports Phase 3C mode, policy, integrity & degradation snapshot
                eng.step_once(now_mono=1.0)
                out_zip = root / "p3c_diag.zip"
                ok, zpath, _ = export_diagnostics_bundle(out_zip, cfg=cfg, engine=eng, app_root=root, log_dir=root / "logs")
                self.assertTrue(ok and zpath == out_zip)
                with zipfile.ZipFile(out_zip, "r") as zf:
                    summary = json.loads(zf.read("diagnostics_summary.json").decode("utf-8"))
                    self.assertEqual(summary["app_version"], __version__)
                    self.assertEqual(summary["map_runtime_mode"], "smart_compat")
                    self.assertEqual(summary["cross_file_policy"], "cautious_partial")
                    self.assertEqual(summary["map_index"]["index_mode"], "partial_isolated")
                    self.assertEqual(summary["map_index"]["isolated_sector_count"], 2)
                    self.assertIn("runtime_degradation", summary)

                # 5. CLI selfcheck reports Smart Compat mode accurately
                sc_file = root / "sc_smart.txt"
                rc = cli.main(["--mode", "selfcheck", "--config", str(cfg_path), "--report-file", str(sc_file)])
                self.assertEqual(rc, 0)
                sc_txt = sc_file.read_text(encoding="utf-8")
                self.assertIn("智能兼容模式（实验性", sc_txt)

                # 6. Wizard build failure prompt routes cleanly to pure_sdk when chosen
                dlg.win.destroy()
                eng.set_map_runtime_mode("standard")
                wiz = FirstRunWizardDialog(win.root, eng, cfg, auto_build_map=False)
                win.root.update()
                with patch("ets2_greenlight.setup_wizard.prompt_map_failure_mode_choice", return_value="pure_sdk"):
                    wiz._prompt_mode_choice_on_failure("encrypted_mod_test")
                self.assertEqual(cfg.effective_map_runtime_mode, "pure_sdk")
                wiz._cancel_timers_and_destroy()
            finally:
                win._on_close()

    def test_sustained_degradation_never_repeatedly_clears_audio_queue_real_winmm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "data" / "map_index_v2.sqlite"
            _create_partial_v23_fixture_db(db_path)

            # Truck inside untrusted sector sec+0009+0014 with an active route + valid SDK traffic light
            tel_r = _StubTelemetryReader(_make_tel(1.0, x=38000.0, z=58000.0, speed_kmh=50.0, limit_kmh=80.0))
            sem_r = _StubSemaphoreReader(
                SemaphoreSnapshot(
                    timestamp_mono=1.0,
                    status=ChannelStatus.ONLINE,
                    items=[_make_sem(1, 38000.0, 57920.0, 0.0, TrafficLightState.GREEN, 12.0, slot_index=0)],
                )
            )
            route_r = _StubRouteReader(
                RouteSnapshot(
                    timestamp_mono=1.0,
                    status=ChannelStatus.ONLINE,
                    nodes=[RouteNode(1001, 600.0, 30.0), RouteNode(1002, 400.0, 20.0), RouteNode(1003, 0.0, 0.0)],
                    route_hash="r_untrusted_active",
                )
            )

            cfg = AppConfig(
                map_runtime_mode="smart_compat",
                smart_compat_notice_ack=True,
                speed_assist_enabled=True,
                road_limit_notice_enabled=True,
                road_limit_voice_enabled=True,
                greenwave_enabled=True,
                greenwave_voice_enabled=True,
                highway_exit_enabled=True,
                recording_enabled=False,
                map_index_path=str(db_path),
                timing_cache_path=str(root / "t.json"),
            )
            ann = VoiceAnnouncer(root / "dummy.wav", dry_run=False)
            eng = CoreEngine(
                cfg,
                telemetry_reader=tel_r,
                semaphore_reader=sem_r,
                route_reader=route_r,
                announcer=ann,
                dry_run_audio=False,
                enable_recording=False,
                auto_detect_env=False,
            )
            ann.start()
            try:
                # Stabilize inside untrusted sector (first frame triggers degradation edge, subsequent 30 frames must NEVER spam cancels!)
                fr0 = eng.step_once(now_mono=1.0)
                self.assertEqual(fr0.degradation.overall_mode, "degraded_pure_sdk")

                # Start a real WinMM playback (simulating SDK current speed limit or greenwave cue)
                clip = _make_silent_pcm(0.45, "sdk_current_limit_60")
                done_results = []
                queued = ann.trigger_async(
                    request_mono=1.1,
                    clip=clip,
                    priority=6,
                    tag="speed_assist",
                    on_done=lambda r: done_results.append(r),
                )
                self.assertTrue(queued)

                # Drive 30 consecutive frames inside the untrusted sector while audio is actively playing
                cancel_spy = 0
                orig_cancel_tag = ann.cancel_by_tag
                orig_cancel_pend = ann.cancel_pending

                def _spy_tag(*a, **kw):
                    nonlocal cancel_spy
                    cancel_spy += 1
                    return orig_cancel_tag(*a, **kw)

                def _spy_pend(*a, **kw):
                    nonlocal cancel_spy
                    cancel_spy += 1
                    return orig_cancel_pend(*a, **kw)

                with patch.object(ann, "cancel_by_tag", side_effect=_spy_tag), patch.object(
                    ann, "cancel_pending", side_effect=_spy_pend
                ):
                    for i in range(1, 31):
                        t = 1.1 + i * 0.02
                        tel_r.snap = _make_tel(t, x=38000.0, z=58000.0 - i * 0.3, speed_kmh=50.0, limit_kmh=80.0)
                        eng.step_once(now_mono=t)
                        time.sleep(0.015)

                # Wait for clip completion
                deadline = time.monotonic() + 2.0
                while not done_results and time.monotonic() < deadline:
                    time.sleep(0.02)

                self.assertEqual(cancel_spy, 0, "Sustained degradation must NOT repeatedly cancel audio on every frame!")
                self.assertEqual(len(done_results), 1)
                self.assertTrue(done_results[0].played)
                self.assertFalse(done_results[0].preempted)
                self.assertEqual(done_results[0].reason, "ok")
            finally:
                eng.stop()


if __name__ == "__main__":
    unittest.main()
