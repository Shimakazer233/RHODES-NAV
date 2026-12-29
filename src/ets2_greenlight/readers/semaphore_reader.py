"""Read-only reader for Local\\ETS2LASemaphore (ETS2LA/plugin 1.62).

Exact verified producer layout (`ETS2LA/plugin/src/memory/virtual/memory_handler.cpp`):
  format = "fffssffffifii" x 40 => 48 bytes x 40 = 1920 bytes
  fields: x, y, z (float), cx, cz (int16), qw, qx, qy, qz (float),
          kind (int32), time_remaining (float), state (int32), lamp_id (int32)
"""

from __future__ import annotations

import logging
import math
import struct
import time

from ..geometry import global_position, quat_norm
from ..models import ChannelStatus, SemaphoreItem, SemaphoreKind, SemaphoreSnapshot, TrafficLightState
from ..win_shm import ReadOnlyWinSharedMemory, SharedMemorySource


logger = logging.getLogger(__name__)

SEMAPHORE_SHM_NAME = r"Local\ETS2LASemaphore"
SEMAPHORE_ROW_STRUCT = struct.Struct("<fffhhffffifii")
SEMAPHORE_COUNT = 40
SEMAPHORE_SIZE = SEMAPHORE_ROW_STRUCT.size * SEMAPHORE_COUNT
assert (SEMAPHORE_ROW_STRUCT.size, SEMAPHORE_SIZE) == (48, 1920)


def decode_semaphore_bytes(
    raw: bytes,
    timestamp_mono: float,
    producer_confirmed_online: bool = False,
) -> SemaphoreSnapshot:
    """Decode and strictly validate a 1920-byte ETS2LASemaphore snapshot."""
    if len(raw) != SEMAPHORE_SIZE:
        return SemaphoreSnapshot(
            timestamp_mono=timestamp_mono,
            status=ChannelStatus.SIZE_MISMATCH,
            reason=f"expected_{SEMAPHORE_SIZE}_got_{len(raw)}",
        )

    if not any(raw):
        if producer_confirmed_online:
            return SemaphoreSnapshot(
                timestamp_mono=timestamp_mono,
                status=ChannelStatus.ONLINE_EMPTY,
                reason="no_nearby_semaphores",
            )
        return SemaphoreSnapshot(
            timestamp_mono=timestamp_mono,
            status=ChannelStatus.UNINITIALIZED_ZERO,
            reason="all_zero_buffer_without_confirmed_producer",
        )

    items: list[SemaphoreItem] = []
    total_non_empty = 0
    excluded_gates = 0
    excluded_unknown_state = 0
    excluded_invalid = 0

    for slot_idx, row in enumerate(SEMAPHORE_ROW_STRUCT.iter_unpack(raw)):
        lx, ly, lz, cx, cz, qw, qx, qy, qz, kind, remaining, state, lamp_id = row

        # Completely zeroed slot means empty trailing entry
        if (
            kind == 0
            and lamp_id == 0
            and state == 0
            and lx == 0.0
            and ly == 0.0
            and lz == 0.0
            and cx == 0
            and cz == 0
        ):
            continue

        total_non_empty += 1

        if kind == SemaphoreKind.GATE:
            excluded_gates += 1
            continue

        if kind != SemaphoreKind.TRAFFIC_LIGHT:
            excluded_invalid += 1
            logger.debug("Ignoring semaphore slot %d with unknown kind=%d", slot_idx, kind)
            continue

        floats = (lx, ly, lz, qw, qx, qy, qz, remaining)
        if not all(math.isfinite(v) for v in floats):
            excluded_invalid += 1
            logger.warning("Excluding semaphore id=%d slot=%d: non-finite float", lamp_id, slot_idx)
            continue

        q_len = quat_norm(qw, qx, qy, qz)
        if not (0.5 <= q_len <= 1.5):
            excluded_invalid += 1
            logger.warning("Excluding semaphore id=%d slot=%d: abnormal quat norm=%.3f", lamp_id, slot_idx, q_len)
            continue

        if remaining < -1.0 or remaining > 3600.0:
            excluded_invalid += 1
            logger.warning("Excluding semaphore id=%d slot=%d: out-of-range remaining=%.3f", lamp_id, slot_idx, remaining)
            continue

        wx, wy, wz = global_position(lx, ly, lz, cx, cz)
        if max(abs(wx), abs(wy), abs(wz)) > 1e7:
            excluded_invalid += 1
            logger.warning("Excluding semaphore id=%d slot=%d: out-of-range world coords", lamp_id, slot_idx)
            continue

        if not TrafficLightState.is_known(state):
            excluded_unknown_state += 1
            logger.warning("Excluding semaphore id=%d slot=%d: unknown traffic light state=%d", lamp_id, slot_idx, state)
            continue

        items.append(
            SemaphoreItem(
                slot_index=slot_idx,
                lamp_id=lamp_id,
                kind=kind,
                state=state,
                time_remaining=remaining,
                local_x=lx,
                local_y=ly,
                local_z=lz,
                cx=cx,
                cz=cz,
                world_x=wx,
                world_y=wy,
                world_z=wz,
                qw=qw / q_len,
                qx=qx / q_len,
                qy=qy / q_len,
                qz=qz / q_len,
            )
        )

    if total_non_empty > 0 and len(items) == 0 and excluded_invalid == total_non_empty:
        return SemaphoreSnapshot(
            timestamp_mono=timestamp_mono,
            status=ChannelStatus.DATA_INVALID,
            total_raw_non_empty=total_non_empty,
            excluded_gates=excluded_gates,
            excluded_unknown_state=excluded_unknown_state,
            excluded_invalid_values=excluded_invalid,
            reason="all_non_empty_rows_invalid",
        )

    if not items:
        return SemaphoreSnapshot(
            timestamp_mono=timestamp_mono,
            status=ChannelStatus.ONLINE_EMPTY,
            total_raw_non_empty=total_non_empty,
            excluded_gates=excluded_gates,
            excluded_unknown_state=excluded_unknown_state,
            excluded_invalid_values=excluded_invalid,
            reason="no_valid_traffic_lights_in_snapshot",
        )

    return SemaphoreSnapshot(
        timestamp_mono=timestamp_mono,
        status=ChannelStatus.ONLINE,
        items=items,
        total_raw_non_empty=total_non_empty,
        excluded_gates=excluded_gates,
        excluded_unknown_state=excluded_unknown_state,
        excluded_invalid_values=excluded_invalid,
        reason="ok",
    )


class SemaphoreReader:
    """Reads and decodes Local\\ETS2LASemaphore snapshots safely."""

    def __init__(self, shm: SharedMemorySource | None = None) -> None:
        self._shm: SharedMemorySource = shm or ReadOnlyWinSharedMemory(SEMAPHORE_SHM_NAME, SEMAPHORE_SIZE)

    def read(
        self,
        now_mono: float | None = None,
        producer_confirmed_online: bool = False,
    ) -> SemaphoreSnapshot:
        ts = time.monotonic() if now_mono is None else now_mono
        raw, err = self._shm.read_snapshot()
        if raw is None:
            status = ChannelStatus.SIZE_MISMATCH if err.startswith("size_too_small") else ChannelStatus.OFFLINE
            return SemaphoreSnapshot(timestamp_mono=ts, status=status, reason=err or "mapping_unavailable")
        return decode_semaphore_bytes(raw, ts, producer_confirmed_online=producer_confirmed_online)

    def close(self) -> None:
        self._shm.close()
