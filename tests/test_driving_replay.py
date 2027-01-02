"""Driving log privacy, compatibility and interrupted-session replay."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from ets2_greenlight.cli import _cmd_replay
from ets2_greenlight.config import AppConfig
from ets2_greenlight.driving_privacy import safe_config, sanitize_record
from ets2_greenlight.replay import replay_session_file


class DrivingPrivacyTests(unittest.TestCase):
    def test_configuration_contains_only_replay_settings(self):
        cfg = AppConfig(
            toll_enabled=True, speed_hud_y=-1, map_runtime_mode="smart_compat",
            active_voice_pack="PrivateVoice", approved_mod_environment="PrivateMod",
            recording_dir="SecretDrive", ets2_docs_dir="PrivateDocs", status_api_host="PrivateMachine",
        )
        exported = safe_config(cfg)
        self.assertTrue(exported["toll_enabled"])
        self.assertEqual(exported["speed_hud_y"], -1)
        self.assertEqual(exported["map_runtime_mode"], "smart_compat")
        self.assertNotIn("Private", json.dumps(exported))
        self.assertNotIn("Secret", json.dumps(exported))
        self.assertEqual(safe_config(dict(exported, sample_hz="Private", map_runtime_mode="Secret")),
                         {k: v for k, v in exported.items() if k not in ("sample_hz", "map_runtime_mode")})
        AppConfig.from_dict(exported).validate()

    def test_nested_legacy_record_and_paths(self):
        uid = 7656119876543210987
        row = {
            "record_type": "frame", "route": {"nodes_snapshot": [[uid, 54.3, 1.0]], "status": "online"},
            "comment": "test-user test-host 76561198765432100", "station": str(uid),
            "event": {"steamID64": "private", "user_name": "private", "clip_label": "private:ready"},
            "privateKey": "private", "secret": "private", "unknown": 76561198765432100,
            "paths": [r"C:\Users\private name\Docs", r"\\server\private\foo", "/home/private/data",
                      "D:/private/data", "test /Users/private/data", Path("relative-private")],
            "details": ["STEAM_0:1:5555", "[U:1:5555]", "-----BEGIN RSA PRIVATE KEY-----\nprivate"],
            "config": {"sample_hz": 10, "recording_dir": "private", "map_runtime_mode": "pure_sdk"},
        }
        with patch.dict(os.environ, USERNAME="test-user", COMPUTERNAME="test-host"):
            clean = sanitize_record(row)
        self.assertEqual(clean["route"], row["route"])
        self.assertEqual(clean["station"], str(uid))
        self.assertEqual(clean["config"], {"sample_hz": 10, "map_runtime_mode": "pure_sdk"})
        for value in ("private", "test-user", "test-host", "76561198765432100", "5555"):
            self.assertNotIn(value, json.dumps(clean).lower())
        self.assertEqual(row["event"]["user_name"], "private")

    def test_username_equal_to_status_does_not_corrupt_replay(self):
        row = {"record_type": "frame", "status": "online", "message": "online"}
        with patch.dict(os.environ, USERNAME="online"):
            clean = sanitize_record(row)
        self.assertEqual(clean["record_type"], "frame")
        self.assertEqual(clean["status"], "online")
        self.assertNotIn("online", clean["message"])

    def test_numeric_username_does_not_change_route_identifiers(self):
        ids = dict(session_id="abc12345", route_hash="abc123456789", map_fingerprint="1234567890abcdef1234")
        with patch.dict(os.environ, USERNAME="12345"):
            self.assertEqual(sanitize_record(ids), ids)


class DrivingReplayTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.sample = Path(__file__).parents[1] / "samples" / "synthetic_ab_demo.jsonl"
        self.lines = self.sample.read_bytes().splitlines(keepends=True)

    def test_any_retained_part_replays_the_session_in_order(self):
        prefix = "session_20270102_103000_9e5154eb"
        first = self.root / f"{prefix}.part000009.jsonl"
        last = self.root / f"{prefix}.part000010.jsonl"
        last.write_bytes(b"".join(self.lines[145:]))
        first.write_bytes(b"".join(self.lines[:145]))
        (self.root / "session_20270102_103000_54eaa001.part000009.jsonl").write_bytes(self.lines[1])
        baseline = replay_session_file(self.sample)
        for path in (first, last):
            actual = replay_session_file(path)
            actual.source_file = baseline.source_file
            self.assertEqual(actual, baseline)

    def test_zip_replay_includes_full_nodes_and_ignores_unrelated_members(self):
        frame = json.loads(self.lines[1])
        frame["route"].update(status="online", node_count=1, route_hash="a1b2c3",
                              nodes_snapshot=[[7122087655705154437, 42, 5]])
        archive = self.root / "drive.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            output.writestr("session.jsonl", json.dumps(frame) + "\n")
            output.writestr("events.jsonl", self.lines[2])
            output.writestr("unrelated/other.txt", "other")
        result = replay_session_file(archive)
        self.assertEqual(result.total_frames, 1)
        self.assertTrue(result.has_full_route_snapshots)
        self.assertEqual(list(self.root.iterdir()), [archive])

    def test_replay_skips_corrupt_rows_and_truncated_tail(self):
        bad = json.loads(self.lines[1])
        bad["telemetry"]["world_z"] = "nan"
        log = self.root / "session_20270102_103000_9e5154eb.jsonl"
        log.write_bytes(
            self.lines[1] + b'\xff\n[]\n{"record_type":"frame"}\n' + json.dumps(bad).encode() +
            b'\n' + self.lines[2] + b'{"record_type":"fra'
        )
        self.assertEqual(replay_session_file(log).total_frames, 2)

    def test_cli_handles_damaged_or_unrelated_archives(self):
        config = AppConfig(map_runtime_mode="pure_sdk")
        path = self.root / "broken.zip"
        path.write_bytes(b"PK")
        with patch("builtins.print"):
            self.assertEqual(_cmd_replay(config, str(path), None), 1)
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("other.txt", "Other")
            self.assertEqual(_cmd_replay(config, str(path), None), 1)
