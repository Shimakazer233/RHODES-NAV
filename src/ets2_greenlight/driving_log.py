"""Discover and export point-in-time, local driving logs for offline analysis."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import zipfile

from . import __version__
from .driving_privacy import safe_config, sanitize_record
from .models import ChannelStatus, EngineFrame, SemaphoreItem, TelemetrySnapshot
from .recorder import FILES_LOCK, SESSION_FILE, encode_record, session_files

_STATUSES = {status.value for status in ChannelStatus}
_FRAME_KEYS = {"record_type", "record_seq", *(f.name for f in fields(EngineFrame))}
_HEADER_KEYS = {
    "record_type", "schema_version", "session_id", "created_local", "created_mono", "version",
    "stream", "segment", "dropped", "config", "map_fingerprint", "game_version",
}
_TELEMETRY_NUMBERS = [f.name for f in fields(TelemetrySnapshot) if type(f.default) in (int, float)]
_LAMP_KEYS = {f.name for f in fields(SemaphoreItem)}


@dataclass(frozen=True)
class SessionInfo:
    base: Path
    session_id: str
    created_local: str
    size_bytes: int
    coverage: str
    rotated: bool
    incomplete: bool
    active: bool
    has_online_frames: bool


def _open_reader(path):
    if os.name != "nt":
        return path.open("rb")
    # Retention can unlink a sealed part while a reader still holds its
    # original contents. Python's default Windows open lacks FILE_SHARE_DELETE.
    import _winapi
    import msvcrt

    handle = _winapi.CreateFile(str(path), 0x80000000, 7, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


@contextmanager
def _snapshot(base, recorder):
    current = recorder if recorder and recorder.base == base else None
    if current:
        current.flush()
    with ExitStack() as stack:
        files = []
        with FILES_LOCK:
            paths = session_files(base.parent).get(base, [])
            for path in sorted(paths):
                info = SESSION_FILE.fullmatch(path.name)
                reader = stack.enter_context(_open_reader(path))
                size = os.fstat(reader.fileno()).st_size
                files.append((info["stream"] or "legacy", int(info["number"] or 1), reader, size))
            stats = _Stats(base, bool(current and current.active))
            if current:
                stats.dropped.update(current.dropped)
        yield files, stats


def _rows(reader, remaining):
    # The last segment may grow while it is read. A torn or oversized line
    # counts as one damaged record and cannot consume the next valid line.
    while remaining:
        raw = reader.readline(min(remaining, 2 * 1024 * 1024))
        if not raw:
            yield None
            return
        remaining -= len(raw)
        if not raw.endswith(b"\n") and remaining:
            while remaining and raw and not raw.endswith(b"\n"):
                raw = reader.readline(min(remaining, 65536))
                remaining -= len(raw)
            yield None
            continue
        try:
            row = json.loads(raw)
            yield row if isinstance(row, dict) else None
        except (ValueError, RecursionError):
            yield None


def _number(value):
    return type(value) in (float, int) and abs(value) < 1e12 and math.isfinite(value)


def _valid_channel(channel):
    return (isinstance(channel, dict) and _number(channel.get("timestamp_mono"))
            and isinstance(channel.get("status"), str) and channel["status"] in _STATUSES)


def _valid_inputs(row):
    if not all(_valid_channel(row.get(k)) for k in ("telemetry", "route", "semaphores")):
        return False
    telemetry = row["telemetry"]
    for key in _TELEMETRY_NUMBERS:
        value = telemetry.get(key, 0)
        if not (type(value) is int or type(value) is float and math.isfinite(value)):
            return False
    lamps = row["semaphores"].get("items", [])
    if not isinstance(lamps, list) or any(
        not isinstance(item, dict) or item.keys() != _LAMP_KEYS or not all(map(_number, item.values()))
        for item in lamps
    ):
        return False
    route = row["route"]
    head = route.get("head_uids", [])
    snapshot = route.get("nodes_snapshot", [])
    return (isinstance(head, list) and all(type(uid) is int for uid in head)
            and isinstance(snapshot, list) and all(
                isinstance(node, list) and node and type(node[0]) is int
                and all(_number(v) for v in node[1:3]) for node in snapshot
            ))


@dataclass
class _Stats:
    base: Path
    active: bool
    frames: int = 0
    events: int = 0
    damaged: int = 0
    first_seq: int | None = None
    last_seq: int | None = None
    first: float | None = None
    last: float | None = None
    first_event: float | None = None
    last_event: float | None = None
    created_mono: float | None = None
    created_local: str = ""
    version: str = ""
    context: dict = field(default_factory=dict)
    dropped: dict = field(default_factory=dict)
    segments: list = field(default_factory=list)
    issues: set = field(default_factory=set)
    ended: bool = False
    rotated: bool = False
    has_online_frames: bool = False

    def _metadata(self, row):
        if row.get("record_type") == "session_header":
            if _number(row.get("created_mono")):
                self.created_mono = row["created_mono"]
            if isinstance(row.get("created_local"), str):
                try:
                    self.created_local = datetime.fromisoformat(row["created_local"]).isoformat()
                except ValueError:
                    self.issues.add("invalid_creation_time")
            if isinstance(row.get("version"), str):
                self.version = row["version"]
        if isinstance(row.get("config"), dict):
            self.context = dict(config=safe_config(row["config"]),
                                map_fingerprint=row.get("map_fingerprint", ""),
                                game_version=row.get("game_version", ""))
        if isinstance(row.get("dropped"), dict):
            for kind in ("frames", "events"):
                count = row["dropped"].get(kind)
                if type(count) is int:
                    self.dropped[kind] = max(count, self.dropped.get(kind, 0))

    def consume(self, row, stream):
        kind = row.get("record_type")
        if kind == "session_header":
            self._metadata(row)
            return "header"
        if kind == "event" and stream != "part" and isinstance(row.get("event_type"), str):
            if row["event_type"] == "session_end":
                self.ended = True
                self._metadata(row)
                if row.get("frames_written", 0) != self.frames:
                    self.issues.add("frames_evicted_or_missing")
            elif row["event_type"] == "context":
                self._metadata(row)
            else:
                self.events += 1
                mono = row.get("mono", row.get("request_mono"))
                if _number(mono):
                    self.first_event = mono if self.first_event is None else min(self.first_event, mono)
                    self.last_event = mono if self.last_event is None else max(self.last_event, mono)
            return "event"
        seq, stamp = row.get("frame_seq"), row.get("timestamp_mono")
        if (stream == "events" or kind != "frame" or not _number(stamp) or type(seq) is not int
                or not _valid_inputs(row)):
            return None
        if self.last_seq is not None and (seq <= self.last_seq or stamp < self.last):
            return None
        if self.first is None:
            self.first, self.first_seq = stamp, seq
            if seq > 1:
                self.issues.add("missing_start")
        elif seq != self.last_seq + 1:
            self.issues.add("frame_gap")
        self.last, self.last_seq = stamp, seq
        self.has_online_frames |= row["telemetry"]["status"] == ChannelStatus.ONLINE.value
        self.frames += 1
        return "frame"

    def finish(self):
        if not (self.frames or self.events):
            return None
        if self.damaged:
            self.issues.add("damaged_rows")
        if any(self.dropped.values()):
            self.issues.add("write_or_queue_loss")
        legacy = any(item["stream"] == "legacy" for item in self.segments)
        if not legacy and not self.active and not self.ended:
            self.issues.add("missing_session_end")
        if legacy and any(item["bytes"] >= 100 * 1024 * 1024 for item in self.segments):
            self.issues.add("legacy_size_limit_possible")
        if legacy and self.last_event is not None and self.last is not None and self.last_event > self.last + 1:
            self.issues.add("events_after_last_frame")
        match = SESSION_FILE.fullmatch(self.base.name + ".jsonl")
        created = datetime.strptime(match["date"], "%Y%m%d_%H%M%S")
        if self.created_local:
            created = datetime.fromisoformat(self.created_local)
        coverage = "仅关键事件，缺少有效逐帧数据"
        if self.frames:
            origin = self.created_mono
            if origin is None or self.first < origin - 1:
                origin = self.first
            start = created + timedelta(seconds=self.first - origin)
            end = created + timedelta(seconds=self.last - origin)
            prefix = "约 " if origin != self.created_mono else ""
            coverage = f"{prefix}{start:%Y-%m-%d %H:%M:%S} – {end:%Y-%m-%d %H:%M:%S} · {self.frames} 帧"
        else:
            self.issues.add("no_frames")
        return SessionInfo(self.base, match["id"], created.isoformat(), sum(p["bytes"] for p in self.segments),
                           coverage, self.rotated, bool(self.issues), self.active, self.has_online_frames)

    def manifest(self, info):
        return sanitize_record(dict(
            format_version=1, exported_by=__version__, recorded_by=self.version or None,
            session_id=info.session_id, created_local=info.created_local, active=info.active,
            coverage=info.coverage, first_mono=self.first, last_mono=self.last,
            first_frame=self.first_seq, last_frame=self.last_seq, frames=self.frames,
            events=self.events, first_event_mono=self.first_event, last_event_mono=self.last_event,
            rotated=self.rotated, incomplete=info.incomplete,
            issues=sorted(self.issues), damaged_rows=self.damaged, dropped=self.dropped,
            segments=self.segments, map_fingerprint=self.context.get("map_fingerprint") or None,
            game_version=self.context.get("game_version") or None,
            privacy="含游戏内驾驶轨迹与遥测数据，仅供本地复盘。",
        ))


def _scan(files, stats, frames=None, events=None):
    previous = {}
    # Frames first, then independent events (including newer context changes).
    for stream, number, reader, size in sorted(files, key=lambda f: (f[0] == "events", f[1])):
        if number != previous.get(stream, 0) + 1:
            stats.issues.add(stream + "_evicted_or_missing")
        previous[stream] = number
        stats.rotated |= number > 1
        segment = dict(stream=stream, number=number, bytes=size, rows=0)
        stats.segments.append(segment)
        route_key = None
        for row in _rows(reader, size):
            previous_seq = stats.last_seq
            kind = stats.consume(row, stream) if row else None
            if not kind:
                stats.damaged += 1
                route_key = None
                continue
            if kind != "header":
                segment["rows"] += 1
            if kind == "frame":
                segment.setdefault("first_frame", row["frame_seq"])
                segment["last_frame"] = row["frame_seq"]
                route = row["route"]
                if previous_seq is not None and row["frame_seq"] != previous_seq + 1:
                    route_key = None
                if route["status"] != "online" or route.get("node_count") == 0:
                    route_key = None
                elif route.get("nodes_snapshot"):
                    route_key = route.get("route_hash")
                    if len(route["nodes_snapshot"]) != route.get("node_count", len(route["nodes_snapshot"])):
                        stats.issues.add("partial_route")
                elif not route_key or route_key != route.get("route_hash") or route.get("rerouted"):
                    route_key = None
                    stats.issues.add("missing_route_snapshot")
            if frames is not None:
                target = events if stream == "events" or kind == "event" else frames
                if kind != "event":
                    keys = _FRAME_KEYS if kind == "frame" else _HEADER_KEYS
                    row = {k: v for k, v in row.items() if k in keys}
                target.write(encode_record(row))
        if not segment["rows"]:
            stats.issues.add("empty_segment")
    return stats.finish()


def list_sessions(cfg, recorder=None) -> list[SessionInfo]:
    directory = cfg.resolve_path(cfg.recording_dir)
    if recorder:
        recorder.flush()
    with FILES_LOCK:
        bases = list(session_files(directory))
    result = []
    for base in bases:
        try:
            with _snapshot(base, recorder) as (files, stats):
                info = _scan(files, stats)
                if info:
                    result.append(info)
        except (OSError, ValueError, OverflowError):
            continue
    # Restarting the app before launching the game creates a waiting session.
    # Keep it selectable but default to the last actual drive.
    return sorted(result, key=lambda s: (s.has_online_frames, s.active, s.created_local), reverse=True)


def export_session(session: SessionInfo, destination: Path | str, recorder=None) -> Path:
    """Build a sanitized ZIP beside the destination, then publish it atomically."""
    destination = Path(destination)
    if destination.suffix.lower() != ".zip":
        raise ValueError("请选择 ZIP 压缩包保存路径")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _snapshot(session.base, recorder) as (files, stats):
        if not files:
            raise ValueError("所选会话已清理，请刷新列表")
        with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as tmp:
            temp = Path(tmp.name)
        try:
            with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as events:
                    with archive.open("session.jsonl", "w") as frames:
                        info = _scan(files, stats, frames, events)
                    if not info:
                        raise ValueError("所选会话没有有效记录")
                    events.seek(0)
                    with archive.open("events.jsonl", "w") as output:
                        shutil.copyfileobj(events, output)
                archive.writestr("manifest.json", json.dumps(stats.manifest(info), ensure_ascii=False, indent=2))
                archive.writestr("config.json", json.dumps(stats.context.get("config", {}), indent=2))
            temp.replace(destination)
        finally:
            temp.unlink(missing_ok=True)
    return destination
