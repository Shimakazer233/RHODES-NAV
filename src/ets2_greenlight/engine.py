"""Core real-time orchestration engine for ETS2 Green-Light Assistant (v1.1).

Wires together:
- Read-only shared memory readers (Telemetry, Semaphores, Route, Camera)
- Local SQLite Map Index + background async MapIndexBuilder with atomic swap
- Lane matcher, Timing estimator (with cycle verification), Announcement state machine
- Independent two-line A/B Preview engine & Green Wave speed advisory controller
- Local VoicePackManager (custom WAV/MP3/ZIP packs + Mandarin number stitching)
- Non-intrusive priority-aware winmm waveOut VoiceAnnouncer
- Compact sanitized JSONL session recorder & optional loopback JSON status endpoint
"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import sqlite3
import threading
import time
from typing import Any, Callable
import uuid
from collections.abc import Iterator

from .audio import (
    PRIORITY_GREENWAVE,
    PRIORITY_NAV_EXIT,
    PRIORITY_SPEED_LIMIT,
    PRIORITY_STOP,
    AudioPlaybackResult,
    VoiceAnnouncer,
)
from .config import AppConfig
from .degradation import DynamicDegradationArbiter
from .driving_events import DrivingEvents, record_event
from .green_wave import GreenWaveController
from .green_wave_logger import GreenWaveDebugLogger
from .highway_exit import HighwayExitController
from .highway_exit_logger import HighwayExitDiagLogger
from .map_builder import DetectedEts2Env, MapBuildStatus, MapIndexBuilder, detect_ets2_environment, sdk_session_key
from .map_cache import CacheBusy, CleanupResult, clear_map_cache, is_local_index
from .map_index import MapIndex
from .matcher import LaneTrafficLightMatcher
from .models import ChannelStatus, EngineFrame, TimingEstimate, TollAdvice
from .toll import TollController
from .preview import IntersectionPreviewEngine
from .readers.camera_reader import CameraReader
from .readers.route_reader import RouteReader
from .readers.semaphore_reader import SemaphoreReader
from .readers.telemetry_reader import TelemetryReader
from .recorder import SessionRecorder
from .speed_assist import SpeedAssistController
from .speed_assist_logger import SpeedAssistDebugLogger
from .state_machine import AnnouncementStateMachine
from .timing import TimingEstimator
from .voice_pack import VoicePackManager


logger = logging.getLogger(__name__)


class CoreEngine:
    """Thread-safe 10 Hz engine consumable by Tk UI, CLI probe, or external dashboard host."""

    def __init__(
        self,
        config: AppConfig,
        *,
        telemetry_reader: TelemetryReader | None = None,
        semaphore_reader: SemaphoreReader | None = None,
        route_reader: RouteReader | None = None,
        camera_reader: CameraReader | None = None,
        map_index: MapIndex | None = None,
        voice_manager: VoicePackManager | None = None,
        announcer: VoiceAnnouncer | None = None,
        dry_run_audio: bool = False,
        enable_recording: bool | None = None,
        auto_detect_env: bool = True,
    ) -> None:
        self.cfg = config
        self.session_id = uuid.uuid4().hex[:8]
        self._lock = threading.RLock()
        self._cache_lock = threading.Lock()

        self.telemetry_reader = telemetry_reader or TelemetryReader(
            heartbeat_timeout_sec=self.cfg.heartbeat_timeout_sec
        )
        self.semaphore_reader = semaphore_reader or SemaphoreReader()
        self.route_reader = route_reader or RouteReader()
        self._camera_reader_injected = camera_reader is not None
        self.camera_reader = camera_reader or CameraReader()

        self._auto_detect_env = bool(auto_detect_env)
        self._map_generation = 0
        self._watch_wake = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._producer_online: bool | None = None
        self._sdk_session: tuple | None = None
        self._session_pending = False
        self.detected_env = self._detect() if auto_detect_env and not self.cfg.map_compat_mode else None
        self._map_db_path = self.cfg.resolve_path(self.cfg.map_index_path)
        if self.cfg.map_compat_mode:
            # Strict isolation in Pure SDK Compatibility Mode: never load or delete existing index file
            self.map_index = MapIndex(load_error="compat_mode_pure_sdk")
        elif map_index is not None:
            self.map_index = map_index
        else:
            self.map_index = self._load_index(self.detected_env)
        self.map_builder = MapIndexBuilder(self._map_db_path)

        # Voice packs & non-intrusive audio playback
        self.voice_manager = voice_manager or VoicePackManager(
            self.cfg.resolve_path(self.cfg.voice_packs_dir),
            active_pack_id=self.cfg.active_voice_pack,
            missing_fallback=self.cfg.voice_missing_fallback,
            speech_mode=self.cfg.greenwave_speech_mode,
            legacy_ready_wav=self.cfg.resolve_path(self.cfg.audio_path),
        )
        self.announcer = announcer or VoiceAnnouncer(
            self.cfg.resolve_path(self.cfg.audio_path), dry_run=dry_run_audio
        )
        self._sync_default_ready_clip()

        self.matcher = LaneTrafficLightMatcher(self.cfg)
        self.timing = self._new_timing(self.detected_env)
        self.state_machine = AnnouncementStateMachine(self.cfg, session_id=self.session_id)
        self.degradation_arbiter = DynamicDegradationArbiter(
            self.cfg,
            map_index=self.map_index,
            cross_file_policy=self.cfg.cross_file_policy,
        )
        self.preview = IntersectionPreviewEngine(self.cfg, map_index=self.map_index)
        self.green_wave = GreenWaveController(self.cfg)
        self.highway_exit = HighwayExitController(self.cfg, map_index=self.map_index)
        self.speed_assist = SpeedAssistController(self.cfg, map_index=self.map_index)

        rec_enabled = self.cfg.recording_enabled if enable_recording is None else enable_recording
        self.recorder = SessionRecorder(
            self.cfg.resolve_path(self.cfg.recording_dir),
            session_id=self.session_id,
            enabled=rec_enabled,
            max_files=self.cfg.max_session_files,
            max_total_mb=self.cfg.max_session_mb,
            config=self.cfg,
        )
        self.driving_events = DrivingEvents(self.recorder)
        self._record_context()
        self.toll = TollController(self._lock, self._detect, self.announcer, self.voice_manager, self.recorder)
        hw_diag_enabled = (self.cfg.highway_exit_diag_log_enabled and rec_enabled)
        self.highway_exit_logger = HighwayExitDiagLogger(
            self.cfg.resolve_path(self.cfg.highway_exit_diag_log_dir),
            session_id=self.session_id,
            enabled=hw_diag_enabled,
            max_files=self.cfg.max_session_files,
            max_total_mb=max(50, self.cfg.max_session_mb // 2),
        )
        self.green_wave_logger = GreenWaveDebugLogger(
            self.cfg.resolve_path(self.cfg.greenwave_debug_log_dir),
            session_id=self.session_id,
            enabled=bool(self.cfg.greenwave_debug_log_enabled),
            max_files=self.cfg.max_session_files,
        )
        self.speed_assist_logger = SpeedAssistDebugLogger(
            self.cfg.resolve_path(self.cfg.speed_assist_debug_log_dir),
            session_id=self.session_id,
            enabled=bool(self.cfg.speed_assist_debug_log_enabled),
            max_files=self.cfg.max_session_files,
        )

        self._frame_seq = 0
        self._latest_frame: EngineFrame | None = None
        self._last_audio_event: dict[str, Any] | None = None
        self._listeners: list[Callable[[EngineFrame], None]] = []
        self._auto_rebuild_attempted: bool = False
        self._dismissed_mod_review = ""
        self._map_index_injected: bool = map_index is not None

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._http_server: HTTPServer | None = None
        self._http_thread: threading.Thread | None = None

    def _record_context(self) -> None:
        if self.recorder.enabled:
            # An injected/loaded index describes actual projection coordinates.
            # During initial construction use the detected environment instead.
            source = self.map_index if self.map_index.is_loaded else self.detected_env or self.map_index
            try:
                self.recorder.update_context(self.cfg, source.map_fingerprint, source.game_version)
            except (OSError, ValueError, TypeError):
                logger.debug("Driving session context unavailable")

    def _sync_default_ready_clip(self) -> None:
        clip = self.voice_manager.resolve_event("ready")
        if clip is not None:
            self.announcer.load_pcm_clip_as_default(clip)
        else:
            # Fallback to legacy wav path if pack muted or missing
            self.announcer.reload(self.cfg.resolve_path(self.cfg.audio_path))

    def add_listener(self, fn: Callable[[EngineFrame], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    @property
    def latest_frame(self) -> EngineFrame | None:
        with self._lock:
            return self._latest_frame

    def update_settings(
        self,
        *,
        voice_enabled: bool | None = None,
        preview_enabled: bool | None = None,
        greenwave_enabled: bool | None = None,
        greenwave_voice_enabled: bool | None = None,
        greenwave_use_map_timing: bool | None = None,
        greenwave_near_onset_enabled: bool | None = None,
        highway_exit_enabled: bool | None = None,
        highway_exit_voice_enabled: bool | None = None,
        highway_hud_enabled: bool | None = None,
        highway_hud_show_distance_m: float | None = None,
        highway_straight_hud_enabled: bool | None = None,
        highway_straight_voice_enabled: bool | None = None,
        highway_exit_lead_mode: str | None = None,
        highway_exit_lead_sec: float | None = None,
        highway_exit_fixed_distance_m: float | None = None,
        lead_time_sec: float | None = None,
        audio_path: str | None = None,
        toll_enabled: bool | None = None,
        toll_voice_enabled: bool | None = None,
        active_voice_pack: str | None = None,
        voice_missing_fallback: str | None = None,
        greenwave_speech_mode: str | None = None,
        speed_assist_enabled: bool | None = None,
        road_limit_notice_enabled: bool | None = None,
        road_limit_voice_enabled: bool | None = None,
        overspeed_visual_enabled: bool | None = None,
        overspeed_tolerance_kmh: float | None = None,
        road_limit_display_sec: float | None = None,
        overspeed_display_sec: float | None = None,
        speed_assist_debug_log_enabled: bool | None = None,
    ) -> None:
        with self._lock:
            if toll_enabled is not None:
                self.cfg.toll_enabled = bool(toll_enabled)
                if not toll_enabled:
                    self.toll.disable()
            if toll_voice_enabled is not None:
                self.cfg.toll_voice_enabled = bool(toll_voice_enabled)
                if not toll_voice_enabled:
                    self.toll.mute()
            if active_voice_pack is not None or voice_enabled is False:
                self.toll.cancel(True, reason="muted" if voice_enabled is False else "voice_pack_changed")
            if voice_enabled is not None:
                self.cfg.voice_enabled = bool(voice_enabled)
                if not self.cfg.voice_enabled:
                    self.announcer.cancel_pending(max_priority=PRIORITY_STOP, include_audition=False)
            if preview_enabled is not None:
                self.cfg.preview_enabled = bool(preview_enabled)
            if greenwave_enabled is not None:
                self.cfg.greenwave_enabled = bool(greenwave_enabled)
                if not self.cfg.greenwave_enabled:
                    self.green_wave.reset()
                    self.announcer.cancel_by_tag("green_wave")
            if greenwave_voice_enabled is not None:
                self.cfg.greenwave_voice_enabled = bool(greenwave_voice_enabled)
                if not self.cfg.greenwave_voice_enabled:
                    self.announcer.cancel_by_tag("green_wave")
            if greenwave_use_map_timing is not None:
                self.cfg.greenwave_use_map_timing = bool(greenwave_use_map_timing)
            if greenwave_near_onset_enabled is not None:
                self.cfg.greenwave_near_onset_enabled = bool(greenwave_near_onset_enabled)
            if highway_exit_enabled is not None:
                self.cfg.highway_exit_enabled = bool(highway_exit_enabled)
                if not self.cfg.highway_exit_enabled:
                    self.highway_exit.reset(clear_spoken=False)
                    self.announcer.cancel_by_tag("highway_exit")
            if highway_exit_voice_enabled is not None:
                self.cfg.highway_exit_voice_enabled = bool(highway_exit_voice_enabled)
                if not self.cfg.highway_exit_voice_enabled:
                    self.announcer.cancel_by_tag("highway_exit")
            if highway_hud_enabled is not None:
                self.cfg.highway_hud_enabled = bool(highway_hud_enabled)
            if highway_hud_show_distance_m is not None:
                self.cfg.highway_hud_show_distance_m = max(300.0, min(1800.0, float(highway_hud_show_distance_m)))
            if highway_straight_hud_enabled is not None:
                self.cfg.highway_straight_hud_enabled = bool(highway_straight_hud_enabled)
            if highway_straight_voice_enabled is not None:
                self.cfg.highway_straight_voice_enabled = bool(highway_straight_voice_enabled)
            if highway_exit_lead_mode is not None and highway_exit_lead_mode in ("dynamic", "fixed"):
                self.cfg.highway_exit_lead_mode = highway_exit_lead_mode
            if highway_exit_lead_sec is not None:
                self.cfg.highway_exit_lead_sec = max(5.0, min(60.0, float(highway_exit_lead_sec)))
            if highway_exit_fixed_distance_m is not None:
                self.cfg.highway_exit_fixed_distance_m = max(200.0, min(1000.0, float(highway_exit_fixed_distance_m)))
            if lead_time_sec is not None:
                self.cfg.lead_time_sec = max(1.0, min(15.0, float(lead_time_sec)))
            if audio_path is not None:
                self.cfg.audio_path = audio_path
                self.announcer.reload(self.cfg.resolve_path(audio_path))
            if active_voice_pack is not None:
                self.voice_manager.switch_pack(active_voice_pack)
                self.cfg.active_voice_pack = self.voice_manager.active_pack_id
                self._sync_default_ready_clip()
            if voice_missing_fallback is not None:
                self.cfg.voice_missing_fallback = voice_missing_fallback
                self.voice_manager.missing_fallback = voice_missing_fallback
                self._sync_default_ready_clip()
            if greenwave_speech_mode is not None:
                self.cfg.greenwave_speech_mode = greenwave_speech_mode
                self.voice_manager.speech_mode = greenwave_speech_mode
            if speed_assist_enabled is not None:
                self.cfg.speed_assist_enabled = bool(speed_assist_enabled)
                if not self.cfg.speed_assist_enabled:
                    # Clear ONLY speed_assist queued/active audio; never flush other modules' queues!
                    self.speed_assist.notify_voice_disabled()
                    self.announcer.cancel_by_tag("speed_assist", reason="speed_assist_disabled", abort_active=True)
            if road_limit_notice_enabled is not None:
                self.cfg.road_limit_notice_enabled = bool(road_limit_notice_enabled)
                if not self.cfg.road_limit_notice_enabled:
                    self.speed_assist.notify_voice_disabled()
                    self.announcer.cancel_by_tag("speed_assist", reason="road_limit_notice_disabled", abort_active=True)
            if road_limit_voice_enabled is not None:
                self.cfg.road_limit_voice_enabled = bool(road_limit_voice_enabled)
                if not self.cfg.road_limit_voice_enabled:
                    self.speed_assist.notify_voice_disabled()
                    self.announcer.cancel_by_tag("speed_assist", reason="road_limit_voice_disabled", abort_active=True)
            if overspeed_visual_enabled is not None:
                self.cfg.overspeed_visual_enabled = bool(overspeed_visual_enabled)
            if overspeed_tolerance_kmh is not None:
                self.cfg.overspeed_tolerance_kmh = max(0.0, min(20.0, float(overspeed_tolerance_kmh)))
            if road_limit_display_sec is not None:
                self.cfg.road_limit_display_sec = max(2.0, min(10.0, float(road_limit_display_sec)))
            if overspeed_display_sec is not None:
                self.cfg.overspeed_display_sec = max(3.0, min(15.0, float(overspeed_display_sec)))
            if speed_assist_debug_log_enabled is not None:
                self.cfg.speed_assist_debug_log_enabled = bool(speed_assist_debug_log_enabled)
                self.speed_assist_logger.set_enabled(self.cfg.speed_assist_debug_log_enabled)
            self._record_context()

    def refresh_voice_packs(self) -> None:
        with self._lock:
            self._sync_default_ready_clip()

    def _detect(self) -> DetectedEts2Env:
        try:
            # Environment detection can rewrite the DLC scan cache outside the sampling lock.
            with self._cache_lock:
                return detect_ets2_environment(
                    game_dir_override=self.cfg.ets2_game_dir, docs_dir_override=self.cfg.ets2_docs_dir,
                    approved_mod_environment=self.cfg.approved_mod_environment,
                )
        except OSError as exc:
            return DetectedEts2Env(errors=[f"environment_io:{type(exc).__name__}"])

    def _new_timing(self, env: DetectedEts2Env | None) -> TimingEstimator:
        path = None
        if not self.cfg.map_compat_mode and env and env.game_dir and env.game_version and env.map_fingerprint and not env.errors:
            base = self.cfg.resolve_path(self.cfg.timing_cache_path)
            path = base.with_name(f"{base.stem}.{env.map_fingerprint}{base.suffix}")
        return TimingEstimator(self.cfg, cache_path=path)

    def _invalidate_session(self) -> None:
        self._map_generation += 1
        if self.map_builder.status.state == "building":
            self._auto_rebuild_attempted = False
        self.map_builder.cancel()
        self._session_pending = True
        self.timing = self._new_timing(None)
        self.matcher.clear_lock()
        self.state_machine.reset_transient(clear_dedup=True)
        self.announcer.cancel_pending(max_priority=PRIORITY_STOP, include_audition=False)
        self.speed_assist.reset()
        reason = "compat_mode_pure_sdk" if self.cfg.map_compat_mode else "environment_pending"
        self._install_index(MapIndex(load_error=reason))

    def refresh_environment(self) -> DetectedEts2Env:
        """Probe off the sampling lock, then install only for the same session."""
        with self._lock:
            generation = self._map_generation
        env = self._detect()
        with self._lock:
            if generation != self._map_generation or self._stop_event.is_set():
                return self.detected_env or env
            old = self.detected_env
            changed = old is None or (old.map_fingerprint, old.errors) != (env.map_fingerprint, env.errors)
            if not changed and not self._session_pending and not self.map_index.file_changed():
                return env
            if self._session_pending:
                self._map_generation += 1  # Supersede any concurrent validation of a pending session.
            else:
                self._invalidate_session()
            if changed:
                self._auto_rebuild_attempted = False
                self._dismissed_mod_review = ""
            self.detected_env = env
            generation = self._map_generation
        index = None if self.cfg.map_compat_mode else self._load_index(env)
        timing = self._new_timing(env)
        with self._lock:
            if generation != self._map_generation or self._stop_event.is_set():
                if index is not None:
                    index.close()
                return self.detected_env or env
            self.timing = timing
            self._session_pending = False
            if index is not None:
                self._install_index(index)
        return env

    def _watch_environment(self) -> None:
        # A reload requests immediate verification. Periodic probes also catch
        # replacements with preserved file times, without scanning on each frame.
        while not self._stop_event.is_set():
            self._watch_wake.wait(timeout=10.0)
            self._watch_wake.clear()
            if self._stop_event.is_set():
                break
            if self.cfg.map_compat_mode:
                marker = sdk_session_key(self.cfg.ets2_docs_dir)
                with self._lock:
                    if self.cfg.map_compat_mode and self._sdk_session != marker:
                        self._invalidate_session()
                        self._session_pending = False
                        self._sdk_session = marker
                continue
            try:
                self.refresh_environment()
                self.maybe_auto_rebuild_map_index()
            except Exception:
                logger.exception("Environment refresh failed")

    def _load_index(self, env: DetectedEts2Env | None) -> MapIndex:
        if self._auto_detect_env:
            return MapIndex.load_runtime(self._map_db_path, env)
        # Explicit offline playback/test harness, with no live installation to verify.
        return MapIndex.load_file(
            self._map_db_path,
            expected_version=env.game_version if env else "",
            expected_fingerprint=env.map_fingerprint if env else "",
        )

    def _install_index(self, index: MapIndex) -> None:
        """Caller owns the engine lock. Revoke old guidance before publishing the new index."""
        self.toll.reset()
        old = self.map_index
        self.map_index = index
        self._record_context()
        self.degradation_arbiter.set_cross_file_policy(self.cfg.cross_file_policy)
        self.degradation_arbiter.set_map_index(index)
        self.preview.set_map_index(index)
        self.highway_exit.set_map_index(index)
        self.highway_exit.reset(clear_spoken=True)
        self.speed_assist.set_map_index(index)
        self.green_wave.reset(clear_spoken=True)
        self.announcer.cancel_pending(max_priority=PRIORITY_NAV_EXIT, include_audition=False)
        self._latest_frame = None
        old.close()

    def set_map_runtime_mode(self, mode: str) -> tuple[bool, str]:
        """Switch between the three user map modes:
        - `standard`: Complete trusted map index (`allow_partial=False`, `cross_file_policy="conservative"`).
        - `smart_compat`: Experimental partial index + `cautious_partial` dynamic degradation & recovery.
        - `pure_sdk`: Strictly isolates static map index (`map_compat_mode=True`, preserves SQLite on disk).

        Returns `(index_loaded_or_isolated_ok, reason)`.
        """
        if mode not in ("standard", "smart_compat", "pure_sdk"):
            raise ValueError(f"Unsupported map runtime mode: {mode!r}")

        with self._lock:
            self._map_generation += 1
            generation = self._map_generation
            self.map_builder.cancel()
            self._dismissed_mod_review = ""
            self.cfg.map_runtime_mode = mode
            self.cfg.map_compat_mode = mode == "pure_sdk"
            self._session_pending = False
            self._auto_rebuild_attempted = False
            if self.cfg.map_compat_mode:
                self.timing = self._new_timing(None)
                self.detected_env = None
                self._sdk_session = None
                self._watch_wake.set()
                self._install_index(MapIndex(load_error="compat_mode_pure_sdk"))
                return True, "compat_mode_pure_sdk"
            self._install_index(MapIndex(load_error="environment_pending"))

        env = self._detect() if self._auto_detect_env else self.detected_env
        validated = self._load_index(env)
        with self._lock:
            if generation != self._map_generation or self._stop_event.is_set():
                validated.close()
                return False, "session_changed"
            if self._auto_detect_env and env != self.detected_env:
                self.timing = self._new_timing(env)
                self.matcher.clear_lock()
                self.state_machine.reset_transient(clear_dedup=True)
                self.speed_assist.reset()
            self.detected_env = env
            self._install_index(validated)
            return validated.is_loaded, validated.load_error

    def set_map_compat_mode(self, enabled: bool) -> tuple[bool, str]:
        """Backward-compatible wrapper mapping `True -> pure_sdk`, `False -> standard`."""
        return self.set_map_runtime_mode("pure_sdk" if enabled else "standard")

    def pending_mod_review(self) -> DetectedEts2Env | None:
        with self._lock:
            env = self.detected_env
            if (self.cfg.map_compat_mode or self._session_pending or self._stop_event.is_set()
                    or not env or not env.needs_review or env.review_key == self._dismissed_mod_review
                    or self.map_builder.status.state == "building"):
                return None
            return env

    def resolve_mod_review(self, review_key: str, choice: str) -> bool:
        """Apply the answer only to the displayed batch. Re-probe before any cache use or build."""
        with self._lock:
            env = self.pending_mod_review()
            if env is None or env.review_key != review_key:
                return False
            if choice == "cancel":
                self._dismissed_mod_review = review_key
                return True
            if choice == "pure_sdk":
                self.set_map_runtime_mode("pure_sdk")
                return True
            if choice != "ignore":
                raise ValueError("invalid_mod_choice")
            self.cfg.approved_mod_environment = review_key
            self._dismissed_mod_review = review_key
            self._auto_rebuild_attempted = False
        if self._watch_thread:
            self._watch_wake.set()
        else:
            self.refresh_environment()
            self.maybe_auto_rebuild_map_index()
        return True

    def needs_map_index_rebuild(self) -> tuple[bool, str]:
        """Return `(True, reason)` when local map index is missing or stale vs current ETS2 install."""
        with self._lock:
            if self.cfg.map_compat_mode:
                return (False, "compat_mode_pure_sdk")
            if self._map_index_injected or self.map_index.is_loaded:
                return (False, "")
            err = self.map_index.load_error or "map_index_unloaded"
            if self._session_pending or self.map_builder.status.state == "building":
                return (False, err)
            if self.detected_env is None or self.detected_env.game_dir is None or self.detected_env.errors:
                return (False, err)
            return (True, err)

    def maybe_auto_rebuild_map_index(
        self,
        *,
        on_progress: Callable[[MapBuildStatus], None] | None = None,
        on_done: Callable[[MapBuildStatus], None] | None = None,
    ) -> bool:
        """Automatically kick off a one-shot background rebuild when map index is missing or invalidated."""
        if self._session_pending and not self._watch_thread:
            self.refresh_environment()
        with self._lock:
            if self._auto_rebuild_attempted or self._stop_event.is_set():
                return False
            needed, reason = self.needs_map_index_rebuild()
            if not needed:
                return False
            self._auto_rebuild_attempted = True
            snapshot = self.detected_env
        logger.warning("Local map index invalid/missing (%s); starting automatic background rebuild.", reason)
        started = self.rebuild_map_index_async(
            on_progress=on_progress, on_done=on_done, _snapshot=snapshot,
        )
        if not started:
            with self._lock:
                if self.detected_env is snapshot and self.map_builder.status.state != "building":
                    self._auto_rebuild_attempted = False
        return started

    def rebuild_map_index_async(
        self,
        *,
        allow_partial: bool | None = None,
        on_progress: Callable[[MapBuildStatus], None] | None = None,
        on_done: Callable[[MapBuildStatus], None] | None = None,
        _snapshot: DetectedEts2Env | None = None,
    ) -> bool:
        with self._lock:
            if _snapshot is not None and (_snapshot is not self.detected_env or self._session_pending):
                return False
            if self.cfg.map_compat_mode or self._stop_event.is_set():
                return False
            generation = self._map_generation
            partial = self.cfg.allow_partial_map_index if allow_partial is None else bool(allow_partial)
        env = _snapshot or self._detect()

        def current() -> bool:
            return (generation == self._map_generation and not self.cfg.map_compat_mode
                    and not self._stop_event.is_set() and self.detected_env is env)

        @contextmanager
        def guard() -> Iterator[None]:
            observed = self._detect()
            with self._lock:
                if not current() or observed.map_fingerprint != env.map_fingerprint or observed.errors:
                    self._watch_wake.set()
                    raise InterruptedError("stale_environment")
                self._install_index(MapIndex(load_error="rebuilding_swap"))
                yield

        def finished(st: MapBuildStatus) -> None:
            # Never reopen an old file on a failed/cancelled build. Verify the
            # replacement against a fresh observation before the final commit.
            index = None
            if st.state == "ready":
                index = self._load_index(env)
            observed = self._detect()
            if (observed.map_fingerprint, observed.errors) != (env.map_fingerprint, env.errors):
                if index is not None:
                    index.close()
                    index = None
                st.state, st.error = "cancelled", "stale_environment"
                self._watch_wake.set()
            with self._lock:
                if not current():
                    if index is not None:
                        index.close()
                    st.state, st.error = "cancelled", "session_changed"
                elif index is not None:
                    self._install_index(index)
                    if not index.is_loaded:
                        st.state, st.stage, st.error = "failed", "索引校验失败", index.load_error
                else:
                    self._install_index(MapIndex(load_error=st.error or "map_build_failed"))
            if on_done is not None:
                on_done(st)

        with self._lock:
            if generation != self._map_generation or self._stop_event.is_set():
                return False
            if self.map_builder.status.state == "building":
                return False
            self._map_generation += 1
            generation = self._map_generation
            if self.detected_env != env:
                self.timing = self._new_timing(env)
                self.matcher.clear_lock()
                self.state_machine.reset_transient(clear_dedup=True)
                self.speed_assist.reset()
            self.detected_env = env
            self._session_pending = False
            if env and env.needs_review:
                self._dismissed_mod_review = ""
                self._install_index(MapIndex(load_error="mod_review_required"))
                return False
            self._install_index(MapIndex(load_error="rebuilding_swap"))
            started = self.map_builder.build_async(
                env=env, allow_partial=partial, on_progress=on_progress, swap_guard=guard, on_done=finished,
            )
            if started:
                self._auto_rebuild_attempted = True
            return started

    def cancel_map_index_build(self) -> None:
        with self._lock:
            self._map_generation += 1
            self.toll.reset()
            self.map_builder.cancel()
            if self.map_index.load_error == "rebuilding_swap":
                self._install_index(MapIndex(load_error="cancelled_by_user"))

    def clear_cache(self) -> CleanupResult:
        """Release idle readers under the same lock used by sampling and index publication."""
        if not self._cache_lock.acquire(blocking=False):
            raise CacheBusy("正在检测地图环境或清理缓存，请稍后再试。")
        try:
            with self._lock:
                if self.map_builder.status.state == "building" or self.toll.store.workers or self._session_pending:
                    raise CacheBusy("正在构建或校验地图索引、收费站数据，请稍后再试。")
                local = is_local_index(self._map_db_path)
                loaded = local and self.map_index.backend_kind == "sqlite" and not self._map_index_injected
                if loaded and self._latest_frame and self._latest_frame.telemetry.is_valid_driving_data:
                    raise CacheBusy("驾驶中正在使用地图索引，请暂停游戏后再试。")

                self._map_generation += 1
                if loaded:
                    self._install_index(MapIndex(load_error="缓存已清除，请重启程序"))
                try:
                    result = clear_map_cache()
                finally:
                    if loaded and self._map_db_path.exists():
                        self._install_index(self._load_index(self.detected_env))
                if local and self._map_db_path.name in result.removed:
                    self._auto_rebuild_attempted = True
                return result
        finally:
            self._cache_lock.release()

    def test_voice(
        self,
        event: str = "ready",
        *,
        kmh: int | None = None,
        pack_id: str | None = None,
        speech_mode: str | None = None,
    ) -> AudioPlaybackResult:
        clip = self.voice_manager.resolve_event(
            event, kmh=kmh, pack_id=pack_id, speech_mode=speech_mode
        )
        if clip is None:
            return AudioPlaybackResult(
                played=False,
                reason=f"clip_unavailable:{event}" + (f"_{kmh}" if kmh is not None else ""),
                request_mono=time.monotonic(),
            )
        return self.announcer.play_blocking_test(clip=clip)

    def _can_still_play_stop_now(self, expected_group_id: str | None) -> bool:
        with self._lock:
            if not self.cfg.voice_enabled:
                return False
            fr = self._latest_frame
            if fr is None or not fr.telemetry.is_valid_driving_data:
                return False
            if not self.state_machine.is_stopped_locked:
                return False
            if abs(fr.telemetry.speed_kmh) >= self.cfg.stop_speed_kmh:
                return False
            if fr.match.lane_uncertain or fr.match.target_group_id != expected_group_id:
                return False
            return True

    def _can_still_play_greenwave_now(
        self,
        expected_window_key: str,
        expected_voice_event: str | None = None,
    ) -> bool:
        with self._lock:
            if not self.cfg.greenwave_enabled or not self.cfg.greenwave_voice_enabled:
                return False
            fr = self._latest_frame
            if fr is None or not fr.telemetry.is_valid_driving_data:
                return False
            if self.state_machine.is_stopped_locked or abs(fr.telemetry.speed_kmh) < 5.0:
                return False
            if not fr.green_wave.active or fr.green_wave.window_key != expected_window_key:
                return False
            if expected_voice_event and fr.green_wave.voice_event != expected_voice_event:
                return False
            return True

    def _can_still_play_highway_exit_now(self, expected_exit_key: str) -> bool:
        with self._lock:
            if not self.cfg.highway_exit_enabled or not self.cfg.highway_exit_voice_enabled:
                return False
            fr = self._latest_frame
            if fr is None or not fr.telemetry.is_valid_driving_data:
                return False
            if fr.telemetry.is_reversing or abs(fr.telemetry.speed_kmh) < self.cfg.highway_exit_min_speed_kmh:
                return False
            if not fr.highway_exit.active or fr.highway_exit.exit_key != expected_exit_key:
                return False
            return True

    def _can_still_play_speed_limit_now(
        self,
        expected_event: str,
        expected_limit_kmh: int,
        expected_approach_id: str,
    ) -> bool:
        with self._lock:
            if (
                not self.cfg.voice_enabled
                or not self.cfg.speed_assist_enabled
                or not self.cfg.road_limit_notice_enabled
                or not self.cfg.road_limit_voice_enabled
            ):
                return False
            fr = self._latest_frame
            if fr is None or not fr.telemetry.is_valid_driving_data:
                return False
            if fr.telemetry.is_reversing:
                return False
            sa = fr.speed_assist
            if expected_event == "speed_limit_ahead":
                if not sa.ahead_active or sa.ahead_approach_id != expected_approach_id:
                    return False
                if sa.ahead_limit_kmh != expected_limit_kmh:
                    return False
                if sa.current_limit_kmh is not None and sa.current_limit_kmh <= expected_limit_kmh:
                    return False
                return True
            if expected_event == "speed_limit_current":
                if not sa.current_limit_trusted or sa.current_limit_kmh != expected_limit_kmh:
                    return False
                return True
            return False

    def step_once(self, now_mono: float | None = None) -> EngineFrame:
        ts = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            self._frame_seq += 1
            self.toll.frame_seq = self._frame_seq

            tel = self.telemetry_reader.read(now_mono=ts)
            producer_online = tel.status == ChannelStatus.ONLINE and tel.sdk_active
            if self._auto_detect_env and not self._map_index_injected:
                reconnect = producer_online and self._producer_online is False
                if reconnect or tel.teleport_or_reload:
                    self._invalidate_session()
                    if self.cfg.map_compat_mode:
                        self._session_pending = False
                    else:
                        self._watch_wake.set()
                self._producer_online = producer_online
            sems = self.semaphore_reader.read(now_mono=ts, producer_confirmed_online=producer_online)
            route = self.route_reader.read(now_mono=ts)
            cam_pose = self.camera_reader.read() if (producer_online or self._camera_reader_injected) else None

            if tel.teleport_or_reload or tel.status in (ChannelStatus.OFFLINE, ChannelStatus.STALE):
                self.timing.reset_transient_tracks()
                self.green_wave.reset(clear_spoken=tel.teleport_or_reload)
                self.highway_exit.reset(clear_spoken=tel.teleport_or_reload)
                if tel.teleport_or_reload:
                    self.matcher.clear_lock()

            match = self.matcher.match(
                tel,
                sems.items,
                is_stopped=self.state_machine.is_stopped_locked,
            )

            target_timing: TimingEstimate | None = None
            if tel.status == ChannelStatus.ONLINE and sems.items:
                item_by_pkey = {item.physical_key: item for item in sems.items}
                for cand in match.candidates:
                    item = item_by_pkey.get(cand.physical_key)
                    if item is None:
                        continue
                    est = self.timing.observe(cand.group_id, item, ts, paused=tel.paused)
                    if cand.selected:
                        target_timing = est

            decision = self.state_machine.step(ts, tel, match, target_timing)

            # A corrupt map must never starve SDK decisions or leave a stale HUD on screen.
            # Retry only the map consumers, once, using the same telemetry and no static data.
            for attempt in range(2):
                try:
                    # Phase 3B/3C: Per-feature corridor integrity, sector/camera pose & dynamic degradation arbiter
                    self.degradation_arbiter.begin_frame(
                        ts,
                        tel,
                        route,
                        is_stopped=self.state_machine.is_stopped_locked,
                        camera_pose=cam_pose,
                    )

                    # Independent ahead-intersection live preview (unaffected by voice toggle or 100m stop filter)
                    prev_state = self.preview.update(
                        ts,
                        tel,
                        sems.items,
                        route,
                        match,
                        self.timing,
                        is_stopped=self.state_machine.is_stopped_locked,
                        degradation_arbiter=self.degradation_arbiter,
                    )

                    # Green Wave V2 speed-interval advisory (100% decoupled from voice-pack tiers/stitching!)
                    gw_advice = self.green_wave.step(
                        ts,
                        tel,
                        prev_state,
                        route,
                        is_stopped=self.state_machine.is_stopped_locked,
                    )

                    # Independent Highway Exit & Interchange advisory (zero coupling to traffic lights / green wave)
                    hw_advice = self.highway_exit.step(
                        ts,
                        tel,
                        route,
                        voice_available_fn=self.voice_manager.has_event_clip,
                        degradation_arbiter=self.degradation_arbiter,
                    )

                    # Independent Speed Limit Assist (does NOT alter Green Wave solver or other modules)
                    sa_snap = self.speed_assist.step(
                        ts,
                        tel,
                        route,
                        degradation_arbiter=self.degradation_arbiter,
                    )

                    deg_snap = self.degradation_arbiter.finalize_frame()

                    break
                except (sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError) as exc:
                    if attempt or self.map_index.backend_kind != "sqlite":
                        raise
                    if not isinstance(exc, sqlite3.Error):
                        # Data conversion errors must originate in a map query, not in unrelated controllers.
                        trace = exc.__traceback__
                        while trace and trace.tb_frame.f_globals.get("__name__") != MapIndex.__module__:
                            trace = trace.tb_next
                        if trace is None:
                            raise
                    reason = f"sqlite_runtime_error:{type(exc).__name__}"
                    logger.error("Map index quarantined (%s)", reason)
                    self._install_index(MapIndex(load_error=reason))
                    self._watch_wake.set()

            self.green_wave_logger.observe_frame(ts, tel, prev_state, gw_advice)
            self.highway_exit_logger.observe_frame(ts, tel, route, hw_advice)
            self.speed_assist_logger.observe_frame(ts, tel, route, sa_snap)

            if decision.cancel_pending_audio:
                self.announcer.cancel_pending(max_priority=PRIORITY_STOP, include_audition=False)
            else:
                if hw_advice.cancel_pending_audio:
                    # An empty route can invalidate highway guidance on every frame.
                    self.announcer.cancel_by_tag("highway_exit")
                if sa_snap.cancel_pending_audio:
                    self.announcer.cancel_by_tag(
                        "speed_assist",
                        reason=sa_snap.suppress_reason or "speed_assist_state_cleared",
                        abort_active=sa_snap.cancel_abort_active,
                    )
                if sa_snap.cancel_conflicting_greenwave:
                    # Cancel conflicting queued/active Green Wave cue (e.g. "accelerate" right before a speed drop)
                    self.announcer.cancel_by_tag(
                        "green_wave",
                        reason="suppressed_by_speed_limit_drop",
                        abort_active=True,
                    )
                if gw_advice.cancel_pending_audio:
                    # Only hard-abort an already playing green wave clip on urgent safety/state interruptions;
                    # normal approach completions or state shifts only drop queued-not-yet-started clips so
                    # a 2.1s spoken cue is never chopped off mid-sentence.
                    gw_reason = gw_advice.reject_reason or ""
                    hard_abort_gw = (
                        gw_reason.startswith("telemetry_unhealthy:")
                        or gw_reason in (
                            "greenwave_disabled",
                            "route_rerouted",
                            "reversing",
                            "stopped_or_low_speed",
                            "hard_braking_detected",
                            "speed_limit_drop_conflict",
                        )
                    )
                    self.announcer.cancel_by_tag(
                        "green_wave",
                        abort_active=hard_abort_gw,
                    )

            audio_event: dict[str, Any] | None = None

            def log_audio_start(kind: str, stamp: float) -> None:
                if self.recorder.enabled:
                    record_event(self.recorder, "audio_start", {
                        "event_kind": kind,
                        "request_mono": round(ts, 4),
                        "mono": stamp,
                        "frame_seq": self._frame_seq,
                    })

            # Stop reminder ALWAYS takes strict priority over Green Wave!
            if decision.should_speak:
                expected_gid = match.target_group_id
                stop_clip = self.voice_manager.resolve_event("ready")

                def _on_stop_audio_done(res: AudioPlaybackResult) -> None:
                    ev = {
                        "event_kind": "stop_ready",
                        "played": res.played,
                        "preempted": res.preempted,
                        "mono": time.monotonic(),
                        "frame_seq": self._frame_seq,
                        "reason": res.reason,
                        "clip_label": res.clip_label,
                        "request_mono": round(res.request_mono, 4),
                        "audio_start_mono": round(res.audio_start_mono, 4) if res.audio_start_mono else None,
                        "dispatch_latency_ms": res.dispatch_latency_ms,
                        "cycle_key": decision.cycle_key,
                    }
                    with self._lock:
                        self._last_audio_event = ev
                    record_event(self.recorder, "audio_playback", ev)

                queued = self.announcer.trigger_async(
                    request_mono=ts,
                    clip=stop_clip,
                    priority=PRIORITY_STOP,
                    recheck_fn=lambda: self._can_still_play_stop_now(expected_gid),
                    on_start=lambda stamp, label: log_audio_start("stop_ready", stamp),
                    on_done=_on_stop_audio_done,
                )
                audio_event = {
                    "event_kind": "stop_ready",
                    "queued": queued,
                    "request_mono": round(ts, 4),
                    "cycle_key": decision.cycle_key,
                    "eta_to_green_sec": round(decision.eta_to_green_sec, 3)
                    if decision.eta_to_green_sec is not None
                    else None,
                }
            elif hw_advice.should_speak:
                hw_clip = self.voice_manager.resolve_event(hw_advice.voice_event)
                if hw_clip is not None:
                    expected_ekey = hw_advice.exit_key
                    expected_ev = hw_advice.voice_event
                    decision_ts = ts

                    def _on_hw_audio_start(start_mono: float, clip_lbl: str) -> None:
                        log_audio_start(expected_ev, start_mono)
                        self.highway_exit_logger.log_audio_event(
                            "audio_start",
                            exit_key=expected_ekey,
                            voice_event=expected_ev,
                            decision_mono=decision_ts,
                            event_mono=start_mono,
                            extra={"clip_label": clip_lbl},
                        )

                    def _on_hw_audio_done(res: AudioPlaybackResult) -> None:
                        ev = {
                            "event_kind": expected_ev,
                            "exit_key": expected_ekey,
                            "played": res.played,
                            "mono": time.monotonic(),
                            "frame_seq": self._frame_seq,
                            "preempted": res.preempted,
                            "reason": res.reason,
                            "clip_label": res.clip_label,
                            "request_mono": round(res.request_mono, 4),
                            "audio_start_mono": round(res.audio_start_mono, 4) if res.audio_start_mono else None,
                            "dispatch_latency_ms": res.dispatch_latency_ms,
                        }
                        with self._lock:
                            self._last_audio_event = ev
                        record_event(self.recorder, "audio_playback", ev)
                        self.highway_exit_logger.log_audio_event(
                            "audio_done",
                            exit_key=expected_ekey,
                            voice_event=expected_ev,
                            decision_mono=decision_ts,
                            event_mono=time.monotonic(),
                            extra={
                                "played": res.played,
                                "preempted": res.preempted,
                                "reason": res.reason,
                                "clip_label": res.clip_label,
                                "audio_start_mono": round(res.audio_start_mono, 4) if res.audio_start_mono else None,
                                "dispatch_latency_ms": res.dispatch_latency_ms,
                                "duration_ms": res.duration_ms,
                            },
                        )

                    queued = self.announcer.trigger_async(
                        request_mono=ts,
                        clip=hw_clip,
                        priority=PRIORITY_NAV_EXIT,
                        tag="highway_exit",
                        recheck_fn=lambda: self._can_still_play_highway_exit_now(expected_ekey),
                        on_start=_on_hw_audio_start,
                        on_done=_on_hw_audio_done,
                    )
                    self.highway_exit_logger.log_audio_event(
                        "queued",
                        exit_key=expected_ekey,
                        voice_event=expected_ev,
                        decision_mono=decision_ts,
                        event_mono=time.monotonic(),
                        extra={"queued": queued, "clip_label": hw_clip.resolved_label},
                    )
                    audio_event = {
                        "event_kind": expected_ev,
                        "exit_key": expected_ekey,
                        "clip_label": hw_clip.resolved_label,
                        "queued": queued,
                        "request_mono": round(ts, 4),
                        "world_distance_m": hw_advice.world_distance_m,
                    }
            elif (
                sa_snap.should_speak
                and self.cfg.voice_enabled
                and self.cfg.road_limit_voice_enabled
                and sa_snap.voice_event in ("speed_limit_ahead", "speed_limit_current")
                and sa_snap.voice_limit_kmh is not None
            ):
                sa_clip = self.voice_manager.resolve_event(sa_snap.voice_event, kmh=sa_snap.voice_limit_kmh)
                if sa_clip is not None:
                    exp_sa_ev = sa_snap.voice_event
                    exp_sa_lim = int(sa_snap.voice_limit_kmh)
                    exp_sa_aid = sa_snap.voice_approach_id

                    def _on_sa_audio_start(start_mono: float, clip_lbl: str) -> None:
                        log_audio_start(exp_sa_ev, start_mono)
                        with self._lock:
                            self.speed_assist.on_audio_lifecycle(
                                exp_sa_aid, "started", limit_kmh=exp_sa_lim, now_mono=start_mono
                            )
                        self.speed_assist_logger.log_audio_event(
                            "started",
                            approach_id=exp_sa_aid,
                            voice_event=exp_sa_ev,
                            limit_kmh=exp_sa_lim,
                            event_mono=start_mono,
                            extra={"clip_label": clip_lbl},
                        )

                    def _on_sa_audio_done(res: AudioPlaybackResult) -> None:
                        fin_state = "completed" if res.played else "cancelled"
                        with self._lock:
                            self.speed_assist.on_audio_lifecycle(
                                exp_sa_aid,
                                fin_state,
                                limit_kmh=exp_sa_lim,
                                now_mono=res.audio_start_mono or res.request_mono,
                            )
                            ev = {
                                "event_kind": exp_sa_ev,
                                "approach_id": exp_sa_aid,
                                "limit_kmh": exp_sa_lim,
                                "played": res.played,
                                "mono": time.monotonic(),
                                "frame_seq": self._frame_seq,
                                "preempted": res.preempted,
                                "reason": res.reason,
                                "clip_label": res.clip_label,
                                "request_mono": round(res.request_mono, 4),
                                "audio_start_mono": round(res.audio_start_mono, 4) if res.audio_start_mono else None,
                                "dispatch_latency_ms": res.dispatch_latency_ms,
                            }
                            self._last_audio_event = ev
                        record_event(self.recorder, "audio_playback", ev)
                        self.speed_assist_logger.log_audio_event(
                            fin_state,
                            approach_id=exp_sa_aid,
                            voice_event=exp_sa_ev,
                            limit_kmh=exp_sa_lim,
                            event_mono=time.monotonic(),
                            extra={
                                "played": res.played,
                                "preempted": res.preempted,
                                "reason": res.reason,
                                "clip_label": res.clip_label,
                                "duration_ms": res.duration_ms,
                            },
                        )

                    self.speed_assist.on_audio_lifecycle(exp_sa_aid, "pending", limit_kmh=exp_sa_lim, now_mono=ts)
                    queued = self.announcer.trigger_async(
                        request_mono=ts,
                        clip=sa_clip,
                        priority=PRIORITY_SPEED_LIMIT,
                        tag="speed_assist",
                        recheck_fn=lambda: self._can_still_play_speed_limit_now(exp_sa_ev, exp_sa_lim, exp_sa_aid),
                        on_start=_on_sa_audio_start,
                        on_done=_on_sa_audio_done,
                    )
                    if not queued:
                        self.speed_assist.on_audio_lifecycle(exp_sa_aid, "cancelled", limit_kmh=exp_sa_lim, now_mono=ts)
                    self.speed_assist_logger.log_audio_event(
                        "pending" if queued else "queue_rejected",
                        approach_id=exp_sa_aid,
                        voice_event=exp_sa_ev,
                        limit_kmh=exp_sa_lim,
                        event_mono=ts,
                        extra={"queued": queued, "clip_label": sa_clip.resolved_label},
                    )
                    audio_event = {
                        "event_kind": exp_sa_ev,
                        "approach_id": exp_sa_aid,
                        "limit_kmh": exp_sa_lim,
                        "clip_label": sa_clip.resolved_label,
                        "queued": queued,
                        "request_mono": round(ts, 4),
                    }
            elif gw_advice.should_speak and gw_advice.voice_event in (
                "hold_speed",
                "greenwave_hold",
                "greenwave_accelerate",
                "greenwave_decelerate",
            ):
                gw_clip = self.voice_manager.resolve_event(gw_advice.voice_event)
                if gw_clip is not None:
                    expected_wkey = gw_advice.window_key
                    expected_ev = gw_advice.voice_event

                    def _on_gw_audio_done(res: AudioPlaybackResult) -> None:
                        ev = {
                            "event_kind": expected_ev,
                            "played": res.played,
                            "preempted": res.preempted,
                            "mono": time.monotonic(),
                            "frame_seq": self._frame_seq,
                            "reason": res.reason,
                            "clip_label": res.clip_label,
                            "request_mono": round(res.request_mono, 4),
                            "audio_start_mono": round(res.audio_start_mono, 4) if res.audio_start_mono else None,
                            "dispatch_latency_ms": res.dispatch_latency_ms,
                            "window_key": expected_wkey,
                        }
                        with self._lock:
                            self._last_audio_event = ev
                        record_event(self.recorder, "audio_playback", ev)

                    queued = self.announcer.trigger_async(
                        request_mono=ts,
                        clip=gw_clip,
                        priority=PRIORITY_GREENWAVE,
                        tag="green_wave",
                        recheck_fn=lambda: self._can_still_play_greenwave_now(expected_wkey, expected_ev),
                        on_start=lambda stamp, label: log_audio_start(expected_ev, stamp),
                        on_done=_on_gw_audio_done,
                    )
                    audio_event = {
                        "event_kind": expected_ev,
                        "clip_label": gw_clip.resolved_label,
                        "queued": queued,
                        "request_mono": round(ts, 4),
                        "window_key": expected_wkey,
                    }

            try:
                toll = self.toll.step(ts, tel, route, self.cfg, self.map_index, self.detected_env,
                                      self.degradation_arbiter)
            except Exception as exc:
                self.toll.clear(reason="failed")
                self.toll.store.fail()
                logger.warning("收费站通道已停用 %s", type(exc).__name__)
                toll = TollAdvice(reason="failed")
            # Loading continues independently of driving state, including while paused.
            toll.index_state = self.toll.store.state

            frame = EngineFrame(
                timestamp_mono=ts,
                session_id=self.session_id,
                frame_seq=self._frame_seq,
                telemetry=tel,
                semaphores=sems,
                route=route,
                match=match,
                timing=target_timing,
                preview=prev_state,
                decision=decision,
                green_wave=gw_advice,
                highway_exit=hw_advice,
                speed_assist=sa_snap,
                toll=toll,
                audio_event=audio_event,
                degradation=deg_snap,
            )
            self._latest_frame = frame
            try:
                self.driving_events.observe(frame, self.toll.projection)
            except (OSError, ValueError, TypeError, AttributeError):
                logger.debug("Driving event observation unavailable")
            try:
                self.recorder.write_frame(frame)
            except (OSError, ValueError, TypeError):
                logger.debug("Driving frame unavailable")
            listeners = list(self._listeners)

        for fn in listeners:
            try:
                fn(frame)
            except Exception as exc:
                logger.debug("Engine listener error: %s", exc)
        return frame

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.announcer.start()
        self._thread = threading.Thread(target=self._loop, name="ETS2GreenLightLoop", daemon=True)
        self._thread.start()
        if self._auto_detect_env and not self._map_index_injected:
            self._watch_thread = threading.Thread(target=self._watch_environment, name="ETS2MapWatch", daemon=True)
            if self.cfg.map_compat_mode:
                self._watch_wake.set()
            self._watch_thread.start()
        if self.cfg.status_api_enabled:
            self._start_status_api()

    def _loop(self) -> None:
        period = 1.0 / max(1.0, self.cfg.sample_hz)
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                self.step_once(now_mono=t0)
            except Exception as exc:
                logger.exception("Unhandled error in CoreEngine step: %s", exc)
            elapsed = time.monotonic() - t0
            sleep_for = max(0.005, period - elapsed)
            self._stop_event.wait(timeout=sleep_for)

    def _start_status_api(self) -> None:
        engine_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path not in ("/status", "/"):
                    self.send_response(404)
                    self.end_headers()
                    return
                fr = engine_ref.latest_frame
                body = json.dumps(
                    fr.to_dict() if fr else {"status": "starting"},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        try:
            self._http_server = HTTPServer((self.cfg.status_api_host, self.cfg.status_api_port), _Handler)
            self._http_thread = threading.Thread(
                target=self._http_server.serve_forever, name="ETS2StatusHTTP", daemon=True
            )
            self._http_thread.start()
        except OSError as exc:
            logger.warning("Could not start loopback status API: %s", exc)

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            self._map_generation += 1
            self.toll.reset()
            self.map_builder.cancel()
            self._watch_wake.set()
        if self._watch_thread:
            self._watch_thread.join(timeout=2.0)
        self.map_builder.wait(2.0)
        with self._lock:
            workers = list(self.toll.store.workers)
        for worker in workers:
            worker.join(timeout=5.0)
        if self._http_server is not None:
            self._http_server.shutdown()
            self._http_server.server_close()
            self._http_server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self.announcer.stop()
        self.timing.save_cache()
        self.recorder.close()
        self.highway_exit_logger.close()
        self.green_wave_logger.close()
        self.speed_assist_logger.close()
        self.map_index.close()
        self.telemetry_reader.close()
        self.semaphore_reader.close()
        self.route_reader.close()
        self.camera_reader.close()
