"""Unit tests for safe plugin deployment & verified rollback without harming third-party plugins."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "tools"))

import plugin_manager as pm  # noqa: E402


class TestPluginManager(unittest.TestCase):
    def test_deploy_and_verified_rollback_preserves_third_party_and_user_edits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_stage = root / "stage"
            fake_plugins = root / "plugins"
            fake_backups = root / "backups"
            fake_stage.mkdir()
            fake_plugins.mkdir()

            (fake_stage / "ets2la_plugin.dll").write_bytes(b"FAKE_ETS2LA_PLUGIN_162")
            (fake_stage / "scs-telemetry.dll").write_bytes(b"FAKE_SCS_TELEMETRY_162")
            # Pre-existing third-party CarPlay plugin
            (fake_plugins / "soham_carplay.dll").write_bytes(b"THIRD_PARTY_CARPLAY")

            with (
                patch.object(pm, "STAGE_DIR", fake_stage),
                patch.object(pm, "BACKUP_DIR", fake_backups),
                patch.object(pm, "RECEIPT_FILE", fake_backups / "installed_by_greenlight.json"),
                patch.object(pm, "is_process_running", return_value=False),
            ):
                rc = pm.cmd_deploy(fake_plugins)
                self.assertEqual(rc, 0)
                self.assertTrue((fake_plugins / "ets2la_plugin.dll").exists())
                self.assertTrue((fake_plugins / "scs-telemetry.dll").exists())
                self.assertEqual((fake_plugins / "soham_carplay.dll").read_bytes(), b"THIRD_PARTY_CARPLAY")

                # Simulate user later customizing scs-telemetry.dll
                (fake_plugins / "scs-telemetry.dll").write_bytes(b"USER_CUSTOM_TELEMETRY")

                rc_rb = pm.cmd_rollback(fake_plugins)
                self.assertEqual(rc_rb, 0)
                # Unmodified managed DLL removed
                self.assertFalse((fake_plugins / "ets2la_plugin.dll").exists())
                # User-modified DLL preserved!
                self.assertEqual((fake_plugins / "scs-telemetry.dll").read_bytes(), b"USER_CUSTOM_TELEMETRY")
                # Third-party CarPlay DLL completely untouched!
                self.assertEqual((fake_plugins / "soham_carplay.dll").read_bytes(), b"THIRD_PARTY_CARPLAY")

    def test_refuses_deploy_while_game_running(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with patch.object(pm, "is_process_running", return_value=True):
                self.assertEqual(pm.cmd_deploy(Path(td)), 2)


if __name__ == "__main__":
    unittest.main()
