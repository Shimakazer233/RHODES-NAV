"""Synthetic reproductions of the Workshop and AEM reports, using live admission and SQLite."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import tkinter as tk
import unittest
from unittest.mock import Mock, patch
import zipfile

from ets2_greenlight import config, map_builder
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.setup_wizard import prompt_mod_review
from ets2_greenlight.toll_data import build_side
from ets2_greenlight.toll_index import TollIndex
from ets2_greenlight.ui import format_runtime_mode_badge
from test_diagnostics_and_encrypted_mods import _create_base_ets2_archives
from test_partial_index_phase3a import _make_base_two_sector_world


WORKSHOP = "workshop mod ID 728675488 (name: 2 camera plus, version: 1.41)"
AEM = (
    "Jaspers_Improved_Brightness",
    "TM Realistic Rain with Coating Glass V1.3_locked",
    "AddOn - TM REAL RAIN PARTICLES_locked",
)


class ModReviewTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        for module in (config, map_builder):
            override = patch.object(module, "PROJECT_ROOT", self.root)
            override.start()
            self.addCleanup(override.stop)
        self.game = self.root / "steamapps/common/ets2"
        self.game.mkdir(parents=True)
        _create_base_ets2_archives(self.game)
        self.ws = self.root / "steamapps/workshop/content/227300/728675488"
        self.mods = self.root / "docs/mod"
        self.mods.mkdir(parents=True)
        self.log = self.mods.parent / "game.log.txt"
        self.cfg = config.AppConfig(
            ets2_game_dir=str(self.game), ets2_docs_dir=str(self.mods.parent),
            map_runtime_mode="smart_compat", recording_enabled=False,
        )
        self.db = self.cfg.resolve_path(self.cfg.map_index_path)
        self.builder = map_builder.MapIndexBuilder(self.db, diag_log_dir=self.root / "logs")
        self.active(WORKSHOP)

    def active(self, *mods):
        lines = ["Euro Truck Simulator 2 init ver.1.62.4.2s", "Set profile finished: 'test'",
                 f"[mods] Active {len(mods)} mods"]
        lines.extend(f"[mods] Active {name}" for name in mods)
        self.log.write_text("\n".join(lines), encoding="utf-8")

    def detect(self, key=""):
        return map_builder.detect_ets2_environment(
            game_dir_override=str(self.game), docs_dir_override=str(self.mods.parent),
            approved_mod_environment=key,
        )

    def engine(self):
        engine = CoreEngine(self.cfg, voice_manager=Mock(), announcer=Mock())
        self.addCleanup(engine.stop)
        return engine

    def approve(self, engine):
        request = engine.pending_mod_review()
        self.assertTrue(engine.resolve_mod_review(request.review_key, "ignore"))
        engine.map_builder.wait(5)
        self.assertTrue(engine.map_index.is_loaded, engine.map_builder.status.error)
        self.assertEqual(engine.map_index.index_mode, "unverified_mods")
        self.assertIsNone(engine.pending_mod_review())

    def test_workshop_missing_empty_incompatible_and_resolved(self):
        missing = self.detect()
        self.assertIn("missing_workshop_mod:728675488", missing.errors[0])
        self.assertIn("2 camera plus", missing.errors[0])
        self.ws.mkdir(parents=True)
        empty = self.detect(missing.review_key)
        self.assertTrue(empty.needs_review)
        self.assertIn("empty_workshop_mod", empty.errors[0])
        versions = self.ws / "versions.sii"
        versions.write_text('package_version_info : .old { package_name: "cam" compatible_versions[]: "1.46.*" }')
        with zipfile.ZipFile(self.ws / "cam.zip", "w") as z:
            z.writestr("def/camera/params.sii", b"")
        mismatch = self.detect(empty.review_key)
        self.assertTrue(mismatch.needs_review)
        self.assertFalse(mismatch.active_mods)
        self.assertEqual(self.builder.build_sync(env=mismatch, allow_partial=True).state, "failed")
        self.assertFalse(self.db.exists())
        versions.write_text(versions.read_text().replace("1.46", "1.62"))
        ok = self.detect(mismatch.review_key)
        self.assertFalse(ok.errors)
        self.assertEqual(ok.active_mods, ["workshop:728675488/cam.zip"])
        self.assertFalse(ok.ignored_mods)

    def test_aem_three_and_lightfix_and_workshop_one_batch(self):
        names = ["abasstreppas_lightfix_kit", *AEM, "broken"]
        self.active(WORKSHOP, *(f"local mod {name} (name: Test)" for name in names))
        for name in AEM:
            (self.mods / (name + ".scs")).write_bytes(b"AEM!")
        (self.mods / "broken.zip").write_bytes(b"PKbad")
        env = self.detect()
        self.assertEqual(len(env.mod_issues), 6)
        self.assertEqual(sum(s.startswith("aem_archive:") for s in env.mod_issues), 3)
        self.assertIn("missing_local_mod:abasstreppas_lightfix_kit", env.mod_issues)
        self.assertTrue(any(s.startswith("mod_open_failed:broken") for s in env.mod_issues))
        self.assertEqual(self.builder.build_sync(env=env).state, "failed")
        self.cfg.map_runtime_mode = "standard"
        engine = self.engine()
        self.approve(engine)
        self.assertEqual(engine.map_index.integrity_summary["ignored_mods"], env.mod_issues)
        self.assertEqual(engine.map_index.unknown_override_risk, "none")
        self.assertIn("未完全验证", format_runtime_mode_badge(self.cfg, engine.map_index, None)[0])
        self.assertFalse(engine.maybe_auto_rebuild_map_index())

    def test_unrecognized_media_folder_also_requires_consent(self):
        self.ws.mkdir(parents=True)
        (self.ws / "icon.jpg").write_bytes(b"jpg")
        env = self.detect()
        self.assertTrue(env.needs_review)
        self.assertFalse(env.ignored_mods)
        self.assertEqual(self.builder.build_sync(env=env).state, "failed")
        self.assertFalse(self.db.exists())
        self.approve(self.engine())
        (self.ws / "unknown.sii").write_bytes(b"unclassified")
        self.assertTrue(self.detect(env.review_key).needs_review)

    def test_cancel_no_reprompt_until_manual_retry(self):
        engine = self.engine()
        env = engine.pending_mod_review()
        self.assertFalse(engine.resolve_mod_review("different", "ignore"))
        self.assertTrue(engine.resolve_mod_review(env.review_key, "cancel"))
        engine.refresh_environment()
        self.assertIsNone(engine.pending_mod_review())
        self.assertFalse(engine.maybe_auto_rebuild_map_index())
        self.assertFalse(engine.rebuild_map_index_async())
        self.assertIsNotNone(engine.pending_mod_review())
        self.assertFalse(self.cfg.approved_mod_environment)
        self.assertFalse(self.db.exists())

    def test_pure_sdk_persists_and_disables_rebuild(self):
        engine = self.engine()
        self.assertTrue(engine.resolve_mod_review(engine.pending_mod_review().review_key, "pure_sdk"))
        saved = self.cfg.save(self.root / "prefs.json")
        self.assertEqual(config.AppConfig.load(saved).effective_map_runtime_mode, "pure_sdk")
        self.assertFalse(engine.rebuild_map_index_async())
        self.assertIsNone(engine.pending_mod_review())
        self.assertFalse(engine.map_index.is_loaded)
        engine.set_map_runtime_mode("smart_compat")
        self.assertIsNotNone(engine.pending_mod_review())

    def test_restart_reuse_cleanup_and_rebuild(self):
        engine = self.engine()
        self.approve(engine)
        prefs = self.cfg.save(self.root / "config/default_config.json")
        engine.stop()
        self.cfg = config.AppConfig.load(prefs)
        restarted = self.engine()
        self.assertTrue(restarted.map_index.is_loaded)
        self.assertFalse(restarted.maybe_auto_rebuild_map_index())
        with closing(MapIndex.load_runtime(self.db, self.detect())) as denied:
            self.assertFalse(denied.is_loaded)
        self.assertIn(self.db.name, restarted.clear_cache().removed)
        self.assertEqual(config.AppConfig.load(prefs).approved_mod_environment, self.cfg.approved_mod_environment)
        self.assertTrue(restarted.rebuild_map_index_async())
        restarted.map_builder.wait(5)
        self.assertEqual(restarted.map_index.index_mode, "unverified_mods")

    def test_order_update_removal_and_repair_invalidate(self):
        self.active(WORKSHOP, "local mod rain")
        path = self.mods / "rain.scs"
        path.write_bytes(b"AEM!abc")
        env = self.detect()
        key = env.review_key
        self.assertTrue(self.detect(key).approved)
        self.active("local mod rain", WORKSHOP)
        self.assertTrue(self.detect(key).needs_review)
        self.active(WORKSHOP)
        self.assertTrue(self.detect(key).needs_review)
        self.active(WORKSHOP, "local mod rain")
        info = path.stat()
        path.write_bytes(b"AEM!def")
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertTrue(self.detect(key).needs_review)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("readme.txt", "ok")
        self.assertTrue(self.detect(key).needs_review)

    def test_watch_rechecks_and_auto_builds_after_change(self):
        engine = self.engine()
        self.approve(engine)
        self.active("local mod new")
        engine.refresh_environment()
        self.assertFalse(engine.map_index.is_loaded)
        self.assertIsNotNone(engine.pending_mod_review())
        self.assertFalse(engine.maybe_auto_rebuild_map_index())
        self.active()
        engine.refresh_environment()
        self.assertTrue(engine.maybe_auto_rebuild_map_index())
        engine.map_builder.wait(5)
        self.assertTrue(engine.map_index.is_loaded)
        self.assertEqual(engine.map_index.index_mode, "complete")
        self.assertFalse(engine.maybe_auto_rebuild_map_index())

    def test_stale_prompt_does_not_accept_new_batch(self):
        engine = self.engine()
        key = engine.pending_mod_review().review_key
        self.active(WORKSHOP, "local mod another")
        engine.resolve_mod_review(key, "ignore")
        self.assertNotEqual(engine.pending_mod_review().review_key, key)
        self.assertFalse(self.db.exists())

    def test_declared_complete_with_ignored_mods_rejected(self):
        env = self.detect(self.detect().review_key)
        self.assertEqual(self.builder.build_sync(env=env).state, "ready")
        with closing(sqlite3.connect(self.db)) as db:
            summary = json.loads(dict(db.execute("SELECT * FROM meta"))["integrity_summary_json"])
            summary["index_mode"] = "complete"
            db.execute("UPDATE meta SET value='complete' WHERE key='index_mode'")
            db.execute("UPDATE meta SET value=? WHERE key='integrity_summary_json'", (json.dumps(summary),))
            db.commit()
        with closing(MapIndex.load_runtime(self.db, env)) as index:
            self.assertFalse(index.is_loaded)

    def test_toll_uses_same_approved_layers(self):
        env = self.detect(self.detect().review_key)
        self.assertEqual(self.builder.build_sync(env=env).state, "ready")
        dest = self.db.with_suffix(".toll.sqlite")
        with closing(TollIndex.load_runtime(self.db, env)) as idx:
            self.assertTrue(idx.is_loaded)
            with self.assertRaises(ValueError):
                build_side(idx, list(reversed(env.archives)), dest, threading.Event())
            build_side(idx, env.archives, dest, threading.Event(), allow_partial=True)
            idx.validate(dest, allow_partial=True)
        self.assertFalse(TollIndex.load_runtime(self.db, self.detect()).is_loaded)

    def test_base_and_dlc_failure_cannot_be_confirmed(self):
        (self.game / "dlc_test.scs").write_bytes(b"AEM!")
        env = self.detect()
        self.assertFalse(env.needs_review)
        self.assertTrue(env.errors)
        (self.game / "dlc_test.scs").unlink()
        (self.game / "def.scs").unlink()
        self.assertFalse(self.detect().needs_review)
        self.assertEqual(self.builder.build_sync(env=self.detect(), allow_partial=True).state, "failed")

    def test_local_isolation_survives_approval_and_all_bad_fails(self):
        _make_base_two_sector_world(self.game)
        self.active(WORKSHOP, "local mod road")
        for count in (1, 2):
            with zipfile.ZipFile(self.mods / "road.scs", "w") as z:
                for i in reversed(range(2 - count, 2)):
                    z.writestr(f"map/europe/sec+000{i}+0000.base", b"bad")
            env = self.detect(self.detect().review_key)
            result = self.builder.build_sync(env=env, allow_partial=True)
            if count == 1:
                self.assertEqual(result.state, "ready")
                with closing(MapIndex.load_runtime(self.db, env)) as idx:
                    self.assertEqual(idx.index_mode, "unverified_mods")
                    self.assertIn((1, 0), idx.untrusted_sectors)
            else:
                self.assertEqual(result.state, "failed")
                self.assertIn("no_readable_sectors", result.error)
                self.assertFalse(MapIndex.load_runtime(self.db, env).is_loaded)


class ModDialogTests(unittest.TestCase):
    def test_windows_scale_scroll_choices_and_close(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        issues = [f"aem_archive:example_{i}.scs" for i in range(120)]
        for dpi, action, expected in (
            (96, "忽略并继续构建", "ignore"),
            (120, "取消", "cancel"),
            (144, "return", "pure_sdk"),
            (144, "close", "cancel"),
        ):
            root.tk.call("tk", "scaling", dpi / 72)
            checks = []

            def inspect():
                dlg = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
                if not dlg.winfo_viewable() or dlg.winfo_width() <= 1:
                    root.after(50, inspect)
                    return
                body = dlg.winfo_children()[0]
                listing = body.grid_slaves(row=1)[0]
                box = next(w for w in listing.winfo_children() if isinstance(w, tk.Text))
                buttons = body.grid_slaves(row=4)[0].winfo_children()
                checks.extend([dlg.title() == "检测到部分模组无法读取", box.yview()[1] < 1,
                               "example_119.scs" in box.get("1.0", "end"), box.winfo_height() > 40,
                               buttons[1]["default"] == "active"])
                for button in buttons:
                    checks.append(button.winfo_width() >= button.winfo_reqwidth())
                    checks.append(button.winfo_rooty() + button.winfo_height() <= dlg.winfo_rooty() + dlg.winfo_height())
                if action == "close":
                    dlg.tk.call(dlg.protocol("WM_DELETE_WINDOW"))
                elif action == "return":
                    dlg.focus_force()
                    dlg.after(30, lambda: dlg.event_generate("<Return>"))
                else:
                    next(b for b in buttons if b["text"] == action).invoke()

            root.after(250, inspect)
            timeout = root.after(3000, lambda: [dlg.destroy() for dlg in root.winfo_children()])
            choice = prompt_mod_review(root, issues)
            root.after_cancel(timeout)
            self.assertEqual(choice, expected)
            self.assertTrue(checks and all(checks), (dpi, checks))
