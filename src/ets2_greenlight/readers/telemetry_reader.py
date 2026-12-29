"""Read-only telemetry reader for Local\\SCSTelemetry (scs-telemetry.dll).

Byte offsets verified directly against `ETS2LA/ETS2LA/ETS2LA.Game/Telemetry/Program.cs`
(RenCloud / truckermudgeon scs-sdk-plugin 32 KiB shared memory layout):
  0    : sdkActive (bool, 1B) + 3B pad
  4    : paused (bool, 1B) + 3B pad
  8    : time (uint64/int64, 8B)
  16   : simulatedTime (uint64/int64, 8B)
  24   : renderTime (uint64/int64, 8B)
  504  : truck.gear (int32, 4B)
  508  : truck.gearDashboard (int32, 4B)
  700  : common.scale (float32, 4B)
  948  : truck.speed (float32, m/s, 4B)
  1060 : truck.routeDistance (float32, m, 4B)
  1064 : truck.routeTime (float32, s, 4B)
  1068 : truck.speedLimit (float32, m/s, 4B)
  1566 : truck.parkingBrake (bool, 1B)
  1578 : truck.blinkerLeftActive (bool, 1B)
  1579 : truck.blinkerRightActive (bool, 1B)
  1580 : truck.blinkerLeftOn (bool, 1B)
  1581 : truck.blinkerRightOn (bool, 1B)
  1587 : truck.lightsReverse (bool, 1B)
  1588 : truck.lightsHazard (bool, 1B)
  2200 : truckPlacement.coordinate (3 x float64: x, y, z)
  2224 : truckPlacement.rotation (3 x float64: heading, pitch, roll in turns)
"""

from __future__ import annotations

import math
import struct
import time
from typing import Callable

from ..models import ChannelStatus, TelemetrySnapshot
from ..win_shm import ReadOnlyWinSharedMemory, SharedMemorySource, is_process_running


SCS_TELEMETRY_SHM_NAME = r"Local\SCSTelemetry"
SCS_TELEMETRY_SIZE = 32 * 1024

# Verified byte offsets
OFF_SDK_ACTIVE = 0
OFF_PAUSED = 4
OFF_TIME = 8
OFF_SIM_TIME = 16
OFF_RENDER_TIME = 24
OFF_GEAR = 504
OFF_GEAR_DASHBOARD = 508
OFF_SCALE = 700
OFF_SPEED = 948
OFF_ROUTE_DISTANCE = 1060
OFF_ROUTE_TIME = 1064
OFF_SPEED_LIMIT = 1068
OFF_PARKING_BRAKE = 1566
OFF_BLINKER_LEFT_ACTIVE = 1578
OFF_BLINKER_RIGHT_ACTIVE = 1579
OFF_BLINKER_LEFT_ON = 1580
OFF_BLINKER_RIGHT_ON = 1581
OFF_LIGHTS_REVERSE = 1587
OFF_LIGHTS_HAZARD = 1588
OFF_TRUCK_POS = 2200
OFF_TRUCK_ROT = 2224


def build_scs_telemetry_bytes(
    *,
    sdk_active: bool = True,
    paused: bool = False,
    time_us: int = 1_000_000,
    sim_time_us: int = 1_000_000,
    render_time_us: int = 1_000_000,
    gear: int = 1,
    gear_dashboard: int = 1,
    scale: float = 19.0,
    speed_mps: float = 0.0,
    route_distance_m: float = 0.0,
    route_time_sec: float = 0.0,
    speed_limit_mps: float = 13.89,
    parking_brake: bool = False,
    blinker_left: bool = False,
    blinker_right: bool = False,
    lights_reverse: bool = False,
    lights_hazard: bool = False,
    world_x: float = 0.0,
    world_y: float = 0.0,
    world_z: float = 0.0,
    heading_turns: float = 0.0,
    pitch_turns: float = 0.0,
    roll_turns: float = 0.0,
) -> bytes:
    """Pack a synthetic 32 KiB Local\\SCSTelemetry buffer (used in tests & replay)."""
    buf = bytearray(SCS_TELEMETRY_SIZE)
    struct.pack_into("<?", buf, OFF_SDK_ACTIVE, sdk_active)
    struct.pack_into("<?", buf, OFF_PAUSED, paused)
    struct.pack_into("<qqq", buf, OFF_TIME, time_us, sim_time_us, render_time_us)
    struct.pack_into("<ii", buf, OFF_GEAR, gear, gear_dashboard)
    struct.pack_into("<f", buf, OFF_SCALE, scale)
    struct.pack_into("<f", buf, OFF_SPEED, speed_mps)
    struct.pack_into("<fff", buf, OFF_ROUTE_DISTANCE, route_distance_m, route_time_sec, speed_limit_mps)
    struct.pack_into("<?", buf, OFF_PARKING_BRAKE, parking_brake)
    struct.pack_into("<????", buf, OFF_BLINKER_LEFT_ACTIVE, blinker_left, blinker_right, blinker_left, blinker_right)
    struct.pack_into("<??", buf, OFF_LIGHTS_REVERSE, lights_reverse, lights_hazard)
    struct.pack_into("<ddd", buf, OFF_TRUCK_POS, world_x, world_y, world_z)
    struct.pack_into("<ddd", buf, OFF_TRUCK_ROT, heading_turns, pitch_turns, roll_turns)
    return bytes(buf)


class TelemetryReader:
    """Reads Local\\SCSTelemetry with genuine producer heartbeat & teleport detection."""

    def __init__(
        self,
        shm: SharedMemorySource | None = None,
        heartbeat_timeout_sec: float = 1.5,
        process_checker: Callable[[], bool] | None = None,
    ) -> None:
        self._shm: SharedMemorySource = shm or ReadOnlyWinSharedMemory(
            SCS_TELEMETRY_SHM_NAME, SCS_TELEMETRY_SIZE
        )
        self._heartbeat_timeout_sec = heartbeat_timeout_sec
        self._process_checker = process_checker or (lambda: is_process_running("eurotrucks2.exe"))

        self._last_clock_tuple: tuple[int, int, int] | None = None
        self._last_heartbeat_mono: float | None = None
        self._last_pos: tuple[float, float, float] | None = None
        self._last_render_time: int | None = None
        self._last_sim_time: int | None = None

    def reset_tracking(self) -> None:
        self._last_clock_tuple = None
        self._last_heartbeat_mono = None
        self._last_pos = None
        self._last_render_time = None
        self._last_sim_time = None

    def read(self, now_mono: float | None = None) -> TelemetrySnapshot:
        ts = time.monotonic() if now_mono is None else now_mono
        game_running = self._process_checker()
        raw, err = self._shm.read_snapshot()

        if raw is None:
            self.reset_tracking()
            status = ChannelStatus.SIZE_MISMATCH if err.startswith("size_too_small") else ChannelStatus.OFFLINE
            return TelemetrySnapshot(
                timestamp_mono=ts,
                status=status,
                backend="scs_telemetry",
                game_running=game_running,
                reason=err or "mapping_unavailable",
            )

        if len(raw) < OFF_TRUCK_ROT + 24:
            self.reset_tracking()
            return TelemetrySnapshot(
                timestamp_mono=ts,
                status=ChannelStatus.SIZE_MISMATCH,
                backend="scs_telemetry",
                game_running=game_running,
                reason=f"expected_{SCS_TELEMETRY_SIZE}_got_{len(raw)}",
            )

        if not any(raw[:2300]):
            self.reset_tracking()
            return TelemetrySnapshot(
                timestamp_mono=ts,
                status=ChannelStatus.UNINITIALIZED_ZERO,
                backend="scs_telemetry",
                game_running=game_running,
                reason="telemetry_buffer_all_zero",
            )

        sdk_active = struct.unpack_from("<?", raw, OFF_SDK_ACTIVE)[0]
        paused = struct.unpack_from("<?", raw, OFF_PAUSED)[0]
        game_time_us, sim_time_us, render_time_us = struct.unpack_from("<qqq", raw, OFF_TIME)
        gear, gear_dashboard = struct.unpack_from("<ii", raw, OFF_GEAR)
        world_scale = struct.unpack_from("<f", raw, OFF_SCALE)[0]
        speed_mps = struct.unpack_from("<f", raw, OFF_SPEED)[0]
        route_dist_m, route_time_sec, speed_limit_mps = struct.unpack_from("<fff", raw, OFF_ROUTE_DISTANCE)
        parking_brake = struct.unpack_from("<?", raw, OFF_PARKING_BRAKE)[0]
        bl_act, br_act, bl_on, br_on = struct.unpack_from("<????", raw, OFF_BLINKER_LEFT_ACTIVE)
        lights_reverse, lights_hazard = struct.unpack_from("<??", raw, OFF_LIGHTS_REVERSE)
        wx, wy, wz = struct.unpack_from("<ddd", raw, OFF_TRUCK_POS)
        heading_turns, pitch_turns, roll_turns = struct.unpack_from("<ddd", raw, OFF_TRUCK_ROT)

        numeric_values = (
            world_scale,
            speed_mps,
            route_dist_m,
            route_time_sec,
            speed_limit_mps,
            wx,
            wy,
            wz,
            heading_turns,
            pitch_turns,
            roll_turns,
        )
        if not all(math.isfinite(v) for v in numeric_values):
            return TelemetrySnapshot(
                timestamp_mono=ts,
                status=ChannelStatus.DATA_INVALID,
                backend="scs_telemetry",
                game_running=game_running,
                reason="non_finite_telemetry_values",
            )

        # Producer heartbeat check: require game clocks to actually advance, never count local polls.
        clock_tuple = (game_time_us, sim_time_us, render_time_us)
        if self._last_clock_tuple is None:
            self._last_clock_tuple = clock_tuple
            self._last_heartbeat_mono = ts
            heartbeat_alive = sdk_active and game_running
        elif clock_tuple != self._last_clock_tuple:
            self._last_clock_tuple = clock_tuple
            self._last_heartbeat_mono = ts
            heartbeat_alive = sdk_active and game_running
        else:
            elapsed = ts - (self._last_heartbeat_mono or ts)
            heartbeat_alive = sdk_active and game_running and (elapsed <= self._heartbeat_timeout_sec)

        # Teleport / save reload / camera cut detection
        teleport_or_reload = False
        if self._last_render_time is not None and render_time_us < self._last_render_time:
            teleport_or_reload = True
        if self._last_sim_time is not None and sim_time_us < self._last_sim_time:
            teleport_or_reload = True
        if self._last_pos is not None:
            jump_m = math.hypot(wx - self._last_pos[0], wz - self._last_pos[2])
            if jump_m > 50.0:
                teleport_or_reload = True

        self._last_pos = (wx, wy, wz)
        self._last_render_time = render_time_us
        self._last_sim_time = sim_time_us

        if not game_running:
            status = ChannelStatus.STALE
            reason = "ets2_process_not_running"
        elif not sdk_active:
            status = ChannelStatus.OFFLINE
            reason = "sdk_inactive"
        elif not heartbeat_alive:
            status = ChannelStatus.STALE
            reason = "producer_clock_frozen"
        else:
            status = ChannelStatus.ONLINE
            reason = "paused" if paused else ("teleport_or_reload" if teleport_or_reload else "ok")

        return TelemetrySnapshot(
            timestamp_mono=ts,
            status=status,
            backend="scs_telemetry",
            game_running=game_running,
            sdk_active=sdk_active,
            paused=paused,
            heartbeat_alive=heartbeat_alive,
            teleport_or_reload=teleport_or_reload,
            sim_time_us=sim_time_us,
            render_time_us=render_time_us,
            game_time_us=game_time_us,
            world_scale=world_scale,
            speed_mps=speed_mps,
            speed_kmh=speed_mps * 3.6,
            gear=gear,
            gear_dashboard=gear_dashboard,
            blinker_left=bool(bl_act or bl_on),
            blinker_right=bool(br_act or br_on),
            lights_reverse=bool(lights_reverse),
            lights_hazard=bool(lights_hazard),
            parking_brake=bool(parking_brake),
            world_x=wx,
            world_y=wy,
            world_z=wz,
            heading_turns=heading_turns,
            pitch_turns=pitch_turns,
            roll_turns=roll_turns,
            route_distance_m=route_dist_m,
            route_time_sec=route_time_sec,
            speed_limit_mps=speed_limit_mps,
            reason=reason,
        )

    def close(self) -> None:
        self._shm.close()
