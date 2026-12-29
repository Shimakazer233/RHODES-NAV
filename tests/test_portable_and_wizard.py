"""Tests for portable plugin one-click install/uninstall/backup-restore and FirstRunWizardDialog."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ets2_greenlight.config import AppConfig
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.map_builder import _discover_map_dlc_archives
from ets2_greenlight.plugin_ops import (
    import_plugin_update,
    inspect_plugins,
    install_plugins,
    resolve_stage_dir,
    uninstall_plugins,
)
from ets2_greenlight.setup_wizard import FirstRunWizardDialog
from ets2_greenlight.ui import GreenLightWindow


class TestPortablePluginOpsAndWizard(unittest.TestCase):
    def test_plugin_ops_install_conflict_backup_restore_and_third_party_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            game_dir = root / "ETS2"
            plugins_dir = game_dir / "bin" / "win_x64" / "plugins"
            stage_dir = root / "stage"
            backup_dir = root / "backups"
            plugins_dir.mkdir(parents=True)
            stage_dir.mkdir(parents=True)

            # Staged DLLs
            (stage_dir / "ets2la_plugin.dll").write_bytes(b"NEW_ETS2LA_DLL_V162")
            (stage_dir / "scs-telemetry.dll").write_bytes(b"NEW_TELEMETRY_DLL_V162")

            # Pre-existing third-party CarPlay DLL + an older conflicting scs-telemetry.dll
            (plugins_dir / "soham_carplay.dll").write_bytes(b"THIRD_PARTY_CARPLAY_KEEP_ME")
            (plugins_dir / "scs-telemetry.dll").write_bytes(b"OLD_TELEMETRY_DLL")

            with patch("ets2_greenlight.plugin_ops.is_process_running", return_value=False):
                st0 = inspect_plugins(game_dir, stage_dir=stage_dir, backup_dir=backup_dir)
                self.assertFalse(st0.is_ready)
                self.assertEqual(st0.hash_conflicts, ["scs-telemetry.dll"])
                self.assertEqual(st0.third_party_dlls, ["soham_carplay.dll"])

                # Without explicit conflict confirmation -> safely refused
                r_refuse = install_plugins(
                    game_dir, stage_dir=stage_dir, backup_dir=backup_dir, backup_and_replace_conflicts=False
                )
                self.assertFalse(r_refuse.ok)
                self.assertEqual(r_refuse.code, "conflict")

                # With backup & replace confirmation -> installs cleanly and backs up old scs-telemetry.dll
                r_ok = install_plugins(
                    game_dir, stage_dir=stage_dir, backup_dir=backup_dir, backup_and_replace_conflicts=True
                )
                self.assertTrue(r_ok.ok)
                st1 = inspect_plugins(game_dir, stage_dir=stage_dir, backup_dir=backup_dir)
                self.assertTrue(st1.is_ready)
                self.assertEqual((plugins_dir / "soham_carplay.dll").read_bytes(), b"THIRD_PARTY_CARPLAY_KEEP_ME")

                # Uninstall -> removes ets2la_plugin.dll, restores OLD_TELEMETRY_DLL from backup, preserves CarPlay!
                r_un = uninstall_plugins(game_dir, backup_dir=backup_dir)
                self.assertTrue(r_un.ok)
                self.assertFalse((plugins_dir / "ets2la_plugin.dll").exists())
                self.assertEqual((plugins_dir / "scs-telemetry.dll").read_bytes(), b"OLD_TELEMETRY_DLL")
                self.assertEqual((plugins_dir / "soham_carplay.dll").read_bytes(), b"THIRD_PARTY_CARPLAY_KEEP_ME")

    def test_first_run_wizard_tk_instantiation_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                recording_enabled=False,
                first_run_completed=False,
                timing_cache_path=str(Path(td) / "t.json"),
            )
            orig_save = cfg.save
            cfg.save = lambda path=None: orig_save(Path(td) / "cfg.json")  # type: ignore[method-assign]
            eng = CoreEngine(cfg, dry_run_audio=True, enable_recording=False, auto_detect_env=False)
            win = GreenLightWindow(eng, cfg, allow_first_run_wizard=False)
            try:
                wiz = FirstRunWizardDialog(win.root, eng, cfg, auto_build_map=False)
                win.root.update()
                self.assertTrue(wiz.win.winfo_exists())
                wiz._finish(enter_driving_mode=False)
                win.root.update()
                self.assertTrue(cfg.first_run_completed)
            finally:
                win._on_close()

    def test_dlc_content_discovery_with_cache_and_corrupt_archive_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "game"
            gdir.mkdir()
            cache_p = root / "dlc_cache.json"

            # 1. Valid ZIP-format .scs representing a future unknown-name map DLC (dlc_ireland.scs)
            with zipfile.ZipFile(gdir / "dlc_ireland.scs", "w") as zf:
                zf.writestr("map/europe/sec-0010-0005.base", b"FAKE_SECTOR")
            # 2. Valid paintjob DLC with zero map/def content
            with zipfile.ZipFile(gdir / "dlc_paint_neon.scs", "w") as zf:
                zf.writestr("def/vehicle/truck/paint_job/neon.sii", b"SiiNunit {}")
            # 3. Corrupted known map DLC (dlc_east.scs) -> must fall back safely without crashing!
            (gdir / "dlc_east.scs").write_bytes(b"NOT_A_VALID_SCS_ARCHIVE")
            # 4. Corrupted non-map DLC -> fallback False, no crash
            (gdir / "dlc_broken_paint.scs").write_bytes(b"CORRUPT")

            notes: list[str] = []
            found1 = _discover_map_dlc_archives(gdir, cache_path=cache_p, notes=notes)
            names1 = [p.name for p in found1]
            self.assertIn("dlc_ireland.scs", names1)
            self.assertIn("dlc_east.scs", names1)
            self.assertNotIn("dlc_paint_neon.scs", names1)
            self.assertNotIn("dlc_broken_paint.scs", names1)
            self.assertTrue(any("dlc_east.scs" in n for n in notes))
            self.assertTrue(cache_p.exists())

            # Second call hits cache without re-probing!
            with patch("ets2_greenlight.map_builder.probe_dlc_has_map_content", side_effect=AssertionError("should use cache")):
                found2 = _discover_map_dlc_archives(gdir, cache_path=cache_p)
                self.assertEqual([p.name for p in found2], names1)

    def test_independent_plugin_version_update_and_auto_matching(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vroot = root / "vendor"
            sdk162 = vroot / "ets2la_sdk_1.62"
            sdk162.mkdir(parents=True)
            (sdk162 / "ets2la_plugin.dll").write_bytes(b"ETS2LA_162")
            (sdk162 / "scs-telemetry.dll").write_bytes(b"TELEM_162")

            # Simulate an ETS2 1.63 update ZIP containing ONLY updated ets2la_plugin.dll
            upd_zip = root / "ets2la_1.63.zip"
            with zipfile.ZipFile(upd_zip, "w") as zf:
                zf.writestr("Windows/ets2la_plugin.dll", b"ETS2LA_163_UPDATED")

            res = import_plugin_update(upd_zip, target_version="1.63", vendor_root=vroot)
            self.assertTrue(res.ok)
            self.assertTrue((vroot / "ets2la_sdk_1.63" / "ets2la_plugin.dll").exists())
            # Companion scs-telemetry.dll carried forward cleanly & 1.62 preserved!
            self.assertEqual((vroot / "ets2la_sdk_1.63" / "scs-telemetry.dll").read_bytes(), b"TELEM_162")
            self.assertEqual((vroot / "ets2la_sdk_1.62" / "ets2la_plugin.dll").read_bytes(), b"ETS2LA_162")

            # Version auto-matching picks 1.63 for 1.63.1.0s and 1.62 for 1.62.4.2s!
            d163, v163, m163 = resolve_stage_dir("1.63.1.0s", vendor_root=vroot)
            d162, v162, m162 = resolve_stage_dir("1.62.4.2s", vendor_root=vroot)
            d164, v164, m164 = resolve_stage_dir("1.64.0.0s", vendor_root=vroot)
            self.assertEqual((d163.name, v163, m163), ("ets2la_sdk_1.63", "1.63", True))
            self.assertEqual((d162.name, v162, m162), ("ets2la_sdk_1.62", "1.62", True))
            self.assertEqual((d164.name, v164, m164), ("ets2la_sdk_1.63", "1.63", False))

            # Reject path-traversal malicious ZIP
            bad_zip = root / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr(zipfile.ZipInfo("../evil/ets2la_plugin.dll"), b"EVIL")
            res_bad = import_plugin_update(bad_zip, target_version="1.65", vendor_root=vroot)
            self.assertFalse(res_bad.ok)
            self.assertEqual(res_bad.code, "unsafe_zip")


if __name__ == "__main__":
    unittest.main()
