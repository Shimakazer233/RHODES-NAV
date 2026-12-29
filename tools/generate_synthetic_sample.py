"""Generate a realistic 2-cycle sanitized synthetic JSONL sample for offline replay demonstration.

Cycle 1 (t=0..11s): First visit to unverified intersection A (red + 2s red-yellow -> green).
  - Strict verification stays silent during RED while passively measuring the 2.0s red-yellow transition.
  - Meanwhile B (260m ahead) is visible simultaneously and changes color independently.
Cycle 2 (t=11..25s): Waiting in queue at A for next cycle (now verified as red_yellow_verified=2.0s).
  - Triggers '即将绿灯' at ~5.0s before actual GREEN (at RED remaining ~3.1s + 2.0s OTG).
Drive through (t=25..29s): Accelerates past A so B promotes cleanly to Line 1.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ets2_greenlight.config import AppConfig
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.geometry import yaw_quat_from_heading_turns
from ets2_greenlight.models import SemaphoreKind, TrafficLightState
from ets2_greenlight.readers.route_reader import ROUTE_SIZE, RouteReader
from ets2_greenlight.readers.semaphore_reader import SEMAPHORE_ROW_STRUCT, SEMAPHORE_SIZE, SemaphoreReader
from ets2_greenlight.readers.telemetry_reader import TelemetryReader, build_scs_telemetry_bytes
from ets2_greenlight.win_shm import InMemorySharedMemory


def generate_sample() -> Path:
    tel_shm = InMemorySharedMemory()
    sem_shm = InMemorySharedMemory()
    route_shm = InMemorySharedMemory(bytes(ROUTE_SIZE))

    cfg = AppConfig(lead_time_sec=5.0, audio_latency_sec=0.12, recording_enabled=False)
    engine = CoreEngine(
        cfg,
        telemetry_reader=TelemetryReader(tel_shm, process_checker=lambda: True),
        semaphore_reader=SemaphoreReader(sem_shm),
        route_reader=RouteReader(route_shm),
        dry_run_audio=True,
        enable_recording=False,
    )

    out_path = PROJECT_ROOT / "samples" / "synthetic_ab_demo.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    qw, qx, qy, qz = yaw_quat_from_heading_turns(0.0)
    lines = [
        json.dumps(
            {
                "record_type": "session_header",
                "session_id": "synthetic_ab_demo",
                "note": "Offline synthetic 2-cycle + A/B preview demo (no real game data).",
            },
            ensure_ascii=False,
        )
    ]

    z = -20.0
    for i in range(290):
        t = i * 0.1
        if t < 25.2:
            speed_kmh = 0.0
        else:
            speed_kmh = min(50.0, (t - 25.2) * 15.0)
            z -= (speed_kmh / 3.6) * 0.1

        tel_shm.set_bytes(
            build_scs_telemetry_bytes(
                sdk_active=True,
                paused=False,
                time_us=int((t + 1.0) * 1_000_000),
                sim_time_us=int((t + 1.0) * 1_000_000),
                render_time_us=int((t + 1.0) * 1_000_000),
                speed_mps=speed_kmh / 3.6,
                world_x=0.0,
                world_y=0.0,
                world_z=z,
                heading_turns=0.0,
            )
        )

        # Intersection A at (0, -50):
        # Cycle 1: RED 0..6, OTG 6..8, GREEN 8..11
        # Cycle 2: RED 11..23, OTG 23..25, GREEN 25..29
        if t < 6.0:
            st_a, rem_a = TrafficLightState.RED, 6.0 - t
        elif t < 8.0:
            st_a, rem_a = TrafficLightState.ORANGE_TO_GREEN, 8.0 - t
        elif t < 11.0:
            st_a, rem_a = TrafficLightState.GREEN, 11.0 - t
        elif t < 23.0:
            st_a, rem_a = TrafficLightState.RED, 23.0 - t
        elif t < 25.0:
            st_a, rem_a = TrafficLightState.ORANGE_TO_GREEN, 25.0 - t
        else:
            st_a, rem_a = TrafficLightState.GREEN, 35.0 - t

        # Intersection B at (0, -310) changes color independently while truck waits at A
        if t < 9.0:
            st_b, rem_b = TrafficLightState.GREEN, 9.0 - t
        elif t < 20.0:
            st_b, rem_b = TrafficLightState.RED, 20.0 - t
        else:
            st_b, rem_b = TrafficLightState.GREEN, 32.0 - t

        buf = bytearray(SEMAPHORE_SIZE)
        SEMAPHORE_ROW_STRUCT.pack_into(buf, 0, 0.0, 4.0, -50.0, 0, 0, qw, qx, qy, qz, SemaphoreKind.TRAFFIC_LIGHT, rem_a, st_a, 1001)
        SEMAPHORE_ROW_STRUCT.pack_into(buf, 48, 0.0, 4.0, -310.0, 0, 0, qw, qx, qy, qz, SemaphoreKind.TRAFFIC_LIGHT, rem_b, st_b, 2001)
        sem_shm.set_bytes(bytes(buf))

        fr = engine.step_once(now_mono=t)
        lines.append(json.dumps({"record_type": "frame", **fr.to_dict()}, ensure_ascii=False))

    engine.stop()
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


if __name__ == "__main__":
    p = generate_sample()
    print(f"Generated synthetic sample: {p}")
