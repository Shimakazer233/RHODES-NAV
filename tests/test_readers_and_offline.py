"""Offline unit tests for shared memory readers, error handling, cross-block math, and guards."""

from __future__ import annotations

import math
from pathlib import Path
import struct
import tempfile
import unittest

from ets2_greenlight.audio import VoiceAnnouncer
from ets2_greenlight.config import AppConfig
from ets2_greenlight.geometry import (
    global_position,
    heading_turns_to_forward_xz,
    relative_longitudinal_lateral,
    yaw_quat_from_heading_turns,
)
from ets2_greenlight.models import ChannelStatus, SemaphoreKind, TrafficLightState
from ets2_greenlight.readers.route_reader import ROUTE_ROW_STRUCT, ROUTE_SIZE, RouteReader, decode_route_bytes
from ets2_greenlight.readers.semaphore_reader import (
    SEMAPHORE_ROW_STRUCT,
    SEMAPHORE_SIZE,
    SemaphoreReader,
    decode_semaphore_bytes,
)
from ets2_greenlight.readers.telemetry_reader import TelemetryReader, build_scs_telemetry_bytes
from ets2_greenlight.win_shm import InMemorySharedMemory, SingleInstanceGuard


def pack_semaphore_buffer(rows: list[tuple]) -> bytes:
    buf = bytearray(SEMAPHORE_SIZE)
    for i, r in enumerate(rows[:40]):
        SEMAPHORE_ROW_STRUCT.pack_into(buf, i * SEMAPHORE_ROW_STRUCT.size, *r)
    return bytes(buf)


class TestReadersAndOffline(unittest.TestCase):
    def test_missing_mapping_is_offline(self) -> None:
        sem_reader = SemaphoreReader(InMemorySharedMemory(None, "mapping_not_found"))
        snap = sem_reader.read(now_mono=1.0)
        self.assertEqual(snap.status, ChannelStatus.OFFLINE)

        tel_reader = TelemetryReader(
            InMemorySharedMemory(None, "mapping_not_found"),
            process_checker=lambda: False,
        )
        tsnap = tel_reader.read(now_mono=1.0)
        self.assertEqual(tsnap.status, ChannelStatus.OFFLINE)
        self.assertFalse(tsnap.game_running)

    def test_all_zero_buffer_distinguishes_uninitialized_vs_online_empty(self) -> None:
        zeros = bytes(SEMAPHORE_SIZE)
        unconfirmed = decode_semaphore_bytes(zeros, 1.0, producer_confirmed_online=False)
        self.assertEqual(unconfirmed.status, ChannelStatus.UNINITIALIZED_ZERO)

        confirmed = decode_semaphore_bytes(zeros, 1.0, producer_confirmed_online=True)
        self.assertEqual(confirmed.status, ChannelStatus.ONLINE_EMPTY)

        tel_reader = TelemetryReader(InMemorySharedMemory(bytes(32 * 1024)), process_checker=lambda: True)
        self.assertEqual(tel_reader.read(1.0).status, ChannelStatus.UNINITIALIZED_ZERO)

    def test_wrong_length_rejected(self) -> None:
        snap = decode_semaphore_bytes(b"\x00" * 100, 1.0)
        self.assertEqual(snap.status, ChannelStatus.SIZE_MISMATCH)

        rsnap = decode_route_bytes(b"\x01" * 17, 1.0)
        self.assertEqual(rsnap.status, ChannelStatus.SIZE_MISMATCH)

    def test_gates_unknown_states_and_abnormal_floats_filtered(self) -> None:
        qw, qx, qy, qz = yaw_quat_from_heading_turns(0.0)
        rows = [
            # Valid traffic light
            (10.0, 0.0, -40.0, 0, 0, qw, qx, qy, qz, SemaphoreKind.TRAFFIC_LIGHT, 8.0, TrafficLightState.RED, 101),
            # Gate -> excluded
            (12.0, 0.0, -30.0, 0, 0, qw, qx, qy, qz, SemaphoreKind.GATE, 5.0, 1, 102),
            # Unknown state 99 -> excluded
            (14.0, 0.0, -20.0, 0, 0, qw, qx, qy, qz, SemaphoreKind.TRAFFIC_LIGHT, 5.0, 99, 103),
            # NaN float -> excluded
            (float("nan"), 0.0, -20.0, 0, 0, qw, qx, qy, qz, SemaphoreKind.TRAFFIC_LIGHT, 5.0, 2, 104),
            # Bad quaternion norm (0) -> excluded
            (15.0, 0.0, -25.0, 0, 0, 0.0, 0.0, 0.0, 0.0, SemaphoreKind.TRAFFIC_LIGHT, 5.0, 2, 105),
        ]
        snap = decode_semaphore_bytes(pack_semaphore_buffer(rows), 2.0, producer_confirmed_online=True)
        self.assertEqual(snap.status, ChannelStatus.ONLINE)
        self.assertEqual(len(snap.items), 1)
        self.assertEqual(snap.items[0].lamp_id, 101)
        self.assertEqual(snap.excluded_gates, 1)
        self.assertEqual(snap.excluded_unknown_state, 1)
        self.assertEqual(snap.excluded_invalid_values, 2)

    def test_all_invalid_rows_returns_data_invalid(self) -> None:
        rows = [(float("inf"), 0.0, 0.0, 0, 0, 1.0, 0.0, 0.0, 0.0, 1, 5.0, 2, 201)]
        snap = decode_semaphore_bytes(pack_semaphore_buffer(rows), 2.0)
        self.assertEqual(snap.status, ChannelStatus.DATA_INVALID)

    def test_cross_sector_coordinate_continuity(self) -> None:
        # Truck at x=510, z=0 facing East (heading=0.75 -> forward=(+1, 0))
        # Lamp at cx=1, local_x=10 => world_x = 522 => exactly 12m ahead, 0m lateral!
        wx, wy, wz = global_position(10.0, 2.0, 0.0, cx=1, cz=0)
        self.assertAlmostEqual(wx, 522.0)
        fx, fz = heading_turns_to_forward_xz(0.75)
        ahead, lateral, dist = relative_longitudinal_lateral(510.0, 0.0, fx, fz, wx, wz)
        self.assertAlmostEqual(ahead, 12.0, places=4)
        self.assertAlmostEqual(lateral, 0.0, places=4)
        self.assertAlmostEqual(dist, 12.0, places=4)

    def test_telemetry_heartbeat_freeze_and_teleport(self) -> None:
        shm = InMemorySharedMemory()
        reader = TelemetryReader(shm, heartbeat_timeout_sec=1.0, process_checker=lambda: True)

        shm.set_bytes(build_scs_telemetry_bytes(time_us=100, sim_time_us=100, render_time_us=100, world_x=0.0, world_z=0.0))
        s1 = reader.read(now_mono=10.0)
        self.assertEqual(s1.status, ChannelStatus.ONLINE)
        self.assertTrue(s1.heartbeat_alive)

        # Clock frozen past timeout -> STALE
        s2 = reader.read(now_mono=11.5)
        self.assertEqual(s2.status, ChannelStatus.STALE)
        self.assertFalse(s2.heartbeat_alive)

        # Clock resumes + sudden 300m jump -> teleport_or_reload
        shm.set_bytes(build_scs_telemetry_bytes(time_us=200, sim_time_us=200, render_time_us=200, world_x=300.0, world_z=0.0))
        s3 = reader.read(now_mono=11.6)
        self.assertTrue(s3.teleport_or_reload)
        self.assertFalse(s3.is_valid_driving_data)

    def test_route_reader_bounded_and_reroute_detection(self) -> None:
        buf1 = bytearray(ROUTE_SIZE)
        ROUTE_ROW_STRUCT.pack_into(buf1, 0, 1001, 500.0, 40.0)
        ROUTE_ROW_STRUCT.pack_into(buf1, 16, 1002, 250.0, 20.0)
        shm = InMemorySharedMemory(bytes(buf1))
        rr = RouteReader(shm)

        r1 = rr.read(1.0)
        self.assertEqual(r1.status, ChannelStatus.ONLINE)
        self.assertEqual(len(r1.nodes), 2)
        self.assertFalse(r1.rerouted)

        # Reroute to new UIDs
        buf2 = bytearray(ROUTE_SIZE)
        ROUTE_ROW_STRUCT.pack_into(buf2, 0, 2001, 800.0, 60.0)
        ROUTE_ROW_STRUCT.pack_into(buf2, 16, 2002, 400.0, 30.0)
        shm.set_bytes(bytes(buf2))
        r2 = rr.read(2.0)
        self.assertTrue(r2.rerouted)

    def test_missing_audio_file_disables_voice_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does_not_exist.wav"
            ann = VoiceAnnouncer(missing, dry_run=True)
            self.assertFalse(ann.is_ready)
            res = ann.play_blocking_test()
            self.assertFalse(res.played)
            self.assertIn("audio_file_missing", res.reason)

    def test_single_instance_guard_blocks_duplicate(self) -> None:
        g1 = SingleInstanceGuard(r"Local\ETS2GreenLightTestUniqueMutex_991")
        g2 = SingleInstanceGuard(r"Local\ETS2GreenLightTestUniqueMutex_991")
        try:
            self.assertTrue(g1.acquire())
            self.assertFalse(g2.acquire())
            self.assertTrue(g2.already_running)
        finally:
            g2.release()
            g1.release()


if __name__ == "__main__":
    unittest.main()
