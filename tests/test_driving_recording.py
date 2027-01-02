"""Exercise rotation, bounded snapshots and offline playback on real JSONL streams."""

from concurrent.futures import ThreadPoolExecutor
import errno
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
import zipfile

from ets2_greenlight import driving_log, replay
from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_log import export_session, list_sessions
from ets2_greenlight.green_wave_logger import GreenWaveDebugLogger
from ets2_greenlight.highway_exit_logger import HighwayExitDiagLogger
from ets2_greenlight.models import (
    AnnounceDecision, ChannelStatus, EngineFrame, PreviewState, RouteNode, RouteSnapshot,
    SemaphoreSnapshot, TargetMatchResult, TelemetrySnapshot,
)
from ets2_greenlight.recorder import MIB, SessionRecorder, frame_paths


def read_lines(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


class RecordingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = AppConfig(recording_dir=temp.name, toll_enabled=True, speed_hud_y=-1)
        self.zip = self.root / "行车日志.zip"

    def start(self, name="a12345bc", **kwargs):
        rec = SessionRecorder(self.root, name, config=self.cfg, **kwargs)
        self.addCleanup(rec.close)
        rec.update_context(self.cfg, "aabbccddeeff11223344", "1.62.4.2s")
        return rec

    def frame(self, rec, seq, *, count=8, variant=0, rerouted=False):
        ts = rec.created_mono + seq / 10
        nodes = [RouteNode(i + 1, 10000 - seq, 500 - seq / 10) for i in range(count)]
        if variant:
            nodes[2] = RouteNode(variant, 10000 - seq, 500 - seq / 10)
        route = RouteSnapshot(ts, ChannelStatus.ONLINE if count else ChannelStatus.ONLINE_EMPTY,
                              nodes, "0123456789ab" if count else "", rerouted)
        return EngineFrame(ts, rec.session_id, seq, TelemetrySnapshot(ts, ChannelStatus.ONLINE),
                           SemaphoreSnapshot(ts, ChannelStatus.ONLINE), route, TargetMatchResult(), None,
                           PreviewState(), AnnounceDecision("OBSERVING"))

    def manifest(self):
        with zipfile.ZipFile(self.zip) as archive:
            return json.loads(archive.read("manifest.json"))

    def test_over_100_mib_continues_with_bounded_parts_and_early_events(self):
        rec = self.start()
        rec.write_event("toll", {"event": "hide", "frame_seq": 1, "reason": "competing"})
        # Numeric candidate data produces >120 MiB without escaping or compression.
        frame = self.frame(rec, 1)
        frame.match.phase_breakdown = [{"samples": [123456789] * 61000}]
        for seq in range(1, 211):
            frame.timestamp_mono = rec.created_mono + seq / 10
            frame.frame_seq = seq
            rec.write_frame(frame)
            if seq % 10 == 0:
                rec.flush()
        rec.close()
        self.assertEqual(rec.frames_written, 210)
        parts = frame_paths(rec.file_path)
        self.assertEqual(len(parts), 5)
        self.assertGreaterEqual(rec._frames.number, 7)
        self.assertLessEqual(sum(p.stat().st_size for p in parts), 100 * MIB)
        indices = []
        for path in parts:
            self.assertLessEqual(path.stat().st_size, 20 * MIB)
            with path.open("rb") as stream:
                header = json.loads(next(stream))
                self.assertEqual(header["session_id"], rec.session_id)
                for raw in stream:
                    row = json.loads(raw)
                    self.assertEqual(row["session_id"], rec.session_id)
                    self.assertAlmostEqual(row["timestamp_mono"], rec.created_mono + row["frame_seq"] / 10, places=3)
                    indices.append(row["frame_seq"])
        self.assertGreater(indices[0], 1)
        self.assertEqual(indices, list(range(indices[0], 211)))
        events = read_lines(next(self.root.glob("*.events*.jsonl")))
        self.assertIn("competing", [r.get("reason") for r in events])
        self.assertFalse(any(rec.dropped.values()))

    def test_independent_segment_uses_current_route_after_first_part_deleted(self):
        rec = self.start()
        rec._frames.limit = 44000
        for seq in range(1, 13):
            rec.write_frame(self.frame(rec, seq, count=650))
        rec.close()
        parts = frame_paths(rec.file_path)
        self.assertGreaterEqual(len(parts), 3)
        parts[0].unlink()
        expected = []
        for part in parts[1:]:
            header, first, *rest = read_lines(part)
            seq = first["frame_seq"]
            self.assertEqual(header["stream"], "part")
            self.assertEqual(len(first["route"]["nodes_snapshot"]), 650)
            self.assertEqual(first["route"]["nodes_snapshot"][-1], [650, 10000 - seq, 500 - seq / 10])
            self.assertTrue(all("nodes_snapshot" not in r["route"] for r in rest))
            expected.extend([seq] + [r["frame_seq"] for r in rest])
        self.assertEqual(expected, list(range(expected[0], 13)))
        info, = list_sessions(self.cfg)
        self.assertTrue(info.rotated and info.incomplete)
        export_session(info, self.zip)
        self.assertEqual(self.manifest()["first_frame"], expected[0])
        for path in (parts[1], self.zip):
            seen = []
            original = replay._deserialize_route

            def observe(data, cache):
                result = original(data, cache)
                seen.append(len(result[0].nodes))
                return result

            with patch.object(replay, "_deserialize_route", side_effect=observe):
                report = replay.replay_session_file(path)
            self.assertEqual(report.total_frames, len(expected))
            self.assertEqual(seen, [650] * len(expected))

    def test_cancel_reroute_and_same_digest_replanning_at_boundary(self):
        rec = self.start()
        for seq in (1, 2):
            rec.write_frame(self.frame(rec, seq))
        rec.flush()
        rec._frames.limit = rec._frames.size + 1
        rec.write_frame(self.frame(rec, 3, count=0, rerouted=True))
        rec.write_frame(self.frame(rec, 4, count=0))
        rec.flush()
        rec._frames.limit = 100000
        rec.write_frame(self.frame(rec, 5))
        rec.write_frame(self.frame(rec, 6, rerouted=True))
        rec.write_frame(self.frame(rec, 7, variant=99))
        rec.write_frame(self.frame(rec, 8, variant=99))
        rec.close()
        rows = [row for part in frame_paths(rec.file_path) for row in read_lines(part)[1:]]
        self.assertEqual([r["frame_seq"] for r in rows if "nodes_snapshot" in r["route"]], [1, 5, 6, 7])
        self.assertEqual(rows[6]["route"]["nodes_snapshot"][2][0], 99)
        self.assertFalse(rows[2]["route"]["head_uids"])
        self.assertEqual(replay.replay_session_file(rec.file_path).total_frames, 8)

    def test_sdk_limit_replan_on_new_part_and_offline_recovery(self):
        rec = self.start()
        rec.write_frame(self.frame(rec, 1, count=6000))
        rec.write_frame(self.frame(rec, 2, count=6000))
        rec.flush()
        rec._frames.limit = rec._frames.size + 1
        rec.write_frame(self.frame(rec, 3, count=6000, variant=7777, rerouted=True))
        rec.flush()
        rec._frames.limit = 20 * MIB
        rec.write_frame(self.frame(rec, 4, count=6000, variant=7777))
        offline = self.frame(rec, 5, count=0)
        offline.route.status = ChannelStatus.OFFLINE
        rec.write_frame(offline)
        rec.write_frame(self.frame(rec, 6, count=6000, variant=7777))
        rec.write_frame(self.frame(rec, 7, count=0, rerouted=True))
        rec.write_frame(self.frame(rec, 8, count=6000, variant=8888))
        rec.close()
        first, second = frame_paths(rec.file_path)
        first.unlink()
        rows = read_lines(second)[1:]
        self.assertEqual([r["frame_seq"] for r in rows if "nodes_snapshot" in r["route"]], [3, 6, 8])
        cache = {}
        actual = []
        for row in rows:
            route, full = replay._deserialize_route(row["route"], cache)
            if full:
                self.assertEqual(len(route.nodes), 6000)
                actual.append((route.nodes[2].node_uid, route.nodes[-1].distance_to_end_m))
            else:
                self.assertFalse(route.nodes or cache)
                actual.append(None)
        self.assertEqual(actual, [(7777, 9997), (7777, 9997), None, (7777, 9994), None, (8888, 9992)])
        self.assertEqual(replay.replay_session_file(second).total_frames, 6)

    def test_queue_pressure_reserves_events_and_reanchors_after_dropped_cancel(self):
        rec = self.start()
        started, resume = Event(), Event()
        write = rec._write_frame

        def stall(*args):
            started.set()
            self.assertTrue(resume.wait(5))
            write(*args)

        with patch.object(rec, "_write_frame", stall):
            rec.write_frame(self.frame(rec, 1))
            try:
                self.assertTrue(started.wait(2))
                for seq in range(2, 501):
                    rec.write_frame(self.frame(rec, seq, count=0 if seq == 500 else 8))
                rec.write_event("toll", {"event": "cancel", "reason": "reroute"})
                self.assertGreater(rec.dropped["frames"], 0)
                self.assertEqual(rec.dropped["events"], 0)
            finally:
                resume.set()
            rec.flush()
        rec.write_frame(self.frame(rec, 501))
        rec.close()
        info, = list_sessions(self.cfg)
        export_session(info, self.zip)
        manifest = self.manifest()
        self.assertIn("write_or_queue_loss", manifest["issues"])
        self.assertIn("frame_gap", manifest["issues"])
        self.assertEqual(manifest["frames"] + manifest["dropped"]["frames"], 501)
        self.assertEqual(manifest["events"], 1)
        self.assertEqual(read_lines(rec.file_path)[-1]["route"]["nodes_snapshot"][0][1], 9499)

    def test_snapshot_survives_concurrent_rotation_and_new_events(self):
        rec = self.start()
        rec._frames.limit = 18500
        for i in range(1, 9):
            rec.write_frame(self.frame(rec, i))
        rec.write_event("toll", {"event": "start"})
        info, = list_sessions(self.cfg, rec)
        self.assertTrue(info.active)
        started, resume = Event(), Event()
        scan = driving_log._scan

        def delayed(*args, **kwargs):
            started.set()
            self.assertTrue(resume.wait(10))
            return scan(*args, **kwargs)

        with ThreadPoolExecutor(1) as pool, patch.object(driving_log, "_scan", delayed):
            result = pool.submit(export_session, info, self.zip, rec)
            try:
                self.assertTrue(started.wait(5))
                rec.write_event("toll", {"event": "done"})
                for i in range(9, 35):
                    rec.write_frame(self.frame(rec, i))
                rec.flush()
                self.assertEqual(rec.frames_written, 34)
                self.assertFalse(any(self.root.glob("*.part000001.jsonl")))
            finally:
                resume.set()
            self.assertEqual(result.result(timeout=10), self.zip)
        self.assertFalse(any(rec.dropped.values()))
        self.assertEqual(replay.replay_session_file(self.zip).total_frames, 8)
        with zipfile.ZipFile(self.zip) as archive:
            events = [json.loads(row) for row in archive.read("events.jsonl").splitlines()]
            self.assertEqual([e["event"] for e in events if e.get("event_type") == "toll"], ["start"])
        rec.close()
        export_session(info, self.zip, rec)
        self.assertEqual(self.manifest()["last_frame"], 34)
        self.assertTrue(self.manifest()["incomplete"])

    def test_legacy_privacy_invalid_lines_and_only_selected_files(self):
        path = self.root / "session_20261231_120000_12345678.jsonl"
        frame = json.loads((Path(__file__).parents[1] / "samples/synthetic_ab_demo.jsonl").read_bytes().splitlines()[1])
        frame.update(session_id="12345678", username="private-user", message=r"C:\Users\private-user\game")
        header = dict(record_type="session_header", created_local="2026-12-31T12:00:00",
                      session_id="12345678", config={"active_voice_pack": "private-voice", "sample_hz": 10})
        event = dict(record_type="event", event_type="toll", event="start", steam_id=76561198765432100,
                     note="76561198765432100", private_key="private-key")
        path.write_bytes(b"\n".join(json.dumps(r).encode() for r in (header, frame, event)) + b'\n\xff\n{"rec')
        for name in ("game.scs", "private.pem", "save.sii", "session_other.jsonl"):
            (self.root / name).write_bytes(b"unrelated")
        info, = list_sessions(self.cfg)
        self.assertTrue(info.incomplete)
        self.assertFalse(info.rotated)
        export_session(info, self.zip)
        with zipfile.ZipFile(self.zip) as archive:
            self.assertEqual(set(archive.namelist()), {"session.jsonl", "events.jsonl", "manifest.json", "config.json"})
            contents = b"".join(archive.read(n) for n in archive.namelist())
            for forbidden in (b"private-", b"76561198765432100", b"unrelated"):
                self.assertNotIn(forbidden, contents)
            self.assertIn(b"start", archive.read("events.jsonl"))
        self.assertEqual(self.manifest()["damaged_rows"], 2)
        self.assertIsNone(self.manifest()["recorded_by"])
        self.assertEqual(replay.replay_session_file(self.zip).total_frames, 1)

    def test_partial_write_disk_full_then_recovery_and_abrupt_exit(self):
        rec = self.start()
        rec.write_frame(self.frame(rec, 1))
        rec.flush()
        handle = rec._frames.handle
        real_write = handle.write

        def disk_full(line):
            real_write(line[:100])
            raise OSError(errno.ENOSPC, "full")

        with patch.object(handle, "write", disk_full):
            rec.write_frame(self.frame(rec, 2))
            rec.flush()
        rec.write_frame(self.frame(rec, 3))
        rec.close()
        self.assertEqual(rec.dropped["frames"], 1)
        info, = list_sessions(self.cfg)
        self.assertTrue(info.incomplete)
        export_session(info, self.zip)
        self.assertEqual(self.manifest()["dropped"]["frames"], 1)
        self.assertEqual(replay.replay_session_file(self.zip).total_frames, 2)
        # Simulate an unclean exit by removing the independent close marker.
        next(self.root.glob("*.events*.jsonl")).unlink()
        export_session(info, self.zip)
        self.assertIn("missing_session_end", self.manifest()["issues"])

    def test_failed_export_preserves_existing_destination(self):
        rec = self.start()
        rec.write_frame(self.frame(rec, 1))
        info, = list_sessions(self.cfg, rec)
        self.zip.write_bytes(b"old")
        with patch.object(zipfile.ZipFile, "writestr", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                export_session(info, self.zip, rec)
        self.assertEqual(self.zip.read_bytes(), b"old")
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_retention_removes_entire_old_sessions_and_bounds_events(self):
        legacy = self.root / "session_20200101_010101_abc12345.jsonl"
        legacy.write_bytes(b"x" * MIB)
        other = self.root / "unrelated.jsonl"
        other.write_bytes(b"retain")
        rec = self.start(max_files=2, max_total_mb=1)
        for i in range(50):
            rec.write_event("sample", dict(value=[123456789] * 1150, ordinal=i))
        rec.write_frame(self.frame(rec, 1))
        rec.close()
        self.assertFalse(legacy.exists())
        self.assertLessEqual(sum(p.stat().st_size for p in self.root.glob("session_*.jsonl")), MIB)
        self.assertEqual(len(list(self.root.glob("*.events*.jsonl"))), 4)
        info, = list_sessions(self.cfg)
        export_session(info, self.zip)
        self.assertIn("events_evicted_or_missing", self.manifest()["issues"])
        self.assertEqual(self.manifest()["recorded_by"], "1.5.4-beta")
        self.assertEqual(self.manifest()["map_fingerprint"], "aabbccddeeff11223344")
        newer = self.start("bbb12345", max_files=1)
        newer.write_frame(self.frame(newer, 1))
        newer.close()
        self.assertFalse(any(self.root.glob("*a12345bc*")))
        self.assertEqual(other.read_bytes(), b"retain")

    def test_small_budget_still_accepts_full_sdk_snapshot(self):
        rec = self.start(max_total_mb=1)
        for seq in range(1, 5):
            frame = self.frame(rec, seq, rerouted=True)
            frame.route.nodes = [
                RouteNode(7122087655705154437 + i, 900000 - i * 43.241, 40000 - i * 2.4)
                for i in range(6000)
            ]
            rec.write_frame(frame)
        rec.close()
        self.assertEqual(rec.frames_written, 4)
        self.assertFalse(any(rec.dropped.values()))
        info, = list_sessions(self.cfg)
        self.assertLessEqual(info.size_bytes, MIB)
        self.assertTrue(info.rotated)
        self.assertEqual(len(read_lines(rec.file_path)[1]["route"]["nodes_snapshot"]), 6000)

    def test_empty_and_invalid_sessions_are_not_offered(self):
        self.start().close()
        self.assertFalse(list(self.root.glob("session_*")))
        (self.root / "session_20261231_010101_bad.jsonl").write_bytes(b"{}\npartial")
        self.assertEqual(list_sessions(self.cfg), [])

    def test_waiting_for_game_defaults_to_last_drive_and_rejects_corrupt_telemetry(self):
        past = self.start("abbabbaa")
        past.write_frame(self.frame(past, 1))
        past.close()
        broken = read_lines(past.file_path)[1]
        broken["frame_seq"] = 2
        broken["telemetry"]["world_z"] = "bad"
        with past.file_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(broken) + "\n")
        current = self.start()
        wait = self.frame(current, 1, count=0)
        wait.telemetry.status = ChannelStatus.OFFLINE
        current.write_frame(wait)
        selected, other = list_sessions(self.cfg, current)
        self.assertEqual(selected.session_id, past.session_id)
        self.assertTrue(other.active)
        export_session(selected, self.zip, current)
        self.assertEqual(self.manifest()["damaged_rows"], 1)
        self.assertEqual(self.manifest()["frames"], replay.replay_session_file(self.zip).total_frames)
        current.write_frame(self.frame(current, 2))
        self.assertTrue(list_sessions(self.cfg, current)[0].active)

    def test_cleanup_failure_does_not_lose_a_successfully_written_frame(self):
        rec = self.start()
        with patch.object(rec, "_retention", side_effect=PermissionError):
            rec.write_frame(self.frame(rec, 1))
            rec.flush()
        rec.close()
        self.assertEqual(rec.frames_written, 1)
        self.assertEqual(rec.dropped["frames"], 0)
        self.assertEqual(replay.replay_session_file(rec.file_path).total_frames, 1)

    def test_auxiliary_loggers_survive_open_and_write_failures(self):
        blocked = self.root / "unwritable"
        blocked.touch()
        frame = self.frame(self.start(), 1)
        for directory in (blocked, self.root):
            highway = HighwayExitDiagLogger(directory, "abcdef12")
            wave = GreenWaveDebugLogger(directory, session_id="abcdef12", enabled=True)
            self.addCleanup(highway.close)
            self.addCleanup(wave.close)
            if directory == self.root:
                with patch.object(highway._fh, "write", side_effect=OSError(errno.ENOSPC, "full")):
                    highway._write_raw({"event": "test"})
                with patch.object(wave._fh, "write", side_effect=OSError(errno.ENOSPC, "full")):
                    wave.observe_frame(1, frame.telemetry, frame.preview, frame.green_wave)
            self.assertIsNone(highway._fh)
            self.assertIsNone(wave._fh)
