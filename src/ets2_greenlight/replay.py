"""Offline session replay & accuracy / coverage / green-wave analyzer (Section 7.2 & v1.1).

Reads legacy JSONL, retained segments and local driving-log ZIP exports.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import closing
from dataclasses import asdict, dataclass, field
import math
import os
from pathlib import Path
from typing import Any
import zipfile

from .config import AppConfig
from .driving_log import _open_reader, _rows
from .green_wave import GreenWaveController
from .degradation import DynamicDegradationArbiter
from .map_index import MapIndex
from .matcher import LaneTrafficLightMatcher
from .models import (
    ChannelStatus,
    RouteNode,
    RouteSnapshot,
    SemaphoreItem,
    SemaphoreSnapshot,
    TelemetrySnapshot,
    TrafficLightState,
)
from .preview import IntersectionPreviewEngine
from .recorder import frame_paths
from .state_machine import AnnouncementStateMachine
from .timing import TimingEstimator


@dataclass
class CycleAuditRecord:
    cycle_key: str
    group_id: str
    trigger_mono: float | None = None
    audio_dispatch_mono: float | None = None
    predicted_eta_at_trigger: float | None = None
    actual_first_green_mono: float | None = None
    lead_time_sec: float | None = None
    in_target_window_4_5_to_5_5: bool | None = None
    event_tags: list[str] = field(default_factory=list)


@dataclass
class ReplayReport:
    source_file: str
    total_frames: int = 0
    online_frames: int = 0
    paused_frames: int = 0
    trigger_count: int = 0
    duplicate_blocked_count: int = 0
    late_stop_count: int = 0
    skipped_jump_count: int = 0
    lane_uncertain_frames: int = 0
    unverified_first_visit_frames: int = 0
    cycles_audited: list[CycleAuditRecord] = field(default_factory=list)
    within_4_5_to_5_5_count: int = 0
    measured_cycles_count: int = 0
    preview_distinct_intersections: list[str] = field(default_factory=list)
    preview_both_ab_frames: int = 0
    preview_b_first_visible_distance_m: float | None = None
    preview_b_independent_color_changes: int = 0
    # v1.1 route & green-wave metrics
    has_full_route_snapshots: bool = False
    route_indexed_frames: int = 0
    greenwave_active_frames: int = 0
    greenwave_ab_frames: int = 0
    greenwave_voice_triggers: int = 0
    map_verification_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def format_summary_zh(self) -> str:
        lines = [
            f"=== 离线回放与误差报告: {Path(self.source_file).name} ===",
            f"总帧数: {self.total_frames} | 在线帧: {self.online_frames} | 暂停帧: {self.paused_frames}",
            f"触发播报次数: {self.trigger_count} | 去重拦截: {self.duplicate_blocked_count} | 迟停跳过: {self.late_stop_count} | 跳变跳过: {self.skipped_jump_count}",
            f"车道不确定帧数: {self.lane_uncertain_frames} | 首访未校准帧数: {self.unverified_first_visit_frames}",
            f"已测得提前量周期数: {self.measured_cycles_count} | 落入 4.5~5.5s 次数: {self.within_4_5_to_5_5_count}",
            f"前方预览可见独立路口数: {len(self.preview_distinct_intersections)} | A/B 同时可见帧数: {self.preview_both_ab_frames}",
            f"第二路口 B 首次可见距离: {f'{self.preview_b_first_visible_distance_m:.1f} m' if self.preview_b_first_visible_distance_m is not None else '未观测到'} | B 独立变色次数: {self.preview_b_independent_color_changes}",
            f"路线索引帧数: {self.route_indexed_frames} | 完整路线快照: {'是' if self.has_full_route_snapshots else '否(旧日志缺节点明细)'} | 绿波有效帧: {self.greenwave_active_frames} (双路口 {self.greenwave_ab_frames}, 播报 {self.greenwave_voice_triggers})",
        ]
        if self.map_verification_note:
            lines.append(f"地图/路线说明: {self.map_verification_note}")
        if self.cycles_audited:
            lines.append("--- 周期提前量明细 (调度时刻基准，非录音声学起点) ---")
            for c in self.cycles_audited:
                lt = f"{c.lead_time_sec:.2f}s" if c.lead_time_sec is not None else "未观测变绿"
                ok = "达标" if c.in_target_window_4_5_to_5_5 else ("超窗" if c.in_target_window_4_5_to_5_5 is False else "待确认")
                lines.append(
                    f"  {c.cycle_key} | 触发预测ETA={c.predicted_eta_at_trigger}s | 实测调度提前量={lt} [{ok}] | tags={c.event_tags}"
                )
        return "\n".join(lines)


def _deserialize_telemetry(d: dict[str, Any]) -> TelemetrySnapshot:
    return TelemetrySnapshot(
        timestamp_mono=float(d["timestamp_mono"]),
        status=ChannelStatus(d["status"]),
        backend=str(d.get("backend", "replay")),
        game_running=bool(d.get("game_running", True)),
        sdk_active=bool(d.get("sdk_active", True)),
        paused=bool(d.get("paused", False)),
        heartbeat_alive=bool(d.get("heartbeat_alive", True)),
        teleport_or_reload=bool(d.get("teleport_or_reload", False)),
        sim_time_us=int(d.get("sim_time_us", 0)),
        render_time_us=int(d.get("render_time_us", 0)),
        game_time_us=int(d.get("game_time_us", 0)),
        world_scale=float(d.get("world_scale", 19.0)),
        speed_mps=float(d.get("speed_mps", 0.0)),
        speed_kmh=float(d.get("speed_kmh", 0.0)),
        gear=int(d.get("gear", 1)),
        gear_dashboard=int(d.get("gear_dashboard", 1)),
        blinker_left=bool(d.get("blinker_left", False)),
        blinker_right=bool(d.get("blinker_right", False)),
        lights_reverse=bool(d.get("lights_reverse", False)),
        lights_hazard=bool(d.get("lights_hazard", False)),
        parking_brake=bool(d.get("parking_brake", False)),
        world_x=float(d.get("world_x", 0.0)),
        world_y=float(d.get("world_y", 0.0)),
        world_z=float(d.get("world_z", 0.0)),
        heading_turns=float(d.get("heading_turns", 0.0)),
        pitch_turns=float(d.get("pitch_turns", 0.0)),
        roll_turns=float(d.get("roll_turns", 0.0)),
        route_distance_m=float(d.get("route_distance_m", 0.0)),
        route_time_sec=float(d.get("route_time_sec", 0.0)),
        speed_limit_mps=float(d.get("speed_limit_mps", 0.0)),
        reason=str(d.get("reason", "replay")),
    )


def _deserialize_semaphores(d: dict[str, Any]) -> SemaphoreSnapshot:
    items = [SemaphoreItem(**item) for item in d.get("items", [])]
    if any(not math.isfinite(value) for item in items for value in vars(item).values()):
        raise ValueError("invalid semaphore data")
    return SemaphoreSnapshot(
        timestamp_mono=float(d["timestamp_mono"]),
        status=ChannelStatus(d["status"]),
        items=items,
        total_raw_non_empty=int(d.get("total_raw_non_empty", len(items))),
        excluded_gates=int(d.get("excluded_gates", 0)),
        excluded_unknown_state=int(d.get("excluded_unknown_state", 0)),
        excluded_invalid_values=int(d.get("excluded_invalid_values", 0)),
        reason=str(d.get("reason", "replay")),
    )


def _deserialize_route(
    d: dict[str, Any],
    cached_nodes_by_hash: dict[str, list[RouteNode]],
) -> tuple[RouteSnapshot, bool]:
    rhash = str(d.get("route_hash", ""))
    has_full = False
    status = ChannelStatus(d["status"])
    timestamp = float(d["timestamp_mono"])
    if not math.isfinite(timestamp):
        raise ValueError("invalid route timestamp")
    if status != ChannelStatus.ONLINE or d.get("node_count") == 0:
        cached_nodes_by_hash.clear()
        return RouteSnapshot(timestamp, status, [], rhash, bool(d.get("rerouted")), str(d.get("reason", ""))), False
    if d.get("rerouted") or rhash not in cached_nodes_by_hash:
        cached_nodes_by_hash.clear()
    if d.get("nodes_snapshot"):
        nodes = [
            RouteNode(
                node_uid=int(row[0]),
                distance_to_end_m=float(row[1]) if len(row) > 1 else 0.0,
                time_to_end_sec=float(row[2]) if len(row) > 2 else 0.0,
            )
            for row in d["nodes_snapshot"]
        ]
        if any(not math.isfinite(n.distance_to_end_m) or not math.isfinite(n.time_to_end_sec) for n in nodes):
            raise ValueError("invalid route data")
        if rhash:
            cached_nodes_by_hash[rhash] = nodes
        has_full = True
    elif rhash and rhash in cached_nodes_by_hash:
        nodes = cached_nodes_by_hash[rhash]
        has_full = True
    else:
        nodes = [
            RouteNode(node_uid=int(uid), distance_to_end_m=0.0, time_to_end_sec=0.0)
            for uid in d.get("head_uids", [])
        ]
    return (
        RouteSnapshot(
            timestamp_mono=timestamp,
            status=status,
            nodes=nodes,
            route_hash=rhash,
            rerouted=bool(d.get("rerouted", False)),
            reason=str(d.get("reason", "replay")),
        ),
        has_full,
    )


def _replay_rows(path: Path) -> Generator[dict[str, Any] | None, None, None]:
    """Stream only the frame log. Never extract archive members to disk."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            try:
                log = archive.getinfo("session.jsonl")
            except KeyError as exc:
                raise ValueError("压缩包中缺少行车日志 session.jsonl") from exc
            if log.flag_bits & 1:
                raise ValueError("请使用直接导出的行车日志 ZIP")
            with archive.open(log) as stream:
                yield from _rows(stream, log.file_size)
        return
    for part in frame_paths(path):
        with _open_reader(part) as stream:
            yield from _rows(stream, os.fstat(stream.fileno()).st_size)


def replay_session_file(
    path: Path | str,
    *,
    config: AppConfig | None = None,
    map_index: MapIndex | None = None,
    seed_verified_timings: dict[str, tuple[str, float | None]] | None = None,
) -> ReplayReport:
    """Replay one retained session through the deterministic core logic."""
    p = Path(path)
    cfg = config or AppConfig()
    matcher = LaneTrafficLightMatcher(cfg)
    timing = TimingEstimator(cfg)
    if seed_verified_timings:
        for gid, (mode, otg) in seed_verified_timings.items():
            timing.register_verified_timing(gid, mode=mode, orange_to_green_sec=otg)
    sm = AnnouncementStateMachine(cfg, session_id="replay")
    if cfg.map_compat_mode:
        map_index = None
    arbiter = DynamicDegradationArbiter(cfg, map_index=map_index, cross_file_policy=cfg.cross_file_policy)
    preview_engine = IntersectionPreviewEngine(cfg, map_index=map_index)
    gw_ctrl = GreenWaveController(cfg)

    report = ReplayReport(source_file=str(p))
    cycles_by_key: dict[str, CycleAuditRecord] = {}
    seen_ix: set[str] = set()
    last_b_state: tuple[str | None, int | None] = (None, None)
    cached_routes: dict[str, list[RouteNode]] = {}
    last_seq = None

    with closing(_replay_rows(p)) as rows:
        for obj in rows:
            if not obj or obj.get("record_type") == "session_header":
                cached_routes.clear()
                continue
            if obj.get("record_type") != "frame":
                continue
            try:
                seq = obj.get("frame_seq")
                if last_seq is not None and seq != last_seq + 1:
                    cached_routes.clear()
                last_seq = seq if type(seq) is int else None
                now_mono = float(obj["timestamp_mono"])
                tel = _deserialize_telemetry(obj["telemetry"])
                if not math.isfinite(now_mono) or any(
                    isinstance(v, float) and not math.isfinite(v) for v in vars(tel).values()
                ):
                    cached_routes.clear()
                    continue
                sems = _deserialize_semaphores(obj["semaphores"])
                route, has_full = _deserialize_route(obj["route"], cached_routes)
            except (ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError):
                # A partial final write or a corrupt row must not hide later segments.
                cached_routes.clear()
                continue

            report.total_frames += 1
            if has_full:
                report.has_full_route_snapshots = True

            if tel.status == ChannelStatus.ONLINE:
                report.online_frames += 1
            if tel.paused:
                report.paused_frames += 1

            match = matcher.match(tel, sems.items, is_stopped=sm.is_stopped_locked)

            t_est = None
            if tel.status == ChannelStatus.ONLINE and sems.items:
                item_by_pkey = {it.physical_key: it for it in sems.items}
                for cand in match.candidates:
                    it = item_by_pkey.get(cand.physical_key)
                    if it is None:
                        continue
                    est = timing.observe(cand.group_id, it, now_mono, paused=tel.paused)
                    if cand.selected:
                        t_est = est

            decision = sm.step(now_mono, tel, match, t_est)
            arbiter.begin_frame(now_mono, tel, route, is_stopped=sm.is_stopped_locked, camera_pose=None)
            prev = preview_engine.update(
                now_mono, tel, sems.items, route, match, timing, is_stopped=sm.is_stopped_locked,
                degradation_arbiter=arbiter,
            )
            gw = gw_ctrl.step(now_mono, tel, prev, route, is_stopped=sm.is_stopped_locked)

            if prev.route_mode == "route_indexed":
                report.route_indexed_frames += 1
            if gw.active:
                report.greenwave_active_frames += 1
                if gw.scope == "ab":
                    report.greenwave_ab_frames += 1
            if gw.should_speak:
                report.greenwave_voice_triggers += 1

            if match.lane_uncertain:
                report.lane_uncertain_frames += 1
            if t_est is not None and t_est.reason == "unverified_first_visit_waiting_cycle":
                report.unverified_first_visit_frames += 1

            if decision.event_tag == "duplicate_blocked":
                report.duplicate_blocked_count += 1
            elif decision.event_tag == "late_stop":
                report.late_stop_count += 1
            elif decision.event_tag == "skipped_threshold_jump":
                report.skipped_jump_count += 1

            if decision.should_speak and decision.cycle_key and match.target_group_id:
                report.trigger_count += 1
                rec = CycleAuditRecord(
                    cycle_key=decision.cycle_key,
                    group_id=match.target_group_id,
                    trigger_mono=now_mono,
                    audio_dispatch_mono=now_mono + cfg.audio_latency_sec,
                    predicted_eta_at_trigger=round(decision.eta_to_green_sec, 3)
                    if decision.eta_to_green_sec is not None
                    else None,
                    event_tags=[decision.event_tag],
                )
                cycles_by_key[decision.cycle_key] = rec

            if match.target_group_id and match.target_state == TrafficLightState.GREEN:
                for rec in cycles_by_key.values():
                    if (
                        rec.group_id == match.target_group_id
                        and rec.actual_first_green_mono is None
                        and rec.trigger_mono is not None
                    ):
                        if now_mono >= rec.trigger_mono:
                            rec.actual_first_green_mono = now_mono
                            ref_audio = rec.audio_dispatch_mono or rec.trigger_mono
                            rec.lead_time_sec = round(now_mono - ref_audio, 3)
                            rec.in_target_window_4_5_to_5_5 = 4.5 <= rec.lead_time_sec <= 5.5

            if prev.current.intersection_id:
                seen_ix.add(prev.current.intersection_id)
            if prev.next_intersection.intersection_id:
                seen_ix.add(prev.next_intersection.intersection_id)
            if prev.both_live_visible:
                report.preview_both_ab_frames += 1
                if prev.next_intersection.distance_m is not None:
                    if (
                        report.preview_b_first_visible_distance_m is None
                        or prev.next_intersection.distance_m > report.preview_b_first_visible_distance_m
                    ):
                        report.preview_b_first_visible_distance_m = prev.next_intersection.distance_m
            b_id = prev.next_intersection.intersection_id
            b_st = prev.next_intersection.state
            if b_id is not None and b_st is not None:
                if last_b_state[0] == b_id and last_b_state[1] is not None and last_b_state[1] != b_st:
                    report.preview_b_independent_color_changes += 1
                last_b_state = (b_id, b_st)

    if map_index is None or not map_index.is_loaded:
        report.map_verification_note = "未加载地图索引，路线匹配项不可验证（仅验证直道走廊与停车播报）。"
    elif not report.has_full_route_snapshots:
        report.map_verification_note = "该旧日志仅保留前 5 个 route head_uids，完整导航路线与远端弯道归属不可验证。"

    report.preview_distinct_intersections = sorted(seen_ix)
    report.cycles_audited = list(cycles_by_key.values())
    measured = [c for c in report.cycles_audited if c.lead_time_sec is not None]
    report.measured_cycles_count = len(measured)
    report.within_4_5_to_5_5_count = sum(1 for c in measured if c.in_target_window_4_5_to_5_5)
    return report
