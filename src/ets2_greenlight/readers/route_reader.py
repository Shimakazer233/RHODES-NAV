"""Bounded read-only reader for Local\\ETS2LARoute (ETS2LA/plugin 1.62).

Verified against `ETS2LA/plugin/src/memory/virtual/memory_handler.cpp` and
`ETS2LA/ETS2LA/ETS2LA.Game/SDK/Navigation.cs`:
  format = "lff" x 6000 => 16 bytes x 6000 = 96,000 bytes
  fields: node_uid (uint64), distance_to_end (float32), time_to_end (float32)

Note: The upstream README contained a typo mentioning 80,000 bytes; the actual
C++ producer allocates `6000 * (8 + 4 + 4) = 96,000` bytes. This reader enforces
strict bounds and never reads past the actual mapped buffer length.
"""

from __future__ import annotations

import hashlib
import math
import struct
import time

from ..models import ChannelStatus, RouteNode, RouteSnapshot
from ..win_shm import ReadOnlyWinSharedMemory, SharedMemorySource


ROUTE_SHM_NAME = r"Local\ETS2LARoute"
ROUTE_ROW_STRUCT = struct.Struct("<Qff")
ROUTE_MAX_ITEMS = 6000
ROUTE_SIZE = ROUTE_ROW_STRUCT.size * ROUTE_MAX_ITEMS
assert (ROUTE_ROW_STRUCT.size, ROUTE_SIZE) == (16, 96000)


def decode_route_bytes(raw: bytes, timestamp_mono: float, previous_hash: str = "") -> RouteSnapshot:
    """Safely decode bounded ETS2LARoute buffer without over-reading."""
    if len(raw) < ROUTE_ROW_STRUCT.size or (len(raw) % ROUTE_ROW_STRUCT.size != 0):
        return RouteSnapshot(
            timestamp_mono=timestamp_mono,
            status=ChannelStatus.SIZE_MISMATCH,
            reason=f"invalid_route_buffer_len_{len(raw)}",
        )

    max_rows = min(ROUTE_MAX_ITEMS, len(raw) // ROUTE_ROW_STRUCT.size)
    nodes: list[RouteNode] = []

    for idx in range(max_rows):
        uid, dist, t_end = ROUTE_ROW_STRUCT.unpack_from(raw, idx * ROUTE_ROW_STRUCT.size)
        if uid == 0:
            break
        if not (math.isfinite(dist) and math.isfinite(t_end)) or dist < -1.0 or t_end < -1.0:
            return RouteSnapshot(
                timestamp_mono=timestamp_mono,
                status=ChannelStatus.DATA_INVALID,
                reason=f"corrupt_route_entry_at_{idx}",
            )
        nodes.append(RouteNode(node_uid=uid, distance_to_end_m=dist, time_to_end_sec=t_end))

    if not nodes:
        return RouteSnapshot(
            timestamp_mono=timestamp_mono,
            status=ChannelStatus.ONLINE_EMPTY,
            nodes=[],
            route_hash="",
            rerouted=bool(previous_hash),
            reason="no_active_route",
        )

    # Fingerprint route endpoints and count to detect reroutes cleanly
    sig_items = [len(nodes), nodes[0].node_uid, nodes[-1].node_uid]
    if len(nodes) > 2:
        sig_items.append(nodes[len(nodes) // 2].node_uid)
    route_hash = hashlib.sha1(repr(sig_items).encode("ascii")).hexdigest()[:12]
    rerouted = bool(previous_hash and previous_hash != route_hash)

    return RouteSnapshot(
        timestamp_mono=timestamp_mono,
        status=ChannelStatus.ONLINE,
        nodes=nodes,
        route_hash=route_hash,
        rerouted=rerouted,
        reason="ok",
    )


class RouteReader:
    """Reads Local\\ETS2LARoute; failures only disable route-enhanced preview."""

    def __init__(self, shm: SharedMemorySource | None = None) -> None:
        self._shm: SharedMemorySource = shm or ReadOnlyWinSharedMemory(ROUTE_SHM_NAME, ROUTE_SIZE)
        self._last_hash: str = ""

    def read(self, now_mono: float | None = None) -> RouteSnapshot:
        ts = time.monotonic() if now_mono is None else now_mono
        raw, err = self._shm.read_snapshot()
        if raw is None:
            status = ChannelStatus.SIZE_MISMATCH if err.startswith("size_too_small") else ChannelStatus.OFFLINE
            return RouteSnapshot(timestamp_mono=ts, status=status, reason=err or "mapping_unavailable")
        snap = decode_route_bytes(raw, ts, previous_hash=self._last_hash)
        if snap.status in (ChannelStatus.ONLINE, ChannelStatus.ONLINE_EMPTY):
            self._last_hash = snap.route_hash
        return snap

    def close(self) -> None:
        self._shm.close()
