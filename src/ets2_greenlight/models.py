"""Core data models for telemetry, semaphores, route, matching, preview, green wave, and voice state."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum, IntEnum
from typing import Any


class SemaphoreKind(IntEnum):
    EMPTY = 0
    TRAFFIC_LIGHT = 1
    GATE = 2


class TrafficLightState(IntEnum):
    OFF = 0
    ORANGE_TO_RED = 1
    RED = 2
    ORANGE_TO_GREEN = 4
    GREEN = 8
    SLEEP = 32

    @classmethod
    def is_known(cls, value: int) -> bool:
        return value in (0, 1, 2, 4, 8, 32)

    @classmethod
    def label_zh(cls, value: int) -> str:
        mapping = {
            0: "熄灭",
            1: "黄灯(转红)",
            2: "红灯",
            4: "红黄(转绿)",
            8: "绿灯",
            32: "黄闪",
        }
        return mapping.get(value, f"未知({value})")

    @classmethod
    def short_icon(cls, value: int) -> str:
        mapping = {
            0: "○",
            1: "◐",
            2: "●",
            4: "◑",
            8: "●",
            32: "◎",
        }
        return mapping.get(value, "?")


class ChannelStatus(str, Enum):
    OFFLINE = "offline"
    UNINITIALIZED_ZERO = "uninitialized_zero"
    SIZE_MISMATCH = "size_mismatch"
    DATA_INVALID = "data_invalid"
    STALE = "stale"
    ONLINE_EMPTY = "online_empty"
    ONLINE = "online"


class DirectionHint(str, Enum):
    STRAIGHT = "直行"
    LEFT = "左转"
    RIGHT = "右转"
    UNKNOWN = "方向待确认"


class HighwayExitKind(str, Enum):
    NONE = "none"
    HIGHWAY_EXIT = "highway_exit"        # Leaving highway onto ramp / lower-class road
    HIGHWAY_SPLIT = "highway_split"      # Highway-to-highway interchange bifurcation
    SERVICE_AREA = "service_area"        # Service / rest / gas station turnout
    STRAIGHT_PASS = "straight_pass"      # Passing an exit while staying on mainline


class HighwayExitSide(str, Enum):
    UNKNOWN = "unknown"
    RIGHT = "right"
    LEFT = "left"


@dataclass(frozen=True)
class SemaphoreItem:
    slot_index: int
    lamp_id: int
    kind: int
    state: int
    time_remaining: float
    local_x: float
    local_y: float
    local_z: float
    cx: int
    cz: int
    world_x: float
    world_y: float
    world_z: float
    qw: float
    qx: float
    qy: float
    qz: float

    @property
    def is_traffic_light(self) -> bool:
        return self.kind == SemaphoreKind.TRAFFIC_LIGHT

    @property
    def is_known_state(self) -> bool:
        return TrafficLightState.is_known(self.state)

    @property
    def physical_key(self) -> str:
        """Session-stable key distinguishing prefab-local lamp_ids across intersections."""
        return f"{round(self.world_x, 1):.1f},{round(self.world_z, 1):.1f}:{self.lamp_id}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SemaphoreSnapshot:
    timestamp_mono: float
    status: ChannelStatus
    items: list[SemaphoreItem] = field(default_factory=list)
    total_raw_non_empty: int = 0
    excluded_gates: int = 0
    excluded_unknown_state: int = 0
    excluded_invalid_values: int = 0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_mono": round(self.timestamp_mono, 4),
            "status": self.status.value,
            "total_raw_non_empty": self.total_raw_non_empty,
            "excluded_gates": self.excluded_gates,
            "excluded_unknown_state": self.excluded_unknown_state,
            "excluded_invalid_values": self.excluded_invalid_values,
            "reason": self.reason,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass
class TelemetrySnapshot:
    timestamp_mono: float
    status: ChannelStatus
    backend: str = "none"
    game_running: bool = False
    sdk_active: bool = False
    paused: bool = False
    heartbeat_alive: bool = False
    teleport_or_reload: bool = False
    sim_time_us: int = 0
    render_time_us: int = 0
    game_time_us: int = 0
    world_scale: float = 0.0
    speed_mps: float = 0.0
    speed_kmh: float = 0.0
    gear: int = 0
    gear_dashboard: int = 0
    blinker_left: bool = False
    blinker_right: bool = False
    lights_reverse: bool = False
    lights_hazard: bool = False
    parking_brake: bool = False
    world_x: float = 0.0
    world_y: float = 0.0
    world_z: float = 0.0
    heading_turns: float = 0.0
    pitch_turns: float = 0.0
    roll_turns: float = 0.0
    route_distance_m: float = 0.0
    route_time_sec: float = 0.0
    speed_limit_mps: float = 0.0
    reason: str = ""

    @property
    def is_reversing(self) -> bool:
        return self.gear < 0 or self.speed_mps < -0.15

    @property
    def is_valid_driving_data(self) -> bool:
        return (
            self.status == ChannelStatus.ONLINE
            and self.sdk_active
            and self.heartbeat_alive
            and not self.paused
            and not self.teleport_or_reload
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d


@dataclass(frozen=True)
class RouteNode:
    node_uid: int
    distance_to_end_m: float
    time_to_end_sec: float


@dataclass
class RouteSnapshot:
    timestamp_mono: float
    status: ChannelStatus
    nodes: list[RouteNode] = field(default_factory=list)
    route_hash: str = ""
    rerouted: bool = False
    reason: str = ""

    def to_dict(self, *, include_all_nodes: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "timestamp_mono": round(self.timestamp_mono, 4),
            "status": self.status.value,
            "node_count": len(self.nodes),
            "route_hash": self.route_hash,
            "rerouted": self.rerouted,
            "head_uids": [n.node_uid for n in self.nodes[:5]],
            "reason": self.reason,
        }
        if include_all_nodes:
            out["nodes_snapshot"] = [
                [n.node_uid, round(n.distance_to_end_m, 1), round(n.time_to_end_sec, 1)]
                for n in self.nodes[:600]
            ]
        return out


@dataclass
class CandidateEvaluation:
    lamp_id: int
    group_id: str
    state: int
    time_remaining: float
    world_x: float
    world_y: float
    world_z: float
    distance_m: float
    ahead_m: float
    lateral_m: float
    facing_angle_deg: float
    selected: bool = False
    eligible: bool = False
    reason: str = ""
    direction_hint: str = DirectionHint.UNKNOWN.value
    physical_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_compact_dict(self) -> dict[str, Any]:
        """Compact candidate entry avoiding redundant coordinate duplication in JSONL logs."""
        return {
            "lamp_id": self.lamp_id,
            "physical_key": self.physical_key,
            "group_id": self.group_id,
            "dist": round(self.distance_m, 2),
            "ahead": round(self.ahead_m, 2),
            "lat": round(self.lateral_m, 2),
            "ang": round(self.facing_angle_deg, 1),
            "sel": self.selected,
            "elig": self.eligible,
            "reason": self.reason,
        }


@dataclass
class TimingEstimate:
    lamp_id: int
    group_id: str
    state: int
    raw_remaining_sec: float
    eta_to_green_sec: float | None
    timing_trusted: bool
    transition_mode: str  # direct_verified | red_yellow_verified | in_orange_to_green | unverified | frozen | jump | non_red
    orange_to_green_sec: float | None = None
    decrement_rate: float | None = None
    reason: str = ""
    cycle_verified_count: int = 0
    green_duration_sec: float | None = None
    orange_to_red_sec: float | None = None
    red_duration_sec: float | None = None
    cycle_consistent: bool = False
    timing_source: str = "live_unverified"  # live_learned | map_profile | live_unverified
    map_timing_available: bool = False
    map_profile_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TargetMatchResult:
    target_lamp_id: int | None = None
    target_physical_key: str | None = None
    target_group_id: str | None = None
    target_state: int | None = None
    target_remaining_sec: float | None = None
    target_distance_m: float | None = None
    direction_label: str = DirectionHint.UNKNOWN.value
    lane_uncertain: bool = False
    locked_while_stopped: bool = False
    reason: str = ""
    candidates: list[CandidateEvaluation] = field(default_factory=list)
    phase_breakdown: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self, *, compact_candidates: bool = False) -> dict[str, Any]:
        return {
            "target_lamp_id": self.target_lamp_id,
            "target_physical_key": self.target_physical_key,
            "target_group_id": self.target_group_id,
            "target_state": self.target_state,
            "target_remaining_sec": self.target_remaining_sec,
            "target_distance_m": self.target_distance_m,
            "direction_label": self.direction_label,
            "lane_uncertain": self.lane_uncertain,
            "locked_while_stopped": self.locked_while_stopped,
            "reason": self.reason,
            "phase_breakdown": self.phase_breakdown,
            "candidates": [
                c.to_compact_dict() if compact_candidates else c.to_dict()
                for c in self.candidates
            ],
        }


@dataclass
class PreviewSlot:
    role: str  # "current" | "next"
    intersection_id: str | None = None
    direction_label: str = DirectionHint.UNKNOWN.value
    distance_m: float | None = None
    distance_ref: str = "灯组位置"
    distance_error_m: float = 12.0
    state: int | None = None
    state_text: str = "暂无实时灯色"
    icon: str = "○"
    time_text: str = ""
    eta_to_green_sec: float | None = None
    raw_remaining_sec: float | None = None
    timing_trusted: bool = False
    mode_tag: str = ""  # e.g. "按导航路线" | "按当前道路" | "路线未确定"
    phase_summary: list[str] = field(default_factory=list)
    available: bool = False
    lane_uncertain: bool = False
    entry_node_idx: int | None = None
    exit_node_idx: int | None = None
    bound_semaphore_ids: list[int] = field(default_factory=list)
    bound_semaphore_timing: tuple[float, float, float, float] | None = None
    bound_semaphore_profile: str = ""
    matched_lamp_id: int | None = None
    matched_physical_key: str | None = None
    match_basis: str = ""
    reason: str = ""
    timing_snapshot: TimingEstimate | None = None

    def format_line(self) -> str:
        prefix = "当前" if self.role == "current" else "下一路口"
        parts = [f"{prefix} · {self.direction_label}"]
        if self.role == "next" and self.distance_m is not None:
            parts.append(f"约 {int(round(self.distance_m))} 米")
        elif self.role == "current" and self.distance_m is not None and self.distance_m > 15:
            parts.append(f"约 {int(round(self.distance_m))} 米")
        parts.append(f"{self.icon} {self.state_text}")
        if self.time_text:
            parts.append(self.time_text)
        if self.mode_tag:
            parts.append(f"[{self.mode_tag}]")
        return "  ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["formatted"] = self.format_line()
        return d


@dataclass
class PreviewState:
    current: PreviewSlot = field(default_factory=lambda: PreviewSlot(role="current"))
    next_intersection: PreviewSlot = field(default_factory=lambda: PreviewSlot(role="next"))
    route_mode: str = "road_corridor"  # route_indexed | road_corridor | uncertain | disabled | offline
    both_live_visible: bool = False
    map_index_version: str = "unloaded"
    route_node_hit_ratio: float | None = None
    discard_reason: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "current": self.current.to_dict(),
            "next_intersection": self.next_intersection.to_dict(),
            "route_mode": self.route_mode,
            "both_live_visible": self.both_live_visible,
            "map_index_version": self.map_index_version,
            "route_node_hit_ratio": self.route_node_hit_ratio,
            "discard_reason": self.discard_reason,
            "reason": self.reason,
        }


@dataclass
class GreenWaveAdvice:
    active: bool = False
    scope: str = "none"  # "none" | "a_only" | "ab"
    intersection_count: int = 0
    action: str = "none"  # "none" | "hold_speed" | "accelerate" | "decelerate" | "range_only"
    direction_arrow: str = ""  # "" | "↑" | "→" | "↓"
    speed_min_kmh: float | None = None
    speed_max_kmh: float | None = None
    display_min_kmh: int | None = None
    display_max_kmh: int | None = None
    recommended_kmh: int | None = None
    speed_limit_kmh: float | None = None
    reference_speed_kmh: float | None = None
    effective_reaction_sec: float | None = None
    measured_accel_mps2: float | None = None
    hud_text: str = ""
    display_text: str = ""
    basis_text: str = ""
    reject_reason: str = ""
    should_speak: bool = False
    cancel_pending_audio: bool = False
    voice_event: str = ""  # "" | "hold_speed" | "greenwave_accelerate" | "greenwave_decelerate"
    voice_kmh: int | None = None
    window_key: str = ""
    opportunity_key: str = ""
    stable_elapsed_sec: float = 0.0
    display_elapsed_sec: float = 0.0
    voice_dedup_reason: str = ""
    intervals_a: list[tuple[float, float]] = field(default_factory=list)
    intervals_b: list[tuple[float, float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnnounceDecision:
    state_name: str  # OBSERVING | STOPPING_DEBOUNCE | STOPPED_WAITING | ANNOUNCED | EXITED | MUTED
    should_speak: bool = False
    cancel_pending_audio: bool = False
    cycle_key: str | None = None
    eta_to_green_sec: float | None = None
    reason: str = ""
    event_tag: str = ""  # trigger | late_stop | skipped_threshold_jump | duplicate_blocked | paused | etc.

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HighwayExitAdvice:
    active: bool = False
    kind: str = HighwayExitKind.NONE.value
    side: str = HighwayExitSide.UNKNOWN.value
    exit_key: str = ""
    prefab_id: str = ""
    model_token: str = ""
    ppd_path: str = ""
    world_distance_m: float | None = None
    gps_distance_m: float | None = None
    trigger_distance_m: float | None = None
    eta_sec: float | None = None
    intermediate_same_side_exits: int = 0
    intermediate_same_side_services: int = 0
    deferred_reason: str = ""
    should_speak: bool = False
    cancel_pending_audio: bool = False
    voice_event: str = ""
    display_text: str = ""
    reject_reason: str = ""
    stable_elapsed_sec: float = 0.0
    country_id: int = 0
    # Phase 2 diagnostic & lane-correspondence telemetry fields
    entry_node_idx: int | None = None
    exit_node_idx: int | None = None
    upstream_road_class: int = 0
    raw_in_road_class: int = 0
    inferred_in_road_class: int = 0
    road_class_inference_reason: str = ""
    in_lanes: int = 0
    chosen_road_class: int = 0
    chosen_lanes: int = 0
    sibling_road_class: int = 0
    sibling_lanes: int = 0
    lane_lat_chosen: float | None = None
    lane_lat_sibling: float | None = None
    in_reach_chosen: int = 0
    in_reach_sibling: int = 0
    recommended_lane_count: int = 0
    classify_reason: str = ""
    side_basis: str = ""
    nearby_tl_300m: int = 0
    matched_route_node_idx: int | None = None
    fork_route_node_idx: int | None = None
    current_road_class: int = 0
    current_road_label: str = ""
    decision_mono: float | None = None
    # Phase 3: Mainline straight-pass continuity, vector HUD payload, and consecutive-exit preview
    mainline_lanes_continuous: bool = True
    keep_side: str = ""  # "" | "left" | "right"
    hud_visible: bool = False
    hud_action: str = "none"  # "none"|"straight"|"keep_left"|"keep_right"|"exit_right"|"exit_left"|"split_right"|"split_left"
    hud_title: str = ""
    next_hud_visible: bool = False
    next_hud_action: str = "none"
    next_hud_title: str = ""
    next_world_distance_m: float | None = None
    next_kind: str = HighwayExitKind.NONE.value
    next_side: str = HighwayExitSide.UNKNOWN.value
    next_exit_key: str = ""
    coupled_consecutive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SpeedAssistSnapshot:
    enabled: bool = False
    road_notice_enabled: bool = False
    road_voice_enabled: bool = False
    overspeed_enabled: bool = False

    # Current speed limit state
    raw_speed_limit_mps: float = 0.0
    current_limit_kmh: int | None = None
    current_limit_trusted: bool = False
    last_valid_limit_kmh: int | None = None
    current_limit_source: str = "none"  # telemetry | missing_gap | baseline | none
    is_imperial_road: bool = False
    country_id: int = 0

    # Ahead lower speed limit preview state
    ahead_active: bool = False
    ahead_limit_kmh: int | None = None
    ahead_distance_m: float | None = None
    ahead_trigger_distance_m: float | None = None
    ahead_zone_key: str = ""
    ahead_approach_id: str = ""
    ahead_source: str = "none"  # map_speed_sign | map_city_start | unavailable | none
    ahead_model_token: str = ""
    ahead_heading_diff_deg: float | None = None
    ahead_confirmed: bool = False
    ahead_available_capability: bool = False  # True when map index v2.2 speed_signs loaded

    # Road limit event state
    road_event_kind: str = "none"  # none | baseline_show | ahead_drop | entry_drop | entry_raise | gap_hold
    road_event_reason: str = ""
    road_display_active: bool = False
    road_display_remaining_sec: float = 0.0

    # Overspeed visual state machine (strictly silent)
    overspeed_state: str = "normal"  # normal | confirming | alerting | suppressed_locked
    overspeed_visual_active: bool = False
    overspeed_display_remaining_sec: float = 0.0
    overspeed_confirm_elapsed_sec: float = 0.0
    overspeed_recover_elapsed_sec: float = 0.0
    overspeed_threshold_kmh: float | None = None
    overspeed_reason: str = ""

    # Unified HUD arbitration output (single component, never stacks extra signs)
    hud_mode: str = "hidden"  # hidden | ahead | current | overspeed
    hud_primary_limit_kmh: int | None = None  # current limit (or new limit on entry)
    hud_ahead_limit_kmh: int | None = None    # target lower limit in ahead mode
    hud_ahead_distance_m: float | None = None
    hud_overspeed_emphasis: bool = False

    # Audio command (ONLY road_limit_notice can ever request audio; overspeed NEVER creates audio)
    should_speak: bool = False
    voice_event: str = ""       # "" | "speed_limit_ahead" | "speed_limit_current"
    voice_limit_kmh: int | None = None
    voice_approach_id: str = ""
    voice_audio_state: str = "idle"  # idle | pending | started | completed | cancelled
    cancel_pending_audio: bool = False
    cancel_abort_active: bool = False
    cancel_conflicting_greenwave: bool = False
    suppress_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DynamicDegradationSnapshot:
    overall_mode: str = "full_map"  # forced_pure_sdk | no_map_index | degraded_pure_sdk | partial_degraded | partial_map_cautious | full_map
    configured_mode: str = "standard"  # standard | smart_compat | pure_sdk
    index_mode: str = "complete"  # complete | partial_isolated | unloaded | compat_mode_pure_sdk
    unknown_override_risk: str = "none"  # none | same_file_shadowed | cross_file_possible
    cross_file_policy: str = "conservative"  # conservative | cautious_partial
    preview_mode: str = "full"  # forced_pure_sdk | degraded_sdk | cautious | full
    highway_exit_mode: str = "full"  # forced_pure_sdk | degraded_sdk | truncated | cautious | full
    speed_ahead_mode: str = "full"  # forced_pure_sdk | degraded_sdk | truncated | cautious | full
    static_timing_allowed: bool = True
    preview_reason: str = ""
    highway_exit_reason: str = ""
    speed_ahead_reason: str = ""
    preview_safe_dist_m: float | None = None
    highway_safe_dist_m: float | None = None
    speed_safe_dist_m: float | None = None
    in_untrusted_sector: bool = False
    isolated_sector_count: int = 0
    truck_sector_x: int | None = None
    truck_sector_z: int | None = None
    truck_sector_id: str = ""
    truck_sector_trusted: bool | None = None  # True=trusted, False=isolated/untrusted, None=unknown/pure_sdk
    truck_sector_reason: str = ""
    recovery_progress_sec: float = 0.0
    recovery_progress_dist_m: float = 0.0
    recovery_stopped_sec: float = 0.0
    recovery_required_sec: float = 2.0
    recovery_required_dist_m: float = 50.0
    recovery_stopped_required_sec: float = 3.0
    cross_file_risk_preserved: bool = False
    camera_available: bool = False
    camera_world_x: float = 0.0
    camera_world_y: float = 0.0
    camera_world_z: float = 0.0
    camera_sector_id: str = ""
    camera_truck_distance_m: float | None = None
    free_cam_detached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TollAdvice:
    reason: str = "disabled"
    station: str = ""
    occurrence: int = -1
    distance_m: float | None = None
    branch: str = ""
    show: bool = False
    token: int = 0
    visible: bool = False
    audio: str = ""
    index_state: str = ""


@dataclass
class EngineFrame:
    timestamp_mono: float
    session_id: str
    frame_seq: int
    telemetry: TelemetrySnapshot
    semaphores: SemaphoreSnapshot
    route: RouteSnapshot
    match: TargetMatchResult
    timing: TimingEstimate | None
    preview: PreviewState
    decision: AnnounceDecision
    green_wave: GreenWaveAdvice = field(default_factory=GreenWaveAdvice)
    highway_exit: HighwayExitAdvice = field(default_factory=HighwayExitAdvice)
    speed_assist: SpeedAssistSnapshot = field(default_factory=SpeedAssistSnapshot)
    audio_event: dict[str, Any] | None = None
    degradation: DynamicDegradationSnapshot = field(default_factory=DynamicDegradationSnapshot)
    toll: TollAdvice = field(default_factory=TollAdvice)

    def to_dict(self, *, compact: bool = False, include_route_snapshot: bool = False) -> dict[str, Any]:
        return {
            "timestamp_mono": round(self.timestamp_mono, 4),
            "session_id": self.session_id,
            "frame_seq": self.frame_seq,
            "telemetry": self.telemetry.to_dict(),
            "semaphores": self.semaphores.to_dict(),
            "route": self.route.to_dict(include_all_nodes=include_route_snapshot),
            "match": self.match.to_dict(compact_candidates=compact),
            "timing": self.timing.to_dict() if self.timing else None,
            "preview": self.preview.to_dict(),
            "decision": self.decision.to_dict(),
            "green_wave": self.green_wave.to_dict(),
            "highway_exit": self.highway_exit.to_dict(),
            "speed_assist": self.speed_assist.to_dict(),
            "audio_event": self.audio_event,
            "degradation": self.degradation.to_dict(),
            "toll": asdict(self.toll),
        }
