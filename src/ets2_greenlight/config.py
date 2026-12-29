"""Configuration loading, validation, and persistence."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import json
from pathlib import Path
import sys
from typing import Any


def _detect_project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


PROJECT_ROOT = _detect_project_root()
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default_config.json"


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
    always_on_top: bool = True

    # Green wave parameters (Section 2)
    greenwave_min_verified_cycles: int = 2
    greenwave_use_map_timing: bool = True
    greenwave_margin_start_sec: float = 1.0
    greenwave_margin_end_sec: float = 2.0
    greenwave_max_horizon_sec: float = 90.0
    greenwave_min_speed_kmh: float = 20.0
    greenwave_max_decel_mps2: float = 1.2
    greenwave_stable_sec: float = 2.0
    greenwave_max_distance_error_ratio: float = 0.35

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
    timing_cache_path: str = "data/verified_timings.json"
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
        if self.voice_missing_fallback not in ("default_voice", "same_pack_generic", "mute"):
            raise ValueError(f"invalid voice_missing_fallback: {self.voice_missing_fallback!r}")
        if self.greenwave_speech_mode not in ("auto", "full_only", "stitch_only"):
            raise ValueError(f"invalid greenwave_speech_mode: {self.greenwave_speech_mode!r}")
        if not (0.7 <= self.hud_scale <= 2.0):
            raise ValueError(f"hud_scale out of range [0.7, 2.0]: {self.hud_scale}")
        if not (0.25 <= self.hud_opacity <= 1.0):
            raise ValueError(f"hud_opacity out of range [0.25, 1.0]: {self.hud_opacity}")
        if not (50.0 <= self.hud_show_distance_m <= 2000.0):
            raise ValueError(f"hud_show_distance_m out of range [50, 2000]: {self.hud_show_distance_m}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        valid_names = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid_names}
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
        with cfg_path.open("w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, ensure_ascii=False, indent=2)
        return cfg_path
