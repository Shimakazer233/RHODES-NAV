"""Current-lane traffic light matcher & spatial intersection clusterer.

Implements Section 5.1 requirements:
- Decides WHICH traffic light belongs to the player's lane BEFORE looking at color
  (never picks a light because it turned green first).
- Filters out behind, side-facing, back-facing, out-of-corridor, and next-intersection lights.
- Supports queues > 30m (up to configured search_radius_m, default 100m).
- Detects multi-phase conflicts (e.g. straight red + left-turn green without verified
  lane topology) -> marks `lane_uncertain=True` and silences voice instead of guessing.
- Maintains short-term target lock while stopped so slot reordering or minor creeping
  does not cause lamp jumping.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math

from .config import AppConfig
from .geometry import (
    angle_between_xz_deg,
    heading_turns_to_forward_xz,
    relative_longitudinal_lateral,
    semaphore_direction_xz,
)
from .models import (
    CandidateEvaluation,
    DirectionHint,
    SemaphoreItem,
    TargetMatchResult,
    TelemetrySnapshot,
    TrafficLightState,
)


@dataclass
class SpatialCluster:
    group_id: str
    center_x: float
    center_z: float
    items: list[SemaphoreItem] = field(default_factory=list)


def make_stable_group_id(world_x: float, world_z: float, grid_m: float = 25.0) -> str:
    """Quantize intersection centroid into a session-stable spatial ID."""
    gx = int(round(world_x / grid_m) * grid_m)
    gz = int(round(world_z / grid_m) * grid_m)
    return f"IX_{gx}_{gz}"


def cluster_semaphores(items: list[SemaphoreItem], radius_m: float = 32.0) -> list[SpatialCluster]:
    """Group nearby semaphore lamp heads into spatial intersection clusters."""
    if not items:
        return []

    # Sort deterministically by world coordinates so slot array reordering never changes clustering
    ordered = sorted(items, key=lambda s: (round(s.world_x, 1), round(s.world_z, 1), s.lamp_id))
    clusters_items: list[list[SemaphoreItem]] = []

    for item in ordered:
        best_idx = -1
        best_dist = float("inf")
        for idx, group in enumerate(clusters_items):
            cx = sum(g.world_x for g in group) / len(group)
            cz = sum(g.world_z for g in group) / len(group)
            d = math.hypot(item.world_x - cx, item.world_z - cz)
            if d <= radius_m and d < best_dist:
                best_dist = d
                best_idx = idx
        if best_idx >= 0:
            clusters_items[best_idx].append(item)
        else:
            clusters_items.append([item])

    result: list[SpatialCluster] = []
    for group in clusters_items:
        cx = sum(g.world_x for g in group) / len(group)
        cz = sum(g.world_z for g in group) / len(group)
        result.append(
            SpatialCluster(
                group_id=make_stable_group_id(cx, cz),
                center_x=cx,
                center_z=cz,
                items=group,
            )
        )
    return result


class LaneTrafficLightMatcher:
    """Evaluates all visible traffic lights and selects the current-lane target."""

    def __init__(self, config: AppConfig) -> None:
        self.cfg = config
        self._locked_group_id: str | None = None
        self._locked_physical_key: str | None = None
        self._locked_world_pos: tuple[float, float] | None = None
        # Track historical phase divergence between lamps in the same cluster
        # Key: (group_id, pkey_a, pkey_b) -> bool
        self._diverged_pairs: set[tuple[str, str, str]] = set()

    def clear_lock(self) -> None:
        self._locked_group_id = None
        self._locked_physical_key = None
        self._locked_world_pos = None

    def reset_session(self) -> None:
        self.clear_lock()
        self._diverged_pairs.clear()

    def _record_phase_divergence(self, group_id: str, eligible_cands: list[CandidateEvaluation]) -> None:
        n = len(eligible_cands)
        for i in range(n):
            for j in range(i + 1, n):
                a, b = eligible_cands[i], eligible_cands[j]
                ka, kb = sorted((a.physical_key, b.physical_key))
                key = (group_id, ka, kb)
                if a.state != b.state or abs(a.time_remaining - b.time_remaining) > 1.8:
                    self._diverged_pairs.add(key)

    def _split_phase_streams(self, group_id: str, eligible_cands: list[CandidateEvaluation]) -> list[list[CandidateEvaluation]]:
        """Group eligible lamps at the same approach by identical live & historical phase."""
        streams: list[list[CandidateEvaluation]] = []
        for cand in eligible_cands:
            placed = False
            for stream in streams:
                rep = stream[0]
                ka, kb = sorted((cand.physical_key, rep.physical_key))
                pair_key = (group_id, ka, kb)
                same_now = (
                    cand.state == rep.state
                    and abs(cand.time_remaining - rep.time_remaining) <= 1.5
                )
                historically_diverged = pair_key in self._diverged_pairs
                if same_now and not historically_diverged:
                    stream.append(cand)
                    placed = True
                    break
            if not placed:
                streams.append([cand])
        return streams

    def match(
        self,
        telemetry: TelemetrySnapshot,
        semaphores: list[SemaphoreItem],
        *,
        is_stopped: bool = False,
        route_turn_hint: str | None = None,
    ) -> TargetMatchResult:
        if not semaphores:
            if not is_stopped:
                self.clear_lock()
            return TargetMatchResult(reason="no_traffic_lights")

        fx, fz = heading_turns_to_forward_xz(telemetry.heading_turns)
        clusters = cluster_semaphores(semaphores, radius_m=self.cfg.intersection_cluster_radius_m)

        # Map each physical lamp (NEVER prefab-local lamp_id!) -> cluster
        lamp_to_cluster: dict[str, SpatialCluster] = {}
        for cl in clusters:
            for item in cl.items:
                lamp_to_cluster[item.physical_key] = cl

        evaluations: list[CandidateEvaluation] = []
        eligible_by_group: dict[str, list[CandidateEvaluation]] = {}

        for item in semaphores:
            cl = lamp_to_cluster[item.physical_key]
            ahead, lateral, dist = relative_longitudinal_lateral(
                telemetry.world_x,
                telemetry.world_z,
                fx,
                fz,
                item.world_x,
                item.world_z,
            )
            sem_dx, sem_dz = semaphore_direction_xz(
                item.qw,
                item.qx,
                item.qy,
                item.qz,
                axis=self.cfg.semaphore_facing_axis,
            )
            facing_angle = angle_between_xz_deg(fx, fz, sem_dx, sem_dz)

            # Allow slightly wider lateral corridor at longer queue distance (30..100m) for mild curves
            corridor = self.cfg.lateral_corridor_m
            if ahead > 30.0:
                corridor = min(corridor + (ahead - 30.0) * 0.06, corridor + 4.5)

            reason = "eligible"
            eligible = True

            if ahead < -2.5:
                eligible = False
                reason = "behind_vehicle"
            elif dist > self.cfg.search_radius_m:
                eligible = False
                reason = "beyond_search_radius"
            elif facing_angle > 135.0:
                eligible = False
                reason = "back_facing"
            elif facing_angle > self.cfg.facing_max_angle_deg:
                eligible = False
                reason = "side_facing"
            elif abs(lateral) > corridor:
                eligible = False
                reason = "out_of_lateral_corridor"
            elif item.state in (TrafficLightState.OFF, TrafficLightState.SLEEP):
                eligible = False
                reason = "lamp_off_or_sleep"

            cand = CandidateEvaluation(
                lamp_id=item.lamp_id,
                group_id=cl.group_id,
                state=item.state,
                time_remaining=item.time_remaining,
                world_x=item.world_x,
                world_y=item.world_y,
                world_z=item.world_z,
                distance_m=dist,
                ahead_m=ahead,
                lateral_m=lateral,
                facing_angle_deg=facing_angle,
                selected=False,
                eligible=eligible,
                reason=reason,
                physical_key=item.physical_key,
            )
            evaluations.append(cand)
            if eligible:
                eligible_by_group.setdefault(cl.group_id, []).append(cand)

        if not eligible_by_group:
            if not is_stopped:
                self.clear_lock()
            evaluations.sort(key=lambda c: c.distance_m)
            return TargetMatchResult(
                reason="no_eligible_ahead_light",
                candidates=evaluations,
            )

        # Pick nearest eligible intersection group (or maintain stopped lock if still valid)
        group_order = sorted(
            eligible_by_group.keys(),
            key=lambda gid: min(c.ahead_m for c in eligible_by_group[gid]),
        )

        selected_group_id = group_order[0]
        locked_used = False
        if is_stopped and self._locked_group_id in eligible_by_group:
            selected_group_id = self._locked_group_id
            locked_used = True
        elif not is_stopped:
            self.clear_lock()

        # Mark farther eligible groups as next_intersection
        for gid in group_order:
            if gid != selected_group_id:
                for cand in eligible_by_group[gid]:
                    cand.eligible = False
                    cand.reason = "next_intersection"

        group_cands = eligible_by_group[selected_group_id]
        self._record_phase_divergence(selected_group_id, group_cands)
        phase_streams = self._split_phase_streams(selected_group_id, group_cands)

        # Build transparent breakdown of observed phases at this approach
        phase_breakdown = []
        for idx, stream in enumerate(phase_streams):
            avg_lat = sum(c.lateral_m for c in stream) / len(stream)
            rep = min(stream, key=lambda c: abs(c.lateral_m))
            pos_hint = "左侧相位" if avg_lat < -1.5 else ("右侧相位" if avg_lat > 1.5 else "中间相位")
            phase_breakdown.append(
                {
                    "stream_index": idx,
                    "position_hint": pos_hint,
                    "lamp_ids": [c.lamp_id for c in stream],
                    "state": rep.state,
                    "state_text": TrafficLightState.label_zh(rep.state),
                    "time_remaining": round(rep.time_remaining, 2),
                    "avg_lateral_m": round(avg_lat, 2),
                }
            )

        # Section 5.1(3): Multiple distinct phases on the same approach without verified lane topology
        # -> MUST mark lane_uncertain and stay silent; blinkers are only auxiliary and cannot override ambiguity.
        if len(phase_streams) > 1:
            for cand in group_cands:
                cand.reason = "ambiguous_multi_phase"
            evaluations.sort(key=lambda c: (not c.eligible, c.distance_m))
            return TargetMatchResult(
                target_lamp_id=None,
                target_group_id=selected_group_id,
                target_state=None,
                target_remaining_sec=None,
                target_distance_m=min(c.distance_m for c in group_cands),
                direction_label=DirectionHint.UNKNOWN.value,
                lane_uncertain=True,
                locked_while_stopped=locked_used,
                reason="ambiguous_multi_phase_silent",
                candidates=evaluations,
                phase_breakdown=phase_breakdown,
            )

        # Single coherent phase stream at this approach!
        # Pick representative lamp head (prefer locked physical lamp if still present, else closest lateral/distance).
        chosen: CandidateEvaluation | None = None
        if is_stopped and self._locked_physical_key is not None:
            for cand in group_cands:
                if cand.physical_key == self._locked_physical_key:
                    chosen = cand
                    break
        if chosen is None and is_stopped and self._locked_world_pos is not None:
            lx, lz = self._locked_world_pos
            chosen = min(group_cands, key=lambda c: math.hypot(c.world_x - lx, c.world_z - lz))
        if chosen is None:
            # Prefer lamp closest to vehicle centerline and facing alignment, NEVER by state/color
            chosen = min(group_cands, key=lambda c: (abs(c.lateral_m) * 1.5 + c.facing_angle_deg * 0.2 + c.ahead_m * 0.05))

        chosen.selected = True
        chosen.reason = "selected_target"
        for cand in group_cands:
            if cand is not chosen:
                cand.reason = "duplicate_lamp_head_same_phase"

        # Update stop lock
        if is_stopped:
            self._locked_group_id = selected_group_id
            self._locked_physical_key = chosen.physical_key
            self._locked_world_pos = (chosen.world_x, chosen.world_z)

        # Determine display direction label (auxiliary blinker or route hint when unambiguous)
        direction_label = DirectionHint.STRAIGHT.value
        if route_turn_hint in (DirectionHint.STRAIGHT.value, DirectionHint.LEFT.value, DirectionHint.RIGHT.value):
            direction_label = route_turn_hint
        elif telemetry.blinker_left and not telemetry.blinker_right:
            direction_label = DirectionHint.LEFT.value
        elif telemetry.blinker_right and not telemetry.blinker_left:
            direction_label = DirectionHint.RIGHT.value
        chosen.direction_hint = direction_label

        evaluations.sort(key=lambda c: (not c.selected, not c.eligible, c.distance_m))
        return TargetMatchResult(
            target_lamp_id=chosen.lamp_id,
            target_physical_key=chosen.physical_key,
            target_group_id=selected_group_id,
            target_state=chosen.state,
            target_remaining_sec=chosen.time_remaining,
            target_distance_m=chosen.distance_m,
            direction_label=direction_label,
            lane_uncertain=False,
            locked_while_stopped=locked_used,
            reason="matched",
            candidates=evaluations,
            phase_breakdown=phase_breakdown,
        )
