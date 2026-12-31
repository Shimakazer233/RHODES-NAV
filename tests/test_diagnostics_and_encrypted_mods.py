"""Tests for v1.3.1-beta diagnostics, rotating logging, redaction, fault isolation, and encrypted Mod handling."""

from __future__ import annotations

import json
import logging
import os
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
from ets2_greenlight.diagnostics import (
    export_diagnostics_bundle,
    sanitize_data,
    sanitize_text,
    setup_app_logging,
)
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.map_builder import DetectedEts2Env, MapIndexBuilder
from ets2_greenlight.scs_archive import (
    EncryptedArchiveError,
    LayeredScsFs,
    MapTopologyCompatibilityError,
    ScsArchive,
)
from ets2_greenlight.setup_wizard import FirstRunWizardDialog
from ets2_greenlight.ui import GreenLightWindow


def _make_minimal_v907_sector(node_uid: int = 10001) -> bytes:
    """Build a valid ETS2 v907 .base binary with 0 items and 1 node."""
    buf = bytearray()
    buf += struct.pack("<IQI", 907, 0, 0)  # version, gameId, pad
    buf += struct.pack("<I", 0)  # item_count = 0
    buf += struct.pack("<I", 1)  # node_count = 1
    buf += struct.pack("<QiiiffffQQI", node_uid, 2560, 0, -5120, 1.0, 0.0, 0.0, 0.0, 0, 0, 0)
    buf += struct.pack("<I", 0)  # visibleAreaChildUids count = 0
    return bytes(buf)


def _create_zip_with_encrypted_entries(
    zip_path: Path,
    entries: dict[str, bytes],
    encrypted_names: set[str],
) -> Path:
    """Create a standard ZIP archive and set PKWARE encryption bit (flag_bits |= 0x1) on chosen entries."""
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)

    if not encrypted_names:
        return zip_path

    raw = bytearray(zip_path.read_bytes())
    target_bytes = {n.replace("\\", "/").encode("utf-8") for n in encrypted_names}

    # Patch Local File Headers (PK\x03\x04)
    pos = 0
    while True:
        idx = raw.find(b"PK\x03\x04", pos)
        if idx < 0 or idx + 30 > len(raw):
            break
        fname_len, extra_len = struct.unpack_from("<HH", raw, idx + 26)
        fname = bytes(raw[idx + 30 : idx + 30 + fname_len])
        if fname in target_bytes:
            flags = struct.unpack_from("<H", raw, idx + 6)[0]
            struct.pack_into("<H", raw, idx + 6, flags | 0x0001)
        pos = idx + 30 + fname_len + extra_len

    # Patch Central Directory File Headers (PK\x01\x02)
    pos = 0
    while True:
        idx = raw.find(b"PK\x01\x02", pos)
        if idx < 0 or idx + 46 > len(raw):
            break
        fname_len, extra_len, comment_len = struct.unpack_from("<HHH", raw, idx + 28)
        fname = bytes(raw[idx + 46 : idx + 46 + fname_len])
        if fname in target_bytes:
            flags = struct.unpack_from("<H", raw, idx + 8)[0]
            struct.pack_into("<H", raw, idx + 8, flags | 0x0001)
        pos = idx + 46 + fname_len + extra_len + comment_len

    zip_path.write_bytes(bytes(raw))
    return zip_path


def _create_base_ets2_archives(game_dir: Path) -> tuple[Path, Path]:
    """Create minimal valid base_map.scs and def.scs ZIP-format archives for MapIndexBuilder tests."""
    base_map = game_dir / "base_map.scs"
    def_scs = game_dir / "def.scs"

    _create_zip_with_encrypted_entries(
        base_map,
        {
            "map/europe/sec+0000+0000.base": _make_minimal_v907_sector(10001),
        },
        set(),
    )
    _create_zip_with_encrypted_entries(
        def_scs,
        {
            "def/world/prefab.sii": b'SiiNunit {\nprefab_model : prefab.cross_01 {\n  prefab_desc: "/prefab/cross/cross_01.ppd"\n}\n}\n',
            "def/world/road_look.sii": b"SiiNunit {}\n",
            "def/world/sign.sii": b'SiiNunit {\nsign_model : sign.spd50 {\n  sign_name: "speed50"\n  traffic_rule: traffic_rule.limit_50\n}\n}\n',
            "def/world/traffic_rules.sii": b'SiiNunit {\ntraffic_rule_data : traffic_rule.limit_50 {\n  rule: "speed_limit"\n  num_params[]: 50\n}\n}\n',
            "def/country/germany.sui": b"country_data : country.data.germany {\n  country_id: 1\n}\n",
            "def/country/germany/speed_limits.sii": (
                b"SiiNunit {\n"
                b"country_speed_limit : .speed_limit.truck {\n"
                b"  vehicle_speed_class: truck\n"
                b"  lane_speed_class[]: local_road\n"
                b"  limit[]: 60\n"
                b"  urban_limit[]: 50\n"
                b"  lane_speed_class[]: motorway\n"
                b"  limit[]: 80\n"
                b"}\n"
                b"}\n"
            ),
        },
        set(),
    )
    return (base_map, def_scs)


class TestDiagnosticsAndEncryptedMods(unittest.TestCase):
    def tearDown(self) -> None:
        # Detach any test file handlers so TemporaryDirectory cleans up cleanly on Windows
        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if getattr(h, "_rhodes_managed", False):
                try:
                    root_logger.removeHandler(h)
                    h.close()
                except Exception:
                    pass

    def test_version_is_current_release(self) -> None:
        self.assertEqual(__version__, "1.3.3-beta")

    def test_rotating_persistent_log_with_traceback_redaction_and_headless_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td) / "logs"
            with patch.object(sys, "stderr", None):
                log_path = setup_app_logging(
                    verbose=True,
                    log_dir=log_dir,
                    max_bytes=1200,
                    backup_count=3,
                    install_hooks=False,
                )
            self.assertIsNotNone(log_path)
            assert log_path is not None

            test_logger = logging.getLogger("ets2_greenlight.test_diag")
            try:
                _ = 1 / 0
            except ZeroDivisionError:
                test_logger.exception(
                    "Failure near C:\\Users\\SecretDriver99\\Documents\\ETS2 profile Set profile finished: 'MyRealName' 76561198012345678"
                )
            # Trigger rotation (at least 1 rollover) while keeping the initial exception within backup_count=3
            for i in range(18):
                test_logger.info("Padding log line #%02d from C:\\Users\\SecretDriver99\\Desktop\\test", i)

            # Flush and detach handlers before TemporaryDirectory cleanup on Windows
            root_logger = logging.getLogger()
            for h in list(root_logger.handlers):
                if getattr(h, "_rhodes_managed", False):
                    h.flush()
                    root_logger.removeHandler(h)
                    h.close()

            self.assertTrue(log_path.exists())
            rotated = log_dir / "app.log.1"
            self.assertTrue(rotated.exists(), "Expected rotating log backup app.log.1")

            combined = "\n".join(
                p.read_text(encoding="utf-8")
                for p in sorted(log_dir.glob("app.log*"))
            )
            self.assertIn("ZeroDivisionError", combined)
            self.assertIn("Traceback (most recent call last)", combined)
            self.assertNotIn("SecretDriver99", combined)
            self.assertNotIn("MyRealName", combined)
            self.assertNotIn("76561198012345678", combined)
            self.assertIn("<USER_HOME>", combined)
            self.assertIn("<PROFILE>", combined)
            self.assertIn("<STEAM_ID>", combined)

    def test_diagnostic_fault_isolation_never_crashes_app(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Point log_dir to a file path (cannot mkdir as directory) -> setup_app_logging must not raise
            blocker = root / "not_a_dir"
            blocker.write_text("file", encoding="utf-8")
            res_log = setup_app_logging(log_dir=blocker, install_hooks=False)
            self.assertIsNone(res_log)

            # MapIndexBuilder failure with unwritable diagnostic dir must still return clean failed status
            db_path = root / "data" / "map.sqlite"
            builder = MapIndexBuilder(db_path, diag_log_dir=blocker)
            empty_env = DetectedEts2Env(game_dir=None, archives=[])
            st = builder.build_sync(env=empty_env)
            self.assertEqual(st.state, "failed")
            self.assertEqual(st.error, "game_dir_or_archives_not_found")
            self.assertEqual(st.failure_report_path, "")

            # Exporting to an impossible path returns (False, None, msg) without raising
            ok, out_p, msg = export_diagnostics_bundle(blocker / "child.zip", app_root=root, log_dir=blocker)
            self.assertFalse(ok)
            self.assertIsNone(out_p)
            self.assertIn("失败", msg)

    def test_map_build_failure_report_captures_stage_locale_encoding_permissions_and_redacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            docs_dir = root / "docs"
            log_dir = root / "logs"
            gdir.mkdir()
            docs_dir.mkdir()
            # Create empty def.scs and base_map.scs without any map/europe/*.base -> triggers no_base_sectors_found
            _create_zip_with_encrypted_entries(gdir / "base_map.scs", {"readme.txt": b"empty"}, set())
            _create_zip_with_encrypted_entries(gdir / "def.scs", {"def/world/road_look.sii": b"SiiNunit {}\n"}, set())

            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=docs_dir,
                game_version="1.62.4.2s",
                active_profile="PrivateTruckerProfile",
                archives=[gdir / "base_map.scs", gdir / "def.scs"],
                map_fingerprint="fp_empty_test",
            )
            db_path = root / "data" / "map_index_v2.sqlite"
            builder = MapIndexBuilder(db_path, diag_log_dir=log_dir)
            st = builder.build_sync(env=env)

            self.assertEqual(st.state, "failed")
            self.assertIn("no_base_sectors_found_in_map/europe", st.error)
            self.assertTrue(st.failure_report_path)

            rep_path = log_dir / "map_build_failure_latest.json"
            self.assertTrue(rep_path.exists())
            raw_text = rep_path.read_text(encoding="utf-8")
            self.assertNotIn("PrivateTruckerProfile", raw_text)
            cur_user = os.environ.get("USERNAME", "")
            if len(cur_user) >= 3:
                self.assertNotIn(cur_user, raw_text)

            rep = json.loads(raw_text)
            self.assertEqual(rep["app_version"], __version__)
            self.assertEqual(rep["failure"]["stage_code"], "enumerate_sectors")
            self.assertEqual(rep["failure"]["error_type"], "RuntimeError")
            self.assertIn("Traceback (most recent call last)", rep["failure"]["traceback"])
            self.assertIn("locale_and_encoding", rep["environment"])
            self.assertIn("preferred_encoding", rep["environment"]["locale_and_encoding"])
            self.assertIn("default_encoding", rep["environment"]["locale_and_encoding"])
            self.assertIn("permissions", rep["environment"])
            self.assertIn("data_dir", rep["environment"]["permissions"])
            self.assertTrue(rep["environment"]["permissions"]["data_dir"]["can_write_probe"])
            self.assertIn("game_dir", rep["environment"]["permissions"])
            self.assertIsNone(rep["environment"]["permissions"]["game_dir"]["can_write_probe"])  # read-only check!

    def test_encrypted_unrelated_mod_is_isolated_and_build_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            log_dir = root / "logs"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)
            base_map, def_scs = _create_base_ets2_archives(gdir)

            # Encrypted truck mod touching ONLY def/vehicle/... (unrelated to map topology)
            truck_mod = _create_zip_with_encrypted_entries(
                mod_dir / "locked_truck_v8.scs",
                {"def/vehicle/truck/scania/sound.sii": b"SECRET_SOUND_DEF"},
                {"def/vehicle/truck/scania/sound.sii"},
            )
            with ScsArchive(truck_mod) as arc:
                self.assertTrue(arc.has_encrypted_entries)
                with self.assertRaises(EncryptedArchiveError):
                    arc.read_bytes("def/vehicle/truck/scania/sound.sii")

            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, truck_mod],
                active_mods=["local:locked_truck_v8.scs"],
                map_fingerprint="fp_enc_unrelated",
            )
            db_path = root / "data" / "map_index_v2.sqlite"
            st = MapIndexBuilder(db_path, diag_log_dir=log_dir).build_sync(env=env)
            self.assertEqual(st.state, "ready")
            self.assertEqual(st.node_count, 1)
            self.assertTrue(db_path.exists())

    def test_encrypted_auxiliary_mod_evaluates_safe_fallback_to_lower_priority_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            log_dir = root / "logs"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)
            base_map, def_scs = _create_base_ets2_archives(gdir)

            # Encrypted mod overriding auxiliary speed_limits.sii & sign.sii (non-topology)
            aux_mod = _create_zip_with_encrypted_entries(
                mod_dir / "locked_traffic_pack.scs",
                {
                    "def/country/germany/speed_limits.sii": b"ENCRYPTED_SPEED_LIMITS",
                    "def/world/sign.sii": b"ENCRYPTED_SIGNS",
                },
                {"def/country/germany/speed_limits.sii", "def/world/sign.sii"},
            )

            # Verify LayeredScsFs isolates & safely falls back to def.scs without decrypting
            with LayeredScsFs([base_map, def_scs, aux_mod]) as fs:
                raw_lim = fs.read_bytes("def/country/germany/speed_limits.sii", topology_critical=False)
                self.assertIsNotNone(raw_lim)
                self.assertIn(b"limit[]: 80", raw_lim or b"")
                self.assertEqual(len(fs.issues), 1)
                iss = fs.issues[0]
                self.assertEqual(iss.mod_name, "local:locked_traffic_pack.scs")
                self.assertEqual(iss.inner_path, "def/country/germany/speed_limits.sii")
                self.assertTrue(iss.is_encrypted)
                self.assertTrue(iss.lower_priority_readable_exists)
                self.assertEqual(iss.lower_priority_archive, "def.scs")
                self.assertTrue(iss.fallback_safe)
                self.assertTrue(iss.fallback_used)
                self.assertEqual(iss.topology_impact, "fallback_safe")

            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, aux_mod],
                active_mods=["local:locked_traffic_pack.scs"],
                map_fingerprint="fp_enc_aux_fallback",
            )
            db_path = root / "data" / "map_index_v2.sqlite"
            st = MapIndexBuilder(db_path, diag_log_dir=log_dir).build_sync(env=env)
            self.assertEqual(st.state, "ready")
            self.assertTrue(any("locked_traffic_pack.scs" in w and "def.scs" in w for w in st.warnings))

            # Verify fallback country truck speed limits actually loaded into SQLite from def.scs
            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute(
                    "SELECT truck_local_limit, truck_motorway_limit FROM country_speed_limits WHERE country_id=1"
                ).fetchone()
                self.assertEqual(row, (60, 80))
            finally:
                conn.close()

    def test_encrypted_topology_sector_refuses_unsafe_fallback_and_prohibits_wrong_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            mod_dir = root / "docs" / "mod"
            log_dir = root / "logs"
            gdir.mkdir(parents=True)
            mod_dir.mkdir(parents=True)
            base_map, def_scs = _create_base_ets2_archives(gdir)

            # Encrypted map mod overriding map/europe/sec+0000+0000.base (which ALSO exists in base_map.scs!)
            # Falling back to vanilla base_map.scs would create a WRONG topology index -> MUST REFUSE!
            locked_map_mod = _create_zip_with_encrypted_entries(
                mod_dir / "locked_map_overhaul.scs",
                {"map/europe/sec+0000+0000.base": b"ENCRYPTED_SECTOR_DATA"},
                {"map/europe/sec+0000+0000.base"},
            )

            env = DetectedEts2Env(
                game_dir=gdir,
                docs_dir=root / "docs",
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, locked_map_mod],
                active_mods=["local:locked_map_overhaul.scs"],
                map_fingerprint="fp_enc_sector_conflict",
            )
            db_path = root / "data" / "map_index_v2.sqlite"
            st = MapIndexBuilder(db_path, diag_log_dir=log_dir).build_sync(env=env)

            self.assertEqual(st.state, "failed")
            self.assertIn("兼容性风险", st.stage)
            self.assertIn("local:locked_map_overhaul.scs", st.error)
            self.assertIn("map/europe/sec+0000+0000.base", st.error)
            self.assertIn("禁止静默生成错误索引", st.error)
            # Crucially: NO wrong SQLite index or leftover .tmp was produced!
            self.assertFalse(db_path.exists())
            self.assertFalse(db_path.with_suffix(".sqlite.tmp").exists())

            rep = json.loads((log_dir / "map_build_failure_latest.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["failure"]["error_type"], "MapTopologyCompatibilityError")
            self.assertEqual(rep["failure"]["stage_code"], "parse_sectors")
            sa = rep["suspected_archive"]
            self.assertEqual(sa["mod_name"], "local:locked_map_overhaul.scs")
            self.assertEqual(sa["archive_name"], "locked_map_overhaul.scs")
            self.assertTrue(sa["archive_path_redacted"].endswith("locked_map_overhaul.scs"))
            self.assertEqual(sa["inner_path"], "map/europe/sec+0000+0000.base")
            self.assertTrue(sa["is_encrypted"])
            self.assertTrue(sa["lower_priority_readable_exists"])
            self.assertEqual(sa["lower_priority_archive"], "base_map.scs")
            self.assertFalse(sa["fallback_safe"])

    def test_encrypted_topology_prefab_def_without_lower_copy_aborts_with_compatibility_risk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            ws_dir = root / "steamapps" / "workshop" / "content" / "227300" / "987654321"
            log_dir = root / "logs"
            gdir.mkdir(parents=True)
            ws_dir.mkdir(parents=True)
            base_map, def_scs = _create_base_ets2_archives(gdir)

            # Workshop encrypted mod adding new prefab definition file (no lower-priority copy)
            ws_mod = _create_zip_with_encrypted_entries(
                ws_dir / "custom_interchanges.zip",
                {"def/world/prefab.custom_ws.sii": b"ENCRYPTED_PREFAB_DEF"},
                {"def/world/prefab.custom_ws.sii"},
            )

            env = DetectedEts2Env(
                game_dir=gdir,
                game_version="1.62.4.2s",
                archives=[base_map, def_scs, ws_mod],
                active_mods=["workshop:987654321/custom_interchanges.zip"],
                map_fingerprint="fp_enc_ws_prefab",
            )
            db_path = root / "data" / "map_index_v2.sqlite"
            st = MapIndexBuilder(db_path, diag_log_dir=log_dir).build_sync(env=env)

            self.assertEqual(st.state, "failed")
            self.assertIn("兼容性风险", st.stage)
            self.assertIn("workshop:987654321/custom_interchanges.zip", st.error)
            self.assertIn("def/world/prefab.custom_ws.sii", st.error)
            self.assertFalse(db_path.exists())

            rep = json.loads((log_dir / "map_build_failure_latest.json").read_text(encoding="utf-8"))
            sa = rep["suspected_archive"]
            self.assertEqual(sa["mod_name"], "workshop:987654321/custom_interchanges.zip")
            self.assertEqual(sa["inner_path"], "def/world/prefab.custom_ws.sii")
            self.assertTrue(sa["is_encrypted"])
            self.assertFalse(sa["lower_priority_readable_exists"])
            self.assertFalse(sa["fallback_safe"])

    def test_one_click_export_bundle_and_cli_and_wizard_button(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_dir = root / "logs"
            docs_dir = root / "docs"
            docs_dir.mkdir(parents=True)
            (docs_dir / "game.log.txt").write_text(
                "00:00:00.000 : Euro Truck Simulator 2 init ver.1.62.4.2s\n"
                "00:00:01.000 : [mods] Active local mod locked_map_overhaul\n"
                "00:00:02.000 : Set profile finished: 'SecretPlayerABC'\n"
                "00:00:03.000 : User path C:\\Users\\SecretWinUser\\Documents\\Euro Truck Simulator 2\n",
                encoding="utf-8",
            )

            setup_app_logging(log_dir=log_dir, install_hooks=False)
            logging.getLogger("ets2_greenlight.test").error("Test error for bundle export")

            # Generate a map build failure report in log_dir
            db_path = root / "data" / "map_index_v2.sqlite"
            MapIndexBuilder(db_path, diag_log_dir=log_dir).build_sync(
                env=DetectedEts2Env(game_dir=None, docs_dir=docs_dir, active_profile="SecretPlayerABC", archives=[])
            )

            cfg = AppConfig(
                recording_enabled=False,
                ets2_docs_dir=str(docs_dir),
                map_index_path=str(db_path),
                timing_cache_path=str(root / "t.json"),
            )
            out_zip = root / "exported_diag.zip"
            ok, zpath, _msg = export_diagnostics_bundle(out_zip, cfg=cfg, app_root=root, log_dir=log_dir)
            self.assertTrue(ok)
            self.assertEqual(zpath, out_zip)
            self.assertTrue(out_zip.exists())

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("README_诊断包说明.txt", names)
                self.assertIn("diagnostics_summary.json", names)
                self.assertIn("logs/app.log", names)
                self.assertIn("logs/map_build_failure_latest.json", names)
                self.assertIn("ets2_game_log_excerpt.txt", names)

                excerpt = zf.read("ets2_game_log_excerpt.txt").decode("utf-8")
                self.assertNotIn("SecretPlayerABC", excerpt)
                self.assertNotIn("SecretWinUser", excerpt)
                self.assertIn("<PROFILE>", excerpt)
                self.assertIn("<USER_HOME>", excerpt)

                summary = json.loads(zf.read("diagnostics_summary.json").decode("utf-8"))
                self.assertEqual(summary["app_version"], __version__)
                self.assertIn("locale_and_encoding", summary["environment"])
                self.assertIn("permissions", summary["environment"])

            # Verify CLI --mode export-diagnostics
            cli_out = root / "cli_diag.zip"
            cfg_path = root / "cfg.json"
            cfg.save(cfg_path)
            rc = cli.main(["--mode", "export-diagnostics", "--config", str(cfg_path), "--out", str(cli_out)])
            self.assertEqual(rc, 0)
            self.assertTrue(cli_out.exists())

            # Verify FirstRunWizardDialog exposes one-click export button and calls export cleanly
            eng = CoreEngine(cfg, dry_run_audio=True, enable_recording=False, auto_detect_env=False)
            win = GreenLightWindow(eng, cfg, allow_first_run_wizard=False)
            try:
                wiz = FirstRunWizardDialog(win.root, eng, cfg, auto_build_map=False)
                win.root.update()
                self.assertTrue(hasattr(wiz, "_export_diag_btn"))
                self.assertEqual(wiz._export_diag_btn.cget("text"), "导出诊断报告")

                wiz_out = root / "wizard_diag.zip"
                with (
                    patch("tkinter.filedialog.asksaveasfilename", return_value=str(wiz_out)),
                    patch("tkinter.messagebox.askyesno", return_value=False),
                ):
                    wiz._on_export_diagnostics()
                self.assertTrue(wiz_out.exists())
                wiz._skip_for_now()
            finally:
                win._on_close()
                root_logger = logging.getLogger()
                for h in list(root_logger.handlers):
                    if getattr(h, "_rhodes_managed", False):
                        root_logger.removeHandler(h)
                        h.close()


if __name__ == "__main__":
    unittest.main()
