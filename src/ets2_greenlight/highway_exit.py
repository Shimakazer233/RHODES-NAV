"""Decoupled Highway Exit, Interchange & Mainline Straight-Pass Controller (Phase 3).

Operates completely independently of traffic-light matching, timing, A/B preview, and Green Wave:
- Uses 1:1 game-world along-route distance (never scaled 1:19 GPS mileage) for trigger timing & HUD.
- Default dynamic lead distance (Phase 3): `clamp(speed_mps * 28 + 40, 350, 900)` (1:1 world meters):
    60 km/h -> 507 m | 80 km/h -> 662 m | 90 km/h -> 740 m | 100 km/h -> 818 m.
  When the user customizes `highway_exit_lead_sec` (5..60 s), the dynamic clamp scales cleanly so
  larger custom lead times are genuinely honored rather than clipped at 900 m.
  Also supports fixed world-distance mode (200..1000 m).
- Distinct voice events:
    * Highway exit: `highway_exit_right` / `highway_exit_left` (+ `*_second_*`)
    * Highway interchange split: `highway_split_right` / `highway_split_left` (+ `*_second_*`)
    * Mainline straight-pass past a real highway exit:
        - `highway_straight` ("请沿主路继续直行") when all mainline lanes continue uninterrupted
          or direction evidence is insufficient
        - `highway_keep_left` ("前方靠左，沿主路继续行驶") when right exit drops a cruising lane
        - `highway_keep_right` ("前方靠右，沿主路继续行驶") when left exit drops a cruising lane
    * Coupled consecutive exits (pass exit A, then take exit/split B):
        - `highway_straight_then_exit_right` / `highway_straight_then_exit_left`
        - `highway_straight_then_split_right` / `highway_straight_then_split_left`
      Eliminates HUD-vs-voice conflict ("↑ 直行" vs immediate right-turn audio) and prevents
      excessive deferral from starving exit B of lane-change time.
- HUD visibility (`hud_visible`, default 1000 m lookahead) is completely independent of voice toggles.
- Service areas / gas stations stay silent by default and never produce straight-pass exit arrows.
- Deduplicates using `(route_hash, exit_key, fork_route_node_idx)`.
"""

from __future__ import annotations

from typing import Any, Callable

from .config import AppConfig
from .geometry import heading_turns_to_forward_xz
from .map_index import HighwayForkProjection, MapIndex
from .models import (
    ChannelStatus,
    HighwayExitAdvice,
    HighwayExitKind,
    HighwayExitSide,
    RouteSnapshot,
    TelemetrySnapshot,
)
from .scs_map_parser import RoadClass


_DISPLAY_TEXT_ZH: dict[str, str] = {
    "highway_exit_right": "前方即将驶离高速，请提前向右侧车道靠拢",
    "highway_exit_left": "前方即将驶离高速，请提前向左侧车道靠拢",
    "highway_exit_second_right": "前方第二个出口驶离高速，请提前向右侧车道靠拢",
    "highway_exit_second_left": "前方第二个出口驶离高速，请提前向左侧车道靠拢",
    "highway_split_right": "前方高速分流，请靠右侧车道行驶",
    "highway_split_left": "前方高速分流，请靠左侧车道行驶",
    "highway_split_second_right": "前方第二个路口高速分流，请靠右侧车道行驶",
    "highway_split_second_left": "前方第二个路口高速分流，请靠左侧车道行驶",
    "highway_straight": "请沿主路继续直行",
    "highway_keep_left": "前方靠左，沿主路继续行驶",
    "highway_keep_right": "前方靠右，沿主路继续行驶",
    "highway_straight_then_exit_right": "前方沿主路直行，随后从右侧出口驶离高速",
    "highway_straight_then_exit_left": "前方沿主路直行，随后从左侧出口驶离高速",
    "highway_straight_then_split_right": "前方沿主路直行，随后右侧高速分流",
    "highway_straight_then_split_left": "前方沿主路直行，随后左侧高速分流",
}

_ROAD_CLASS_LABEL_ZH: dict[int, str] = {
    int(RoadClass.NON_DRIVABLE): "非行车道",
    int(RoadClass.SLOW_OR_INVIS): "服务/慢速道",
    int(RoadClass.LOCAL): "普通道路",
    int(RoadClass.EXPRESSWAY): "快速路",
    int(RoadClass.MOTORWAY): "高速公路",
}

_STRAIGHT_PASS_REAL_EXIT_REASONS = frozenset({"passed_highway_exit", "higher_road_class_mainline"})


def road_class_label_zh(road_class: int) -> str:
    return _ROAD_CLASS_LABEL_ZH.get(int(road_class), f"未知({road_class})")


def is_real_straight_pass_exit(fork: HighwayForkProjection) -> bool:
    """Return True ONLY when STRAIGHT_PASS represents passing a genuine highway exit (never a service area)."""
    return (
        fork.kind == HighwayExitKind.STRAIGHT_PASS.value
        and fork.reason in _STRAIGHT_PASS_REAL_EXIT_REASONS
    )


class HighwayExitController:
    """State machine managing highway exit, interchange split, mainline straight-pass, and HUD state."""

    def __init__(self, config: AppConfig, map_index: MapIndex | None = None) -> None:
        self.cfg = config
        self.map_index = map_index or MapIndex()

        self._last_route_hash: str = ""
        self._spoken_keys: set[str] = set()
        self._active_key: str = ""
        self._stable_since_mono: float | None = None
        self._last_distance_m: float | None = None
        self._was_active: bool = False

    def set_map_index(self, map_index: MapIndex) -> None:
        self.map_index = map_index
        self.reset(clear_spoken=True)

    def reset(self, *, clear_spoken: bool = False) -> None:
        self._active_key = ""
        self._stable_since_mono = None
        self._last_distance_m = None
        self._was_active = False
        if clear_spoken:
            self._spoken_keys.clear()
            self._last_route_hash = ""
            self.map_index.reset_tracking("highway_exit")

    def effective_dynamic_bounds(self) -> tuple[float, float]:
        """Compute `(min_m, max_m)` for dynamic mode, scaling cleanly when user customizes `lead_sec`.

        At default `lead_sec = 28.0`, returns `(highway_exit_min_distance_m=350, highway_exit_max_distance_m=900)`.
        When user increases `lead_sec` (e.g. 40 s or 60 s), the ceiling scales to `30 m/s * lead_sec + buffer`
        (up to 1800 m) so larger custom lead times are genuinely honored instead of silently clamped at 900 m.
        When user decreases `lead_sec` (e.g. 10 s), the floor relaxes down to `max(late_skip+20, 15*lead_sec+buffer)`.
        """
        lead_sec = self.cfg.highway_exit_lead_sec
        buf = self.cfg.highway_exit_buffer_m
        base_min = self.cfg.highway_exit_min_distance_m
        base_max = self.cfg.highway_exit_max_distance_m

        eff_max = max(base_max, min(1800.0, 30.0 * lead_sec + buf))
        eff_min = min(base_min, max(self.cfg.highway_exit_late_skip_m + 20.0, 15.0 * lead_sec + buf))
        if eff_min > eff_max:
            eff_min = eff_max
        return (eff_min, eff_max)

    def compute_trigger_distance_m(self, speed_mps: float) -> float:
        """Compute trigger distance in 1:1 game-world meters per user config."""
        if self.cfg.highway_exit_lead_mode == "fixed":
            return max(200.0, min(1000.0, self.cfg.highway_exit_fixed_distance_m))
        eff_min, eff_max = self.effective_dynamic_bounds()
        raw = abs(speed_mps) * self.cfg.highway_exit_lead_sec + self.cfg.highway_exit_buffer_m
        return max(eff_min, min(eff_max, raw))

    @staticmethod
    def _voice_event_for(kind: str, side: str, *, second_exit: bool) -> str:
        if side not in (HighwayExitSide.RIGHT.value, HighwayExitSide.LEFT.value):
            return ""
        if kind == HighwayExitKind.HIGHWAY_EXIT.value:
            return f"highway_exit_{'second_' if second_exit else ''}{side}"
        if kind == HighwayExitKind.HIGHWAY_SPLIT.value:
            return f"highway_split_{'second_' if second_exit else ''}{side}"
        return ""

    @staticmethod
    def _straight_voice_event_for(fork: HighwayForkProjection) -> str:
        if not fork.mainline_lanes_continuous:
            if fork.keep_side == HighwayExitSide.LEFT.value:
                return "highway_keep_left"
            if fork.keep_side == HighwayExitSide.RIGHT.value:
                return "highway_keep_right"
        return "highway_straight"

    @staticmethod
    def _coupled_voice_event_for(next_fork: HighwayForkProjection) -> str:
        if next_fork.side not in (HighwayExitSide.RIGHT.value, HighwayExitSide.LEFT.value):
            return ""
        if next_fork.kind == HighwayExitKind.HIGHWAY_EXIT.value:
            return f"highway_straight_then_exit_{next_fork.side}"
        if next_fork.kind == HighwayExitKind.HIGHWAY_SPLIT.value:
            return f"highway_straight_then_split_{next_fork.side}"
        return ""

    @staticmethod
    def _hud_spec_for(fork: HighwayForkProjection | None) -> tuple[str, str]:
        """Return `(hud_action, hud_title)` for a highway navigation target."""
        if fork is None:
            return ("none", "")
        if fork.kind == HighwayExitKind.HIGHWAY_EXIT.value:
            if fork.side == HighwayExitSide.RIGHT.value:
                return ("exit_right", "驶离高速")
            if fork.side == HighwayExitSide.LEFT.value:
                return ("exit_left", "驶离高速")
            return ("none", "")
        if fork.kind == HighwayExitKind.HIGHWAY_SPLIT.value:
            if fork.side == HighwayExitSide.RIGHT.value:
                return ("split_right", "高速分流")
            if fork.side == HighwayExitSide.LEFT.value:
                return ("split_left", "高速分流")
            return ("none", "")
        if is_real_straight_pass_exit(fork):
            if not fork.mainline_lanes_continuous:
                if fork.keep_side == HighwayExitSide.LEFT.value:
                    return ("keep_left", "靠左直行")
                if fork.keep_side == HighwayExitSide.RIGHT.value:
                    return ("keep_right", "靠右直行")
            return ("straight", "直行")
        return ("none", "")

    @staticmethod
    def _format_display_text(
        voice_event: str,
        kind: str,
        side: str,
        recommended_lane_count: int,
        *,
        fallback_fork: HighwayForkProjection | None = None,
    ) -> str:
        base = _DISPLAY_TEXT_ZH.get(voice_event, "")
        if not base:
            if kind == HighwayExitKind.STRAIGHT_PASS.value and fallback_fork is not None:
                ev0 = HighwayExitController._straight_voice_event_for(fallback_fork)
            else:
                ev0 = HighwayExitController._voice_event_for(kind, side, second_exit=False)
            base = _DISPLAY_TEXT_ZH.get(ev0, "")
        if kind == HighwayExitKind.HIGHWAY_SPLIT.value and recommended_lane_count == 2 and "then_" not in voice_event:
            side_zh = "右侧" if side == HighwayExitSide.RIGHT.value else "左侧"
            if "second" in voice_event:
                return f"前方第二个路口高速分流，请保持{side_zh}两条车道行驶"
            return f"前方高速分流，请保持{side_zh}两条车道行驶"
        return base

    @staticmethod
    def _is_urban_expressway_filtered(telemetry: TelemetrySnapshot, fork: HighwayForkProjection) -> bool:
        """Composite live-telemetry urban EXPRESSWAY safeguard (Case #94 runtime complement)."""
        speed_limit_kmh = telemetry.speed_limit_mps * 3.6 if telemetry.speed_limit_mps > 0.1 else 0.0
        return bool(
            fork.in_road_class == int(RoadClass.EXPRESSWAY)
            and fork.chosen_road_class < int(RoadClass.MOTORWAY)
            and fork.sibling_road_class < int(RoadClass.MOTORWAY)
            and 0.0 < telemetry.world_scale <= 4.0
            and 0.0 < speed_limit_kmh <= 52.0
            and (fork.nearby_tl_300m >= 2 or fork.chosen_hits_tl_near)
        )

    @staticmethod
    def _instance_key(fork: HighwayForkProjection) -> str:
        prog_tag = fork.fork_route_node_idx if fork.fork_route_node_idx is not None else 0
        return f"{fork.exit_key}@{prog_tag}"

    def _inactive(
        self,
        reason: str,
        *,
        cancel_audio: bool = False,
        matched_route_node_idx: int | None = None,
        current_road_class: int = 0,
        trigger_distance_m: float | None = None,
        target: HighwayForkProjection | None = None,
        hud_visible: bool = False,
        hud_action: str = "none",
        hud_title: str = "",
        next_target: HighwayForkProjection | None = None,
        next_hud_visible: bool = False,
        next_hud_action: str = "none",
        next_hud_title: str = "",
    ) -> HighwayExitAdvice:
        was = self._was_active
        self._active_key = ""
        self._stable_since_mono = None
        self._last_distance_m = None
        self._was_active = False
        return HighwayExitAdvice(
            active=False,
            kind=target.kind if target else HighwayExitKind.NONE.value,
            side=target.side if target else HighwayExitSide.UNKNOWN.value,
            exit_key=target.exit_key if target else "",
            prefab_id=target.prefab_id if target else "",
            model_token=target.model_token if target else "",
            ppd_path=target.ppd_path if target else "",
            world_distance_m=round(target.world_distance_m, 1) if target else None,
            gps_distance_m=target.gps_distance_m if target else None,
            trigger_distance_m=round(trigger_distance_m, 1) if trigger_distance_m is not None else None,
            cancel_pending_audio=cancel_audio or was,
            reject_reason=reason,
            entry_node_idx=target.entry_node_idx if target else None,
            exit_node_idx=target.exit_node_idx if target else None,
            upstream_road_class=target.upstream_road_class if target else 0,
            raw_in_road_class=target.raw_in_road_class if target else 0,
            inferred_in_road_class=target.in_road_class if target else 0,
            road_class_inference_reason=target.road_class_inference_reason if target else "",
            in_lanes=target.in_lanes if target else 0,
            chosen_road_class=target.chosen_road_class if target else 0,
            chosen_lanes=target.chosen_lanes if target else 0,
            sibling_road_class=target.sibling_road_class if target else 0,
            sibling_lanes=target.sibling_lanes if target else 0,
            lane_lat_chosen=target.lane_lat_chosen if target else None,
            lane_lat_sibling=target.lane_lat_sibling if target else None,
            in_reach_chosen=target.in_reach_chosen if target else 0,
            in_reach_sibling=target.in_reach_sibling if target else 0,
            recommended_lane_count=target.recommended_lane_count if target else 0,
            classify_reason=target.reason if target else "",
            side_basis=target.side_basis if target else "",
            nearby_tl_300m=target.nearby_tl_300m if target else 0,
            matched_route_node_idx=matched_route_node_idx,
            fork_route_node_idx=target.fork_route_node_idx if target else None,
            current_road_class=current_road_class,
            current_road_label=road_class_label_zh(current_road_class) if current_road_class else "-",
            mainline_lanes_continuous=target.mainline_lanes_continuous if target else True,
            keep_side=target.keep_side if target else "",
            hud_visible=hud_visible,
            hud_action=hud_action if hud_visible else "none",
            hud_title=hud_title if hud_visible else "",
            next_hud_visible=next_hud_visible if hud_visible else False,
            next_hud_action=next_hud_action if (hud_visible and next_hud_visible) else "none",
            next_hud_title=next_hud_title if (hud_visible and next_hud_visible) else "",
            next_world_distance_m=round(next_target.world_distance_m, 1) if (next_target and hud_visible and next_hud_visible) else None,
            next_kind=next_target.kind if next_target else HighwayExitKind.NONE.value,
            next_side=next_target.side if next_target else HighwayExitSide.UNKNOWN.value,
            next_exit_key=next_target.exit_key if next_target else "",
        )

    def evaluate_fork(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        route_hash: str,
        target: HighwayForkProjection | None,
        *,
        next_target: HighwayForkProjection | None = None,
        voice_available_fn: Callable[[str], bool] | None = None,
        matched_route_node_idx: int | None = None,
        current_road_class: int = 0,
    ) -> HighwayExitAdvice:
        """Pure state-machine evaluation given primary (and optional consecutive next) target fork."""
        speed_mps = max(0.0, abs(telemetry.speed_mps))
        trigger_dist_m = self.compute_trigger_distance_m(speed_mps)
        hud_limit_m = self.cfg.highway_hud_show_distance_m

        if not self.cfg.highway_exit_enabled:
            return self._inactive(
                "disabled_by_user",
                cancel_audio=True,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
            )

        if not telemetry.is_valid_driving_data:
            return self._inactive(
                f"telemetry_invalid:{telemetry.reason}",
                cancel_audio=True,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
            )

        if telemetry.is_reversing:
            return self._inactive(
                "reversing",
                cancel_audio=True,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
            )

        if target is None:
            return self._inactive(
                "no_actionable_exit_ahead",
                cancel_audio=False,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
            )

        if target.kind == HighwayExitKind.SERVICE_AREA.value and not self.cfg.highway_exit_announce_service:
            return self._inactive(
                "service_area_silent",
                cancel_audio=False,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
                target=target,
            )

        is_straight_target = is_real_straight_pass_exit(target)
        is_exit_or_split = target.kind in (
            HighwayExitKind.HIGHWAY_EXIT.value,
            HighwayExitKind.HIGHWAY_SPLIT.value,
        )
        if not (is_exit_or_split or is_straight_target):
            return self._inactive(
                f"non_actionable_kind:{target.kind}",
                cancel_audio=False,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
                target=target,
            )

        if is_exit_or_split and target.side not in (HighwayExitSide.RIGHT.value, HighwayExitSide.LEFT.value):
            reason = (
                "side_geometry_conflict_silent"
                if target.reason == "side_geometry_conflict_silent"
                else "exit_side_unknown_silent"
            )
            return self._inactive(
                reason,
                cancel_audio=False,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
                target=target,
            )

        if self._is_urban_expressway_filtered(telemetry, target):
            return self._inactive(
                "urban_expressway_low_speed_silent",
                cancel_audio=False,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
                target=target,
            )

        # Validate optional consecutive secondary target (only real exit/split with known side)
        valid_next: HighwayForkProjection | None = None
        if (
            next_target is not None
            and next_target.kind in (HighwayExitKind.HIGHWAY_EXIT.value, HighwayExitKind.HIGHWAY_SPLIT.value)
            and next_target.side in (HighwayExitSide.RIGHT.value, HighwayExitSide.LEFT.value)
            and not self._is_urban_expressway_filtered(telemetry, next_target)
            and next_target.world_distance_m > target.world_distance_m + 5.0
        ):
            valid_next = next_target

        # Compute HUD visibility completely independently of voice settings!
        hud_action, hud_title = self._hud_spec_for(target)
        hud_visible = False
        if self.cfg.highway_hud_enabled and hud_action != "none" and target.world_distance_m <= hud_limit_m:
            if is_straight_target:
                hud_visible = bool(self.cfg.highway_straight_hud_enabled)
            else:
                hud_visible = True

        next_hud_action, next_hud_title = self._hud_spec_for(valid_next)
        next_hud_limit_m = max(hud_limit_m + 350.0, trigger_dist_m + 250.0)
        next_hud_visible = bool(
            hud_visible
            and valid_next is not None
            and next_hud_action != "none"
            and valid_next.world_distance_m <= next_hud_limit_m
        )

        # Below minimum driving speed: keep HUD visible if already approaching on highway (e.g. traffic jam/toll),
        # but suppress voice announcement until moving above min speed!
        if abs(telemetry.speed_kmh) < self.cfg.highway_exit_min_speed_kmh:
            return self._inactive(
                "speed_below_min_threshold",
                cancel_audio=False,
                matched_route_node_idx=matched_route_node_idx,
                current_road_class=current_road_class,
                trigger_distance_m=trigger_dist_m,
                target=target,
                hud_visible=hud_visible,
                hud_action=hud_action,
                hud_title=hud_title,
                next_target=valid_next,
                next_hud_visible=next_hud_visible,
                next_hud_action=next_hud_action,
                next_hud_title=next_hud_title,
            )

        eff_speed_mps = max(0.1, speed_mps)
        world_dist_m = target.world_distance_m
        eta_sec = round(world_dist_m / eff_speed_mps, 1)

        exit_key = target.exit_key
        instance_key = self._instance_key(target)

        if instance_key != self._active_key:
            self._active_key = instance_key
            self._stable_since_mono = now_mono
            self._last_distance_m = world_dist_m
        else:
            if self._last_distance_m is not None and (world_dist_m - self._last_distance_m) > 80.0:
                self._stable_since_mono = now_mono
            self._last_distance_m = world_dist_m

        stable_elapsed = max(0.0, now_mono - (self._stable_since_mono or now_mono))

        # Helper to check clip availability
        def _has_clip(ev: str) -> bool:
            if not ev:
                return False
            return voice_available_fn is None or voice_available_fn(ev)

        inter_cnt = target.intermediate_same_side_exits
        inter_svc = target.intermediate_same_side_services
        ambig_inter = target.ambiguous_intermediate_count
        deferred_reason = ""
        voice_event = ""
        coupled_consecutive = False
        effective_dist_for_trigger = world_dist_m
        also_mark_next_spoken = False

        if is_straight_target:
            # Check if a real exit/split B closely follows this straight-pass exit A!
            if valid_next is not None:
                gap_m = valid_next.world_distance_m - world_dist_m
                couple_gap_limit = max(550.0, trigger_dist_m * 0.90)
                if gap_m <= couple_gap_limit:
                    coupled_consecutive = True
                    cand_coupled = self._coupled_voice_event_for(valid_next)
                    if _has_clip(cand_coupled):
                        voice_event = cand_coupled
                    elif valid_next.side == target.side:
                        cand_second = self._voice_event_for(valid_next.kind, valid_next.side, second_exit=True)
                        if _has_clip(cand_second):
                            voice_event = cand_second
                    if not voice_event:
                        # Fallback to straight voice so we NEVER shout "turn right now" while HUD says straight!
                        cand_s = self._straight_voice_event_for(target)
                        voice_event = cand_s if _has_clip(cand_s) else ""
                    else:
                        # Trigger as soon as EITHER A or B enters trigger_dist_m (so B is never starved!)
                        effective_dist_for_trigger = min(world_dist_m, valid_next.world_distance_m)
                        # If B is close behind A (<= 420 m), avoid repeating B a few seconds later;
                        # HUD seamlessly promotes B to primary as soon as A is passed.
                        if gap_m <= 420.0:
                            also_mark_next_spoken = True

            if not coupled_consecutive:
                cand_s = self._straight_voice_event_for(target)
                if _has_clip(cand_s):
                    voice_event = cand_s
                elif cand_s != "highway_straight" and _has_clip("highway_straight"):
                    voice_event = "highway_straight"
        else:
            # Primary is HIGHWAY_EXIT or HIGHWAY_SPLIT
            # Deferral safety floor: NEVER let service-turnout or intermediate deferral push a real exit
            # below safe lane-change distance!
            safe_defer_floor_m = max(300.0, 0.58 * trigger_dist_m)
            if ambig_inter > 0:
                if world_dist_m > safe_defer_floor_m:
                    deferred_reason = "ambiguous_intermediate_fork_deferred"
                else:
                    cand_c = self._coupled_voice_event_for(target)
                    voice_event = cand_c if _has_clip(cand_c) else self._voice_event_for(target.kind, target.side, second_exit=False)
            elif inter_svc > 0:
                if world_dist_m > safe_defer_floor_m:
                    deferred_reason = "intermediate_service_turnout_deferred"
                else:
                    cand_c = self._coupled_voice_event_for(target)
                    voice_event = cand_c if _has_clip(cand_c) else self._voice_event_for(target.kind, target.side, second_exit=False)
            elif inter_cnt == 0:
                voice_event = self._voice_event_for(target.kind, target.side, second_exit=False)
            elif inter_cnt == 1:
                cand_second = self._voice_event_for(target.kind, target.side, second_exit=True)
                if _has_clip(cand_second):
                    voice_event = cand_second
                elif world_dist_m > safe_defer_floor_m:
                    deferred_reason = "awaiting_pass_first_exit_no_second_clip"
                else:
                    voice_event = self._voice_event_for(target.kind, target.side, second_exit=False)
            else:
                if world_dist_m > safe_defer_floor_m:
                    deferred_reason = "too_many_intermediate_exits_deferred"
                else:
                    cand_c = self._coupled_voice_event_for(target)
                    voice_event = cand_c if _has_clip(cand_c) else self._voice_event_for(target.kind, target.side, second_exit=False)

        display_text = self._format_display_text(
            voice_event,
            target.kind,
            target.side,
            target.recommended_lane_count,
            fallback_fork=target,
        )

        spoken_token = f"{route_hash}:{instance_key}"
        already_spoken = spoken_token in self._spoken_keys

        # For standalone straight-pass, respect independent `highway_straight_voice_enabled` toggle;
        # for coupled consecutive exits (which announce an upcoming mandatory exit/split B), obey main exit voice toggle.
        straight_voice_muted = (
            is_straight_target
            and not coupled_consecutive
            and not self.cfg.highway_straight_voice_enabled
        )

        should_speak = False
        reject_reason = ""
        if already_spoken:
            reject_reason = "already_announced"
        elif deferred_reason:
            reject_reason = deferred_reason
        elif effective_dist_for_trigger > trigger_dist_m:
            reject_reason = "beyond_trigger_distance"
        elif world_dist_m < self.cfg.highway_exit_late_skip_m and not (
            coupled_consecutive and valid_next is not None and valid_next.world_distance_m >= self.cfg.highway_exit_late_skip_m
        ):
            reject_reason = "too_close_late_skip"
        elif stable_elapsed + 1e-6 < self.cfg.highway_exit_stable_sec:
            reject_reason = "stabilizing"
        elif not self.cfg.highway_exit_voice_enabled:
            reject_reason = "voice_disabled_by_user"
        elif straight_voice_muted:
            reject_reason = "straight_voice_disabled_by_user"
        elif not voice_event:
            reject_reason = "no_voice_event"
        else:
            should_speak = True
            self._spoken_keys.add(spoken_token)
            if also_mark_next_spoken and valid_next is not None:
                self._spoken_keys.add(f"{route_hash}:{self._instance_key(valid_next)}")

        self._was_active = True
        return HighwayExitAdvice(
            active=True,
            kind=target.kind,
            side=target.side,
            exit_key=exit_key,
            prefab_id=target.prefab_id,
            model_token=target.model_token,
            ppd_path=target.ppd_path,
            world_distance_m=round(world_dist_m, 1),
            gps_distance_m=target.gps_distance_m,
            trigger_distance_m=round(trigger_dist_m, 1),
            eta_sec=eta_sec,
            intermediate_same_side_exits=inter_cnt,
            intermediate_same_side_services=inter_svc,
            deferred_reason=deferred_reason,
            should_speak=should_speak,
            cancel_pending_audio=False,
            voice_event=voice_event if should_speak else "",
            display_text=display_text,
            reject_reason=reject_reason,
            stable_elapsed_sec=round(stable_elapsed, 2),
            country_id=target.country_id,
            entry_node_idx=target.entry_node_idx,
            exit_node_idx=target.exit_node_idx,
            upstream_road_class=target.upstream_road_class,
            raw_in_road_class=target.raw_in_road_class or target.in_road_class,
            inferred_in_road_class=target.in_road_class,
            road_class_inference_reason=target.road_class_inference_reason,
            in_lanes=target.in_lanes,
            chosen_road_class=target.chosen_road_class,
            chosen_lanes=target.chosen_lanes,
            sibling_road_class=target.sibling_road_class,
            sibling_lanes=target.sibling_lanes,
            lane_lat_chosen=target.lane_lat_chosen,
            lane_lat_sibling=target.lane_lat_sibling,
            in_reach_chosen=target.in_reach_chosen,
            in_reach_sibling=target.in_reach_sibling,
            recommended_lane_count=target.recommended_lane_count,
            classify_reason=target.reason,
            side_basis=target.side_basis,
            nearby_tl_300m=target.nearby_tl_300m,
            matched_route_node_idx=matched_route_node_idx,
            fork_route_node_idx=target.fork_route_node_idx,
            current_road_class=current_road_class or target.in_road_class,
            current_road_label=road_class_label_zh(current_road_class or target.in_road_class),
            decision_mono=round(now_mono, 4) if should_speak else None,
            mainline_lanes_continuous=target.mainline_lanes_continuous,
            keep_side=target.keep_side,
            hud_visible=hud_visible,
            hud_action=hud_action if hud_visible else "none",
            hud_title=hud_title if hud_visible else "",
            next_hud_visible=next_hud_visible,
            next_hud_action=next_hud_action if next_hud_visible else "none",
            next_hud_title=next_hud_title if next_hud_visible else "",
            next_world_distance_m=round(valid_next.world_distance_m, 1) if (valid_next and next_hud_visible) else None,
            next_kind=valid_next.kind if valid_next else HighwayExitKind.NONE.value,
            next_side=valid_next.side if valid_next else HighwayExitSide.UNKNOWN.value,
            next_exit_key=valid_next.exit_key if valid_next else "",
            coupled_consecutive=coupled_consecutive,
        )

    def _select_primary_and_next(
        self,
        telemetry: TelemetrySnapshot,
        forks: list[HighwayForkProjection],
    ) -> tuple[HighwayForkProjection | None, HighwayForkProjection | None]:
        """Pick nearest navigable highway event (`primary`) and optional following exit/split (`next_target`)."""
        candidates: list[HighwayForkProjection] = []
        want_straight = bool(self.cfg.highway_straight_hud_enabled or self.cfg.highway_straight_voice_enabled)

        for fk in forks:
            if self._is_urban_expressway_filtered(telemetry, fk):
                continue
            if fk.kind in (HighwayExitKind.HIGHWAY_EXIT.value, HighwayExitKind.HIGHWAY_SPLIT.value):
                candidates.append(fk)
            elif is_real_straight_pass_exit(fk):
                candidates.append(fk)
            elif fk.kind == HighwayExitKind.SERVICE_AREA.value and self.cfg.highway_exit_announce_service:
                candidates.append(fk)

        if not candidates:
            return (None, None)

        # If user disabled BOTH straight HUD and straight voice, skip standalone straight passes
        # UNLESS a real exit/split immediately follows (so we can still coordinate consecutive ordering).
        primary_idx = 0
        if not want_straight:
            for i, fk in enumerate(candidates):
                if fk.kind != HighwayExitKind.STRAIGHT_PASS.value:
                    primary_idx = i
                    break
            else:
                return (None, None)

        primary = candidates[primary_idx]
        next_target: HighwayForkProjection | None = None
        if primary_idx + 1 < len(candidates):
            for nxt in candidates[primary_idx + 1 :]:
                if nxt.kind in (HighwayExitKind.HIGHWAY_EXIT.value, HighwayExitKind.HIGHWAY_SPLIT.value):
                    next_target = nxt
                    break
        return (primary, next_target)

    def step(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        route: RouteSnapshot,
        *,
        voice_available_fn: Callable[[str], bool] | None = None,
        degradation_arbiter: Any = None,
    ) -> HighwayExitAdvice:
        """Main 10 Hz entry point called by CoreEngine."""
        if not self.cfg.highway_exit_enabled:
            return self._inactive("disabled_by_user", cancel_audio=True)

        if not telemetry.is_valid_driving_data:
            return self._inactive(f"telemetry_invalid:{telemetry.reason}", cancel_audio=True)

        if route.status != ChannelStatus.ONLINE or not route.nodes:
            if self._last_route_hash:
                self.reset(clear_spoken=True)
            return self._inactive("no_active_route", cancel_audio=True)

        if route.rerouted or (self._last_route_hash and route.route_hash != self._last_route_hash):
            self.reset(clear_spoken=True)
        self._last_route_hash = route.route_hash

        if degradation_arbiter is not None and degradation_arbiter.is_globally_degraded:
            rsn = degradation_arbiter.global_block_reason or "degraded_pure_sdk"
            _deg, deg_edge, _rec = degradation_arbiter.evaluate_highway_exit_blocked(rsn)
            # Edge-triggered cancel ONLY when transitioning from active -> degraded (NEVER repeats per frame!)
            return self._inactive(
                rsn if rsn == "compat_mode_pure_sdk" else f"degraded:{rsn}",
                cancel_audio=bool(deg_edge and self._was_active),
            )

        if not self.map_index.is_loaded or not self.map_index.has_highway_topology:
            reason = (
                "compat_mode_pure_sdk"
                if self.map_index.load_error == "compat_mode_pure_sdk"
                else "map_index_no_highway_topology"
            )
            return self._inactive(reason, cancel_audio=False)

        fx, fz = heading_turns_to_forward_xz(telemetry.heading_turns)
        _, eff_max = self.effective_dynamic_bounds()
        ceiling = max(eff_max, self.cfg.highway_exit_fixed_distance_m, self.cfg.highway_hud_show_distance_m)
        lookahead = max(1600.0, ceiling + 500.0)
        diag = self.map_index.project_ahead_highway_exits(
            route.nodes,
            telemetry.world_x,
            telemetry.world_z,
            fx,
            fz,
            route_hash=route.route_hash,
            max_lookahead_m=lookahead,
        )
        if degradation_arbiter is not None:
            deg_hw, deg_edge, rec_edge, deg_rsn = degradation_arbiter.evaluate_highway_exit(diag)
            if rec_edge:
                # Reset transient tracking on clean recovery without replaying historical exits
                self.reset(clear_spoken=False)
            if deg_hw:
                # Edge-triggered cancel ONLY when actively presenting/queued on transition frame (NEVER per-frame spam!)
                return self._inactive(
                    f"degraded:{deg_rsn or diag.discard_reason}",
                    cancel_audio=bool(deg_edge and self._was_active),
                    matched_route_node_idx=diag.matched_segment_index,
                    current_road_class=diag.current_road_class,
                )

        if not diag.on_route:
            return self._inactive(
                diag.discard_reason or "off_route",
                cancel_audio=bool(self._was_active),
                matched_route_node_idx=diag.matched_segment_index,
                current_road_class=diag.current_road_class,
            )

        primary, next_target = self._select_primary_and_next(telemetry, diag.forks)
        return self.evaluate_fork(
            now_mono,
            telemetry,
            route.route_hash,
            primary,
            next_target=next_target,
            voice_available_fn=voice_available_fn,
            matched_route_node_idx=diag.matched_segment_index,
            current_road_class=diag.current_road_class,
        )
