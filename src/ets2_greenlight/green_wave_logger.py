"""State-change diagnostic logger for Green Wave V2 (disabled by default; zero overhead when off)."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from .models import GreenWaveAdvice, PreviewState, TelemetrySnapshot


class GreenWaveDebugLogger:
    """Writes compact JSONL state-change records for Green Wave V2 debugging and offline analysis."""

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

        if self.enabled:
            try:
                self._open()
            except OSError:
                self.close()

    def _open(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.file_path = self.log_dir / f"green_wave_{ts}_{self.session_id}.jsonl"
        self._fh = self.file_path.open("a", encoding="utf-8")
        self._rotate()

    def _rotate(self) -> None:
        try:
            files = sorted(self.log_dir.glob("green_wave_*.jsonl"), key=lambda p: p.stat().st_mtime)
            while len(files) > self.max_files:
                old = files.pop(0)
                if old != self.file_path:
                    old.unlink(missing_ok=True)
        except OSError:
            pass

    def observe_frame(
        self,
        now_mono: float,
        telemetry: TelemetrySnapshot,
        preview: PreviewState,
        advice: GreenWaveAdvice,
    ) -> None:
        if not self.enabled or self._fh is None:
            return

        slot_a = preview.current
        slot_b = preview.next_intersection
        sig = (
            advice.active,
            advice.scope,
            advice.action,
            advice.direction_arrow,
            advice.display_min_kmh,
            advice.display_max_kmh,
            advice.reject_reason,
            advice.should_speak,
            advice.voice_event,
            advice.voice_dedup_reason,
            advice.opportunity_key,
            slot_a.intersection_id,
            slot_b.intersection_id,
        )
        if sig == self._last_sig:
            return
        self._last_sig = sig

        record = {
            "ts_mono": round(now_mono, 3),
            "speed_kmh": round(abs(telemetry.speed_kmh), 1),
            "limit_kmh": round(telemetry.speed_limit_mps * 3.6, 1),
            "ref_speed_kmh": advice.reference_speed_kmh,
            "a_ix": slot_a.intersection_id,
            "a_dist_m": round(slot_a.distance_m, 1) if slot_a.distance_m is not None else None,
            "a_err_m": round(slot_a.distance_error_m, 1) if slot_a.distance_m is not None else None,
            "a_state": slot_a.state,
            "a_rem_s": round(slot_a.raw_remaining_sec, 1) if slot_a.raw_remaining_sec is not None else None,
            "b_ix": slot_b.intersection_id,
            "b_dist_m": round(slot_b.distance_m, 1) if slot_b.distance_m is not None else None,
            "intervals_a": advice.intervals_a,
            "intervals_b": advice.intervals_b,
            "active": advice.active,
            "scope": advice.scope,
            "bounds": [advice.display_min_kmh, advice.display_max_kmh],
            "action": advice.action,
            "arrow": advice.direction_arrow,
            "hud_text": advice.hud_text,
            "basis": advice.basis_text,
            "reject_reason": advice.reject_reason,
            "opp_key": advice.opportunity_key,
            "should_speak": advice.should_speak,
            "voice_event": advice.voice_event,
            "voice_dedup": advice.voice_dedup_reason,
        }
        try:
            self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._fh.flush()
        except OSError:
            self.close()

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
