"""P4 end-to-end integration & regression tests: CoreEngine + SQLite MapIndex + Green Wave + MP3 import + v1.1 compact replay + UI smoke."""

from __future__ import annotations

import math
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave

from ets2_greenlight.config import AppConfig
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.geometry import yaw_quat_from_heading_turns
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.models import ChannelStatus, TrafficLightState
from ets2_greenlight.readers.route_reader import ROUTE_MAX_ITEMS, ROUTE_ROW_STRUCT, RouteReader
from ets2_greenlight.readers.semaphore_reader import SEMAPHORE_COUNT, SEMAPHORE_ROW_STRUCT, SemaphoreReader
from ets2_greenlight.readers.telemetry_reader import TelemetryReader, build_scs_telemetry_bytes
from ets2_greenlight.replay import replay_session_file
from ets2_greenlight.voice_pack import VoicePackManager

from test_map_index_and_routing import _create_fixture_sqlite


class _FakeShm:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read_snapshot(self) -> tuple[bytes | None, str]:
        return (self.data, "")

    def close(self) -> None:
        pass


def _pack_sems(rows: list[tuple[int, float, float, float, int, float]]) -> bytes:
    """Pack `(lamp_id, wx, wz, heading_turns, state, rem)` into 1920B ETS2LASemaphore buffer."""
    buf = bytearray(SEMAPHORE_ROW_STRUCT.size * SEMAPHORE_COUNT)
    for idx, (lid, wx, wz, hd, st, rem) in enumerate(rows):
        qw, qx, qy, qz = yaw_quat_from_heading_turns(hd)
        SEMAPHORE_ROW_STRUCT.pack_into(
            buf,
            idx * SEMAPHORE_ROW_STRUCT.size,
            wx,
            0.0,
            wz,
            0,
            0,
            qw,
            qx,
            qy,
            qz,
            1,  # TRAFFIC_LIGHT
            rem,
            st,
            lid,
        )
    return bytes(buf)


def _pack_route(uids: list[int]) -> bytes:
    buf = bytearray(ROUTE_ROW_STRUCT.size * ROUTE_MAX_ITEMS)
    for idx, uid in enumerate(uids):
        ROUTE_ROW_STRUCT.pack_into(buf, idx * ROUTE_ROW_STRUCT.size, uid, float((len(uids) - idx) * 50), 10.0)
    return bytes(buf)


class TestV11Integration(unittest.TestCase):
    def test_v11_compact_recorder_and_full_route_replay_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "map_index.sqlite"
            _create_fixture_sqlite(db_path)

            tel_shm = _FakeShm(
                build_scs_telemetry_bytes(
                    speed_mps=40.0 / 3.6,
                    speed_limit_mps=50.0 / 3.6,
                    world_x=0.0,
                    world_z=-20.0,
                    heading_turns=0.0,
                    sim_time_us=1_000_000,
                    render_time_us=1_000_000,
                    time_us=1_000_000,
                )
            )
            sem_shm = _FakeShm(
                _pack_sems(
                    [
                        (0, 0.0, -105.0, 0.0, TrafficLightState.GREEN, 12.0),
                        (0, -225.0, -120.0, 0.25, TrafficLightState.GREEN, 14.0),
                    ]
                )
            )
            route_shm = _FakeShm(_pack_route([1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008]))

            cfg = AppConfig(
                recording_enabled=True,
                recording_dir=str(root / "logs"),
                timing_cache_path=str(root / "timings.json"),
                voice_packs_dir=str(root / "vpacks"),
                map_index_path=str(db_path),
            )
            idx = MapIndex.load_file(db_path, expected_version="1.62.4.2s", expected_fingerprint="fp_test_1234")
            vm = VoicePackManager(root / "vpacks", auto_bootstrap_builtin=False)

            eng = CoreEngine(
                cfg,
                telemetry_reader=TelemetryReader(shm=tel_shm, process_checker=lambda: True),
                semaphore_reader=SemaphoreReader(shm=sem_shm),
                route_reader=RouteReader(shm=route_shm),
                map_index=idx,
                voice_manager=vm,
                dry_run_audio=True,
                auto_detect_env=False,
            )
            try:
                for step in range(8):
                    t = 100.0 + step * 0.2
                    tel_shm.data = build_scs_telemetry_bytes(
                        speed_mps=34.0 / 3.6,
                        speed_limit_mps=50.0 / 3.6,
                        world_x=0.0,
                        world_z=-10.0 - step * 1.8,
                        heading_turns=0.0,
                        sim_time_us=1_000_000 + step * 200_000,
                        render_time_us=1_000_000 + step * 200_000,
                        time_us=1_000_000 + step * 200_000,
                    )
                    sem_shm.data = _pack_sems(
                        [
                            (0, 0.0, -105.0, 0.0, TrafficLightState.GREEN, 14.0 - step * 0.2),
                            (0, -225.0, -120.0, 0.25, TrafficLightState.GREEN, 16.0 - step * 0.2),
                        ]
                    )
                    fr = eng.step_once(now_mono=t)
                self.assertEqual(fr.preview.route_mode, "route_indexed")
                self.assertTrue(fr.preview.both_live_visible)
                self.assertTrue(fr.green_wave.active, msg=f"reject={fr.green_wave.reject_reason}")
                rec_path = eng.recorder.file_path
            finally:
                eng.stop()

            self.assertIsNotNone(rec_path)
            idx2 = MapIndex.load_file(db_path, expected_version="1.62.4.2s", expected_fingerprint="fp_test_1234")
            try:
                rep = replay_session_file(rec_path, config=cfg, map_index=idx2)
                self.assertTrue(rep.has_full_route_snapshots)
                self.assertEqual(rep.route_indexed_frames, 8)
                self.assertGreater(rep.greenwave_active_frames, 0)
            finally:
                idx2.close()

    def test_mp3_import_decodes_and_normalizes(self) -> None:
        ffmpeg_exe = shutil.which("ffmpeg")
        if not ffmpeg_exe:
            self.skipTest("ffmpeg not installed to synthesize mp3 fixture")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wav_p = root / "src.wav"
            mp3_p = root / "ready.mp3"
            sr = 22050
            n = int(sr * 0.35)
            pcm = b"".join(struct.pack("<h", int(10000 * math.sin(2.0 * math.pi * 600.0 * i / sr))) for i in range(n))
            with wave.open(str(wav_p), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(pcm)
            subprocess.run([ffmpeg_exe, "-y", "-v", "error", "-i", str(wav_p), str(mp3_p)], check=True, timeout=15)

            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            info = vm.import_pack_from_path(mp3_p, pack_name="MP3单条测试", switch_after=True)
            self.assertIn("ready", info.clips)
            self.assertGreater(info.clips["ready"].duration_ms, 200.0)
            clip = vm.resolve_event("ready")
            self.assertIsNotNone(clip)
            self.assertEqual(clip.sample_rate, 22050)


if __name__ == "__main__":
    unittest.main()
