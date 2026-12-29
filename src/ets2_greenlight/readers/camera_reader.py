"""Optional read-only reader for Local\\ETS2LACameraProps (128 bytes) for diagnostic cross-check."""

from __future__ import annotations

from dataclasses import dataclass
import math
import struct

from ..geometry import global_position
from ..win_shm import ReadOnlyWinSharedMemory, SharedMemorySource


CAMERA_SHM_NAME = r"Local\ETS2LACameraProps"
# format from memory_handler.cpp: "ffffssfffffffffffffffffffffffffff" = 128 bytes
CAMERA_STRUCT = struct.Struct("<ffffhh27f")
assert CAMERA_STRUCT.size == 128


@dataclass(frozen=True)
class CameraTruckPose:
    available: bool
    truck_x: float = 0.0
    truck_y: float = 0.0
    truck_z: float = 0.0
    cam_world_x: float = 0.0
    cam_world_y: float = 0.0
    cam_world_z: float = 0.0
    reason: str = ""


class CameraReader:
    """Diagnostic-only reader for interpolated truck position in ETS2LACameraProps."""

    def __init__(self, shm: SharedMemorySource | None = None) -> None:
        self._shm: SharedMemorySource = shm or ReadOnlyWinSharedMemory(CAMERA_SHM_NAME, CAMERA_STRUCT.size)

    def read(self) -> CameraTruckPose:
        raw, err = self._shm.read_snapshot()
        if raw is None or len(raw) != CAMERA_STRUCT.size:
            return CameraTruckPose(available=False, reason=err or "unavailable")
        if not any(raw):
            return CameraTruckPose(available=False, reason="all_zero")
        vals = CAMERA_STRUCT.unpack(raw)
        cam_x, cam_y, cam_z = vals[1], vals[2], vals[3]
        cx, cz = vals[4], vals[5]
        truck_x, truck_y, truck_z = vals[26], vals[27], vals[28]
        if not all(math.isfinite(v) for v in (cam_x, cam_y, cam_z, truck_x, truck_y, truck_z)):
            return CameraTruckPose(available=False, reason="non_finite")
        cwx, cwy, cwz = global_position(cam_x, cam_y, cam_z, cx, cz)
        return CameraTruckPose(
            available=True,
            truck_x=truck_x,
            truck_y=truck_y,
            truck_z=truck_z,
            cam_world_x=cwx,
            cam_world_y=cwy,
            cam_world_z=cwz,
            reason="ok",
        )

    def close(self) -> None:
        self._shm.close()
