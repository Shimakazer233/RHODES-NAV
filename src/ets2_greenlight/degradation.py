"""Phase 3B per-feature dynamic degradation and hysteresis recovery arbiter.

Strictly enforces:
- Highest priority for user-forced Pure SDK Compatibility Mode (`cfg.map_compat_mode=True`).
- Conservative handling of `unknown_override_risk == "cross_file_possible"` (never erased by
  sector retention or geometric checks; degrades to Pure SDK under default `conservative` policy
  and never claims `full_map` even under explicit `cautious_partial` opt-in).
- Feature-scoped integrity checks (preview / highway_exit / speed_ahead independently evaluated).
- Asymmetric hysteresis: 0 ms fail-safe degradation with single-frame edge trigger (never repeating
  audio cancellation on subsequent frames) and stability-confirmed recovery (>=2.0s & >=50m moving,
  or >=3.0s stopped).
- Instant state reset on route reroute, navigation cancellation, teleport/reload, or index swap.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import TYPE_CHECKING

from .config import AppConfig
from .map_index import (
    HighwayExitProjectionDiagnostics,
    MapIndex,
    RouteProjectionDiagnostics,
    SpeedLimitProjectionDiagnostics,
)
from .models import (
    ChannelStatus,
    DynamicDegradationSnapshot,
    RouteSnapshot,
    TelemetrySnapshot,
)

if TYPE_CHECKING:
    from .readers.camera_reader import CameraTruckPose


FREE_CAM_DETACHED_THRESHOLD_M: float = 30.0


def world_to_sector(world_x: float, world_z: float) -> tuple[int, int, str]:
    """Convert ETS2 world `(x, z)` coordinates to `(sector_x, sector_z, 'sec±XXXX±YYYY')`."""
    sx = int(math.floor(float(world_x) / 4000.0))
    sz = int(math.floor(float(world_z) / 4000.0))
    return (sx, sz, f"sec{sx:+05d}{sz:+05d}")


@dataclass
class _ChannelHysteresis:
    """Asymmetric fail-safe degradation (0 ms) + stability-confirmed recovery tracker."""

    degraded: bool = False
    reason: str = ""
    clean_elapsed_sec: float = 0.0
    clean_dist_m: float = 0.0
    stopped_clean_sec: float = 0.0

    def reset(self) -> None:
        self.degraded = False
        self.reason = ""
        self.clean_elapsed_sec = 0.0
        self.clean_dist_m = 0.0
        self.stopped_clean_sec = 0.0

    def step(
        self,
        *,
        dt_drive: float,
        speed_mps: float,
        is_stopped: bool,
        untrusted: bool,
        reason: str,
        min_sec: float,
        min_dist_m: float,
        stopped_min_sec: float,
    ) -> tuple[bool, bool, bool]:
        """Return `(is_degraded_now, degraded_edge_this_frame, recovered_edge_this_frame)`."""
        if untrusted:
            was = self.degraded
            self.degraded = True
            self.reason = reason or "untrusted_corridor"
            self.clean_elapsed_sec = 0.0
            self.clean_dist_m = 0.0
            self.stopped_clean_sec = 0.0
            return (True, not was, False)

        if not self.degraded:
            self.reason = ""
            return (False, False, False)

        if dt_drive > 0.0:
            self.clean_elapsed_sec += dt_drive
            if is_stopped or abs(speed_mps) < (1.0 / 3.6):
                self.stopped_clean_sec += dt_drive
            else:
                self.clean_dist_m += abs(speed_mps) * dt_drive

        recovered = (
            (self.clean_elapsed_sec >= min_sec and self.clean_dist_m >= min_dist_m)
            or (self.stopped_clean_sec >= stopped_min_sec)
        )
        if recovered:
            self.reset()
            return (False, False, True)
        return (True, False, False)


class DynamicDegradationArbiter:
    """Coordinates per-feature runtime degradation and recovery across Preview, HighwayExit, and SpeedAssist."""

    RECOVERY_MIN_SEC: float = 2.0
    RECOVERY_MIN_DIST_M: float = 50.0
    RECOVERY_STOPPED_MIN_SEC: float = 3.0

    PREVIEW_NEAR_BREAK_FALLBACK_M: float = 150.0
    HIGHWAY_NEAR_BREAK_DEGRADE_M: float = 150.0
    SPEED_AHEAD_NEAR_BREAK_DEGRADE_M: float = 80.0

    def __init__(
        self,
        cfg: AppConfig,
        map_index: MapIndex | None = None,
        *,
        cross_file_policy: str = "conservative",
    ) -> None:
        if cross_file_policy not in ("conservative", "cautious_partial"):
            raise ValueError(f"Unsupported cross_file_policy: {cross_file_policy!r}")
        self.cfg = cfg
        self.map_index = map_index
        self.cross_file_policy = cross_file_policy

        self._sector_hyst = _ChannelHysteresis()
        self._preview_hyst = _ChannelHysteresis()
        self._highway_hyst = _ChannelHysteresis()
        self._speed_hyst = _ChannelHysteresis()
        self._toll_hyst = _ChannelHysteresis()

        self._last_mono: float | None = None
        self._last_route_hash: str = ""
        self._last_route_online: bool = False

        # Per-frame working state populated by `begin_frame()` and feature evaluators
        self._dt_drive: float = 0.0
        self._speed_mps: float = 0.0
        self._is_stopped: bool = False
        self._route_active: bool = False
        self._in_untrusted_sector: bool = False
        self._global_block_reason: str = ""
        self._cautious_partial: bool = False
        self._cross_file_risk_preserved: bool = False

        self._preview_mode: str = "full"
        self._preview_reason: str = ""
        self._preview_safe_dist_m: float | None = None
        self._static_timing_allowed: bool = True

        self._highway_mode: str = "full"
        self._highway_reason: str = ""
        self._highway_safe_dist_m: float | None = None

        self._speed_mode: str = "full"
        self._speed_reason: str = ""
        self._speed_safe_dist_m: float | None = None

        self._truck_sector_x: int | None = None
        self._truck_sector_z: int | None = None
        self._truck_sector_id: str = ""
        self._truck_sector_trusted: bool | None = None
        self._truck_sector_reason: str = ""
        self._camera_available: bool = False
        self._camera_world_x: float = 0.0
        self._camera_world_y: float = 0.0
        self._camera_world_z: float = 0.0
        self._camera_sector_id: str = ""
        self._camera_truck_distance_m: float | None = None
        self._free_cam_detached: bool = False

        self._latest_snapshot = DynamicDegradationSnapshot()

    def set_map_index(self, map_index: MapIndex | None) -> None:
        self.map_index = map_index
        self.reset()

    def set_cross_file_policy(self, policy: str) -> None:
        if policy not in ("conservative", "cautious_partial"):
            raise ValueError(f"Unsupported cross_file_policy: {policy!r}")
        self.cross_file_policy = policy
        self.reset()

    def reset(self) -> None:
        # A reload can temporarily detach the database while crossing a boundary.
        # Preserve an active hold, discarding elapsed time from the old session.
        held = self._sector_hyst.degraded
        self._sector_hyst.reset()
        self._sector_hyst.degraded = held
        self._preview_hyst.reset()
        self._highway_hyst.reset()
        self._speed_hyst.reset()
        self._toll_hyst.reset()
        self._last_mono = None
        self._last_route_hash = ""
        self._last_route_online = False

    @property
    def is_globally_degraded(self) -> bool:
        return bool(self._global_block_reason)

    @property
    def global_block_reason(self) -> str:
        return self._global_block_reason

    @property
    def is_cross_file_cautious(self) -> bool:
        return self._cross_file_risk_preserved and self.cross_file_policy == "cautious_partial"

    @property
    def latest_snapshot(self) -> DynamicDegradationSnapshot:
        return self._latest_snapshot

    def begin_frame(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        route: RouteSnapshot,
        *,
        is_stopped: bool = False,
        camera_pose: "CameraTruckPose | None" = None,
    ) -> None:
        """Update per-frame clock, reset triggers, and global hard gates before running feature controllers."""
        dt = 0.0
        if self._last_mono is not None:
            raw_dt = now_mono - self._last_mono
            if 0.0 < raw_dt <= 2.0:
                dt = raw_dt
        self._last_mono = now_mono

        route_online = route.status == ChannelStatus.ONLINE and len(route.nodes) >= 2
        rerouted = bool(
            route.rerouted
            or (route.route_hash and self._last_route_hash and route.route_hash != self._last_route_hash)
        )
        route_cancelled = self._last_route_online and not route_online

        # Reset hysteresis & map tracking immediately on teleport/reload, reroute, or nav cancellation
        if telemetry.teleport_or_reload or rerouted or route_cancelled:
            self._preview_hyst.reset()
            self._highway_hyst.reset()
            self._speed_hyst.reset()
            self._toll_hyst.reset()
            if self.map_index is not None and (telemetry.teleport_or_reload or route_cancelled):
                self.map_index.reset_tracking()

        self._last_route_online = route_online
        if route_online and route.route_hash:
            self._last_route_hash = route.route_hash
        elif not route_online:
            self._last_route_hash = ""

        driving_valid = bool(telemetry.is_valid_driving_data and not telemetry.paused)
        self._dt_drive = dt if driving_valid else 0.0
        self._speed_mps = abs(float(telemetry.speed_mps)) if math.isfinite(telemetry.speed_mps) else 0.0
        self._is_stopped = bool(is_stopped or self._speed_mps < (1.0 / 3.6))
        self._route_active = route_online

        # Evaluate global hard gates (user Pure SDK Compatibility Mode ALWAYS has highest priority!)
        self._in_untrusted_sector = False
        self._global_block_reason = ""
        self._cautious_partial = False
        self._cross_file_risk_preserved = False

        idx = self.map_index
        # Track truck actual sector & free-camera separation for live diagnostics (even when paused/console open!)
        self._truck_sector_x = None
        self._truck_sector_z = None
        self._truck_sector_id = ""
        self._truck_sector_trusted = None
        self._truck_sector_reason = ""
        self._camera_available = False
        self._camera_world_x = 0.0
        self._camera_world_y = 0.0
        self._camera_world_z = 0.0
        self._camera_sector_id = ""
        self._camera_truck_distance_m = None
        self._free_cam_detached = False

        truck_coords_ok = (
            telemetry.status == ChannelStatus.ONLINE
            and math.isfinite(telemetry.world_x)
            and math.isfinite(telemetry.world_z)
        )
        if truck_coords_ok:
            tsx, tsz, tsec_id = world_to_sector(telemetry.world_x, telemetry.world_z)
            self._truck_sector_x = tsx
            self._truck_sector_z = tsz
            self._truck_sector_id = tsec_id
            if not self.cfg.map_compat_mode and idx is not None and idx.is_loaded:
                untrusted_reason = idx.sector_reason(tsx, tsz)
                if untrusted_reason is not None:
                    self._truck_sector_trusted = False
                    self._truck_sector_reason = untrusted_reason or "untrusted_sector"
                else:
                    self._truck_sector_trusted = True
                    self._truck_sector_reason = "trusted"

        if camera_pose is not None and camera_pose.available:
            self._camera_available = True
            self._camera_world_x = round(float(camera_pose.cam_world_x), 2)
            self._camera_world_y = round(float(camera_pose.cam_world_y), 2)
            self._camera_world_z = round(float(camera_pose.cam_world_z), 2)
            _, _, self._camera_sector_id = world_to_sector(
                camera_pose.cam_world_x, camera_pose.cam_world_z
            )
            if truck_coords_ok:
                cam_dist = math.hypot(
                    camera_pose.cam_world_x - telemetry.world_x,
                    camera_pose.cam_world_z - telemetry.world_z,
                )
                self._camera_truck_distance_m = round(cam_dist, 1)
                self._free_cam_detached = cam_dist > FREE_CAM_DETACHED_THRESHOLD_M

        if self.cfg.map_compat_mode:
            self._global_block_reason = "compat_mode_pure_sdk"
            self._preview_mode = "forced_pure_sdk"
            self._highway_mode = "forced_pure_sdk"
            self._speed_mode = "forced_pure_sdk"
            self._preview_reason = "compat_mode_pure_sdk"
            self._highway_reason = "compat_mode_pure_sdk"
            self._speed_reason = "compat_mode_pure_sdk"
            self._static_timing_allowed = False
            self._preview_safe_dist_m = 0.0
            self._highway_safe_dist_m = 0.0
            self._speed_safe_dist_m = 0.0
            return

        if idx is None or not idx.is_loaded:
            rsn = (idx.load_error if idx is not None and idx.load_error else "map_index_unloaded")
            self._global_block_reason = rsn
            self._preview_mode = "degraded_sdk"
            self._highway_mode = "degraded_sdk"
            self._speed_mode = "degraded_sdk"
            self._preview_reason = rsn
            self._highway_reason = rsn
            self._speed_reason = rsn
            self._static_timing_allowed = False
            self._preview_safe_dist_m = 0.0
            self._highway_safe_dist_m = 0.0
            self._speed_safe_dist_m = 0.0
            return

        # Requirement 9: NEVER erase cross_file_possible based on sector retention or geometry checks!
        if idx.unknown_override_risk == "cross_file_possible":
            self._cross_file_risk_preserved = True
            self._cautious_partial = True
            if self.cross_file_policy == "conservative":
                rsn = "cross_file_override_risk_conservative_degrade"
                self._global_block_reason = rsn
                self._preview_mode = "degraded_sdk"
                self._highway_mode = "degraded_sdk"
                self._speed_mode = "degraded_sdk"
                self._preview_reason = rsn
                self._highway_reason = rsn
                self._speed_reason = rsn
                self._static_timing_allowed = False
                self._preview_safe_dist_m = 0.0
                self._highway_safe_dist_m = 0.0
                self._speed_safe_dist_m = 0.0
                return
        elif idx.is_partial_index or idx.unknown_override_risk != "none":
            self._cautious_partial = True

        # This gate runs even without a route. Reroutes may clear route-specific
        # history but cannot establish that the truck has left a protected area.
        self._in_untrusted_sector = self._truck_sector_trusted is False
        blocked, _, recovered = self._sector_hyst.step(
            dt_drive=self._dt_drive if truck_coords_ok else 0.0,
            speed_mps=self._speed_mps,
            is_stopped=self._is_stopped,
            untrusted=self._in_untrusted_sector,
            reason="in_untrusted_sector",
            min_sec=self.RECOVERY_MIN_SEC,
            min_dist_m=self.RECOVERY_MIN_DIST_M,
            stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
        )
        if recovered:
            # The common hold already satisfied the recovery threshold.
            self._preview_hyst.reset()
            self._highway_hyst.reset()
            self._speed_hyst.reset()
            self._toll_hyst.reset()
        if blocked:
            self._global_block_reason = "in_untrusted_sector" if self._in_untrusted_sector else "sector_recovery"
            self._preview_mode = "degraded_sdk"
            self._highway_mode = "degraded_sdk"
            self._speed_mode = "degraded_sdk"
            self._preview_reason = self._global_block_reason
            self._highway_reason = self._global_block_reason
            self._speed_reason = self._global_block_reason
            self._static_timing_allowed = False
            self._preview_safe_dist_m = 0.0
            self._highway_safe_dist_m = 0.0
            self._speed_safe_dist_m = 0.0
            return

        base_mode = "cautious" if self._cautious_partial else "full"
        self._preview_mode = base_mode
        self._highway_mode = base_mode
        self._speed_mode = base_mode
        self._preview_reason = ""
        self._highway_reason = ""
        self._speed_reason = ""
        self._static_timing_allowed = True
        self._preview_safe_dist_m = None
        self._highway_safe_dist_m = None
        self._speed_safe_dist_m = None

    def evaluate_preview(
        self,
        diag: RouteProjectionDiagnostics,
    ) -> tuple[bool, bool, bool, str]:
        """Evaluate preview corridor integrity.

        Returns `(degraded_to_sdk, degraded_edge, recovered_edge, reason)`.
        """
        if self._global_block_reason:
            deg, edge, rec = self._preview_hyst.step(
                dt_drive=self._dt_drive,
                speed_mps=self._speed_mps,
                is_stopped=self._is_stopped,
                untrusted=True,
                reason=self._global_block_reason,
                min_sec=self.RECOVERY_MIN_SEC,
                min_dist_m=self.RECOVERY_MIN_DIST_M,
                stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
            )
            self._preview_safe_dist_m = 0.0
            self._static_timing_allowed = False
            return (deg, edge, rec, self._global_block_reason)

        self._preview_safe_dist_m = diag.corridor_safe_dist_m
        untrusted = False
        reason = ""
        if self._in_untrusted_sector or diag.in_untrusted_sector:
            untrusted = True
            reason = "in_untrusted_sector"
        elif diag.discard_reason == "route_nodes_not_in_map_index":
            untrusted = True
            reason = diag.corridor_break_reason or "route_nodes_not_in_map_index"
        elif diag.truncated_by_integrity:
            has_safe_proj_before_break = bool(
                diag.projections
                and (
                    diag.corridor_safe_dist_m is None
                    or diag.projections[0].distance_along_route_m < diag.corridor_safe_dist_m
                )
            )
            if not has_safe_proj_before_break and (
                diag.corridor_safe_dist_m is None
                or diag.corridor_safe_dist_m <= self.PREVIEW_NEAR_BREAK_FALLBACK_M
                or not diag.projections
            ):
                untrusted = True
                reason = diag.corridor_break_reason or "corridor_truncated"

        deg, edge, rec = self._preview_hyst.step(
            dt_drive=self._dt_drive,
            speed_mps=self._speed_mps,
            is_stopped=self._is_stopped,
            untrusted=untrusted,
            reason=reason,
            min_sec=self.RECOVERY_MIN_SEC,
            min_dist_m=self.RECOVERY_MIN_DIST_M,
            stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
        )
        if deg:
            self._preview_mode = "degraded_sdk"
            self._preview_reason = self._preview_hyst.reason
            self._static_timing_allowed = False
        else:
            self._preview_mode = "cautious" if self._cautious_partial else "full"
            self._preview_reason = diag.corridor_break_reason if diag.truncated_by_integrity else ""
            # Static timing is disabled per-intersection when TIMING_UNTRUSTED is set on the target projection
            self._static_timing_allowed = all(p.timing_trusted for p in diag.projections) if diag.projections else True
        return (deg, edge, rec, self._preview_reason)

    def toll_corridor_blocked(self, reason: str) -> bool:
        """Independent corridor hold, using the same driving clock as the other channels."""
        blocked, _, _ = self._toll_hyst.step(
            dt_drive=self._dt_drive if reason in ("", "no_plaza", "outside", "branch_wait") else 0,
            speed_mps=self._speed_mps,
            is_stopped=self._is_stopped,
            untrusted=reason in ("road_trust", "unknown_road", "boundary", "topology",
                                 "untrusted_neighbor", "untrusted_sector", "untrusted_road",
                                 "crossed_untrusted_sector", "untrusted_road_segment", "missing_route_node"),
            reason=reason,
            min_sec=self.RECOVERY_MIN_SEC,
            min_dist_m=self.RECOVERY_MIN_DIST_M,
            stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
        )
        return blocked

    def evaluate_highway_exit_blocked(self, reason: str) -> tuple[bool, bool, bool]:
        """Record a hard-blocked highway exit frame and return `(degraded, degraded_edge, recovered_edge)`."""
        deg, edge, rec = self._highway_hyst.step(
            dt_drive=self._dt_drive,
            speed_mps=self._speed_mps,
            is_stopped=self._is_stopped,
            untrusted=True,
            reason=reason,
            min_sec=self.RECOVERY_MIN_SEC,
            min_dist_m=self.RECOVERY_MIN_DIST_M,
            stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
        )
        self._highway_mode = "forced_pure_sdk" if self.cfg.map_compat_mode else "degraded_sdk"
        self._highway_reason = self._highway_hyst.reason
        self._highway_safe_dist_m = 0.0
        return (deg, edge, rec)

    def evaluate_highway_exit(
        self,
        diag: HighwayExitProjectionDiagnostics,
    ) -> tuple[bool, bool, bool, str]:
        """Evaluate highway exit corridor integrity.

        Returns `(degraded_fully, degraded_edge, recovered_edge, reason)`.
        When a distant break exists (`corridor_safe_dist_m > HIGHWAY_NEAR_BREAK_DEGRADE_M`),
        verified forks strictly before the break remain allowed (`mode="truncated"`).
        """
        if self._global_block_reason:
            deg, edge, rec = self.evaluate_highway_exit_blocked(self._global_block_reason)
            return (deg, edge, rec, self._global_block_reason)

        self._highway_safe_dist_m = diag.corridor_safe_dist_m
        untrusted = False
        reason = ""
        if self._in_untrusted_sector or diag.in_untrusted_sector:
            untrusted = True
            reason = "in_untrusted_sector"
        elif diag.discard_reason == "route_nodes_not_in_map_index":
            untrusted = True
            reason = diag.corridor_break_reason or "route_nodes_not_in_map_index"
        elif diag.truncated_by_integrity and (
            diag.corridor_safe_dist_m is None
            or diag.corridor_safe_dist_m <= self.HIGHWAY_NEAR_BREAK_DEGRADE_M
        ):
            untrusted = True
            reason = diag.corridor_break_reason or "corridor_truncated"

        deg, edge, rec = self._highway_hyst.step(
            dt_drive=self._dt_drive,
            speed_mps=self._speed_mps,
            is_stopped=self._is_stopped,
            untrusted=untrusted,
            reason=reason,
            min_sec=self.RECOVERY_MIN_SEC,
            min_dist_m=self.RECOVERY_MIN_DIST_M,
            stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
        )
        if deg:
            self._highway_mode = "degraded_sdk"
            self._highway_reason = self._highway_hyst.reason
        elif diag.truncated_by_integrity:
            self._highway_mode = "truncated"
            self._highway_reason = diag.corridor_break_reason
        else:
            self._highway_mode = "cautious" if self._cautious_partial else "full"
            self._highway_reason = ""
        return (deg, edge, rec, self._highway_reason)

    def evaluate_speed_ahead_blocked(self, reason: str) -> tuple[bool, bool, bool]:
        """Record a hard-blocked ahead-speed-limit frame (SDK current limit & overspeed stay active!)."""
        deg, edge, rec = self._speed_hyst.step(
            dt_drive=self._dt_drive,
            speed_mps=self._speed_mps,
            is_stopped=self._is_stopped,
            untrusted=True,
            reason=reason,
            min_sec=self.RECOVERY_MIN_SEC,
            min_dist_m=self.RECOVERY_MIN_DIST_M,
            stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
        )
        self._speed_mode = "forced_pure_sdk" if self.cfg.map_compat_mode else "degraded_sdk"
        self._speed_reason = self._speed_hyst.reason
        self._speed_safe_dist_m = 0.0
        return (deg, edge, rec)

    def evaluate_speed_ahead(
        self,
        diag: SpeedLimitProjectionDiagnostics,
    ) -> tuple[bool, bool, bool, str]:
        """Evaluate ahead-speed-limit corridor integrity independently of preview/highway."""
        if self._global_block_reason:
            deg, edge, rec = self.evaluate_speed_ahead_blocked(self._global_block_reason)
            return (deg, edge, rec, self._global_block_reason)

        self._speed_safe_dist_m = diag.corridor_safe_dist_m
        untrusted = False
        reason = ""
        if self._in_untrusted_sector or diag.in_untrusted_sector:
            untrusted = True
            reason = "in_untrusted_sector"
        elif diag.discard_reason in ("route_nodes_not_in_map_index", "speed_sign_integrity_untrusted"):
            untrusted = True
            reason = diag.corridor_break_reason or diag.discard_reason
        elif diag.truncated_by_integrity and (
            diag.corridor_safe_dist_m is None
            or diag.corridor_safe_dist_m <= self.SPEED_AHEAD_NEAR_BREAK_DEGRADE_M
        ):
            untrusted = True
            reason = diag.corridor_break_reason or "corridor_truncated"

        deg, edge, rec = self._speed_hyst.step(
            dt_drive=self._dt_drive,
            speed_mps=self._speed_mps,
            is_stopped=self._is_stopped,
            untrusted=untrusted,
            reason=reason,
            min_sec=self.RECOVERY_MIN_SEC,
            min_dist_m=self.RECOVERY_MIN_DIST_M,
            stopped_min_sec=self.RECOVERY_STOPPED_MIN_SEC,
        )
        if deg:
            self._speed_mode = "degraded_sdk"
            self._speed_reason = self._speed_hyst.reason
        elif diag.truncated_by_integrity:
            self._speed_mode = "truncated"
            self._speed_reason = diag.corridor_break_reason
        else:
            self._speed_mode = "cautious" if self._cautious_partial else "full"
            self._speed_reason = ""
        return (deg, edge, rec, self._speed_reason)

    def finalize_frame(self) -> DynamicDegradationSnapshot:
        """Assemble the unified read-only degradation snapshot for `EngineFrame`."""
        idx = self.map_index
        if self.cfg.map_compat_mode:
            index_mode = "compat_mode_pure_sdk"
            unknown_risk = "none"
            overall = "forced_pure_sdk"
        elif idx is None or not idx.is_loaded:
            index_mode = "unloaded"
            unknown_risk = "none"
            overall = "no_map_index"
        else:
            index_mode = idx.index_mode
            unknown_risk = idx.unknown_override_risk
            modes = (self._preview_mode, self._highway_mode, self._speed_mode)
            if self._global_block_reason or all(m == "degraded_sdk" for m in modes):
                overall = "degraded_pure_sdk"
            elif any(m in ("degraded_sdk", "truncated") for m in modes) or not self._static_timing_allowed:
                overall = "partial_degraded"
            elif self._cautious_partial or self._cross_file_risk_preserved:
                # NEVER claim `full_map` when partial_isolated or cross_file_possible is present!
                overall = "partial_map_cautious"
            else:
                overall = "full_map"

        rec_sec = max(
            self._sector_hyst.clean_elapsed_sec,
            self._preview_hyst.clean_elapsed_sec,
            self._highway_hyst.clean_elapsed_sec,
            self._speed_hyst.clean_elapsed_sec,
        )
        rec_dist = max(
            self._sector_hyst.clean_dist_m,
            self._preview_hyst.clean_dist_m,
            self._highway_hyst.clean_dist_m,
            self._speed_hyst.clean_dist_m,
        )
        rec_stopped = max(
            self._sector_hyst.stopped_clean_sec,
            self._preview_hyst.stopped_clean_sec,
            self._highway_hyst.stopped_clean_sec,
            self._speed_hyst.stopped_clean_sec,
        )
        isolated_cnt = idx.isolated_count if (idx is not None and idx.is_loaded) else 0

        snap = DynamicDegradationSnapshot(
            overall_mode=overall,
            configured_mode=self.cfg.effective_map_runtime_mode,
            index_mode=index_mode,
            unknown_override_risk=unknown_risk,
            cross_file_policy=self.cross_file_policy,
            preview_mode=self._preview_mode,
            highway_exit_mode=self._highway_mode,
            speed_ahead_mode=self._speed_mode,
            static_timing_allowed=self._static_timing_allowed,
            preview_reason=self._preview_reason,
            highway_exit_reason=self._highway_reason,
            speed_ahead_reason=self._speed_reason,
            preview_safe_dist_m=self._preview_safe_dist_m,
            highway_safe_dist_m=self._highway_safe_dist_m,
            speed_safe_dist_m=self._speed_safe_dist_m,
            in_untrusted_sector=self._in_untrusted_sector,
            isolated_sector_count=isolated_cnt,
            truck_sector_x=self._truck_sector_x,
            truck_sector_z=self._truck_sector_z,
            truck_sector_id=self._truck_sector_id,
            truck_sector_trusted=self._truck_sector_trusted,
            truck_sector_reason=self._truck_sector_reason,
            recovery_progress_sec=round(rec_sec, 2),
            recovery_progress_dist_m=round(rec_dist, 1),
            recovery_stopped_sec=round(rec_stopped, 2),
            recovery_required_sec=self.RECOVERY_MIN_SEC,
            recovery_required_dist_m=self.RECOVERY_MIN_DIST_M,
            recovery_stopped_required_sec=self.RECOVERY_STOPPED_MIN_SEC,
            cross_file_risk_preserved=self._cross_file_risk_preserved,
            camera_available=self._camera_available,
            camera_world_x=self._camera_world_x,
            camera_world_y=self._camera_world_y,
            camera_world_z=self._camera_world_z,
            camera_sector_id=self._camera_sector_id,
            camera_truck_distance_m=self._camera_truck_distance_m,
            free_cam_detached=self._free_cam_detached,
        )
        self._latest_snapshot = snap
        return snap
