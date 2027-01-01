"""Independent two-line ahead-intersection live preview engine (Sections 6 & 1.2).

Completely independent of stop detection, voice toggle, and the 100m near-field filter:
- Line 1 (A): Current / approaching intersection. Held steady while stopped at A.
- Line 2 (B): Next intersection along the route/road. Updates live in real time even
  while stopped at A, and NEVER triggers voice.
- Promotes B -> A only after confirmed exit past A.
- Never copies A's color to B, never reuses stale color for B when live data is missing.
- Supports both route-indexed preview (via MapIndex + Local\\ETS2LARoute, using each
  intersection's own entry/exit heading & PPD semaphore bindings) and road-corridor fallback.
- Exposes unified trust & distance-error fields consumed by both UI and Green Wave.
"""

from __future__ import annotations

import math
from typing import Any

from .config import AppConfig
from .geometry import (
    angle_between_xz_deg,
    heading_turns_to_forward_xz,
    relative_longitudinal_lateral,
    semaphore_direction_xz,
)
from .map_index import MapIndex, RouteIntersectionProjection, RouteProjectionDiagnostics
from .matcher import SpatialCluster, cluster_semaphores
from .models import (
    ChannelStatus,
    DirectionHint,
    PreviewSlot,
    PreviewState,
    RouteSnapshot,
    SemaphoreItem,
    TargetMatchResult,
    TelemetrySnapshot,
    TimingEstimate,
    TrafficLightState,
)
from .timing import TimingEstimator


def _format_current_time_text(
    state: int | None,
    timing: TimingEstimate | None,
    raw_remaining: float | None,
) -> str:
    if state is None:
        return ""
    if state in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN):
        if timing is not None and timing.timing_trusted and timing.eta_to_green_sec is not None:
            sec = max(0, int(round(timing.eta_to_green_sec)))
            return f"预计 {sec} 秒后变绿"
        if raw_remaining is not None and raw_remaining >= 0:
            return f"当前灯色剩余 {int(round(raw_remaining))} 秒(未校准)"
        return ""
    if state in (TrafficLightState.GREEN, TrafficLightState.ORANGE_TO_RED):
        if raw_remaining is not None and raw_remaining >= 0:
            return f"当前灯色剩余 {int(round(raw_remaining))} 秒"
        return ""
    return ""


def _build_slot_from_items(
    *,
    role: str,
    intersection_id: str,
    direction_label: str,
    distance_m: float,
    distance_ref: str,
    distance_error_m: float,
    matched_items: list[SemaphoreItem],
    timing_estimator: TimingEstimator,
    now_mono: float,
    paused: bool,
    mode_tag: str,
    entry_node_idx: int | None = None,
    exit_node_idx: int | None = None,
    bound_semaphore_ids: tuple[int, ...] = (),
    bound_semaphore_timing: tuple[float, float, float, float] | None = None,
    bound_semaphore_profile: str = "",
    map_index: MapIndex | None = None,
    use_map_timing: bool = True,
    match_basis: str = "",
) -> PreviewSlot:
    if not matched_items:
        return PreviewSlot(
            role=role,
            intersection_id=intersection_id,
            direction_label=direction_label,
            distance_m=distance_m,
            distance_ref=distance_ref,
            distance_error_m=distance_error_m,
            state=None,
            state_text="暂无实时灯色",
            icon="○",
            time_text="",
            timing_trusted=False,
            mode_tag=mode_tag,
            available=False,
            entry_node_idx=entry_node_idx,
            exit_node_idx=exit_node_idx,
            bound_semaphore_ids=list(bound_semaphore_ids),
            match_basis=match_basis,
            reason="no_live_semaphore_for_intersection",
        )

    # Check if there are multiple distinct live phases facing this entry
    distinct_phases: list[tuple[int, float, SemaphoreItem]] = []
    for item in matched_items:
        found = False
        for st, rem, _ in distinct_phases:
            if item.state == st and abs(item.time_remaining - rem) <= 1.5:
                found = True
                break
        if not found:
            distinct_phases.append((item.state, item.time_remaining, item))

    if len(distinct_phases) > 1:
        summary = [
            f"{TrafficLightState.short_icon(st)}{TrafficLightState.label_zh(st)}({int(round(rem))}s)"
            for st, rem, _ in distinct_phases
        ]
        return PreviewSlot(
            role=role,
            intersection_id=intersection_id,
            direction_label=(
                DirectionHint.UNKNOWN.value
                if direction_label == DirectionHint.UNKNOWN.value
                else f"{direction_label}(多相位)"
            ),
            distance_m=distance_m,
            distance_ref=distance_ref,
            distance_error_m=distance_error_m,
            state=None,
            state_text="多方向分灯",
            icon="◈",
            time_text=" / ".join(summary),
            timing_trusted=False,
            mode_tag=mode_tag,
            phase_summary=summary,
            available=True,
            lane_uncertain=True,
            entry_node_idx=entry_node_idx,
            exit_node_idx=exit_node_idx,
            bound_semaphore_ids=list(bound_semaphore_ids),
            match_basis=match_basis,
            reason="multiple_live_phases",
        )

    rep = matched_items[0]
    timing = timing_estimator.observe(intersection_id, rep, now_mono, paused=paused)

    # Apply map-defined semaphore timing fallback (with strict live cross-check) for first-visit Green Wave
    resolved_map_iv = bound_semaphore_timing
    resolved_map_prof = bound_semaphore_profile
    if use_map_timing and resolved_map_iv is None and map_index is not None and map_index.is_loaded:
        hit = map_index.lookup_semaphore_timing_near(rep.world_x, rep.world_z, rep.lamp_id)
        if hit is not None:
            resolved_map_iv, resolved_map_prof = hit
    if use_map_timing and resolved_map_iv is not None:
        timing = timing_estimator.apply_map_timing_fallback(timing, resolved_map_iv, resolved_map_prof)

    if role == "current":
        time_text = _format_current_time_text(rep.state, timing, rep.time_remaining)
    else:
        if (
            timing.timing_trusted
            and rep.state in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN)
            and timing.eta_to_green_sec is not None
        ):
            time_text = f"当前灯色剩余 {int(round(rep.time_remaining))} 秒 · 距绿约 {int(round(timing.eta_to_green_sec))} 秒"
        elif rep.time_remaining >= 0 and timing.transition_mode not in ("frozen", "jump"):
            time_text = f"当前灯色剩余 {int(round(rep.time_remaining))} 秒"
        else:
            time_text = ""

    return PreviewSlot(
        role=role,
        intersection_id=intersection_id,
        direction_label=direction_label,
        distance_m=distance_m,
        distance_ref=distance_ref,
        distance_error_m=distance_error_m,
        state=rep.state,
        state_text=TrafficLightState.label_zh(rep.state),
        icon=TrafficLightState.short_icon(rep.state),
        time_text=time_text,
        eta_to_green_sec=timing.eta_to_green_sec if timing.timing_trusted else None,
        raw_remaining_sec=rep.time_remaining,
        timing_trusted=timing.timing_trusted,
        mode_tag=mode_tag,
        available=True,
        lane_uncertain=False,
        entry_node_idx=entry_node_idx,
        exit_node_idx=exit_node_idx,
        bound_semaphore_ids=list(bound_semaphore_ids),
        bound_semaphore_timing=resolved_map_iv,
        bound_semaphore_profile=resolved_map_prof,
        matched_lamp_id=rep.lamp_id,
        matched_physical_key=rep.physical_key,
        match_basis=match_basis,
        reason="live_ok",
        timing_snapshot=timing,
    )


class IntersectionPreviewEngine:
    """Computes live two-line A/B intersection preview independent of voice & stop filter."""

    def __init__(self, config: AppConfig, map_index: MapIndex | None = None) -> None:
        self.cfg = config
        self.map_index = map_index or MapIndex()
        self._pinned_current_id: str | None = None
        self._pinned_current_pos: tuple[float, float] | None = None
        self._last_route_hash: str = ""

    def set_map_index(self, map_index: MapIndex) -> None:
        self.map_index = map_index
        self.reset()

    def reset(self) -> None:
        self._pinned_current_id = None
        self._pinned_current_pos = None
        self._last_route_hash = ""
        self.map_index.reset_tracking()

    def _match_semaphores_to_route_intersection(
        self,
        proj: RouteIntersectionProjection,
        semaphores: list[SemaphoreItem],
    ) -> tuple[list[SemaphoreItem], str]:
        """Match live semaphores belonging to `proj` using its OWN entry direction and PPD bindings."""
        search_r = max(proj.radius_m, self.cfg.intersection_cluster_radius_m)

        # Pass 1: Prefer verified PPD bound semaphore positions + IDs + entry direction
        if proj.bound_semaphore_positions:
            pos_matched: list[tuple[float, SemaphoreItem]] = []
            all_facing_p1: list[tuple[float, SemaphoreItem]] = []
            for item in semaphores:
                if math.hypot(item.world_x - proj.world_x, item.world_z - proj.world_z) > search_r:
                    continue
                sem_dx, sem_dz = semaphore_direction_xz(
                    item.qw, item.qx, item.qy, item.qz, axis=self.cfg.semaphore_facing_axis
                )
                ang = angle_between_xz_deg(proj.entry_forward_x, proj.entry_forward_z, sem_dx, sem_dz)
                if ang > self.cfg.facing_max_angle_deg:
                    continue
                all_facing_p1.append((ang, item))
                if proj.bound_semaphore_ids and item.lamp_id not in proj.bound_semaphore_ids:
                    continue
                if any(
                    sid == item.lamp_id and math.hypot(item.world_x - sx, item.world_z - sz) <= 6.0
                    for sid, sx, sz in proj.bound_semaphore_positions
                ):
                    pos_matched.append((ang, item))
            if pos_matched:
                best_pos_ang = min(a for a, _ in pos_matched)
                # Conservative guard: for a STRAIGHT route, if even the pos-bound lamp is >30 deg
                # angled while another conflicting-phase lamp faces dead ahead (<=15 deg), degrade safely!
                if proj.turn_hint == DirectionHint.STRAIGHT.value and best_pos_ang > 30.0:
                    better_straight = [
                        it
                        for a, it in all_facing_p1
                        if a <= 15.0
                        and any(
                            it.state != p_it.state or abs(it.time_remaining - p_it.time_remaining) > 1.5
                            for _, p_it in pos_matched
                        )
                    ]
                    if better_straight:
                        return ([it for _, it in all_facing_p1], "ppd_pos_angle_conflict")
                return ([it for _, it in pos_matched], "ppd_pos_and_id_bound")

        # Pass 2: Bound semaphore IDs + entry direction within prefab radius
        # Conservative safety guard: if Pass 1 (exact PPD position match) failed and Pass 2 ONLY
        # matches a strongly angled lamp (>25 deg) while another live lamp at the same junction is
        # tightly aligned (<=15 deg) with a conflicting phase, refuse to guess a single direction
        # and expose all facing lamps so `_build_slot_from_items` degrades safely to multi-phase!
        if proj.bound_semaphore_ids:
            id_matched: list[tuple[float, SemaphoreItem]] = []
            all_facing: list[tuple[float, SemaphoreItem]] = []
            for item in semaphores:
                if math.hypot(item.world_x - proj.world_x, item.world_z - proj.world_z) > search_r:
                    continue
                sem_dx, sem_dz = semaphore_direction_xz(
                    item.qw, item.qx, item.qy, item.qz, axis=self.cfg.semaphore_facing_axis
                )
                ang = angle_between_xz_deg(proj.entry_forward_x, proj.entry_forward_z, sem_dx, sem_dz)
                if ang <= self.cfg.facing_max_angle_deg:
                    all_facing.append((ang, item))
                    if item.lamp_id in proj.bound_semaphore_ids:
                        id_matched.append((ang, item))
            if id_matched:
                best_bound_ang = min(a for a, _ in id_matched)
                if best_bound_ang > 25.0:
                    better_other = [
                        it
                        for a, it in all_facing
                        if a <= 15.0
                        and it.lamp_id not in proj.bound_semaphore_ids
                        and any(
                            it.state != b_it.state or abs(it.time_remaining - b_it.time_remaining) > 1.5
                            for _, b_it in id_matched
                        )
                    ]
                    if better_other:
                        return ([it for _, it in all_facing], "ppd_id_angle_conflict")
                return ([it for _, it in id_matched], "ppd_id_bound")

        # Pass 3: Entry direction + prefab radius (for JSON fixtures or PPDs without navCurve sem bindings)
        matched: list[SemaphoreItem] = []
        for item in semaphores:
            dist = math.hypot(item.world_x - proj.world_x, item.world_z - proj.world_z)
            if dist > search_r:
                continue
            sem_dx, sem_dz = semaphore_direction_xz(
                item.qw, item.qx, item.qy, item.qz, axis=self.cfg.semaphore_facing_axis
            )
            ang = angle_between_xz_deg(proj.entry_forward_x, proj.entry_forward_z, sem_dx, sem_dz)
            if ang <= self.cfg.facing_max_angle_deg:
                matched.append(item)
        return (matched, "entry_heading_radius")

    def _compute_route_indexed_preview(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        semaphores: list[SemaphoreItem],
        route: RouteSnapshot,
        match: TargetMatchResult,
        timing_estimator: TimingEstimator,
        is_stopped: bool,
        *,
        degradation_arbiter: Any = None,
    ) -> tuple[PreviewState | None, str, float | None, bool]:
        if degradation_arbiter is not None and degradation_arbiter.is_globally_degraded:
            rsn = degradation_arbiter.global_block_reason or "degraded_pure_sdk"
            if route.status == ChannelStatus.ONLINE and len(route.nodes) >= 2:
                degradation_arbiter.evaluate_preview(
                    RouteProjectionDiagnostics(
                        projections=[],
                        discard_reason=rsn,
                        corridor_safe_dist_m=0.0,
                        corridor_break_reason=rsn,
                        truncated_by_integrity=True,
                    )
                )
            return (None, rsn, None, False)

        if not self.map_index.is_loaded or route.status != ChannelStatus.ONLINE or not route.nodes:
            reason = self.map_index.load_error or ("no_active_route" if route.status != ChannelStatus.ONLINE else "map_index_unloaded")
            return (None, reason, None, True)

        fx, fz = heading_turns_to_forward_xz(telemetry.heading_turns)
        diag = self.map_index.project_ahead_intersections_detailed(
            route.nodes,
            telemetry.world_x,
            telemetry.world_z,
            fx,
            fz,
            max_count=3,
            route_hash=route.route_hash,
            signalized_only=True,
        )
        if degradation_arbiter is not None:
            deg_sdk, _deg_edge, rec_edge, deg_rsn = degradation_arbiter.evaluate_preview(diag)
            if rec_edge:
                self._pinned_current_id = None
                self._pinned_current_pos = None
            if deg_sdk:
                return (None, f"partial_degraded:{deg_rsn or diag.discard_reason}", diag.route_node_hit_ratio, False)

        if not diag.projections:
            if (
                diag.on_route
                and not diag.truncated_by_integrity
                and diag.discard_reason == "no_signalized_intersections_ahead_on_route"
                and diag.route_node_hit_ratio >= 0.8
            ):
                if not is_stopped:
                    self._pinned_current_id = None
                    self._pinned_current_pos = None
                return (
                    PreviewState(
                        current=PreviewSlot(
                            role="current",
                            direction_label=DirectionHint.UNKNOWN.value,
                            state_text="前方路线无信号灯",
                            icon="—",
                            mode_tag="按导航路线",
                            available=False,
                            reason="no_signalized_intersections_ahead_on_route",
                        ),
                        next_intersection=PreviewSlot(
                            role="next",
                            direction_label=DirectionHint.UNKNOWN.value,
                            state_text="前方暂无下一路口",
                            icon="○",
                            mode_tag="按导航路线",
                            available=False,
                            reason="no_signalized_intersections_ahead_on_route",
                        ),
                        route_mode="route_indexed",
                        both_live_visible=False,
                        map_index_version=self.map_index.index_version_tag,
                        route_node_hit_ratio=diag.route_node_hit_ratio,
                        discard_reason="",
                        reason="no_signalized_intersections_ahead_on_route",
                    ),
                    "",
                    diag.route_node_hit_ratio,
                    True,
                )
            allow_mt = not (diag.truncated_by_integrity or diag.in_untrusted_sector)
            return (None, diag.discard_reason or "route_projection_empty", diag.route_node_hit_ratio, allow_mt)

        projections = diag.projections

        # Maintain pinned A while stopped if still in projections
        idx_a = 0
        if is_stopped and self._pinned_current_id is not None:
            for i, p in enumerate(projections):
                if p.intersection_id == self._pinned_current_id:
                    idx_a = i
                    break

        proj_a = projections[idx_a]
        proj_b = projections[idx_a + 1] if (idx_a + 1) < len(projections) else None

        self._pinned_current_id = proj_a.intersection_id
        self._pinned_current_pos = (proj_a.world_x, proj_a.world_z)

        cross_file_cautious = bool(degradation_arbiter is not None and degradation_arbiter.is_cross_file_cautious)

        # Build Slot A
        if not proj_a.has_traffic_light:
            slot_a = PreviewSlot(
                role="current",
                intersection_id=proj_a.intersection_id,
                direction_label=proj_a.turn_hint,
                distance_m=proj_a.distance_along_route_m,
                distance_ref=proj_a.distance_ref,
                distance_error_m=proj_a.distance_error_m,
                state=None,
                state_text="无信号灯",
                icon="—",
                mode_tag="按导航路线",
                available=False,
                entry_node_idx=proj_a.entry_node_idx,
                exit_node_idx=proj_a.exit_node_idx,
                match_basis=proj_a.match_reason,
                reason="confirmed_no_traffic_light",
            )
        else:
            items_a, basis_a = self._match_semaphores_to_route_intersection(proj_a, semaphores)
            slot_a = _build_slot_from_items(
                role="current",
                intersection_id=proj_a.intersection_id,
                direction_label=proj_a.turn_hint,
                distance_m=proj_a.distance_along_route_m,
                distance_ref=proj_a.distance_ref,
                distance_error_m=proj_a.distance_error_m,
                matched_items=items_a,
                timing_estimator=timing_estimator,
                now_mono=now_mono,
                paused=telemetry.paused,
                mode_tag="按导航路线",
                entry_node_idx=proj_a.entry_node_idx,
                exit_node_idx=proj_a.exit_node_idx,
                bound_semaphore_ids=proj_a.bound_semaphore_ids,
                bound_semaphore_timing=proj_a.bound_semaphore_timing if proj_a.timing_trusted else None,
                bound_semaphore_profile=proj_a.bound_semaphore_profile if proj_a.timing_trusted else "",
                map_index=self.map_index,
                use_map_timing=bool(self.cfg.greenwave_use_map_timing and proj_a.timing_trusted),
                match_basis=basis_a,
            )
            # Conflict check:
            # 1. If near-field matcher flagged lane_uncertain on an unverified (non-pos-bound) match,
            #    OR if a non-pos-bound route match disagrees in live state with the near-field matcher,
            #    OR under cross_file_possible cautious mode even on pos-bound matches (guards against
            #    encrypted semaphore-only overrides that preserve control-node geometry!),
            #    degrade strictly to neutral multi-phase (state=None, lane_uncertain=True).
            strict_live_check = cross_file_cautious or (basis_a != "ppd_pos_and_id_bound")
            near_conflict = (
                match.target_group_id is not None
                and proj_a.distance_along_route_m <= self.cfg.search_radius_m
                and strict_live_check
                and (
                    match.lane_uncertain
                    or (
                        not match.lane_uncertain
                        and match.target_state is not None
                        and slot_a.state is not None
                        and match.target_state != slot_a.state
                    )
                )
            )
            if near_conflict:
                summary = [
                    f"{TrafficLightState.short_icon(int(p['state']))}{p['state_text']}({int(round(float(p['time_remaining'])))}s)"
                    for p in match.phase_breakdown
                ]
                if not summary and match.target_state is not None and slot_a.state is not None:
                    summary = [
                        f"{TrafficLightState.short_icon(slot_a.state)}{TrafficLightState.label_zh(slot_a.state)}",
                        f"{TrafficLightState.short_icon(match.target_state)}{TrafficLightState.label_zh(match.target_state)}",
                    ]
                slot_a.direction_label = DirectionHint.UNKNOWN.value
                slot_a.state = None
                slot_a.state_text = "多方向分灯"
                slot_a.icon = "◈"
                slot_a.time_text = " / ".join(summary)
                slot_a.phase_summary = summary
                slot_a.eta_to_green_sec = None
                slot_a.raw_remaining_sec = None
                slot_a.lane_uncertain = True
                slot_a.timing_trusted = False
                slot_a.reason = "multiple_live_phases"

        # Build Slot B (strictly independent of A, never copies A's color!)
        if proj_b is None:
            slot_b = PreviewSlot(
                role="next",
                direction_label=DirectionHint.UNKNOWN.value,
                state_text="前方暂无下一路口",
                icon="○",
                mode_tag="按导航路线",
                available=False,
                reason="no_second_intersection_on_route",
            )
        elif not proj_b.has_traffic_light:
            slot_b = PreviewSlot(
                role="next",
                intersection_id=proj_b.intersection_id,
                direction_label=proj_b.turn_hint,
                distance_m=proj_b.distance_along_route_m,
                distance_ref=proj_b.distance_ref,
                distance_error_m=proj_b.distance_error_m,
                state=None,
                state_text="无信号灯",
                icon="—",
                mode_tag="按导航路线",
                available=False,
                entry_node_idx=proj_b.entry_node_idx,
                exit_node_idx=proj_b.exit_node_idx,
                match_basis=proj_b.match_reason,
                reason="confirmed_no_traffic_light",
            )
        else:
            items_b, basis_b = self._match_semaphores_to_route_intersection(proj_b, semaphores)
            slot_b = _build_slot_from_items(
                role="next",
                intersection_id=proj_b.intersection_id,
                direction_label=proj_b.turn_hint,
                distance_m=proj_b.distance_along_route_m,
                distance_ref=proj_b.distance_ref,
                distance_error_m=proj_b.distance_error_m,
                matched_items=items_b,
                timing_estimator=timing_estimator,
                now_mono=now_mono,
                paused=telemetry.paused,
                mode_tag="按导航路线",
                entry_node_idx=proj_b.entry_node_idx,
                exit_node_idx=proj_b.exit_node_idx,
                bound_semaphore_ids=proj_b.bound_semaphore_ids,
                bound_semaphore_timing=proj_b.bound_semaphore_timing if proj_b.timing_trusted else None,
                bound_semaphore_profile=proj_b.bound_semaphore_profile if proj_b.timing_trusted else "",
                map_index=self.map_index,
                use_map_timing=bool(self.cfg.greenwave_use_map_timing and proj_b.timing_trusted),
                match_basis=basis_b,
            )

        state = PreviewState(
            current=slot_a,
            next_intersection=slot_b,
            route_mode="route_indexed",
            both_live_visible=slot_a.available and slot_b.available,
            map_index_version=self.map_index.index_version_tag,
            route_node_hit_ratio=diag.route_node_hit_ratio,
            discard_reason="",
            reason="ok",
        )
        return (state, "", diag.route_node_hit_ratio, True)

    def _compute_corridor_preview(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        semaphores: list[SemaphoreItem],
        route: RouteSnapshot,
        match: TargetMatchResult,
        timing_estimator: TimingEstimator,
        is_stopped: bool,
        *,
        route_discard_reason: str = "",
        route_hit_ratio: float | None = None,
        allow_map_timing: bool = True,
    ) -> PreviewState:
        """Fallback preview when no local map index is loaded, degraded to SDK, or truck is off-route."""
        fx, fz = heading_turns_to_forward_xz(telemetry.heading_turns)
        clusters = cluster_semaphores(semaphores, radius_m=self.cfg.intersection_cluster_radius_m)

        if self.map_index.load_error == "compat_mode_pure_sdk":
            mode_tag = "纯SDK兼容模式"
        elif route_discard_reason.startswith("partial_degraded:") or route_discard_reason in (
            "in_untrusted_sector",
            "sector_recovery",
            "cross_file_override_risk_conservative_degrade",
        ):
            mode_tag = "自动降级(纯SDK)"
        elif route.status != ChannelStatus.ONLINE:
            mode_tag = "按当前道路"
        elif not self.map_index.is_loaded:
            mode_tag = "按当前道路(无地图索引)"
        else:
            mode_tag = "按当前道路(偏离导航)"

        corridor_clusters: list[tuple[float, SpatialCluster, list[SemaphoreItem]]] = []
        for cl in clusters:
            ahead_items: list[tuple[float, SemaphoreItem]] = []
            for item in cl.items:
                ahead, lateral, dist = relative_longitudinal_lateral(
                    telemetry.world_x,
                    telemetry.world_z,
                    fx,
                    fz,
                    item.world_x,
                    item.world_z,
                )
                if ahead < -5.0 or dist > self.cfg.preview_max_distance_m:
                    continue
                sem_dx, sem_dz = semaphore_direction_xz(
                    item.qw, item.qx, item.qy, item.qz, axis=self.cfg.semaphore_facing_axis
                )
                ang = angle_between_xz_deg(fx, fz, sem_dx, sem_dz)
                if ang > self.cfg.facing_max_angle_deg:
                    continue
                base_lat = self.cfg.lateral_corridor_m + min(12.0, max(0.0, ahead - 40.0) * 0.03)
                if abs(lateral) > base_lat:
                    # Cautious gentle-curve tolerance ONLY for mid/far approach (>=150m),
                    # requiring tight lamp heading alignment (<=35 deg) and narrow bearing (<=~6.8 deg)
                    # so adjacent/parallel city streets never enter the corridor.
                    curve_lat = self.cfg.lateral_corridor_m + min(22.0, max(0.0, ahead - 40.0) * 0.05)
                    if not (
                        ahead >= 150.0
                        and ang <= 35.0
                        and abs(lateral) <= curve_lat
                        and (abs(lateral) / max(ahead, 1.0)) <= 0.12
                    ):
                        continue
                ahead_items.append((ahead, item))

            if ahead_items:
                min_ahead = min(a for a, _ in ahead_items)
                if min_ahead < -3.0 and not (is_stopped and cl.group_id == self._pinned_current_id):
                    continue
                corridor_clusters.append((max(0.0, min_ahead), cl, [it for _, it in ahead_items]))

        corridor_clusters.sort(key=lambda t: t[0])

        if is_stopped and self._pinned_current_id is not None:
            for idx, (_, cl, _) in enumerate(corridor_clusters):
                if cl.group_id == self._pinned_current_id and idx > 0:
                    pinned = corridor_clusters.pop(idx)
                    corridor_clusters.insert(0, pinned)
                    break

        if not corridor_clusters:
            if not is_stopped:
                self._pinned_current_id = None
                self._pinned_current_pos = None
            return PreviewState(
                current=PreviewSlot(
                    role="current",
                    direction_label=DirectionHint.UNKNOWN.value,
                    state_text="前方暂无信号灯",
                    icon="○",
                    mode_tag=mode_tag,
                    available=False,
                    reason="no_corridor_intersections",
                ),
                next_intersection=PreviewSlot(
                    role="next",
                    direction_label=DirectionHint.UNKNOWN.value,
                    state_text="暂无实时灯色",
                    icon="○",
                    mode_tag=mode_tag,
                    available=False,
                    reason="no_second_corridor_intersection",
                ),
                route_mode="road_corridor",
                both_live_visible=False,
                map_index_version=self.map_index.index_version_tag,
                route_node_hit_ratio=route_hit_ratio,
                discard_reason=route_discard_reason,
                reason="no_ahead_semaphores",
            )

        dist_a, cl_a, items_a = corridor_clusters[0]
        self._pinned_current_id = cl_a.group_id
        self._pinned_current_pos = (cl_a.center_x, cl_a.center_z)

        dir_a = match.direction_label if match.target_group_id == cl_a.group_id else DirectionHint.STRAIGHT.value

        def trusted_timing(items: list[SemaphoreItem]) -> bool:
            return self.cfg.greenwave_use_map_timing and allow_map_timing and all(
                self.map_index.first_untrusted_fraction(
                    telemetry.world_x, telemetry.world_z, item.world_x, item.world_z
                ) is None for item in items
            )

        slot_a = _build_slot_from_items(
            role="current",
            intersection_id=cl_a.group_id,
            direction_label=dir_a,
            distance_m=dist_a,
            distance_ref="灯组位置",
            distance_error_m=10.0,
            matched_items=items_a,
            timing_estimator=timing_estimator,
            now_mono=now_mono,
            paused=telemetry.paused,
            mode_tag=mode_tag,
            map_index=self.map_index,
            use_map_timing=trusted_timing(items_a),
            match_basis="corridor_cluster",
        )
        if match.lane_uncertain and match.target_group_id == cl_a.group_id:
            slot_a.direction_label = DirectionHint.UNKNOWN.value
            slot_a.lane_uncertain = True
            slot_a.timing_trusted = False

        if len(corridor_clusters) >= 2:
            dist_b, cl_b, items_b = corridor_clusters[1]
            slot_b = _build_slot_from_items(
                role="next",
                intersection_id=cl_b.group_id,
                direction_label=DirectionHint.STRAIGHT.value,
                distance_m=dist_b,
                distance_ref="灯组位置",
                distance_error_m=12.0,
                matched_items=items_b,
                timing_estimator=timing_estimator,
                now_mono=now_mono,
                paused=telemetry.paused,
                mode_tag=mode_tag,
                map_index=self.map_index,
                use_map_timing=trusted_timing(items_b),
                match_basis="corridor_cluster",
            )
        else:
            slot_b = PreviewSlot(
                role="next",
                direction_label=DirectionHint.UNKNOWN.value,
                state_text="暂无实时灯色",
                icon="○",
                mode_tag=mode_tag,
                available=False,
                reason="second_intersection_not_in_live_semaphores",
            )

        return PreviewState(
            current=slot_a,
            next_intersection=slot_b,
            route_mode="road_corridor",
            both_live_visible=slot_a.available and slot_b.available,
            map_index_version=self.map_index.index_version_tag,
            route_node_hit_ratio=route_hit_ratio,
            discard_reason=route_discard_reason,
            reason="ok",
        )

    def update(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        semaphores: list[SemaphoreItem],
        route: RouteSnapshot,
        match: TargetMatchResult,
        timing_estimator: TimingEstimator,
        *,
        is_stopped: bool = False,
        degradation_arbiter: Any = None,
    ) -> PreviewState:
        if not self.cfg.preview_enabled:
            return PreviewState(
                current=PreviewSlot(role="current", state_text="预览已关闭", icon="—"),
                next_intersection=PreviewSlot(role="next", state_text="预览已关闭", icon="—"),
                route_mode="disabled",
                map_index_version=self.map_index.index_version_tag,
                reason="preview_disabled_by_user",
            )

        if telemetry.status != ChannelStatus.ONLINE or telemetry.teleport_or_reload:
            self.reset()
            msg = "等待游戏连接" if telemetry.status != ChannelStatus.ONLINE else "场景切换·重新同步"
            return PreviewState(
                current=PreviewSlot(role="current", state_text=msg, icon="○", reason=telemetry.reason),
                next_intersection=PreviewSlot(role="next", state_text="暂无实时灯色", icon="○"),
                route_mode="offline",
                map_index_version=self.map_index.index_version_tag,
                reason=telemetry.reason,
            )

        if route.rerouted or (self._last_route_hash and route.route_hash != self._last_route_hash):
            self._pinned_current_id = None
            self._pinned_current_pos = None
            self.map_index.reset_tracking()
        self._last_route_hash = route.route_hash

        # 1. Try route-indexed preview first when map index + live route are available
        route_state, discard_reason, hit_ratio, allow_mt = self._compute_route_indexed_preview(
            now_mono,
            telemetry,
            semaphores,
            route,
            match,
            timing_estimator,
            is_stopped,
            degradation_arbiter=degradation_arbiter,
        )
        if route_state is not None:
            return route_state

        # 2. Fallback to road-corridor preview
        return self._compute_corridor_preview(
            now_mono,
            telemetry,
            semaphores,
            route,
            match,
            timing_estimator,
            is_stopped,
            route_discard_reason=discard_reason,
            route_hit_ratio=hit_ratio,
            allow_map_timing=allow_mt,
        )
