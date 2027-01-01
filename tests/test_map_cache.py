"""Exercise manual cleanup only inside a disposable installation."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from ets2_greenlight import config, map_builder, map_cache
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.ui import VoiceAndMapSettingsDialog
from test_partial_index_phase3a import _make_base_two_sector_world


class TestMapCache(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        self.db = self.data / "map_index_v2.sqlite"
        self.side = self.db.with_suffix(".toll.sqlite")
        for module in (config, map_builder):
            override = patch.object(module, "PROJECT_ROOT", self.root)
            override.start()
            self.addCleanup(override.stop)

    def engine(self, **options):
        cfg = config.AppConfig(recording_enabled=False, **options)
        engine = CoreEngine(
            cfg, voice_manager=Mock(), announcer=Mock(), auto_detect_env=bool(cfg.ets2_game_dir)
        )
        self.addCleanup(engine.stop)
        return engine

    def test_whitelist_and_size(self):
        temp = ".0123456789abcdef0123456789abcdef.tmp"
        remove = [
            self.db.name, self.side.name, "map_index.sqlite", "dlc_scan_cache.json",
            self.db.name + ".tmp", self.db.name + temp, self.side.name + temp,
            self.side.name + temp + "-journal", self.db.name + "-wal", self.db.name + "-shm",
            "map_index.toll.sqlite-journal",
        ]
        keep = [
            "verified_timings.json", "verified_timings.123.json", "verified_timings.json" + temp,
            "other.sqlite", "other.tmp", self.db.name + ".unknown.tmp", self.side.name + ".bak",
            "voice_packs/map_index.sqlite", "updates/map_index_v2.sqlite", "diagnostics.zip",
            "../logs/app.log", "../config/default_config.json", "../game/mod/map_index_v2.sqlite",
        ]
        for name in remove + keep:
            path = self.data / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"test")
        result = map_cache.clear_map_cache()
        self.assertCountEqual(result.removed, remove)
        self.assertEqual(result.freed_bytes, 4 * len(remove))
        self.assertFalse(result.failed)
        self.assertFalse(map_cache.clear_map_cache().removed)
        for name in keep:
            self.assertEqual((self.data / name).read_bytes(), b"test")

    def test_external_config_and_link_are_protected(self):
        outside = self.root / self.db.name
        outside.write_bytes(b"external")
        engine = self.engine(map_index_path=str(outside), map_compat_mode=True)
        self.side.write_bytes(b"orphan")
        self.assertEqual(engine.clear_cache().removed, [self.side.name])
        os.link(outside, self.db)
        with self.assertRaises(map_cache.CacheBusy):
            engine.clear_cache()
        self.assertEqual(outside.read_bytes(), b"external")
        self.assertTrue(self.db.exists())

    def test_missing_or_redirected_data_directory(self):
        self.data.rmdir()
        self.assertEqual(map_cache.clear_map_cache().freed_bytes, 0)
        self.assertFalse(self.data.exists())
        self.data.mkdir()
        self.db.write_bytes(b"protected")
        with patch.object(map_cache, "_linked", return_value=True), self.assertRaises(map_cache.CacheBusy):
            map_cache.clear_map_cache()
        self.assertEqual(self.db.read_bytes(), b"protected")

    def test_build_and_detection_block_entire_batch(self):
        engine = self.engine()
        self.side.write_bytes(b"cache")
        with engine._cache_lock, self.assertRaises(map_cache.CacheBusy):
            engine.clear_cache()
        with patch.object(engine, "map_builder") as builder:
            builder.status.state = "building"
            with self.assertRaises(map_cache.CacheBusy):
                engine.clear_cache()
        with patch.object(engine.toll.store, "workers", {Mock()}):
            with self.assertRaises(map_cache.CacheBusy):
                engine.clear_cache()
        self.assertTrue(self.side.exists())

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_occupied_file_prevents_any_deletion(self):
        self.db.write_bytes(b"main")
        self.side.write_bytes(b"side")
        with closing(sqlite3.connect(self.side)), self.assertRaises(map_cache.CacheBusy):
            map_cache.clear_map_cache()
        self.assertEqual(self.db.read_bytes(), b"main")
        self.assertEqual(map_cache.clear_map_cache().freed_bytes, 8)

    def test_failure_keeps_journal_and_counts_only_successes(self):
        self.db.write_bytes(b"main")
        self.side.write_bytes(b"side")
        journal = self.data / (self.side.name + "-journal")
        journal.write_bytes(b"journal")
        delete = map_cache._delete

        def fail_one(path, handle):
            if path == self.side:
                raise PermissionError("read only")
            delete(path, handle)

        with patch.object(map_cache, "_delete", fail_one), self.assertLogs(map_cache.logger, "WARNING") as logs:
            result = map_cache.clear_map_cache()
        self.assertIn(self.side.name, logs.output[0])
        self.assertEqual(result.failed, [self.side.name, journal.name])
        self.assertEqual(result.freed_bytes, 4)
        self.assertFalse(self.db.exists())
        self.assertTrue(self.side.exists() and journal.exists())

    def test_active_readers_then_restart_and_rebuild(self):
        game = self.root / "game"
        game.mkdir()
        _make_base_two_sector_world(game)
        (self.root / "game.log.txt").write_text(
            "Euro Truck Simulator 2 init ver.1.62.4.2s\nSet profile finished: 'Demo'\n[mods] Active 0 mods\n",
            encoding="utf-8",
        )
        paths = dict(ets2_game_dir=str(game), ets2_docs_dir=str(self.root))
        engine = self.engine(**paths)
        self.assertTrue(engine.maybe_auto_rebuild_map_index())
        engine.map_builder.wait(5)
        self.assertTrue(engine.map_index.is_loaded)
        store = engine.toll.store
        with store.lock:
            store.ensure(engine.map_index, engine.detected_env, False)
            workers = list(store.workers)
        for worker in workers:
            worker.join(5)
        self.assertEqual(store.state, "ready")
        engine._latest_frame = Mock()
        engine._latest_frame.telemetry.is_valid_driving_data = True
        with self.assertRaises(map_cache.CacheBusy):
            engine.clear_cache()
        engine._latest_frame = None
        with patch.object(map_cache, "_reserve", side_effect=PermissionError()), self.assertRaises(map_cache.CacheBusy):
            engine.clear_cache()
        self.assertTrue(engine.map_index.is_loaded)
        self.assertTrue(self.db.exists() and self.side.exists())
        result = engine.clear_cache()
        self.assertCountEqual(result.removed, [self.db.name, self.side.name])
        self.assertFalse(engine.map_index.is_loaded)
        self.assertIsNone(store.index)
        self.assertFalse(engine.maybe_auto_rebuild_map_index())
        fresh = self.engine(**paths)
        self.assertTrue(fresh.maybe_auto_rebuild_map_index())
        fresh.map_builder.wait(5)
        self.assertTrue(fresh.map_index.is_loaded)

    def test_confirmation_cancel_reentry_and_summary(self):
        dialog = VoiceAndMapSettingsDialog.__new__(VoiceAndMapSettingsDialog)
        dialog.engine = self.engine()
        dialog.cfg = dialog.engine.cfg
        dialog.win = Mock()
        dialog.on_status_msg = Mock()
        button = dialog._clear_cache_btn = Mock()
        state = {"state": "normal"}
        button.__getitem__ = Mock(side_effect=state.__getitem__)
        button.config.side_effect = state.update
        self.db.write_bytes(b"test")

        def confirm(*args, **kwargs):
            self.assertEqual(state["state"], "disabled")
            dialog._on_clear_cache()
            return True

        with patch("ets2_greenlight.ui.messagebox") as box:
            box.askyesno.return_value = False
            dialog._on_clear_cache()
            self.assertTrue(self.db.exists())
            box.askyesno.side_effect = confirm
            dialog._on_clear_cache()
            self.assertEqual(box.askyesno.call_count, 2)
            self.assertIn("4 字节", box.showinfo.call_args.args[1])
            self.assertIn("重启", box.showinfo.call_args.args[1])
            with patch.object(dialog.engine, "clear_cache", side_effect=map_cache.CacheBusy("正在建图")):
                dialog._on_clear_cache()
            self.assertIn("正在建图", box.showwarning.call_args.args[1])
            partial = map_cache.CleanupResult([self.db.name], [self.side.name], 1048576)
            with patch.object(dialog.engine, "clear_cache", return_value=partial):
                dialog._on_clear_cache()
            self.assertIn("未清除 1 个文件", box.showwarning.call_args.args[1])
            self.assertIn("1.00 MiB", box.showwarning.call_args.args[1])
        self.assertEqual(state["state"], "normal")
        self.assertFalse(self.db.exists())
