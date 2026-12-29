"""Green-light early announcement state machine (Section 5.3).

Guarantees:
- Stop threshold uses abs(speed_kmh) < stop_speed_kmh (1.0 km/h) held for >= stop_hold_sec (1.5 s).
- Reverse gear or reverse light never triggers.
- Trigger occurs strictly on crossing from > trigger_threshold to <= trigger_threshold
  (never float equality), compensated by audio_latency_sec (e.g. 5.12s for 5.0s target).
- Late stop: if first becoming stopped when eta <= trigger_threshold, only allows catch-up
  in [late_stop_min_sec, trigger_threshold]; otherwise marks `late_stop` and skips cycle.
- Jump guard: if eta jumps from > jump_skip_upper_sec straight to < late_stop_min_sec (e.g. 6->2s), skips.
- Cycle deduplication key: (session_id, group_id, red_cycle_id).
  - RED -> ORANGE_TO_GREEN does NOT reset dedup.
  - Pause/resume, brief dropouts, creeping forward (< exit_speed_kmh) do NOT reset dedup.
  - Only observing actual GREEN(8) followed by a new RED(2) increments red_cycle_id.
- Exit: speed >= stop_speed_kmh immediately blocks new triggers; >= exit_speed_kmh releases stop lock.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import AppConfig
from .models import (
    AnnounceDecision,
    TargetMatchResult,
    TelemetrySnapshot,
    TimingEstimate,
    TrafficLightState,
)


@dataclass
class _GroupCycleState:
    cycle_id: int = 1
    saw_green_since_red: bool = False
    in_red_family: bool = False
    last_eta: float | None = None
    last_eta_mono: float | None = None


class AnnouncementStateMachine:
    """Deterministic, zero-duplicate announcement controller."""

    def __init__(self, config: AppConfig, session_id: str) -> None:
        self.cfg = config
        self.session_id = session_id

        self._stop_start_mono: float | None = None
        self._is_stopped_locked: bool = False
        self._just_entered_stopped: bool = False
        self._stopped_group_id: str | None = None
        self._reverse_gear_since_mono: float | None = None

        self._group_cycles: dict[str, _GroupCycleState] = {}
        self._handled_cycle_keys: set[str] = set()  # Announced OR late_stop/jump skipped

    @property
    def is_stopped_locked(self) -> bool:
        return self._is_stopped_locked

    def reset_transient(self, *, clear_dedup: bool = False) -> None:
        self._stop_start_mono = None
        self._is_stopped_locked = False
        self._just_entered_stopped = False
        self._stopped_group_id = None
        self._reverse_gear_since_mono = None
        for g in self._group_cycles.values():
            g.last_eta = None
            g.last_eta_mono = None
        if clear_dedup:
            self._group_cycles.clear()
            self._handled_cycle_keys.clear()

    def _update_group_cycle(self, group_id: str, state: int) -> str:
        """Advance cycle counter ONLY after observing GREEN followed by a new RED."""
        gc = self._group_cycles.get(group_id)
        if gc is None:
            gc = _GroupCycleState(
                cycle_id=1,
                saw_green_since_red=(state == TrafficLightState.GREEN),
                in_red_family=(state in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN)),
            )
            self._group_cycles[group_id] = gc
        else:
            if state == TrafficLightState.GREEN:
                gc.saw_green_since_red = True
                gc.in_red_family = False
            elif state in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN):
                if gc.saw_green_since_red and not gc.in_red_family:
                    gc.cycle_id += 1
                    gc.saw_green_since_red = False
                gc.in_red_family = True
            elif state == TrafficLightState.ORANGE_TO_RED:
                # Transitioning from green towards next red
                gc.in_red_family = False

        return f"{self.session_id}:{group_id}:c{gc.cycle_id}"

    def step(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        match: TargetMatchResult,
        timing: TimingEstimate | None,
    ) -> AnnounceDecision:
        # 1. Fault / pause / disconnect / teleport checks -> cancel pending audio & pause stop timer
        if not telemetry.is_valid_driving_data:
            self.reset_transient(clear_dedup=telemetry.teleport_or_reload)
            if telemetry.paused:
                return AnnounceDecision(
                    state_name="MUTED",
                    cancel_pending_audio=True,
                    reason="game_paused",
                    event_tag="paused",
                )
            if telemetry.teleport_or_reload:
                return AnnounceDecision(
                    state_name="MUTED",
                    cancel_pending_audio=True,
                    reason="teleport_or_reload",
                    event_tag="teleport_or_reload",
                )
            return AnnounceDecision(
                state_name="MUTED",
                cancel_pending_audio=True,
                reason=f"telemetry_unhealthy:{telemetry.reason}",
                event_tag="data_unhealthy",
            )

        # 2. Reverse gear / reversing check -> never trigger
        # Ignore a 1-frame (<0.35s) stationary gear=-1 flicker caused by ETS2 Simple Automatic braking to stop;
        # any actual rearward motion (speed_mps < -0.15) or sustained reverse gear (>=0.35s) blocks immediately.
        if telemetry.speed_mps < -0.15:
            self._reverse_gear_since_mono = now_mono
            self._stop_start_mono = None
            self._is_stopped_locked = False
            self._just_entered_stopped = False
            return AnnounceDecision(
                state_name="OBSERVING",
                reason="reversing_motion_blocked",
                event_tag="reversing",
            )
        if telemetry.gear < 0:
            if self._reverse_gear_since_mono is None:
                self._reverse_gear_since_mono = now_mono
            if (now_mono - self._reverse_gear_since_mono) >= 0.35:
                self._stop_start_mono = None
                self._is_stopped_locked = False
                self._just_entered_stopped = False
                return AnnounceDecision(
                    state_name="OBSERVING",
                    reason="reversing_gear_blocked",
                    event_tag="reversing",
                )
        else:
            self._reverse_gear_since_mono = None

        abs_speed = abs(telemetry.speed_kmh)

        # 3. Always update red-cycle tracking if we have a matched group & state (even while moving or voice off)
        cycle_key: str | None = None
        group_state: _GroupCycleState | None = None
        if match.target_group_id is not None and match.target_state is not None and not match.lane_uncertain:
            cycle_key = self._update_group_cycle(match.target_group_id, match.target_state)
            group_state = self._group_cycles[match.target_group_id]

        # 4. Update stop detection & exit hysteresis
        self._just_entered_stopped = False
        if abs_speed < self.cfg.stop_speed_kmh:
            if self._stop_start_mono is None:
                self._stop_start_mono = now_mono
            held_sec = now_mono - self._stop_start_mono
            if not self._is_stopped_locked and held_sec >= self.cfg.stop_hold_sec:
                self._is_stopped_locked = True
                self._just_entered_stopped = True
                self._stopped_group_id = match.target_group_id
        else:
            # Speed >= stop_speed_kmh immediately resets debounce and blocks new triggers!
            self._stop_start_mono = None
            if self._is_stopped_locked and abs_speed >= self.cfg.exit_speed_kmh:
                self._is_stopped_locked = False
                self._stopped_group_id = None
                return AnnounceDecision(
                    state_name="EXITED",
                    cycle_key=cycle_key,
                    reason="speed_exceeded_exit_threshold",
                    event_tag="exited_moving",
                )

        # If currently creeping (stop_speed_kmh <= speed < exit_speed_kmh), hold lock but forbid new announcement
        if abs_speed >= self.cfg.stop_speed_kmh:
            if group_state is not None and timing is not None and timing.timing_trusted and timing.eta_to_green_sec is not None:
                group_state.last_eta = timing.eta_to_green_sec
                group_state.last_eta_mono = now_mono
            return AnnounceDecision(
                state_name="STOPPED_WAITING" if self._is_stopped_locked else "OBSERVING",
                cycle_key=cycle_key,
                eta_to_green_sec=timing.eta_to_green_sec if timing else None,
                reason="vehicle_moving_above_stop_threshold",
            )

        # Not yet held stop long enough
        if not self._is_stopped_locked:
            if group_state is not None and timing is not None and timing.timing_trusted and timing.eta_to_green_sec is not None:
                group_state.last_eta = timing.eta_to_green_sec
                group_state.last_eta_mono = now_mono
            held = 0.0 if self._stop_start_mono is None else (now_mono - self._stop_start_mono)
            return AnnounceDecision(
                state_name="STOPPING_DEBOUNCE",
                cycle_key=cycle_key,
                eta_to_green_sec=timing.eta_to_green_sec if timing else None,
                reason=f"stopping_hold_{held:.2f}s_of_{self.cfg.stop_hold_sec:.2f}s",
            )

        # 5. Stopped and locked: check voice toggle, lane certainty, target presence, and timing trust
        if not self.cfg.voice_enabled:
            return AnnounceDecision(
                state_name="MUTED",
                cancel_pending_audio=True,
                cycle_key=cycle_key,
                eta_to_green_sec=timing.eta_to_green_sec if timing else None,
                reason="voice_disabled_by_user",
                event_tag="voice_disabled",
            )

        if match.lane_uncertain:
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                reason="lane_uncertain_silent",
                event_tag="lane_uncertain",
            )

        if match.target_group_id is None or match.target_state is None or cycle_key is None or group_state is None:
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                reason=f"no_target:{match.reason}",
            )

        if match.target_state == TrafficLightState.GREEN:
            group_state.last_eta = None
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                cycle_key=cycle_key,
                reason="already_green_silent",
                event_tag="already_green",
            )

        if match.target_state not in (TrafficLightState.RED, TrafficLightState.ORANGE_TO_GREEN):
            group_state.last_eta = None
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                cycle_key=cycle_key,
                reason=f"non_red_state_{match.target_state}",
            )

        if timing is None or not timing.timing_trusted or timing.eta_to_green_sec is None:
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                cycle_key=cycle_key,
                eta_to_green_sec=None,
                reason=f"timing_untrusted:{timing.reason if timing else 'none'}",
                event_tag="timing_untrusted",
            )

        eta = timing.eta_to_green_sec
        threshold = self.cfg.trigger_threshold_sec
        prev_eta = group_state.last_eta
        prev_mono = group_state.last_eta_mono

        # Update stored eta at end of evaluation
        def _remember_eta() -> None:
            group_state.last_eta = eta
            group_state.last_eta_mono = now_mono

        # Already announced or explicitly skipped in this red cycle -> never repeat
        if cycle_key in self._handled_cycle_keys:
            _remember_eta()
            return AnnounceDecision(
                state_name="ANNOUNCED",
                cycle_key=cycle_key,
                eta_to_green_sec=eta,
                reason="already_handled_in_this_cycle",
                event_tag="duplicate_blocked",
            )

        # Case A: First frame entering STOPPED_WAITING (late-stop check)
        if self._just_entered_stopped and eta <= threshold:
            if eta >= self.cfg.late_stop_min_sec:
                self._handled_cycle_keys.add(cycle_key)
                _remember_eta()
                return AnnounceDecision(
                    state_name="ANNOUNCED",
                    should_speak=True,
                    cycle_key=cycle_key,
                    eta_to_green_sec=eta,
                    reason=f"late_stop_within_catchup_window_{eta:.2f}s",
                    event_tag="trigger_catchup",
                )
            self._handled_cycle_keys.add(cycle_key)
            _remember_eta()
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                should_speak=False,
                cycle_key=cycle_key,
                eta_to_green_sec=eta,
                reason=f"late_stop_below_{self.cfg.late_stop_min_sec:.2f}s_eta_{eta:.2f}s",
                event_tag="late_stop",
            )

        # Case B: Normal crossing check (prev_eta > threshold and eta <= threshold)
        stale_prev = prev_mono is not None and (now_mono - prev_mono) > 2.5
        if prev_eta is not None and not stale_prev and prev_eta > threshold and eta <= threshold:
            # Guard against large downward jump skipping across the trigger window (e.g. 6.0 -> 2.0)
            if prev_eta >= self.cfg.jump_skip_upper_sec and eta < self.cfg.late_stop_min_sec:
                self._handled_cycle_keys.add(cycle_key)
                _remember_eta()
                return AnnounceDecision(
                    state_name="STOPPED_WAITING",
                    should_speak=False,
                    cycle_key=cycle_key,
                    eta_to_green_sec=eta,
                    reason=f"skipped_threshold_jump_{prev_eta:.2f}s_to_{eta:.2f}s",
                    event_tag="skipped_threshold_jump",
                )

            if eta >= self.cfg.late_stop_min_sec:
                self._handled_cycle_keys.add(cycle_key)
                _remember_eta()
                return AnnounceDecision(
                    state_name="ANNOUNCED",
                    should_speak=True,
                    cycle_key=cycle_key,
                    eta_to_green_sec=eta,
                    reason=f"crossed_threshold_{threshold:.2f}s_at_eta_{eta:.2f}s",
                    event_tag="trigger",
                )

            # Crossed directly below late_stop_min_sec (e.g. large poll gap)
            self._handled_cycle_keys.add(cycle_key)
            _remember_eta()
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                should_speak=False,
                cycle_key=cycle_key,
                eta_to_green_sec=eta,
                reason=f"crossed_too_late_eta_{eta:.2f}s",
                event_tag="skipped_threshold_jump",
            )

        # Case C: Already below late_stop_min_sec without ever crossing cleanly -> mark late_stop
        if eta < self.cfg.late_stop_min_sec:
            self._handled_cycle_keys.add(cycle_key)
            _remember_eta()
            return AnnounceDecision(
                state_name="STOPPED_WAITING",
                should_speak=False,
                cycle_key=cycle_key,
                eta_to_green_sec=eta,
                reason=f"expired_below_window_eta_{eta:.2f}s",
                event_tag="late_stop",
            )

        _remember_eta()
        return AnnounceDecision(
            state_name="STOPPED_WAITING",
            cycle_key=cycle_key,
            eta_to_green_sec=eta,
            reason=f"waiting_eta_{eta:.2f}s_target_{threshold:.2f}s",
        )
