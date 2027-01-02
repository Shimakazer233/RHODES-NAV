"""Bounded JSONL recording. Only the writer thread performs filesystem I/O."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
from pathlib import Path
from queue import Full, Queue
import re
import threading
import time
from typing import BinaryIO

from . import __version__
from .driving_privacy import safe_config, sanitize_record
from .models import ChannelStatus, EngineFrame

logger = logging.getLogger(__name__)
MIB = 1024 * 1024
FRAME_PART_BYTES = 20 * MIB
EVENT_PART_BYTES = MIB
SESSION_FILE = re.compile(
    r"(?P<base>session_(?P<date>\d{8}_\d{6})_(?P<id>[a-zA-Z0-9_-]{1,64}))"
    r"(?:\.(?P<stream>part|events)(?P<number>\d{6,}))?\.jsonl"
)
# Open snapshot handles and capture byte limits between complete JSONL writes.
# Never hold this lock for compression, scanning contents or queue submission.
FILES_LOCK = threading.RLock()
_ACTIVE: set[Path] = set()


def session_files(directory: Path) -> dict[Path, list[Path]]:
    groups = {}
    if directory.is_dir():
        for path in directory.glob("session_*.jsonl"):
            match = SESSION_FILE.fullmatch(path.name)
            if match and not path.is_symlink() and path.is_file():
                groups.setdefault(directory / match["base"], []).append(path)
    return groups


def frame_paths(path: Path) -> list[Path]:
    match = SESSION_FILE.fullmatch(path.name)
    if not match or not match["stream"]:
        return [path]
    base = match["base"]
    parts = []
    for sibling in path.parent.glob(base + ".part*.jsonl"):
        info = SESSION_FILE.fullmatch(sibling.name)
        if info and info["base"] == base and not sibling.is_symlink():
            parts.append((int(info["number"]), sibling))
    return [item for _, item in sorted(parts)] or [path]


def encode_record(row: dict) -> bytes:
    return (json.dumps(sanitize_record(row), ensure_ascii=False, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("utf-8")


@dataclass
class _Stream:
    name: str
    limit: int
    keep: int
    number: int = 0
    size: int = 0
    handle: BinaryIO | None = None
    paths: deque[Path] = field(default_factory=deque)

    def close(self):
        handle, self.handle = self.handle, None
        if handle is not None:
            handle.close()


class SessionRecorder:
    """One FIFO for frames, callbacks and configuration changes, two retention rings."""

    def __init__(self, output_dir: Path | str, session_id: str, *, enabled: bool = True,
                 max_files: int = 20, max_total_mb: int = 200, config=None) -> None:
        self.output_dir = Path(output_dir)
        self.session_id = session_id
        self.enabled = enabled
        self.max_files = max(1, max_files)
        self.max_total_bytes = max(1, max_total_mb) * MIB
        # Even a 1 MiB global setting should fit an SDK-sized route. Reduce
        # the number of parts first when splitting the frame budget too finely.
        frame_budget = self.max_total_bytes // 2
        part_count = min(5, max(1, frame_budget // (MIB // 2)))
        self._frames = _Stream("part", min(FRAME_PART_BYTES, frame_budget // part_count), part_count)
        self._events = _Stream("events", min(EVENT_PART_BYTES, self.max_total_bytes // 16), 4)
        now = datetime.now()
        self.created_local = now.isoformat(timespec="milliseconds")
        self.created_mono = time.monotonic()
        self.base = self.output_dir / f"session_{now:%Y%m%d_%H%M%S}_{session_id}"
        self.file_path = self._path(self._frames, 1) if enabled else None
        self._context = {"config": safe_config(config), "map_fingerprint": "", "game_version": ""}
        self._submitted_context = None
        self._last_route = None
        self._last_frame_seq = None
        self._frames_written = 0
        self._record_seq = 0
        self._available = 0
        self._retry_cleanup = 0.0
        self._closed = False
        self._submit_lock = threading.Lock()
        self._queue = Queue(maxsize=512)
        self.dropped = {"frames": 0, "events": 0}
        self._worker = None
        if enabled:
            self._worker = threading.Thread(target=self._run, name="DrivingLogWriter", daemon=True)
            self._worker.start()

    def _path(self, stream, number):
        return self.base.with_suffix(f".{stream.name}{number:06d}.jsonl")

    def _retention(self):
        """Count sessions, not parts. Include both rings in the shared disk budget."""
        groups = session_files(self.output_dir)
        sizes = {base: sum(p.stat().st_size for p in files) for base, files in groups.items()}
        total = sum(sizes.values())
        count = len(groups.keys() | {self.base})
        for base in sorted(groups, key=lambda b: max(p.stat().st_mtime_ns for p in groups[b])):
            if count <= self.max_files and total <= self.max_total_bytes:
                break
            if base in _ACTIVE:
                continue
            removed = True
            for path in groups[base]:
                try:
                    size = path.stat().st_size
                    path.unlink()
                    total -= size
                except OSError:
                    removed = False
                    logger.warning("历史行车记录清理失败")
            if removed:
                count -= 1
        self._available = self.max_total_bytes - total
        if count > self.max_files or self._available < 0:
            self._retry_cleanup = time.monotonic() + 5

    def _cleanup(self, new_part):
        if not new_part:
            if self._retry_cleanup:
                if time.monotonic() < self._retry_cleanup:
                    return
            elif self._available >= 0:
                return
        self._retry_cleanup = 0.0
        try:
            for stream in (self._frames, self._events):
                if len(stream.paths) <= stream.keep:
                    continue
                for oldest in list(stream.paths)[:-stream.keep]:
                    try:
                        oldest.unlink(missing_ok=True)
                    except OSError:
                        self._retry_cleanup = time.monotonic() + 5
                    else:
                        stream.paths.remove(oldest)
            self._retention()
        except OSError:
            # A locked old segment must not turn a successful append into a lost frame.
            self._retry_cleanup = time.monotonic() + 5
            logger.warning("行车记录清理暂不可用，将稍后重试")

    def _submit(self, kind, payload):
        with self._submit_lock:
            if self._closed:
                return
            try:
                # Reserve slots for events even if the drive is temporarily slow.
                if self._queue.qsize() >= (448 if kind == "frame" else 510):
                    raise Full
                self._queue.put_nowait((kind, payload))
            except Full:
                self.dropped["frames" if kind == "frame" else "events"] += 1
                return False
        return True

    def update_context(self, cfg, map_fingerprint="", game_version=""):
        if not self.enabled:
            return
        context = dict(config=safe_config(cfg), map_fingerprint=map_fingerprint, game_version=game_version)
        if context != self._submitted_context and self._submit("context", (time.monotonic(), context)):
            self._submitted_context = context

    def write_frame(self, frame: EngineFrame) -> None:
        if not self.enabled or self._closed:
            return
        try:
            # The SDK provides a new list every frame. Keep immutable nodes so
            # a rotation can use this exact frame's distance/time values.
            nodes = tuple(frame.route.nodes) if frame.route.status == ChannelStatus.ONLINE else ()
            self._submit("frame", (frame.to_dict(compact=True), nodes))
        except Exception:
            self.dropped["frames"] += 1

    def write_event(self, event_type: str, data: dict) -> None:
        if self.enabled and not self._closed:
            self._submit("event", {"mono": time.monotonic(), **data, "event_type": event_type})

    def _header(self, stream):
        return encode_record(dict(
            record_type="session_header", schema_version="1.2", session_id=self.session_id,
            created_local=self.created_local, created_mono=self.created_mono, version=__version__,
            stream=stream.name, segment=stream.number, dropped=self.dropped.copy(), **self._context,
        ))

    def _append(self, stream, line):
        with FILES_LOCK:
            new_part = stream.handle is None or stream.size + len(line) > stream.limit
            if new_part:
                stream.close()
                stream.number += 1
                header = self._header(stream)
                if len(header) + len(line) > stream.limit:
                    raise ValueError("单条行车记录超过分段容量")
                self.output_dir.mkdir(parents=True, exist_ok=True)
                path = self._path(stream, stream.number)
                stream.handle = path.open("xb", buffering=0)
                stream.paths.append(path)
                stream.size = 0
                if stream is self._frames:
                    self.file_path = path
                line = header + line
            try:
                if stream.handle.write(line) != len(line):
                    raise OSError("行车记录写入不完整")
            except OSError:
                try:
                    stream.handle.truncate(stream.size)
                finally:
                    stream.close()
                    if not stream.size:
                        stream.paths.pop().unlink(missing_ok=True)
                raise
            stream.size += len(line)
            self._available -= len(line)
            self._cleanup(new_part)

    def _write_frame(self, payload, nodes):
        route = payload["route"]
        key = (route["route_hash"], tuple(n.node_uid for n in nodes)) if nodes else None
        stream = self._frames
        payload.update(record_type="frame", record_seq=self._record_seq, session_id=self.session_id)
        continuous = self._last_frame_seq is not None and payload["frame_seq"] == self._last_frame_seq + 1
        snapshot = bool(nodes) and (
            not continuous or stream.handle is None or key != self._last_route or route["rerouted"]
        )
        if snapshot:
            route["nodes_snapshot"] = self._snapshot(nodes)
        line = encode_record(payload)
        fresh = stream.size + len(line) > stream.limit
        if fresh and nodes and not snapshot:
            route["nodes_snapshot"] = self._snapshot(nodes)
            line = encode_record(payload)
        self._append(stream, line)
        self._last_route = key
        self._last_frame_seq = payload["frame_seq"]
        self._frames_written += 1

    @staticmethod
    def _snapshot(nodes):
        return [[n.node_uid, round(n.distance_to_end_m, 1), round(n.time_to_end_sec, 1)] for n in nodes]

    def _process(self, kind, payload):
        if kind == "context":
            mono, self._context = payload
            # Until the first real record the initial settings live in the
            # future segment header. An empty launch must not evict history.
            if not self._events.paths and not self._frames.paths:
                return
            payload = dict(event_type="context", mono=mono, **self._context)
        self._record_seq += 1
        if kind == "frame":
            self._write_frame(*payload)
            return
        payload.update(record_type="event", session_id=self.session_id, record_seq=self._record_seq)
        self._append(self._events, encode_record(payload))

    def _run(self):
        with FILES_LOCK:
            _ACTIVE.add(self.base)
        try:
            while True:
                kind, payload = self._queue.get()
                try:
                    if kind == "stop":
                        if self._frames_written:
                            self._process("event", dict(event_type="session_end", mono=time.monotonic(),
                                                        dropped=self.dropped.copy(), frames_written=self._frames_written))
                        break
                    if kind == "flush":
                        payload.set()
                    else:
                        self._process(kind, payload)
                except Exception as exc:
                    self.dropped["frames" if kind == "frame" else "events"] += 1
                    if sum(self.dropped.values()) == 1:
                        logger.warning("行车记录写入失败，将继续尝试 (%s)", type(exc).__name__)
                    if kind == "stop":
                        break
        finally:
            with FILES_LOCK:
                for stream in (self._frames, self._events):
                    try:
                        stream.close()
                    except OSError:
                        pass
                _ACTIVE.discard(self.base)

    def flush(self):
        """Background readers can wait for a FIFO barrier, without stopping producers."""
        if not self._worker:
            return
        done = threading.Event()
        with self._submit_lock:
            closed = self._closed
            if not closed:
                if self._queue.qsize() >= 511:
                    raise TimeoutError("行车日志仍在写入，请稍后重试")
                self._queue.put_nowait(("flush", done))
        if closed:
            self._worker.join(timeout=10)
        elif not done.wait(10):
            raise TimeoutError("行车日志仍在写入，请稍后重试")

    @property
    def frames_written(self) -> int:
        return self._frames_written

    @property
    def active(self):
        return self.enabled and not self._closed

    def close(self):
        with self._submit_lock:
            if self._closed or not self._worker:
                return
            self._closed = True
        self._queue.put_nowait(("stop", None))
        self._worker.join(timeout=3)
        if not self._frames_written and self._events.paths:
            self.file_path = self._events.paths[-1]
