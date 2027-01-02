"""Log driving decisions on transitions, independently of frame retention."""

from __future__ import annotations

import logging
from typing import Any

from .models import EngineFrame


logger = logging.getLogger(__name__)


def record_event(recorder, event_type, data):
    """A failed log sink must not interrupt HUD or audio callbacks."""
    try:
        recorder.write_event(event_type, data)
    except (OSError, ValueError, TypeError):
        logger.debug("Driving event unavailable: %s", event_type)


class DrivingEvents:
    """Only discrete state participates in deduplication, never moving distances."""

    def __init__(self, recorder):
        self.recorder = recorder
        self.previous: dict[str, dict[str, Any]] = {}
        self.route_nodes = None
        self.display_token = None

    def observe(self, frame: EngineFrame, projection: dict) -> None:
        if not self.recorder.enabled:
            return

        def emit(event_type, **fields):
            record_event(self.recorder, event_type, dict(mono=frame.timestamp_mono, frame_seq=frame.frame_seq, **fields))

        def changed(kind, state, **details):
            if self.previous.get(kind) != state:
                emit(kind, **state, **details)
                self.previous[kind] = state

        tel, route = frame.telemetry, frame.route
        changed("telemetry", dict(
            status=tel.status.value, paused=tel.paused,
            teleport_or_reload=tel.teleport_or_reload, sdk_active=tel.sdk_active,
        ))
        # The SDK hash samples only three UIDs. A changed intermediate exit
        # still invalidates the corridor even when its hash is unchanged.
        nodes = tuple(n.node_uid for n in route.nodes)
        navigation = dict(status=route.status.value, route_hash=route.route_hash, rerouted=route.rerouted)
        if nodes != self.route_nodes or navigation != self.previous.get("navigation"):
            replaced = self.route_nodes is not None and nodes != self.route_nodes
            emit("navigation", **navigation, node_count=len(nodes), nodes_changed=replaced)
            self.previous["navigation"] = navigation
            self.route_nodes = nodes

        deg = frame.degradation
        changed(
            "degradation",
            dict(
                configured_mode=deg.configured_mode, overall_mode=deg.overall_mode, index_mode=deg.index_mode,
                preview_mode=deg.preview_mode, highway_exit_mode=deg.highway_exit_mode,
                speed_ahead_mode=deg.speed_ahead_mode, in_untrusted_sector=deg.in_untrusted_sector,
            ),
            preview_reason=deg.preview_reason, highway_exit_reason=deg.highway_exit_reason,
            speed_ahead_reason=deg.speed_ahead_reason, truck_sector_id=deg.truck_sector_id,
        )

        toll = frame.toll
        target = dict(station=toll.station, occurrence=toll.occurrence)
        changed(
            "toll_state",
            dict(
                **target, reason=toll.reason, index_state=toll.index_state, branch=toll.branch,
                show=toll.show, visible=toll.visible, audio=toll.audio,
                competing_road=projection.get("competing_road"),
                projection_error=projection.get("projection_error"),
            ),
            distance_m=toll.distance_m, speed_mps=tel.speed_mps, route_hash=route.route_hash,
            world_x=tel.world_x, world_y=tel.world_y, world_z=tel.world_z,
            lateral_m=projection.get("lateral_m"), height_error_m=projection.get("height_error_m"),
            heading_error_deg=projection.get("heading_error_deg"), road=projection.get("road"),
        )
        if toll.show and self.display_token != toll.token:
            emit("toll", event="show_request", **target, token=toll.token, distance_m=toll.distance_m)
        self.display_token = toll.token if toll.show else None

        decision = frame.decision
        changed(
            "traffic_light",
            dict(state_name=decision.state_name, event_tag=decision.event_tag, cycle_key=decision.cycle_key),
            reason=decision.reason, target_group_id=frame.match.target_group_id,
            eta_to_green_sec=decision.eta_to_green_sec,
        )
        wave = frame.green_wave
        changed(
            "green_wave", dict(active=wave.active, scope=wave.scope, action=wave.action),
            reason=wave.reject_reason, recommended_kmh=wave.recommended_kmh,
        )
        highway = frame.highway_exit
        changed(
            "highway_exit",
            dict(
                active=highway.active, exit_key=highway.exit_key, kind=highway.kind,
                hud_action=highway.hud_action, hud_visible=highway.hud_visible,
            ),
            reason=highway.reject_reason, world_distance_m=highway.world_distance_m,
        )
        speed = frame.speed_assist
        changed(
            "speed_assist",
            dict(
                current_limit_kmh=speed.current_limit_kmh, ahead_active=speed.ahead_active,
                ahead_limit_kmh=speed.ahead_limit_kmh, road_event_kind=speed.road_event_kind,
                overspeed_state=speed.overspeed_state,
            ),
            reason=speed.suppress_reason, speed_kmh=tel.speed_kmh,
        )
        if frame.audio_event:
            emit("audio_queue", **frame.audio_event)
