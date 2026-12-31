"""Speed limit assist module: current limit filter, ahead drop preview, road event dedup, and silent overspeed visual.

Architecture (strictly decoupled from traffic-light matcher, Green Wave solver, and Highway Exit):
- CurrentLimitTracker: sanitizes `telemetry.speed_limit_mps` -> integer km/h, handles transient missing gaps
  (e.g. 50 -> 0 -> 50 for 3.86s) without fabricating 0/unlimited or breaking overspeed suppression locks.
- AheadLimitTracker: queries directional map speed signs strictly along the active route via MapIndex
  (only when both master toggle and road-limit notice are enabled), confirms for 0.5s, deduplicates per
  approach process, and tracks audio lifecycle (pending / started / completed / cancelled).
- OverspeedVisualTracker: strictly silent, driving-time-based state machine (NORMAL -> CONFIRMING(1s) ->
  ALERTING(overspeed_display_sec) -> SUPPRESSED_LOCKED -> recover(<= limit for 2s) -> NORMAL).
- Unified HUD arbiter: single rightmost speed-sign component (hidden | ahead | current | overspeed),
  never stacks duplicate signs or chains 5s + 8s timers.
"""

from __future__ import annotations

import math
from typing import Any, Callable

from .config import AppConfig
from .geometry import heading_turns_to_forward_xz
from .map_index import MapIndex, SpeedLimitProjection
from .models import (
    ChannelStatus,
    RouteSnapshot,
    SpeedAssistSnapshot,
    TelemetrySnapshot,
)


def sanitize_speed_limit_kmh(speed_limit_mps: float) -> int | None:
    """Convert telemetry `speed_limit_mps` to clean integer km/h, or None when invalid/unknown.

    Rejects non-finite values, <= 0.5 m/s (0 / -1 / unknown), and implausible values (> 250 km/h).
    Removes float32 representation noise (e.g. 13.88889 * 3.6 = 50.000004 -> 50).
    """
    if not isinstance(speed_limit_mps, (int, float)) or not math.isfinite(speed_limit_mps):
        return None
    if speed_limit_mps <= 0.5:
        return None
    kmh = float(speed_limit_mps) * 3.6
    if kmh < 5.0 or kmh > 250.0:
        return None
    return int(round(kmh))


def compute_ahead_trigger_distance_m(speed_mps: float) -> float:
    """Dynamic advance notice distance: clamp(speed_mps * 12, 100, 300) meters."""
    return max(100.0, min(300.0, max(0.0, float(speed_mps)) * 12.0))


class SpeedAssistController:
    """Single-timestamp-snapshot controller for road speed limit notice and silent overspeed visual."""

    AHEAD_CONFIRM_SEC = 0.5
    OVERSPEED_CONFIRM_SEC = 1.0
    OVERSPEED_RECOVER_SEC = 2.0
    BASELINE_CONFIRM_FRAMES = 2
    LONG_OFFLINE_RESET_SEC = 15.0
    GAP_MAX_CONTINUOUS_SEC = 12.0
    AHEAD_ENTRY_MATCH_WINDOW_SEC = 15.0
    MIN_AHEAD_SPEED_KMH = 5.0
    APPROACH_LEAVE_RESET_M = 80.0

    def __init__(self, config: AppConfig, *, map_index: MapIndex | None = None) -> None:
        self.cfg = config
        self.map_index = map_index

        # Current limit state
        self._baseline_established: bool = False
        self._baseline_cand_kmh: int | None = None
        self._baseline_cand_count: int = 0
        self._current_valid_kmh: int | None = None
        self._last_valid_kmh: int | None = None
        self._last_valid_mono: float | None = None
        self._gap_start_mono: float | None = None
        self._last_frame_mono: float | None = None
        self._offline_start_mono: float | None = None

        # Road limit short-display state
        self._road_display_limit_kmh: int | None = None
        self._road_display_remaining_sec: float = 0.0
        self._road_display_kind: str = "none"

        # Ahead preview & per-approach dedup state
        self._approach_seq: int = 0
        self._active_zone_key: str = ""
        self._active_approach_id: str = ""
        self._active_ahead_limit_kmh: int | None = None
        self._active_ahead_confirm_sec: float = 0.0
        self._active_ahead_first_dist_m: float | None = None
        self._active_ahead_min_dist_m: float | None = None
        self._active_ahead_too_late: bool = False
        self._active_ahead_last_seen_mono: float | None = None
        self._active_ahead_source: str = "none"
        self._active_ahead_model: str = ""
        self._active_ahead_hdg_diff: float | None = None
        self._active_ahead_is_imperial: bool = False
        self._active_ahead_country_id: int = 0

        # Audio lifecycle per approach_id: "idle" | "pending" | "started" | "completed" | "cancelled"
        self._approach_audio_state: dict[str, str] = {}
        self._approach_announced_ok: set[str] = set()
        self._approach_voice_suppressed: set[str] = set()
        self._recent_announced_ahead: tuple[int, str, float] | None = None  # (limit_kmh, approach_id, mono)
        self._recent_suppressed_ahead: tuple[int, str, float] | None = None  # (limit_kmh, approach_id, mono)
        self._last_route_hash: str = ""
        self._pending_entry_voice_approach_id: str = ""

        # Overspeed visual state machine (strictly silent)
        self._os_state: str = "normal"  # normal | confirming | alerting | suppressed_locked
        self._os_confirm_elapsed: float = 0.0
        self._os_alert_remaining: float = 0.0
        self._os_recover_elapsed: float = 0.0
        self._os_limit_kmh: int | None = None

        # Toggle transition tracking (so toggling ON never replays missed road events)
        self._prev_master_enabled: bool = bool(self.cfg.speed_assist_enabled)
        self._prev_road_enabled: bool = bool(self.cfg.road_limit_notice_enabled)
        self._prev_road_voice_enabled: bool = bool(self.cfg.road_limit_voice_enabled)
        self._prev_overspeed_enabled: bool = bool(self.cfg.overspeed_visual_enabled)

    def set_map_index(self, map_index: MapIndex | None) -> None:
        self.map_index = map_index
        if map_index is None or not map_index.has_speed_signs:
            self._clear_ahead_state(keep_recent_announced=False)

    def reset(self, *, clear_all: bool = True) -> None:
        self._baseline_established = False
        self._baseline_cand_kmh = None
        self._baseline_cand_count = 0
        self._current_valid_kmh = None
        self._last_valid_kmh = None
        self._last_valid_mono = None
        self._gap_start_mono = None
        self._offline_start_mono = None
        self._road_display_limit_kmh = None
        self._road_display_remaining_sec = 0.0
        self._road_display_kind = "none"
        self._clear_ahead_state(keep_recent_announced=False)
        self._clear_overspeed_state()
        if clear_all:
            self._approach_audio_state.clear()
            self._approach_announced_ok.clear()
            self._approach_voice_suppressed.clear()
            self._recent_announced_ahead = None
            self._recent_suppressed_ahead = None
            self._last_route_hash = ""
            self._pending_entry_voice_approach_id = ""
            self._last_frame_mono = None

    def _clear_ahead_state(self, *, keep_recent_announced: bool = True) -> None:
        self._active_zone_key = ""
        self._active_approach_id = ""
        self._active_ahead_limit_kmh = None
        self._active_ahead_confirm_sec = 0.0
        self._active_ahead_first_dist_m = None
        self._active_ahead_min_dist_m = None
        self._active_ahead_too_late = False
        self._active_ahead_last_seen_mono = None
        self._active_ahead_source = "none"
        self._active_ahead_model = ""
        self._active_ahead_hdg_diff = None
        if not keep_recent_announced:
            self._recent_announced_ahead = None
            self._recent_suppressed_ahead = None

    def _clear_overspeed_state(self) -> None:
        self._os_state = "normal"
        self._os_confirm_elapsed = 0.0
        self._os_alert_remaining = 0.0
        self._os_recover_elapsed = 0.0
        self._os_limit_kmh = None

    def on_audio_lifecycle(self, approach_id: str, state: str, *, limit_kmh: int | None = None, now_mono: float | None = None) -> None:
        """Record actual audio playback lifecycle (`pending`, `started`, `completed`, `cancelled`).

        ONLY `started` or `completed` marks an approach as successfully announced!
        """
        if not approach_id:
            return
        self._approach_audio_state[approach_id] = state
        if state in ("started", "completed"):
            self._approach_announced_ok.add(approach_id)
            if approach_id.startswith("ahead:") and limit_kmh is not None:
                ts = now_mono if now_mono is not None else (self._last_frame_mono or 0.0)
                self._recent_announced_ahead = (int(limit_kmh), approach_id, ts)
        elif state == "cancelled":
            # Cancelled before play does NOT mark announced_ok
            pass
        # Keep dict bounded
        if len(self._approach_audio_state) > 64:
            for k in list(self._approach_audio_state.keys())[:32]:
                self._approach_audio_state.pop(k, None)
                self._approach_announced_ok.discard(k)

    def has_announced(self, approach_id: str) -> bool:
        return approach_id in self._approach_announced_ok

    def get_audio_state(self, approach_id: str) -> str:
        return self._approach_audio_state.get(approach_id, "idle")

    def _mark_approach_voice_suppressed(
        self,
        approach_id: str,
        *,
        limit_kmh: int | None = None,
        now_mono: float | None = None,
    ) -> None:
        if not approach_id:
            return
        self._approach_voice_suppressed.add(approach_id)
        if approach_id.startswith("ahead:") and limit_kmh is not None:
            ts = now_mono if now_mono is not None else (self._last_frame_mono or 0.0)
            self._recent_suppressed_ahead = (int(limit_kmh), approach_id, ts)
        if len(self._approach_voice_suppressed) > 128:
            # Keep active approach_id and prune excess oldest-arbitrary entries
            keep = {self._active_approach_id} if self._active_approach_id else set()
            self._approach_voice_suppressed = keep

    def notify_voice_disabled(self) -> None:
        """Called immediately on runtime voice-OFF toggle so re-enabling never replays cancelled/historical events."""
        if self._active_approach_id:
            self._mark_approach_voice_suppressed(
                self._active_approach_id,
                limit_kmh=self._active_ahead_limit_kmh,
                now_mono=self._last_frame_mono,
            )
        if self._pending_entry_voice_approach_id:
            self._mark_approach_voice_suppressed(self._pending_entry_voice_approach_id)

    def _handle_toggle_transitions(self, tel: TelemetrySnapshot) -> tuple[bool, bool]:
        """Handle live enable/disable transitions cleanly without replaying missed road events.

        Returns `(cancel_pending_audio, abort_active_audio)`.
        """
        master = bool(self.cfg.speed_assist_enabled)
        road = bool(self.cfg.road_limit_notice_enabled)
        road_voice = bool(self.cfg.road_limit_voice_enabled)
        os_en = bool(self.cfg.overspeed_visual_enabled)

        cancel_audio = False
        abort_active = False

        if self._prev_master_enabled and not master:
            # Master turned OFF: immediately clear display and module audio
            self._road_display_limit_kmh = None
            self._road_display_remaining_sec = 0.0
            self._road_display_kind = "none"
            self._clear_ahead_state(keep_recent_announced=False)
            self._clear_overspeed_state()
            cancel_audio = True
            abort_active = True
        elif not self._prev_master_enabled and master:
            # Master turned ON: re-sync current baseline silently so missed transitions are NEVER replayed
            cur_lim = sanitize_speed_limit_kmh(tel.speed_limit_mps) if tel.is_valid_driving_data else None
            self._baseline_established = cur_lim is not None
            self._current_valid_kmh = cur_lim
            self._last_valid_kmh = cur_lim
            self._road_display_limit_kmh = None
            self._road_display_remaining_sec = 0.0
            self._clear_ahead_state(keep_recent_announced=False)
            self._clear_overspeed_state()

        if self._prev_road_enabled and not road:
            # Road notice turned OFF: clear road prompts & pending speed-limit audio immediately
            self.notify_voice_disabled()
            self._road_display_limit_kmh = None
            self._road_display_remaining_sec = 0.0
            self._road_display_kind = "none"
            self._clear_ahead_state(keep_recent_announced=False)
            cancel_audio = True
            abort_active = True
        elif not self._prev_road_enabled and road and master:
            # Road notice turned ON: sync baseline silently without replaying missed drops
            cur_lim = sanitize_speed_limit_kmh(tel.speed_limit_mps) if tel.is_valid_driving_data else None
            if cur_lim is not None:
                self._baseline_established = True
                self._current_valid_kmh = cur_lim
                self._last_valid_kmh = cur_lim

        if self._prev_road_voice_enabled and not road_voice:
            # Road voice turned OFF: keep ALL visuals intact; only cancel speed-limit audio & suppress active event
            self.notify_voice_disabled()
            cancel_audio = True
            abort_active = True
        elif not self._prev_road_voice_enabled and road_voice and master and road:
            # Road voice turned ON: do NOT replay any already-confirmed/active historical event
            if self._active_approach_id and self._active_ahead_confirm_sec + 1e-6 >= self.AHEAD_CONFIRM_SEC:
                self._mark_approach_voice_suppressed(
                    self._active_approach_id,
                    limit_kmh=self._active_ahead_limit_kmh,
                    now_mono=self._last_frame_mono,
                )

        if self._prev_overspeed_enabled and not os_en:
            self._clear_overspeed_state()

        self._prev_master_enabled = master
        self._prev_road_enabled = road
        self._prev_road_voice_enabled = road_voice
        self._prev_overspeed_enabled = os_en
        return (cancel_audio, abort_active)

    def step(
        self,
        now_mono: float,
        tel: TelemetrySnapshot,
        route: RouteSnapshot,
        *,
        ahead_override: list[SpeedLimitProjection] | None = None,
        voice_available_fn: Callable[[str, int], bool] | None = None,
        degradation_arbiter: Any = None,
    ) -> SpeedAssistSnapshot:
        """Advance speed limit assist by one frame using a single timestamp snapshot."""
        cancel_from_toggle, abort_from_toggle = self._handle_toggle_transitions(tel)

        master = bool(self.cfg.speed_assist_enabled)
        road_en = bool(master and self.cfg.road_limit_notice_enabled)
        road_voice_en = bool(road_en and self.cfg.road_limit_voice_enabled)
        os_en = bool(master and self.cfg.overspeed_visual_enabled)
        has_ahead_cap = bool(
            (self.map_index is not None and self.map_index.has_speed_signs) or (ahead_override is not None)
        )

        # Compute elapsed dt safely
        dt = 0.0
        if self._last_frame_mono is not None:
            raw_dt = now_mono - self._last_frame_mono
            if 0.0 < raw_dt <= 2.0:
                dt = raw_dt
        self._last_frame_mono = now_mono

        snap = SpeedAssistSnapshot(
            enabled=master,
            road_notice_enabled=road_en,
            road_voice_enabled=road_voice_en,
            overspeed_enabled=os_en,
            raw_speed_limit_mps=round(float(tel.speed_limit_mps), 4) if math.isfinite(tel.speed_limit_mps) else 0.0,
            ahead_available_capability=has_ahead_cap,
            cancel_pending_audio=cancel_from_toggle,
            cancel_abort_active=abort_from_toggle,
        )

        # 1. Master switch OFF or both sub-features OFF -> completely silent & stop ahead queries
        if not master or (not road_en and not os_en):
            snap.suppress_reason = "master_disabled" if not master else "both_subfeatures_disabled"
            return snap

        # 2. Telemetry health, teleport/reload, pause, offline handling
        if tel.teleport_or_reload:
            self.reset(clear_all=True)
            snap.cancel_pending_audio = True
            snap.cancel_abort_active = True
            snap.suppress_reason = "teleport_or_reload"
            return snap

        if tel.status in (ChannelStatus.OFFLINE, ChannelStatus.STALE, ChannelStatus.DATA_INVALID, ChannelStatus.UNINITIALIZED_ZERO, ChannelStatus.SIZE_MISMATCH):
            if self._offline_start_mono is None:
                self._offline_start_mono = now_mono
            if (now_mono - self._offline_start_mono) >= self.LONG_OFFLINE_RESET_SEC:
                self.reset(clear_all=True)
            else:
                # Clear visible untrusted prompts during transient disconnect without unlocking overspeed silence
                self._clear_ahead_state(keep_recent_announced=True)
                self._road_display_remaining_sec = 0.0
            snap.cancel_pending_audio = True
            snap.cancel_abort_active = True
            snap.suppress_reason = f"telemetry_{tel.status.value}"
            return snap

        self._offline_start_mono = None

        if tel.paused or not tel.sdk_active or not tel.heartbeat_alive:
            # Freeze effective driving timers during pause; cancel pending unplayed road audio
            snap.overspeed_state = self._os_state
            snap.current_limit_kmh = self._current_valid_kmh
            snap.last_valid_limit_kmh = self._last_valid_kmh
            snap.cancel_pending_audio = True
            snap.cancel_abort_active = True
            snap.suppress_reason = "paused" if tel.paused else "telemetry_not_driving"
            return snap

        # Effective driving dt (only advances when unpaused & valid driving data)
        dt_drive = dt

        # Detect route reroute -> cancel stale ahead preview & unplayed ahead audio
        if route.rerouted or (route.route_hash and self._last_route_hash and route.route_hash != self._last_route_hash):
            if self._active_ahead_limit_kmh is not None:
                snap.cancel_pending_audio = True
                snap.cancel_abort_active = True
            self._clear_ahead_state(keep_recent_announced=False)
        if route.route_hash:
            self._last_route_hash = route.route_hash

        # 3. Current speed limit sanitization & transition detection
        cur_lim = sanitize_speed_limit_kmh(tel.speed_limit_mps)
        real_limit_changed = False
        prev_effective_lim = self._last_valid_kmh

        if cur_lim is None:
            # Transient missing / 0 / -1: hide untrusted numbers, pause new alerts, preserve last_valid & overspeed lock!
            if self._gap_start_mono is None:
                self._gap_start_mono = now_mono
            self._current_valid_kmh = None
            snap.current_limit_kmh = None
            snap.current_limit_trusted = False
            snap.last_valid_limit_kmh = self._last_valid_kmh
            snap.current_limit_source = "missing_gap"
            self._road_display_remaining_sec = 0.0
            self._road_display_limit_kmh = None
            # If missing for too long, reset baseline on next recovery
            if (now_mono - self._gap_start_mono) >= self.LONG_OFFLINE_RESET_SEC:
                self._baseline_established = False
                self._last_valid_kmh = None
                self._clear_overspeed_state()
                self._clear_ahead_state(keep_recent_announced=False)
            snap.overspeed_state = self._os_state
            snap.road_event_kind = "gap_hold"
            snap.road_event_reason = "speed_limit_missing_unknown"
            snap.suppress_reason = "current_limit_unknown"
            return snap

        # Valid positive speed limit present
        gap_dur = (now_mono - self._gap_start_mono) if self._gap_start_mono is not None else 0.0
        self._gap_start_mono = None
        self._current_valid_kmh = cur_lim
        self._last_valid_mono = now_mono

        if not self._baseline_established:
            # First stable value establishes baseline (never speaks!)
            if self._baseline_cand_kmh == cur_lim:
                self._baseline_cand_count += 1
            else:
                self._baseline_cand_kmh = cur_lim
                self._baseline_cand_count = 1
            if self._baseline_cand_count >= self.BASELINE_CONFIRM_FRAMES or dt_drive == 0.0:
                self._baseline_established = True
                self._last_valid_kmh = cur_lim
                snap.current_limit_source = "baseline"
                if road_en:
                    self._road_display_limit_kmh = cur_lim
                    self._road_display_remaining_sec = float(self.cfg.road_limit_display_sec)
                    self._road_display_kind = "baseline_show"
                    snap.road_event_kind = "baseline_show"
                    snap.road_event_reason = "initial_baseline_silent_display"
        else:
            snap.current_limit_source = "telemetry"
            if prev_effective_lim is not None and cur_lim != prev_effective_lim:
                if gap_dur <= self.GAP_MAX_CONTINUOUS_SEC:
                    real_limit_changed = True
                else:
                    # Recovered after long gap -> re-baseline silently
                    self._last_valid_kmh = cur_lim
                    snap.current_limit_source = "baseline"
            elif prev_effective_lim is not None and cur_lim == prev_effective_lim and gap_dur > 0.0:
                # Recovered same limit after transient gap (e.g. 50 -> 0 -> 50): NOT a new segment!
                snap.road_event_reason = "gap_recovered_same_limit"

        if real_limit_changed and prev_effective_lim is not None:
            self._last_valid_kmh = cur_lim
            # Check if we just entered the limit we had previously announced ahead
            matched_announced_ahead = False
            if self._recent_announced_ahead is not None:
                ann_lim, ann_aid, ann_ts = self._recent_announced_ahead
                if ann_lim == cur_lim and (now_mono - ann_ts) <= self.AHEAD_ENTRY_MATCH_WINDOW_SEC:
                    matched_announced_ahead = True
            # Also check currently tracked active approach if its audio already started/completed
            if (
                not matched_announced_ahead
                and self._active_ahead_limit_kmh == cur_lim
                and self._active_approach_id
                and self.has_announced(self._active_approach_id)
            ):
                matched_announced_ahead = True

            # Check if this exact drop had its ahead preview already shown silently (voice muted / cancelled)
            matched_suppressed_ahead = False
            if self._recent_suppressed_ahead is not None:
                sup_lim, sup_aid, sup_ts = self._recent_suppressed_ahead
                if sup_lim == cur_lim and (now_mono - sup_ts) <= self.AHEAD_ENTRY_MATCH_WINDOW_SEC:
                    matched_suppressed_ahead = True
            if (
                not matched_suppressed_ahead
                and self._active_ahead_limit_kmh == cur_lim
                and self._active_approach_id
                and self._active_approach_id in self._approach_voice_suppressed
            ):
                matched_suppressed_ahead = True

            # Clear old ahead preview if it was targeting this zone or is no longer lower than cur_lim
            if self._active_ahead_limit_kmh is not None and (
                self._active_ahead_limit_kmh >= cur_lim or matched_announced_ahead or matched_suppressed_ahead
            ):
                # Cancel any stale unplayed ahead audio (do NOT abort if it was the matching one already playing)
                if not matched_announced_ahead:
                    snap.cancel_pending_audio = True
                    snap.cancel_abort_active = True
                self._clear_ahead_state(keep_recent_announced=False)

            if road_en:
                self._road_display_limit_kmh = cur_lim
                self._road_display_remaining_sec = float(self.cfg.road_limit_display_sec)
                if cur_lim < prev_effective_lim:
                    self._road_display_kind = "entry_drop"
                    snap.road_event_kind = "entry_drop"
                    if matched_announced_ahead:
                        snap.road_event_reason = "entry_drop_already_announced_ahead"
                    elif matched_suppressed_ahead:
                        snap.road_event_reason = "entry_drop_ahead_already_shown_silent"
                    elif not road_voice_en:
                        snap.road_event_reason = "entry_drop_voice_muted"
                    else:
                        snap.road_event_reason = "entry_drop_unannounced_speak_current"
                        self._approach_seq += 1
                        entry_aid = f"entry:{self._approach_seq}:{cur_lim}"
                        self._pending_entry_voice_approach_id = entry_aid
                        snap.should_speak = True
                        snap.voice_event = "speed_limit_current"
                        snap.voice_limit_kmh = cur_lim
                        snap.voice_approach_id = entry_aid
                        snap.cancel_conflicting_greenwave = True
                else:
                    # Speed limit raised (e.g. 60 -> 80): short display only, zero voice!
                    self._road_display_kind = "entry_raise"
                    snap.road_event_kind = "entry_raise"
                    snap.road_event_reason = "limit_raised_silent_display"

            # Re-evaluate overspeed state on real limit change without spamming if already overspeeding
            if os_en:
                self._on_real_limit_changed_overspeed(cur_lim, abs(tel.speed_kmh))

        elif self._baseline_established and self._last_valid_kmh is None:
            self._last_valid_kmh = cur_lim

        # Advance road short-display countdown (driving time)
        if self._road_display_remaining_sec > 0.0 and not real_limit_changed:
            self._road_display_remaining_sec = max(0.0, self._road_display_remaining_sec - dt_drive)
            if self._road_display_remaining_sec <= 0.0:
                self._road_display_limit_kmh = None
                self._road_display_kind = "none"

        snap.current_limit_kmh = cur_lim
        snap.current_limit_trusted = True
        snap.last_valid_limit_kmh = self._last_valid_kmh

        # 4. Ahead lower speed limit tracking (ONLY when road_en is True!)
        if road_en and self._baseline_established:
            self._step_ahead_preview(
                now_mono,
                dt_drive,
                tel,
                route,
                cur_lim,
                snap,
                road_voice_en=road_voice_en,
                ahead_override=ahead_override,
                degradation_arbiter=degradation_arbiter,
            )
        else:
            if self._active_ahead_limit_kmh is not None:
                self._clear_ahead_state(keep_recent_announced=False)

        # 5. Overspeed visual state machine (strictly uses CURRENT confirmed limit, NEVER ahead limit!)
        if os_en and self._baseline_established:
            self._step_overspeed(dt_drive, abs(tel.speed_kmh), cur_lim, snap)
        else:
            snap.overspeed_state = "normal"
            snap.overspeed_visual_active = False

        # 6. Unified HUD arbitration (single component in top-right; zero duplicate signs!)
        self._arbitrate_hud(cur_lim, snap)

        # Record road display metadata
        snap.road_display_active = self._road_display_remaining_sec > 0.0 and self._road_display_limit_kmh is not None
        snap.road_display_remaining_sec = round(self._road_display_remaining_sec, 2)
        if snap.voice_approach_id:
            snap.voice_audio_state = self.get_audio_state(snap.voice_approach_id)
        elif self._active_approach_id:
            snap.voice_audio_state = self.get_audio_state(self._active_approach_id)

        return snap

    def _step_ahead_preview(
        self,
        now_mono: float,
        dt_drive: float,
        tel: TelemetrySnapshot,
        route: RouteSnapshot,
        cur_lim: int,
        snap: SpeedAssistSnapshot,
        *,
        road_voice_en: bool = True,
        ahead_override: list[SpeedLimitProjection] | None = None,
        degradation_arbiter: Any = None,
    ) -> None:
        spd_mps = max(0.0, float(tel.speed_mps))
        spd_kmh = abs(float(tel.speed_kmh))
        trigger_dist_m = compute_ahead_trigger_distance_m(spd_mps)
        snap.ahead_trigger_distance_m = round(trigger_dist_m, 1)

        # Do not initiate/keep ahead preview while stopped, reversing, or off-route
        if tel.is_reversing or spd_kmh < self.MIN_AHEAD_SPEED_KMH:
            if self._active_ahead_limit_kmh is not None:
                # Hide stalled preview while stopped; retain approach_id announced status so resuming doesn't double-speak!
                snap.ahead_active = False
                snap.road_event_reason = "stopped_or_reversing_hide_ahead"
                snap.cancel_pending_audio = True
                snap.cancel_abort_active = False
            return

        def _degrade_ahead_edge(deg_edge: bool, reason: str) -> None:
            # Cancel speed_assist audio ONLY on the transition edge when an AHEAD clip was actually pending/active,
            # NEVER interrupting an unrelated SDK `speed_limit_current` entry-drop cue and NEVER spamming per frame!
            if deg_edge and self._active_ahead_limit_kmh is not None:
                aid = self._active_approach_id
                if aid and self.get_audio_state(aid) in ("pending", "started"):
                    snap.cancel_pending_audio = True
                    snap.cancel_abort_active = False
            if self._active_ahead_limit_kmh is not None:
                self._clear_ahead_state(keep_recent_announced=False)
            snap.ahead_available_capability = False
            snap.ahead_source = "unavailable"
            snap.road_event_reason = f"degraded:{reason}" if reason else "degraded_ahead"

        candidates: list[SpeedLimitProjection] = []
        if ahead_override is not None:
            candidates = list(ahead_override)
            snap.ahead_available_capability = True
        elif (
            degradation_arbiter is not None
            and degradation_arbiter.is_globally_degraded
            and route.status == ChannelStatus.ONLINE
            and len(route.nodes) >= 2
        ):
            rsn = degradation_arbiter.global_block_reason or "degraded_pure_sdk"
            _deg, deg_edge, _rec = degradation_arbiter.evaluate_speed_ahead_blocked(rsn)
            _degrade_ahead_edge(deg_edge, rsn)
            return
        elif self.map_index is not None and self.map_index.has_speed_signs and route.status == ChannelStatus.ONLINE and len(route.nodes) >= 2:
            fx, fz = heading_turns_to_forward_xz(tel.heading_turns)
            diag = self.map_index.project_ahead_speed_limits(
                route.nodes,
                tel.world_x,
                tel.world_y,
                tel.world_z,
                fx,
                fz,
                route_hash=route.route_hash,
                max_distance_m=max(360.0, trigger_dist_m + 60.0),
            )
            snap.ahead_available_capability = diag.speed_signs_available
            if degradation_arbiter is not None:
                deg_sp, deg_edge, rec_edge, deg_rsn = degradation_arbiter.evaluate_speed_ahead(diag)
                if rec_edge:
                    self._clear_ahead_state(keep_recent_announced=False)
                if deg_sp:
                    _degrade_ahead_edge(deg_edge, deg_rsn or diag.discard_reason)
                    return
            if not diag.on_route:
                if self._active_ahead_limit_kmh is not None:
                    aid = self._active_approach_id
                    if aid and self.get_audio_state(aid) in ("pending", "started"):
                        snap.cancel_pending_audio = True
                        snap.cancel_abort_active = True
                    self._clear_ahead_state(keep_recent_announced=False)
                snap.ahead_source = "none"
                snap.road_event_reason = diag.discard_reason or "off_route"
                return
            candidates = diag.candidates
        else:
            if self._active_ahead_limit_kmh is not None:
                self._clear_ahead_state(keep_recent_announced=False)
            snap.ahead_source = "unavailable" if not snap.ahead_available_capability else "none"
            return

        # Filter ONLY strictly lower limits ahead (handle nearest first!)
        lower_cands = [c for c in candidates if 0 < c.limit_kmh < cur_lim]
        if not lower_cands:
            if self._active_ahead_limit_kmh is not None:
                # Target disappeared (passed or branch changed)
                if self._active_ahead_last_seen_mono is None or (now_mono - self._active_ahead_last_seen_mono) > 0.6:
                    # Keep recent_announced_ahead so imminent entry matches without double-speaking
                    self._clear_ahead_state(keep_recent_announced=True)
            return

        nearest = lower_cands[0]
        snap.ahead_source = nearest.source
        snap.ahead_model_token = nearest.model_token
        snap.ahead_heading_diff_deg = nearest.heading_diff_deg
        snap.is_imperial_road = nearest.is_imperial
        snap.country_id = nearest.country_id

        # Check if within dynamic trigger distance
        if nearest.distance_along_route_m > trigger_dist_m:
            # If we had a previous approach to this zone and drove away (> 80m further), reset approach
            if (
                self._active_zone_key == nearest.zone_key
                and self._active_ahead_min_dist_m is not None
                and (nearest.distance_along_route_m - self._active_ahead_min_dist_m) > self.APPROACH_LEAVE_RESET_M
            ):
                self._clear_ahead_state(keep_recent_announced=False)
            return

        # Detect new zone or new approach process (e.g. drove away and looped back)
        is_same_approach = (
            self._active_zone_key == nearest.zone_key
            and self._active_ahead_limit_kmh == nearest.limit_kmh
            and (
                self._active_ahead_min_dist_m is None
                or (nearest.distance_along_route_m - self._active_ahead_min_dist_m) <= self.APPROACH_LEAVE_RESET_M
            )
        )

        if not is_same_approach:
            # Start a fresh approach process
            self._approach_seq += 1
            self._active_zone_key = nearest.zone_key
            self._active_approach_id = f"ahead:{self._approach_seq}:{nearest.zone_key}"
            self._active_ahead_limit_kmh = nearest.limit_kmh
            self._active_ahead_confirm_sec = dt_drive
            self._active_ahead_first_dist_m = nearest.distance_along_route_m
            self._active_ahead_min_dist_m = nearest.distance_along_route_m
            self._active_ahead_last_seen_mono = now_mono
            self._active_ahead_source = nearest.source
            self._active_ahead_model = nearest.model_token
            self._active_ahead_hdg_diff = nearest.heading_diff_deg
            self._active_ahead_is_imperial = nearest.is_imperial
            self._active_ahead_country_id = nearest.country_id

            # Skip ahead preview if first credible recognition is already too close to the zone
            too_late_m = max(25.0, spd_mps * 1.8)
            self._active_ahead_too_late = nearest.distance_along_route_m < too_late_m
        else:
            self._active_ahead_confirm_sec += dt_drive
            self._active_ahead_last_seen_mono = now_mono
            if self._active_ahead_min_dist_m is None or nearest.distance_along_route_m < self._active_ahead_min_dist_m:
                self._active_ahead_min_dist_m = nearest.distance_along_route_m

        if self._active_ahead_too_late:
            snap.road_event_reason = "ahead_skipped_too_late_wait_entry"
            return

        snap.ahead_zone_key = self._active_zone_key
        snap.ahead_approach_id = self._active_approach_id
        snap.ahead_limit_kmh = nearest.limit_kmh
        snap.ahead_distance_m = round(nearest.distance_along_route_m, 1)

        if self._active_ahead_confirm_sec + 1e-6 < self.AHEAD_CONFIRM_SEC:
            snap.ahead_confirmed = False
            snap.road_event_reason = "ahead_confirming"
            return

        # Confirmed ahead drop!
        snap.ahead_confirmed = True
        snap.ahead_active = True
        snap.road_event_kind = "ahead_drop"

        # Speak ONCE per approach process (only when road voice enabled & not already announced/suppressed/pending)
        cur_audio_st = self.get_audio_state(self._active_approach_id)
        if not road_voice_en:
            self._mark_approach_voice_suppressed(
                self._active_approach_id,
                limit_kmh=nearest.limit_kmh,
                now_mono=now_mono,
            )
            snap.road_event_reason = "ahead_drop_voice_muted"
        elif (
            not self.has_announced(self._active_approach_id)
            and self._active_approach_id not in self._approach_voice_suppressed
            and cur_audio_st != "pending"
        ):
            snap.should_speak = True
            snap.voice_event = "speed_limit_ahead"
            snap.voice_limit_kmh = nearest.limit_kmh
            snap.voice_approach_id = self._active_approach_id
            snap.cancel_conflicting_greenwave = True
            snap.road_event_reason = "ahead_drop_confirmed_speak"
        else:
            snap.road_event_reason = "ahead_drop_tracking_distance"

    def _on_real_limit_changed_overspeed(self, new_limit_kmh: int, speed_kmh: float) -> None:
        """Re-evaluate overspeed state on real speed limit change without spamming on road slices."""
        tol = float(self.cfg.overspeed_tolerance_kmh)
        new_thresh = float(new_limit_kmh) + tol
        still_over = speed_kmh > (new_thresh + 1e-6)
        self._os_limit_kmh = new_limit_kmh

        if self._os_state in ("alerting", "suppressed_locked"):
            if still_over:
                # Continuous overspeed across limit change: do NOT re-popup or extend timer!
                self._os_recover_elapsed = 0.0
            else:
                # Dropped into tolerance or below limit -> end active alert early, wait for normal recovery
                if self._os_state == "alerting":
                    self._os_state = "suppressed_locked"
                    self._os_alert_remaining = 0.0
        elif self._os_state == "confirming":
            if not still_over:
                self._os_state = "normal"
                self._os_confirm_elapsed = 0.0

    def _step_overspeed(
        self,
        dt_drive: float,
        speed_kmh: float,
        cur_lim: int,
        snap: SpeedAssistSnapshot,
    ) -> None:
        tol = float(self.cfg.overspeed_tolerance_kmh)
        thresh = float(cur_lim) + tol
        self._os_limit_kmh = cur_lim
        snap.overspeed_threshold_kmh = round(thresh, 1)

        is_strictly_over = speed_kmh > (thresh + 1e-6)
        is_at_or_below_limit = speed_kmh <= (float(cur_lim) + 1e-6)

        if self._os_state == "normal":
            self._os_recover_elapsed = 0.0
            if is_strictly_over:
                self._os_state = "confirming"
                self._os_confirm_elapsed = dt_drive
                snap.overspeed_reason = "over_threshold_confirming"
                if self._os_confirm_elapsed + 1e-6 >= self.OVERSPEED_CONFIRM_SEC:
                    self._os_state = "alerting"
                    self._os_alert_remaining = float(self.cfg.overspeed_display_sec)
                    snap.overspeed_reason = "overspeed_alert_started"
            else:
                self._os_confirm_elapsed = 0.0
                snap.overspeed_reason = "normal"

        elif self._os_state == "confirming":
            if not is_strictly_over:
                self._os_state = "normal"
                self._os_confirm_elapsed = 0.0
                snap.overspeed_reason = "confirm_cancelled_back_within_tolerance"
            else:
                self._os_confirm_elapsed += dt_drive
                if self._os_confirm_elapsed + 1e-6 >= self.OVERSPEED_CONFIRM_SEC:
                    self._os_state = "alerting"
                    self._os_alert_remaining = float(self.cfg.overspeed_display_sec)
                    snap.overspeed_reason = "overspeed_alert_started"
                else:
                    snap.overspeed_reason = "over_threshold_confirming"

        elif self._os_state == "alerting":
            if not is_strictly_over:
                # Dropped back within tolerance -> fade out early, STILL require stable <= limit for 2s to re-arm!
                self._os_state = "suppressed_locked"
                self._os_alert_remaining = 0.0
                self._os_recover_elapsed = dt_drive if is_at_or_below_limit else 0.0
                snap.overspeed_reason = "early_fade_within_tolerance"
            else:
                self._os_alert_remaining = max(0.0, self._os_alert_remaining - dt_drive)
                if self._os_alert_remaining <= 1e-6:
                    self._os_state = "suppressed_locked"
                    self._os_alert_remaining = 0.0
                    self._os_recover_elapsed = 0.0
                    snap.overspeed_reason = "overspeed_display_expired_locked_silent"
                else:
                    snap.overspeed_reason = "overspeed_alerting"

        elif self._os_state == "suppressed_locked":
            if is_at_or_below_limit:
                self._os_recover_elapsed += dt_drive
                if self._os_recover_elapsed + 1e-6 >= self.OVERSPEED_RECOVER_SEC:
                    self._os_state = "normal"
                    self._os_recover_elapsed = 0.0
                    self._os_confirm_elapsed = 0.0
                    snap.overspeed_reason = "recovered_normal_rearmed"
                else:
                    snap.overspeed_reason = "recovering_below_limit"
            else:
                # Fluctuating in (limit, threshold] or > threshold: stay locked, NEVER re-popup!
                self._os_recover_elapsed = 0.0
                snap.overspeed_reason = "suppressed_locked_same_event"

        snap.overspeed_state = self._os_state
        snap.overspeed_visual_active = self._os_state == "alerting" and self._os_alert_remaining > 0.0
        snap.overspeed_display_remaining_sec = round(self._os_alert_remaining, 2)
        snap.overspeed_confirm_elapsed_sec = round(self._os_confirm_elapsed, 2)
        snap.overspeed_recover_elapsed_sec = round(self._os_recover_elapsed, 2)

    def _arbitrate_hud(self, cur_lim: int, snap: SpeedAssistSnapshot) -> None:
        """Arbitrate unified top-right speed sign HUD (Section 5.2 & 6.2)."""
        ahead_on = bool(snap.road_notice_enabled and snap.ahead_active and snap.ahead_limit_kmh is not None)
        overspeed_on = bool(snap.overspeed_enabled and snap.overspeed_visual_active)
        road_entry_on = bool(
            snap.road_notice_enabled
            and self._road_display_remaining_sec > 0.0
            and self._road_display_limit_kmh is not None
        )

        # Case 1: Ahead drop preview active (reuses left current sign if overspeed is also active — NEVER 3 signs!)
        if ahead_on:
            snap.hud_mode = "ahead"
            snap.hud_primary_limit_kmh = cur_lim
            snap.hud_ahead_limit_kmh = snap.ahead_limit_kmh
            snap.hud_ahead_distance_m = snap.ahead_distance_m
            snap.hud_overspeed_emphasis = overspeed_on
            return

        # Case 2: Overspeed visual active (if road entry card was also showing same limit, seamlessly transition
        # in-place into overspeed timer without stacking two cards or chaining 5s + 8s!)
        if overspeed_on:
            if road_entry_on and self._road_display_limit_kmh == cur_lim:
                # Consume overlapping road entry timer so it doesn't extend after overspeed expires
                self._road_display_remaining_sec = 0.0
                self._road_display_limit_kmh = None
            snap.hud_mode = "overspeed"
            snap.hud_primary_limit_kmh = cur_lim
            snap.hud_ahead_limit_kmh = None
            snap.hud_ahead_distance_m = None
            snap.hud_overspeed_emphasis = True
            return

        # Case 3: Road entry / baseline / raise short display (ONLY when road_notice_enabled!)
        if road_entry_on:
            snap.hud_mode = "current"
            snap.hud_primary_limit_kmh = self._road_display_limit_kmh
            snap.hud_ahead_limit_kmh = None
            snap.hud_ahead_distance_m = None
            snap.hud_overspeed_emphasis = False
            return

        # Case 4: Nothing active -> completely hidden
        snap.hud_mode = "hidden"
        snap.hud_primary_limit_kmh = None
        snap.hud_ahead_limit_kmh = None
        snap.hud_ahead_distance_m = None
        snap.hud_overspeed_emphasis = False
