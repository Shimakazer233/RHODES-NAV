"""Independent, low-overhead diagnostic JSONL logger for Highway Exit & Interchange alerts.

Design guarantees (Section 10):
- Completely decoupled from traffic-light SessionRecorder (`logs/highway_exit/`).
- Event-driven logging: emits static prefab/road topology ONCE per candidate `(route_hash, exit_key)`
  rather than repeating topology every 10 Hz frame, keeping file size tiny and CPU overhead negligible.
- Explicitly separates:
    * `confirmed` (`decision_mono`) — when the state machine commits to speaking
    * `queued` (`queue_mono`) — when audio is enqueued into VoiceAnnouncer
    * `audio_start` (`audio_start_mono`, `decision_to_audio_ms`) — exact waveOut playback onset
    * `audio_done` (`played`, `preempted`, `reason`, `duration_ms`) — completion/preemption outcome
    * `candidate` / `suppressed` / `cancelled` — full lifecycle traceability
- Local-only, sanitized against username / personal path leakage, with rolling retention caps.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import threading
from typing import Any

from .models import HighwayExitAdvice, RouteSnapshot, TelemetrySnapshot
from .diagnostics import sanitize_data


class HighwayExitDiagLogger:
    """Event-driven JSONL diagnostic logger for highway exit & interchange evaluation."""

    def __init__(
        self,
        output_dir: Path | str,
        session_id: str,
        *,
        enabled: bool = True,
        max_files: int = 20,
        max_total_mb: int = 100,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.session_id = session_id
        self.enabled = enabled
        self.max_files = max(1, max_files)
        self.max_total_bytes = max(1, max_total_mb) * 1024 * 1024

        self.file_path: Path | None = None
        self._fh = None
        self._lock = threading.Lock()
        self._bytes_written = 0
        self._events_written = 0

        # State change tracking to suppress redundant per-frame logging
        self._announced_topology_keys: set[str] = set()
        self._last_state_sig: tuple[str, str, str, str, int, int] | None = None
        self._last_route_hash: str = ""
        self._last_cancel_sig: tuple[str, str] | None = None

        if self.enabled:
            try:
                self._open()
            except OSError:
                self.close()

    def _open(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._enforce_retention()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.file_path = self.output_dir / f"highway_exit_{stamp}_{self.session_id}.jsonl"
        self._fh = self.file_path.open("w", encoding="utf-8", buffering=1)
        self._write_raw(
            {
                "event": "session_header",
                "session_id": self.session_id,
                "created_local": datetime.now().isoformat(timespec="seconds"),
                "schema_version": "hw_diag_1.0",
            }
        )

    def _enforce_retention(self) -> None:
        if not self.output_dir.exists():
            return
        files = sorted(self.output_dir.glob("highway_exit_*.jsonl"), key=lambda p: p.stat().st_mtime)
        while len(files) >= self.max_files:
            oldest = files.pop(0)
            try:
                oldest.unlink()
            except OSError:
                break
        total_size = sum(p.stat().st_size for p in files if p.exists())
        while files and total_size > self.max_total_bytes:
            oldest = files.pop(0)
            try:
                sz = oldest.stat().st_size
                oldest.unlink()
                total_size -= sz
            except OSError:
                break

    def _write_raw(self, payload: dict[str, Any]) -> None:
        if not self.enabled or self._fh is None:
            return
        if self._bytes_written >= max(5 * 1024 * 1024, self.max_total_bytes // 2):
            return
        line = json.dumps(sanitize_data(payload), ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            if self._fh is None:
                return
            try:
                self._fh.write(line)
            except OSError:
                self._close_file()
                return
            self._bytes_written += len(line.encode("utf-8"))
            self._events_written += 1

    @staticmethod
    def _vehicle_ctx(ts_mono: float, tel: TelemetrySnapshot, route: RouteSnapshot, adv: HighwayExitAdvice) -> dict[str, Any]:
        return {
            "ts_local": datetime.now().isoformat(timespec="milliseconds"),
            "ts_mono": round(ts_mono, 4),
            "world_x": round(tel.world_x, 2),
            "world_z": round(tel.world_z, 2),
            "heading_turns": round(tel.heading_turns, 4),
            "speed_kmh": round(tel.speed_kmh, 1),
            "speed_limit_kmh": round(tel.speed_limit_mps * 3.6, 1) if tel.speed_limit_mps > 0.1 else 0.0,
            "world_scale": round(tel.world_scale, 2),
            "route_hash": route.route_hash,
            "matched_route_node_idx": adv.matched_route_node_idx,
        }

    @staticmethod
    def _static_topology(adv: HighwayExitAdvice) -> dict[str, Any]:
        return {
            "prefab_id": adv.prefab_id,
            "model_token": adv.model_token,
            "ppd_path": adv.ppd_path,
            "entry_idx": adv.entry_node_idx,
            "exit_idx": adv.exit_node_idx,
            "fork_route_node_idx": adv.fork_route_node_idx,
            "country_id": adv.country_id,
            "upstream_road_class": adv.upstream_road_class,
            "raw_in_road_class": adv.raw_in_road_class,
            "inferred_in_road_class": adv.inferred_in_road_class,
            "road_class_inference_reason": adv.road_class_inference_reason,
            "in_lanes": adv.in_lanes,
            "chosen_branch": {
                "road_class": adv.chosen_road_class,
                "lanes": adv.chosen_lanes,
                "lane_lat": adv.lane_lat_chosen,
                "in_reach": adv.in_reach_chosen,
            },
            "sibling_branch": {
                "road_class": adv.sibling_road_class,
                "lanes": adv.sibling_lanes,
                "lane_lat": adv.lane_lat_sibling,
                "in_reach": adv.in_reach_sibling,
            },
            "recommended_lane_count": adv.recommended_lane_count,
            "kind": adv.kind,
            "side": adv.side,
            "side_basis": adv.side_basis,
            "classify_reason": adv.classify_reason,
            "nearby_tl_300m": adv.nearby_tl_300m,
            "mainline_lanes_continuous": adv.mainline_lanes_continuous,
            "keep_side": adv.keep_side,
        }

    def observe_frame(
        self,
        ts_mono: float,
        tel: TelemetrySnapshot,
        route: RouteSnapshot,
        adv: HighwayExitAdvice,
    ) -> None:
        """Record candidate discovery, state transitions, suppressions, confirmations, and cancellations."""
        if not self.enabled or self._fh is None:
            return

        if route.route_hash != self._last_route_hash:
            self._announced_topology_keys.clear()
            self._last_state_sig = None
            self._last_cancel_sig = None
            self._last_route_hash = route.route_hash

        # 1. Cancellation event
        if adv.cancel_pending_audio:
            csig = (route.route_hash, adv.reject_reason)
            if csig != self._last_cancel_sig:
                self._last_cancel_sig = csig
                self._write_raw(
                    {
                        "event": "cancelled",
                        **self._vehicle_ctx(ts_mono, tel, route, adv),
                        "exit_key": adv.exit_key,
                        "cancel_reason": adv.reject_reason,
                    }
                )
        else:
            self._last_cancel_sig = None

        # 2. First sighting of a candidate prefab (with full static topology written ONCE!)
        if adv.exit_key:
            topo_key = f"{route.route_hash}:{adv.exit_key}@{adv.fork_route_node_idx or 0}"
            if topo_key not in self._announced_topology_keys:
                self._announced_topology_keys.add(topo_key)
                self._write_raw(
                    {
                        "event": "candidate",
                        **self._vehicle_ctx(ts_mono, tel, route, adv),
                        "exit_key": adv.exit_key,
                        "world_distance_m": adv.world_distance_m,
                        "gps_distance_m": adv.gps_distance_m,
                        "trigger_distance_m": adv.trigger_distance_m,
                        "intermediate_same_side_exits": adv.intermediate_same_side_exits,
                        "intermediate_same_side_services": adv.intermediate_same_side_services,
                        "topology": self._static_topology(adv),
                    }
                )

        # 3. Confirmed decision event (decision timestamp separated from audio playback!)
        if adv.should_speak:
            self._write_raw(
                {
                    "event": "confirmed",
                    **self._vehicle_ctx(ts_mono, tel, route, adv),
                    "exit_key": adv.exit_key,
                    "prefab_id": adv.prefab_id,
                    "kind": adv.kind,
                    "side": adv.side,
                    "voice_event": adv.voice_event,
                    "decision_mono": adv.decision_mono or round(ts_mono, 4),
                    "world_distance_m": adv.world_distance_m,
                    "gps_distance_m": adv.gps_distance_m,
                    "trigger_distance_m": adv.trigger_distance_m,
                    "intermediate_same_side_exits": adv.intermediate_same_side_exits,
                    "intermediate_same_side_services": adv.intermediate_same_side_services,
                    "stable_elapsed_sec": adv.stable_elapsed_sec,
                    "recommended_lane_count": adv.recommended_lane_count,
                    "mainline_lanes_continuous": adv.mainline_lanes_continuous,
                    "keep_side": adv.keep_side,
                    "coupled_consecutive": adv.coupled_consecutive,
                    "next_exit_key": adv.next_exit_key,
                    "next_world_distance_m": adv.next_world_distance_m,
                }
            )
            self._last_state_sig = (
                adv.exit_key,
                "confirmed",
                adv.voice_event,
                "",
                adv.intermediate_same_side_exits,
                adv.intermediate_same_side_services,
            )
            return

        # 4. Suppressed / deferred / waiting transitions (logged ONLY when state changes!)
        if adv.exit_key and adv.reject_reason and adv.reject_reason not in ("beyond_trigger_distance", "stabilizing"):
            sig = (
                adv.exit_key,
                "suppressed",
                adv.reject_reason,
                adv.deferred_reason,
                adv.intermediate_same_side_exits,
                adv.intermediate_same_side_services,
            )
            if sig != self._last_state_sig:
                self._last_state_sig = sig
                self._write_raw(
                    {
                        "event": "suppressed",
                        **self._vehicle_ctx(ts_mono, tel, route, adv),
                        "exit_key": adv.exit_key,
                        "prefab_id": adv.prefab_id,
                        "kind": adv.kind,
                        "side": adv.side,
                        "world_distance_m": adv.world_distance_m,
                        "gps_distance_m": adv.gps_distance_m,
                        "trigger_distance_m": adv.trigger_distance_m,
                        "intermediate_same_side_exits": adv.intermediate_same_side_exits,
                        "intermediate_same_side_services": adv.intermediate_same_side_services,
                        "suppress_reason": adv.reject_reason,
                        "deferred_reason": adv.deferred_reason,
                    }
                )

    def log_audio_event(
        self,
        event: str,
        *,
        exit_key: str,
        voice_event: str,
        decision_mono: float,
        event_mono: float,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Record `queued`, `audio_start`, or `audio_done` with exact decision-to-playback delta."""
        if not self.enabled or self._fh is None:
            return
        payload: dict[str, Any] = {
            "event": event,
            "ts_local": datetime.now().isoformat(timespec="milliseconds"),
            "ts_mono": round(event_mono, 4),
            "exit_key": exit_key,
            "voice_event": voice_event,
            "decision_mono": round(decision_mono, 4),
            "delta_from_decision_ms": round((event_mono - decision_mono) * 1000.0, 2),
        }
        if extra:
            payload.update(extra)
        self._write_raw(payload)

    @property
    def events_written(self) -> int:
        return self._events_written

    def close(self) -> None:
        with self._lock:
            self._close_file()

    def _close_file(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
