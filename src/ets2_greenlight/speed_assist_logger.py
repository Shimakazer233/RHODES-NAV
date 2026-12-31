"""Optional state-change-driven debug JSONL logger for Speed Limit Assist (default OFF).

Only writes records when speed limit assist state actually changes or an audio lifecycle event
occurs, keeping runtime overhead near zero and log files compact.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from .models import RouteSnapshot, SpeedAssistSnapshot, TelemetrySnapshot


class SpeedAssistDebugLogger:
    """Writes compact JSONL state transitions to `<log_dir>/speed_assist_<ts>_<sid>.jsonl`."""

    def __init__(
        self,
        log_dir: Path | str,
        *,
        session_id: str,
        enabled: bool = False,
        max_files: int = 20,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.session_id = session_id
        self.enabled = bool(enabled)
        self.max_files = max(1, int(max_files))
        self.file_path: Path | None = None
        self._fh = None
        self._last_sig: tuple[Any, ...] | None = None
        self._event_count: int = 0

        if self.enabled:
            self._open()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        if self.enabled and self._fh is None:
            self._open()
        elif not self.enabled and self._fh is not None:
            self.close()

    def _open(self) -> None:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._prune_old_files()
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.file_path = self.log_dir / f"speed_assist_{ts}_{self.session_id}.jsonl"
            self._fh = self.file_path.open("a", encoding="utf-8")
            self._write_raw(
                {
                    "type": "session_start",
                    "session_id": self.session_id,
                    "started_local": datetime.now().isoformat(timespec="seconds"),
                    "log_path": str(self.file_path),
                }
            )
        except OSError:
            self._fh = None

    def _prune_old_files(self) -> None:
        try:
            files = sorted(self.log_dir.glob("speed_assist_*.jsonl"), key=lambda p: p.stat().st_mtime)
            while len(files) >= self.max_files:
                old = files.pop(0)
                try:
                    old.unlink()
                except OSError:
                    break
        except OSError:
            pass

    def _write_raw(self, payload: dict[str, Any]) -> None:
        if not self.enabled or self._fh is None:
            return
        try:
            self._fh.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._fh.flush()
            self._event_count += 1
        except OSError:
            pass

    def observe_frame(
        self,
        now_mono: float,
        tel: TelemetrySnapshot,
        route: RouteSnapshot,
        sa: SpeedAssistSnapshot,
    ) -> None:
        if not self.enabled:
            return
        if self._fh is None:
            self._open()
        dist_bucket = int(sa.ahead_distance_m // 50) if sa.ahead_distance_m is not None else None
        sig = (
            sa.enabled,
            sa.road_notice_enabled,
            sa.road_voice_enabled,
            sa.overspeed_enabled,
            sa.current_limit_kmh,
            sa.current_limit_trusted,
            sa.ahead_active,
            sa.ahead_limit_kmh,
            sa.ahead_zone_key,
            dist_bucket,
            sa.road_event_kind,
            sa.overspeed_state,
            sa.hud_mode,
            sa.hud_primary_limit_kmh,
            sa.hud_ahead_limit_kmh,
            sa.hud_overspeed_emphasis,
            sa.should_speak,
            sa.voice_event,
            sa.suppress_reason,
        )
        if sig == self._last_sig:
            return
        self._last_sig = sig
        self._write_raw(
            {
                "type": "state",
                "t": round(now_mono, 3),
                "road_voice_enabled": sa.road_voice_enabled,
                "speed_kmh": round(tel.speed_kmh, 1),
                "raw_limit_mps": sa.raw_speed_limit_mps,
                "trusted_limit_kmh": sa.current_limit_kmh,
                "limit_source": sa.current_limit_source,
                "ahead_limit_kmh": sa.ahead_limit_kmh,
                "ahead_source": sa.ahead_source,
                "ahead_dist_m": sa.ahead_distance_m,
                "ahead_zone_key": sa.ahead_zone_key,
                "ahead_hdg_diff": sa.ahead_heading_diff_deg,
                "route_hash": route.route_hash,
                "road_event": sa.road_event_kind,
                "road_reason": sa.road_event_reason,
                "overspeed_state": sa.overspeed_state,
                "overspeed_reason": sa.overspeed_reason,
                "suppress_reason": sa.suppress_reason,
                "hud_mode": sa.hud_mode,
                "hud_primary": sa.hud_primary_limit_kmh,
                "hud_ahead": sa.hud_ahead_limit_kmh,
                "hud_os_emphasis": sa.hud_overspeed_emphasis,
                "voice_event": sa.voice_event,
                "voice_limit": sa.voice_limit_kmh,
                "voice_approach_id": sa.voice_approach_id,
            }
        )

    def log_audio_event(
        self,
        stage: str,
        *,
        approach_id: str,
        voice_event: str,
        limit_kmh: int | None,
        event_mono: float,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if not self.enabled:
            return
        if self._fh is None:
            self._open()
        rec: dict[str, Any] = {
            "type": "audio",
            "stage": stage,
            "t": round(event_mono, 3),
            "approach_id": approach_id,
            "voice_event": voice_event,
            "limit_kmh": limit_kmh,
        }
        if extra:
            rec.update(extra)
        self._write_raw(rec)

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
