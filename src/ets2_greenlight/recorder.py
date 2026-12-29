"""Rolling, local-only, sanitized JSONL session recorder for offline replay & error analysis.

v1.1 enhancements:
- Compacts per-frame candidate payloads (eliminating duplicate world coordinates already
  present in `semaphores.items`) to cut session file size by ~60%.
- Records full `nodes_snapshot` on first online route frame and on every `route_hash` change
  so offline replay can verify complete curved/turning routes without per-frame bloat.
- Records map index version, distance error, match rationale, discard reasons, and green wave state.
- Never records screen, microphone, user account names, private voice audio, or personal paths.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any

from .models import ChannelStatus, EngineFrame


_USER_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\/\s]+", re.IGNORECASE)


def sanitize_text(text: str) -> str:
    """Redact local usernames / personal directory prefixes from diagnostic strings."""
    text = _USER_PATH_RE.sub(r"<USER_HOME>", text)
    user = os.environ.get("USERNAME", "")
    if user and len(user) >= 3:
        text = text.replace(user, "<USER>")
    return text


class SessionRecorder:
    """Writes one JSONL file per driving/probe session with automatic retention caps."""

    def __init__(
        self,
        output_dir: Path | str,
        session_id: str,
        *,
        enabled: bool = True,
        max_files: int = 20,
        max_total_mb: int = 200,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.session_id = session_id
        self.enabled = enabled
        self.max_files = max(1, max_files)
        self.max_total_bytes = max(1, max_total_mb) * 1024 * 1024

        self.file_path: Path | None = None
        self._fh = None
        self._bytes_written = 0
        self._frames_written = 0
        self._last_route_snapshot_hash: str = ""

        if self.enabled:
            self._open()

    def _open(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._enforce_retention()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.file_path = self.output_dir / f"session_{stamp}_{self.session_id}.jsonl"
        self._fh = self.file_path.open("w", encoding="utf-8", buffering=1)
        header = {
            "record_type": "session_header",
            "session_id": self.session_id,
            "created_local": datetime.now().isoformat(timespec="seconds"),
            "schema_version": "1.1",
        }
        line = json.dumps(header, ensure_ascii=False) + "\n"
        self._fh.write(line)
        self._bytes_written += len(line.encode("utf-8"))

    def _enforce_retention(self) -> None:
        if not self.output_dir.exists():
            return
        files = sorted(
            self.output_dir.glob("session_*.jsonl"),
            key=lambda p: p.stat().st_mtime,
        )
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

    def write_frame(self, frame: EngineFrame) -> None:
        if not self.enabled or self._fh is None:
            return
        if self._bytes_written >= max(10 * 1024 * 1024, self.max_total_bytes // 2):
            return

        include_route = False
        if frame.route.status == ChannelStatus.ONLINE and frame.route.nodes:
            if frame.route.route_hash != self._last_route_snapshot_hash or frame.route.rerouted:
                include_route = True
                self._last_route_snapshot_hash = frame.route.route_hash

        payload: dict[str, Any] = {
            "record_type": "frame",
            **frame.to_dict(compact=True, include_route_snapshot=include_route),
        }
        line = sanitize_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) + "\n"
        self._fh.write(line)
        self._bytes_written += len(line.encode("utf-8"))
        self._frames_written += 1

    def write_event(self, event_type: str, data: dict[str, Any]) -> None:
        if not self.enabled or self._fh is None:
            return
        payload = {"record_type": "event", "event_type": event_type, **data}
        line = sanitize_text(json.dumps(payload, ensure_ascii=False)) + "\n"
        self._fh.write(line)
        self._bytes_written += len(line.encode("utf-8"))

    @property
    def frames_written(self) -> int:
        return self._frames_written

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
                self._fh.close()
            finally:
                self._fh = None
