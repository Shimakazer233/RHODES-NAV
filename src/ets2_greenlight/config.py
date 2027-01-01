"""Configuration loading, validation, and persistence."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import json
from pathlib import Path
import sys
import uuid
from typing import Any


def _detect_project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


PROJECT_ROOT = _detect_project_root()
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default_config.json"
MAP_RUNTIME_MODES = ("standard", "smart_compat", "pure_sdk")


@dataclass
class AppConfig:
    lead_time_sec: float = 5.0
    audio_latency_sec: float = 0.12
    late_stop_min_sec: float = 4.5
    jump_skip_upper_sec: float = 5.6
    stop_speed_kmh: float = 1.0
    stop_hold_sec: float = 1.5
    exit_speed_kmh: float = 5.0
    search_radius_m: float = 100.0
    preview_max_distance_m: float = 1200.0
    lateral_corridor_m: float = 14.0
    facing_max_angle_deg: float = 45.0
    intersection_cluster_radius_m: float = 32.0
    sample_hz: float = 10.0
    heartbeat_timeout_sec: float = 1.5
    semaphore_facing_axis: str = "-z"
    strict_transition_verification: bool = True

    # Independent feature toggles
    voice_enabled: bool = True
    preview_enabled: bool = True
    greenwave_enabled: bool = True
    greenwave_voice_enabled: bool = True
    highway_exit_enabled: bool = True
    highway_exit_voice_enabled: bool = True
    highway_hud_enabled: bool = True
    highway_straight_hud_enabled: bool = True
    highway_straight_voice_enabled: bool = True
    always_on_top: bool = True

    # Speed limit assist (independent module; master default False for safe upgrade)
    toll_enabled: bool = False
    toll_voice_enabled: bool = False
    speed_assist_enabled: bool = False
    road_limit_notice_enabled: bool = True
    road_limit_voice_enabled: bool = True
    overspeed_visual_enabled: bool = True
    overspeed_tolerance_kmh: float = 5.0
    road_limit_display_sec: float = 5.0
    overspeed_display_sec: float = 8.0
    speed_assist_debug_log_enabled: bool = False
    speed_assist_debug_log_dir: str = "logs/speed_assist"
    speed_hud_x: int = -1
    speed_hud_y: int = 40

    # Highway exit & interchange advance notice parameters (1:1 game-world meters)
    highway_exit_config_version: int = 2
    highway_exit_lead_mode: str = "dynamic"  # "dynamic" | "fixed"
    highway_exit_lead_sec: float = 28.0
    highway_exit_buffer_m: float = 40.0
    highway_exit_fixed_distance_m: float = 650.0
    highway_exit_min_distance_m: float = 350.0
    highway_exit_max_distance_m: float = 900.0
    highway_exit_late_skip_m: float = 80.0
    highway_exit_min_speed_kmh: float = 30.0
    highway_exit_stable_sec: float = 0.4
    highway_exit_announce_service: bool = False
    highway_hud_show_distance_m: float = 1000.0
    highway_exit_diag_log_enabled: bool = True
    highway_exit_diag_log_dir: str = "logs/highway_exit"

    # Green wave parameters (V2 interval + comfort + kinematic model)
    greenwave_min_verified_cycles: int = 2
    greenwave_use_map_timing: bool = True
    greenwave_margin_start_sec: float = 1.0
    greenwave_margin_end_sec: float = 2.0
    greenwave_max_horizon_sec: float = 90.0
    greenwave_min_speed_kmh: float = 20.0
    greenwave_min_speed_limit_ratio: float = 0.70
    greenwave_max_drop_ratio: float = 0.20
    greenwave_max_drop_kmh: float = 10.0
    greenwave_max_boost_kmh: float = 10.0
    greenwave_reaction_sec: float = 1.5
    greenwave_comfort_accel_mps2: float = 0.5
    greenwave_max_decel_mps2: float = 1.2
    greenwave_display_confirm_sec: float = 0.5
    greenwave_stable_sec: float = 2.0
    greenwave_min_interval_width_kmh: float = 3.0
    greenwave_max_distance_error_ratio: float = 0.35
    greenwave_near_onset_enabled: bool = True
    greenwave_near_onset_max_distance_m: float = 150.0
    greenwave_near_onset_max_eta_sec: float = 12.0
    greenwave_near_onset_min_speed_kmh: float = 18.0
    greenwave_debug_log_enabled: bool = False
    greenwave_debug_log_dir: str = "logs/green_wave"

    # Minimalist driving HUD overlay settings
    start_in_driving_mode: bool = False
    hud_x: int = 40
    hud_y: int = 40
    hud_scale: float = 1.0
    hud_opacity: float = 0.85
    hud_show_distance_m: float = 400.0
    hud_auto_hide: bool = True
    hud_click_through: bool = True

    # Voice pack & audio paths (Section 3)
    audio_path: str = "assets/audio/green_soon_zh.wav"
    voice_packs_dir: str = "data/voice_packs"
    active_voice_pack: str = "builtin_default"
    voice_missing_fallback: str = "default_voice"  # default_voice | same_pack_generic | mute
    greenwave_speech_mode: str = "auto"  # auto | full_only | stitch_only

    # First-run setup wizard & game path overrides (optional; auto-detected when empty)
    first_run_completed: bool = False
    map_runtime_mode: str = "standard"  # "standard" | "smart_compat" | "pure_sdk"
    map_compat_mode: bool = False  # Pure SDK compatibility mode (highest-priority safety flag)
    smart_compat_notice_ack: bool = False  # One-time acknowledgment for experimental Smart Compat Mode
    timing_cache_path: str = "data/verified_timings.json"
    approved_mod_environment: str = ""  # Explicit consent for exactly one ordered environment
    map_index_path: str = "data/map_index_v2.sqlite"
    ets2_game_dir: str = ""
    ets2_docs_dir: str = ""

    # Recording & optional status API
    recording_enabled: bool = True
    recording_dir: str = "logs/sessions"
    max_session_files: int = 20
    max_session_mb: int = 200
    status_api_enabled: bool = False
    status_api_host: str = "127.0.0.1"
    status_api_port: int = 18962

    def __post_init__(self) -> None:
        if self.map_compat_mode:
            self.map_runtime_mode = "pure_sdk"
        elif self.map_runtime_mode == "pure_sdk":
            self.map_compat_mode = True

    @property
    def effective_map_runtime_mode(self) -> str:
        """Return effective runtime mode (`pure_sdk` always wins when `map_compat_mode=True`)."""
        if self.map_compat_mode:
            return "pure_sdk"
        if self.map_runtime_mode in MAP_RUNTIME_MODES:
            return self.map_runtime_mode
        return "standard"

    @property
    def allow_partial_map_index(self) -> bool:
        """True ONLY when user explicitly selected experimental Smart Compatibility Mode."""
        return self.effective_map_runtime_mode == "smart_compat"

    @property
    def cross_file_policy(self) -> str:
        """Conservative by default; `cautious_partial` ONLY in explicit Smart Compatibility Mode."""
        return "cautious_partial" if self.effective_map_runtime_mode == "smart_compat" else "conservative"

    def resolve_path(self, relative_or_abs: str) -> Path:
        p = Path(relative_or_abs)
        if p.is_absolute():
            return p
        return (PROJECT_ROOT / p).resolve()

    @property
    def trigger_threshold_sec(self) -> float:
        return max(0.5, self.lead_time_sec + max(0.0, self.audio_latency_sec))

    def validate(self) -> None:
        if not (1.0 <= self.lead_time_sec <= 15.0):
            raise ValueError(f"lead_time_sec out of range [1, 15]: {self.lead_time_sec}")
        if not (0.0 <= self.audio_latency_sec <= 2.0):
            raise ValueError(f"audio_latency_sec out of range [0, 2]: {self.audio_latency_sec}")
        if not (0.0 <= self.late_stop_min_sec <= self.lead_time_sec):
            raise ValueError(
                f"late_stop_min_sec ({self.late_stop_min_sec}) must be <= lead_time_sec ({self.lead_time_sec})"
            )
        if not (0.1 <= self.stop_speed_kmh <= 10.0):
            raise ValueError(f"stop_speed_kmh out of range: {self.stop_speed_kmh}")
        if not (0.2 <= self.stop_hold_sec <= 10.0):
            raise ValueError(f"stop_hold_sec out of range: {self.stop_hold_sec}")
        if self.exit_speed_kmh < self.stop_speed_kmh:
            raise ValueError("exit_speed_kmh must be >= stop_speed_kmh")
        if not (10.0 <= self.search_radius_m <= 500.0):
            raise ValueError(f"search_radius_m out of range: {self.search_radius_m}")
        if not (1.0 <= self.sample_hz <= 60.0):
            raise ValueError(f"sample_hz out of range: {self.sample_hz}")
        if self.semaphore_facing_axis not in ("-z", "+z"):
            raise ValueError(f"semaphore_facing_axis must be '-z' or '+z', got {self.semaphore_facing_axis!r}")
        if self.greenwave_min_verified_cycles < 1 or self.greenwave_min_verified_cycles > 10:
            raise ValueError("greenwave_min_verified_cycles out of range [1, 10]")
        if not (0.3 <= self.greenwave_min_speed_limit_ratio <= 0.95):
            raise ValueError(
                f"greenwave_min_speed_limit_ratio out of range [0.3, 0.95]: {self.greenwave_min_speed_limit_ratio}"
            )
        if not (0.05 <= self.greenwave_max_drop_ratio <= 0.6):
            raise ValueError(f"greenwave_max_drop_ratio out of range [0.05, 0.6]: {self.greenwave_max_drop_ratio}")
        if not (1.0 <= self.greenwave_max_drop_kmh <= 40.0):
            raise ValueError(f"greenwave_max_drop_kmh out of range [1, 40]: {self.greenwave_max_drop_kmh}")
        if not (0.0 <= self.greenwave_max_boost_kmh <= 30.0):
            raise ValueError(f"greenwave_max_boost_kmh out of range [0, 30]: {self.greenwave_max_boost_kmh}")
        if not (0.0 <= self.greenwave_reaction_sec <= 5.0):
            raise ValueError(f"greenwave_reaction_sec out of range [0, 5]: {self.greenwave_reaction_sec}")
        if not (0.1 <= self.greenwave_comfort_accel_mps2 <= 2.5):
            raise ValueError(
                f"greenwave_comfort_accel_mps2 out of range [0.1, 2.5]: {self.greenwave_comfort_accel_mps2}"
            )
        if not (0.2 <= self.greenwave_max_decel_mps2 <= 3.0):
            raise ValueError(f"greenwave_max_decel_mps2 out of range [0.2, 3.0]: {self.greenwave_max_decel_mps2}")
        if not (0.0 <= self.greenwave_display_confirm_sec <= 5.0):
            raise ValueError(
                f"greenwave_display_confirm_sec out of range [0, 5]: {self.greenwave_display_confirm_sec}"
            )
        if not (0.0 <= self.greenwave_stable_sec <= 10.0):
            raise ValueError(f"greenwave_stable_sec out of range [0, 10]: {self.greenwave_stable_sec}")
        if not (1.0 <= self.greenwave_min_interval_width_kmh <= 20.0):
            raise ValueError(
                f"greenwave_min_interval_width_kmh out of range [1, 20]: {self.greenwave_min_interval_width_kmh}"
            )
        if not (30.0 <= self.greenwave_near_onset_max_distance_m <= 300.0):
            raise ValueError(
                f"greenwave_near_onset_max_distance_m out of range [30, 300]: {self.greenwave_near_onset_max_distance_m}"
            )
        if not (3.0 <= self.greenwave_near_onset_max_eta_sec <= 30.0):
            raise ValueError(
                f"greenwave_near_onset_max_eta_sec out of range [3, 30]: {self.greenwave_near_onset_max_eta_sec}"
            )
        if not (10.0 <= self.greenwave_near_onset_min_speed_kmh <= 40.0):
            raise ValueError(
                f"greenwave_near_onset_min_speed_kmh out of range [10, 40]: {self.greenwave_near_onset_min_speed_kmh}"
            )
        if self.voice_missing_fallback not in ("default_voice", "same_pack_generic", "mute"):
            raise ValueError(f"invalid voice_missing_fallback: {self.voice_missing_fallback!r}")
        if self.greenwave_speech_mode not in ("auto", "full_only", "stitch_only"):
            raise ValueError(f"invalid greenwave_speech_mode: {self.greenwave_speech_mode!r}")
        if self.map_runtime_mode not in MAP_RUNTIME_MODES:
            raise ValueError(f"invalid map_runtime_mode: {self.map_runtime_mode!r}")
        if not (0.7 <= self.hud_scale <= 2.0):
            raise ValueError(f"hud_scale out of range [0.7, 2.0]: {self.hud_scale}")
        if not (0.25 <= self.hud_opacity <= 1.0):
            raise ValueError(f"hud_opacity out of range [0.25, 1.0]: {self.hud_opacity}")
        if not (50.0 <= self.hud_show_distance_m <= 2000.0):
            raise ValueError(f"hud_show_distance_m out of range [50, 2000]: {self.hud_show_distance_m}")
        if self.highway_exit_lead_mode not in ("dynamic", "fixed"):
            raise ValueError(f"invalid highway_exit_lead_mode: {self.highway_exit_lead_mode!r}")
        if not (5.0 <= self.highway_exit_lead_sec <= 60.0):
            raise ValueError(f"highway_exit_lead_sec out of range [5, 60]: {self.highway_exit_lead_sec}")
        if not (0.0 <= self.highway_exit_buffer_m <= 200.0):
            raise ValueError(f"highway_exit_buffer_m out of range [0, 200]: {self.highway_exit_buffer_m}")
        if not (200.0 <= self.highway_exit_fixed_distance_m <= 1000.0):
            raise ValueError(
                f"highway_exit_fixed_distance_m out of range [200, 1000]: {self.highway_exit_fixed_distance_m}"
            )
        if not (50.0 <= self.highway_exit_min_distance_m <= 600.0):
            raise ValueError(
                f"highway_exit_min_distance_m out of range [50, 600]: {self.highway_exit_min_distance_m}"
            )
        if not (300.0 <= self.highway_exit_max_distance_m <= 2000.0):
            raise ValueError(
                f"highway_exit_max_distance_m out of range [300, 2000]: {self.highway_exit_max_distance_m}"
            )
        if not (30.0 <= self.highway_exit_late_skip_m <= 200.0):
            raise ValueError(
                f"highway_exit_late_skip_m out of range [30, 200]: {self.highway_exit_late_skip_m}"
            )
        if not (300.0 <= self.highway_hud_show_distance_m <= 1800.0):
            raise ValueError(
                f"highway_hud_show_distance_m out of range [300, 1800]: {self.highway_hud_show_distance_m}"
            )
        if not (0.0 <= self.overspeed_tolerance_kmh <= 20.0):
            raise ValueError(
                f"overspeed_tolerance_kmh out of range [0, 20]: {self.overspeed_tolerance_kmh}"
            )
        if not (2.0 <= self.road_limit_display_sec <= 10.0):
            raise ValueError(
                f"road_limit_display_sec out of range [2, 10]: {self.road_limit_display_sec}"
            )
        if not (3.0 <= self.overspeed_display_sec <= 15.0):
            raise ValueError(
                f"overspeed_display_sec out of range [3, 15]: {self.overspeed_display_sec}"
            )

    def to_dict(self) -> dict[str, Any]:
        if self.map_compat_mode:
            self.map_runtime_mode = "pure_sdk"
        elif self.map_runtime_mode == "pure_sdk":
            self.map_compat_mode = True
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        valid_names = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid_names}

        # Legacy config upgrade (v1.3.x -> v1.4.0-beta):
        # Preserve conservative default (`standard`) unless legacy `map_compat_mode` was True (`pure_sdk`).
        if "map_runtime_mode" not in filtered:
            if bool(filtered.get("map_compat_mode", False)):
                filtered["map_runtime_mode"] = "pure_sdk"
                filtered["map_compat_mode"] = True
            else:
                filtered["map_runtime_mode"] = "standard"
                filtered["map_compat_mode"] = False
        else:
            mode = str(filtered["map_runtime_mode"] or "standard")
            if bool(filtered.get("map_compat_mode", False)):
                # Highest-priority safety override: `map_compat_mode=True` always resolves to `pure_sdk`
                filtered["map_runtime_mode"] = "pure_sdk"
                filtered["map_compat_mode"] = True
            elif mode == "pure_sdk":
                filtered["map_compat_mode"] = True
            elif mode in ("standard", "smart_compat"):
                filtered["map_compat_mode"] = False

        # Migrate Phase 2 default highway lead parameters (v1) -> Phase 3 defaults (v2)
        # ONLY when the saved value matches the exact old default, preserving any user-customized value!
        hw_cfg_ver = int(filtered.get("highway_exit_config_version", 1) or 1)
        if hw_cfg_ver < 2:
            if "highway_exit_lead_sec" in filtered and abs(float(filtered["highway_exit_lead_sec"]) - 18.0) < 1e-6:
                filtered["highway_exit_lead_sec"] = 28.0
            if (
                "highway_exit_min_distance_m" in filtered
                and abs(float(filtered["highway_exit_min_distance_m"]) - 250.0) < 1e-6
            ):
                filtered["highway_exit_min_distance_m"] = 350.0
            if (
                "highway_exit_max_distance_m" in filtered
                and abs(float(filtered["highway_exit_max_distance_m"]) - 600.0) < 1e-6
            ):
                filtered["highway_exit_max_distance_m"] = 900.0
            if (
                "highway_exit_fixed_distance_m" in filtered
                and abs(float(filtered["highway_exit_fixed_distance_m"]) - 450.0) < 1e-6
            ):
                filtered["highway_exit_fixed_distance_m"] = 650.0
            filtered["highway_exit_config_version"] = 2

        cfg = cls(**filtered)
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: Path | str | None = None) -> "AppConfig":
        cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
        if not cfg_path.exists():
            cfg = cls()
            cfg.validate()
            return cfg
        with cfg_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return cls.from_dict(raw)

    def save(self, path: Path | str | None = None) -> Path:
        self.validate()
        cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        temp = cfg_path.with_name(uuid.uuid4().hex + ".tmp")
        try:
            with temp.open("x", encoding="utf-8") as fh:
                json.dump(self.to_dict(), fh, ensure_ascii=False, indent=2)
            temp.replace(cfg_path)
        finally:
            temp.unlink(missing_ok=True)
        return cfg_path
