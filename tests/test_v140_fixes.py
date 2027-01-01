"""Regression checks using only synthetic game archives, temporary files and SDK stubs."""

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import test_map_compat_mode as mc
import test_partial_index_phase3a as pa
from ets2_greenlight.config import AppConfig
from ets2_greenlight.diagnostics import sanitize_text
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight import map_builder as builder
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.models import ChannelStatus, RouteSnapshot, SemaphoreSnapshot, TrafficLightState
from ets2_greenlight.recorder import SessionRecorder
from ets2_greenlight.replay import replay_session_file
from ets2_greenlight.ui import GreenLightWindow


class TestRuntimeFixes(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.game = self.root / "game"
        self.game.mkdir()
        self.base, _ = pa._make_base_two_sector_world(self.game)
        self.docs = self.root / "docs"
        self.mods = self.docs / "mod"
        self.mods.mkdir(parents=True)
        self.db = self.root / "cache.sqlite"
        self.log = self.docs / "game.log.txt"
        self.profile("First")
        self.cfg = AppConfig(
            ets2_game_dir=str(self.game),
            ets2_docs_dir=str(self.docs),
            timing_cache_path=str(self.root / "timing.json"),
            map_index_path=str(self.db),
            voice_enabled=False,
            greenwave_use_map_timing=True,
            speed_assist_enabled=True,
        )
        self.builder = builder.MapIndexBuilder(self.db, diag_log_dir=self.root / "logs")

    def profile(self, name, mods=()):
        self.log.write_text(
            f"Euro Truck Simulator 2 init ver.1.62.4.2s\nSet profile finished: '{name}'\n"
            f"[mods] Active {len(mods)} mods\n"
            + "".join(f"[mods] Active local mod {mod} (name: demo)\n" for mod in mods),
            encoding="utf-8",
        )

    def detect(self):
        return builder.detect_ets2_environment(
            game_dir_override=str(self.game),
            docs_dir_override=str(self.docs),
            dlc_cache_path=self.root / "dlc.json",
        )

    def build(self):
        env = self.detect()
        self.assertEqual(self.builder.build_sync(env=env).state, "ready")
        with contextlib.closing(MapIndex.load_runtime(self.db, env)) as idx:
            self.assertTrue(idx.is_loaded, idx.load_error)

    def engine(self):
        engine = CoreEngine(
            self.cfg,
            dry_run_audio=True,
            enable_recording=False,
            telemetry_reader=mc._StubTelemetryReader(mc._make_tel(1, z=1)),
            semaphore_reader=mc._StubSemaphoreReader(
                SemaphoreSnapshot(
                    1, ChannelStatus.ONLINE, [mc._make_sem(1, 0, -120, 0, TrafficLightState.GREEN, 14)]
                )
            ),
            route_reader=mc._StubRouteReader(RouteSnapshot(1, ChannelStatus.OFFLINE)),
        )
        self.addCleanup(engine.stop)
        return engine

    def sql(self, statement):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute(statement)
            conn.commit()

    def test_legacy_even_with_matching_fingerprint(self):
        for version in ("2.1", "2.2"):
            self.build()
            self.sql(f"UPDATE meta SET value='{version}' WHERE key='schema_version'")
            with contextlib.closing(MapIndex.load_file(self.db)) as offline:
                self.assertTrue(offline.is_loaded)
            self.assertFalse(MapIndex.load_runtime(self.db, self.detect()).is_loaded)

    def test_bad_metadata_columns_values_and_json(self):
        for statement in (
            "ALTER TABLE nodes RENAME COLUMN x TO missing_x",
            "UPDATE nodes SET z='NaN'",
            "UPDATE prefabs SET semaphores_json='['",
            "UPDATE prefabs SET semaphores_json='[null]'",
            "UPDATE meta SET value='-1' WHERE key='sector_count'",
            "UPDATE meta SET value='1' WHERE key='untrusted_sector_count'",
            "UPDATE prefabs SET trust_flags=128",
            "DELETE FROM meta WHERE key='unknown_override_risk'",
            "UPDATE meta SET value='{}' WHERE key='integrity_summary_json'",
            "UPDATE meta SET value='1e9' WHERE key='traffic_light_prefab_count'",
        ):
            with self.subTest(statement=statement):
                self.build()
                self.sql(statement)
                with contextlib.closing(MapIndex.load_runtime(self.db, self.detect())) as idx:
                    self.assertFalse(idx.is_loaded, statement)

    def test_invalid_non_header_page(self):
        self.build()
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='roads'").fetchone()[0]
            size = conn.execute("PRAGMA page_size").fetchone()[0]
        with self.db.open("r+b") as db:
            db.seek((page - 1) * size)
            db.write(bytes(size))
        self.assertFalse(MapIndex.load_runtime(self.db, self.detect()).is_loaded)

    def test_runtime_fault_revokes_once_and_delivers_same_telemetry(self):
        self.build()
        engine = self.engine()
        old = engine.map_index
        with patch.object(
            old, "lookup_semaphore_timing_near", side_effect=sqlite3.DatabaseError("bad page")
        ) as lookup, patch.object(engine.announcer, "cancel_pending") as revoke, patch(
            "ets2_greenlight.engine.logger.error"
        ) as error:
            for k in range(6):
                engine.telemetry_reader.snap = mc._make_tel(2 + k / 10, z=1)
                frame = engine.step_once(2 + k / 10)
                self.assertIs(frame, engine.latest_frame)
                self.assertEqual(frame.telemetry.timestamp_mono, 2 + k / 10)
                self.assertFalse(frame.speed_assist.ahead_active or frame.highway_exit.active)
                self.assertEqual(frame.degradation.overall_mode, "no_map_index")
                self.assertFalse(frame.preview.current.timing_snapshot.map_timing_available)
            self.assertTrue(revoke.called)
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(error.call_count, 1)
        self.assertTrue(engine.maybe_auto_rebuild_map_index())
        engine.map_builder.wait(5)
        self.assertTrue(engine.map_index.is_loaded)
        self.assertFalse(engine.maybe_auto_rebuild_map_index())

    def test_offline_disk_change_rechecked_without_route(self):
        self.build()
        engine = self.engine()
        engine.telemetry_reader.snap.status = ChannelStatus.OFFLINE
        self.sql("DROP TABLE roads")
        engine.refresh_environment()
        self.assertFalse(engine.map_index.is_loaded)
        self.assertEqual(engine.step_once(2).degradation.overall_mode, "no_map_index")

    def test_profile_reconnect_and_recovery_from_failed_env(self):
        self.build()
        engine = self.engine()
        engine.telemetry_reader.snap.status = ChannelStatus.OFFLINE
        engine.step_once(1)
        self.profile("Second", ["absent"])
        engine.telemetry_reader.snap = mc._make_tel(2)
        self.assertEqual(engine.step_once(2).degradation.overall_mode, "no_map_index")
        engine.refresh_environment()
        self.assertFalse(engine.maybe_auto_rebuild_map_index())
        self.profile("First")
        engine.refresh_environment()
        self.assertTrue(engine.map_index.is_loaded)

    def test_live_watch_wakes_on_reload(self):
        self.build()
        engine = self.engine()
        engine.start()
        self.profile("Changed")
        engine._watch_wake.set()
        expected = self.detect().map_fingerprint
        end = time.monotonic() + 6
        while time.monotonic() < end and engine.map_index.map_fingerprint != expected:
            time.sleep(0.02)
        self.assertEqual(engine.map_index.map_fingerprint, expected)
        self.assertTrue(engine.map_index.is_loaded)

    def test_reordered_and_empty_activation_batch(self):
        for name in ("A", "B"):
            pa._create_zip_with_encrypted_entries(self.mods / f"{name}.scs", {"readme.txt": b"text"})
        self.profile("First", ["A", "B"])
        initial = self.detect()
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(
                "[mods] Active 2 mods\n[mods] Active local mod B (name: B)\n[mods] Active local mod A (name: A)\n"
            )
        new = self.detect()
        self.assertEqual(new.active_mods, initial.active_mods[::-1])
        self.assertNotEqual(new.map_fingerprint, initial.map_fingerprint)
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write("Set profile finished: 'Next'\n[mods] Active 0 mods\n")
        self.assertEqual(self.detect().active_mods, [])
        self.assertFalse(self.detect().errors)

    def test_missing_and_truncated_log_no_fallback(self):
        self.log.unlink()
        self.assertTrue(self.detect().errors)
        self.assertEqual(self.detect().docs_dir, self.docs)
        self.profile("First")
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write("[mods] Active 2 mods\n")
        self.assertIn("incomplete_mod_list", self.detect().errors)

    def test_disappearing_archive(self):
        self.profile("First", ["Cosmetic"])
        path = self.mods / "Cosmetic.scs"
        pa._create_zip_with_encrypted_entries(path, {"readme.txt": b"ok"})
        env = self.detect()
        self.build()
        path.unlink()
        self.assertEqual(self.builder.build_sync(env=env).state, "failed")
        self.assertFalse(self.engine().map_index.is_loaded)

    def test_dlc_failure_is_not_cached(self):
        (self.game / "dlc_dummy.scs").write_bytes(b"x")
        with patch.object(
            builder, "probe_dlc_has_map_content", side_effect=[OSError("busy"), False]
        ) as probe:
            self.assertTrue(self.detect().errors)
            self.assertFalse(self.detect().errors)
            self.assertEqual(probe.call_count, 2)

    def test_directory_override_same_size_same_time(self):
        path = self.mods / "Directory" / "def" / "world" / "test.sii"
        path.parent.mkdir(parents=True)
        self.profile("First", ["Directory"])
        path.write_bytes(b"1234")
        before = self.detect()
        stat = path.stat()
        path.write_bytes(b"5678")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertNotEqual(before.map_fingerprint, self.detect().map_fingerprint)

    def test_boundaries_and_bidirectional_negative_cells(self):
        idx = MapIndex()
        idx._untrusted_sectors[(-1, -1)] = "test"
        self.assertAlmostEqual(idx.first_untrusted_fraction(-4010, -3970, -3910, -4070), 0.1)
        self.assertAlmostEqual(idx.first_untrusted_fraction(-3910, -4070, -4010, -3970), 0.7)
        self.assertIsNone(idx.first_untrusted_fraction(-4010, -3990, -3990, -4010))
        self.assertEqual(idx.first_untrusted_fraction(-4010, -3900, -4000, -3900), 1)
        self.assertEqual(idx.first_untrusted_fraction(-4000, -3900, -4010, -3900), 0)
        self.assertIsNone(idx.first_untrusted_fraction(0, -3900, 0, -3800))
        self.assertIsNone(idx.first_untrusted_fraction(-20, 0, -30, 0))
        self.assertEqual(idx.first_untrusted_fraction(-12000, -2000, 4000, -2000), 0.5)

    def test_no_navigation_target_across_boundary_has_no_static_timing(self):
        self.build()
        engine = self.engine()
        engine.map_index._untrusted_sectors[(0, -1)] = "test"
        with patch.object(engine.map_index, "lookup_semaphore_timing_near", side_effect=AssertionError):
            frame = engine.step_once(1)
        self.assertFalse(frame.preview.current.timing_snapshot.map_timing_available)

    def test_timing_namespaced_within_process(self):
        engine = self.engine()
        engine.timing.register_verified_timing("shared", mode="direct_verified", green_duration_sec=20)
        engine.timing.save_cache()
        self.profile("Other")
        engine.refresh_environment()
        self.assertIsNone(engine.timing.get_verified_profile("shared"))
        self.profile("First")
        engine.refresh_environment()
        self.assertEqual(engine.timing.get_verified_profile("shared").green_duration_sec, 20)

    def test_no_probe_or_static_replay_in_pure_sdk(self):
        self.cfg.map_runtime_mode = "pure_sdk"
        self.cfg.map_compat_mode = True
        with patch("ets2_greenlight.engine.detect_ets2_environment", side_effect=AssertionError):
            engine = self.engine()
            self.assertFalse(engine.maybe_auto_rebuild_map_index())
        idx = MagicMock()
        report = replay_session_file(
            Path(__file__).parents[1] / "samples/synthetic_ab_demo.jsonl", config=self.cfg, map_index=idx
        )
        self.assertEqual(report.total_frames, 290)
        self.assertEqual(report.route_indexed_frames, 0)
        self.assertFalse(idx.mock_calls)

    def test_single_owner_and_final_cancel(self):
        self.db.write_bytes(b"preserved")
        barrier = threading.Barrier(3)
        entered = threading.Event()
        release = threading.Event()
        answers = []
        env = self.detect()

        def before_swap():
            entered.set()
            release.wait(5)

        def start():
            barrier.wait(timeout=5)
            answers.append(self.builder.build_async(env=env, before_swap=before_swap))

        threads = [threading.Thread(target=start) for _ in range(2)]
        for worker in threads:
            worker.start()
        barrier.wait(timeout=5)
        for worker in threads:
            worker.join(5)
        self.assertTrue(entered.wait(5))
        self.builder.cancel()
        release.set()
        self.builder.wait(5)
        self.assertCountEqual(answers, [True, False])
        self.assertEqual(self.builder.status.state, "cancelled")
        self.assertEqual(self.db.read_bytes(), b"preserved")
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_stale_without_explicit_mode_change(self):
        engine = self.engine()

        def progress(st):
            self.profile("Other")

        self.assertTrue(engine.rebuild_map_index_async(on_progress=progress))
        engine.map_builder.wait(5)
        self.assertEqual(engine.map_builder.status.state, "cancelled")
        self.assertFalse(engine.map_index.is_loaded)
        self.assertFalse(self.db.exists())

    def test_close_during_build(self):
        engine = self.engine()
        entered = threading.Event()

        def progress(st):
            entered.set()
            engine._stop_event.wait(3)

        self.assertTrue(engine.rebuild_map_index_async(on_progress=progress))
        self.assertTrue(entered.wait(3))
        engine.stop()
        self.assertFalse(engine.map_builder._thread.is_alive())
        self.assertFalse(self.db.exists())
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_fast_success_and_cancelled_notices_once(self):
        engine = self.engine()
        window = MagicMock(engine=engine, cfg=engine.cfg)
        window._last_map_task = 0
        window._map_notice_clear_mono = None
        self.assertTrue(engine.maybe_auto_rebuild_map_index())
        engine.map_builder.wait(5)
        self.assertTrue(engine.map_index.is_loaded)
        for _ in range(2):
            GreenLightWindow._sync_map_build_notices(window, 1)
        self.assertEqual(window._set_footer.call_count, 1)
        self.assertTrue(engine.rebuild_map_index_async(on_progress=lambda _: engine.map_builder.cancel()))
        engine.map_builder.wait(5)
        GreenLightWindow._sync_map_build_notices(window, 2)
        self.assertEqual(engine.map_builder.status.state, "cancelled")
        self.assertEqual(window._set_footer.call_count, 2)
        self.assertFalse(window.root.after.called)

    def test_jsonl_numeric_fields_and_private_strings(self):
        with patch.dict(os.environ, {"USERNAME": "12345", "COMPUTERNAME": "AlphaHost"}):
            recorder = SessionRecorder(self.root, "sample")
            recorder.write_event(
                "sample",
                {"counter": 12345, "location": r"D:\Private\folder\asset.scs", "machine": "alphahost"},
            )
            recorder.close()
            value = json.loads(recorder.file_path.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(value["counter"], 12345)
            self.assertNotIn("Private", value["location"])
            self.assertNotIn("alphahost", value["machine"])
        self.assertNotIn("澜", sanitize_text("档案澜", extra_redactions=("澜",)))
