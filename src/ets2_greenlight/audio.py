"""Non-intrusive asynchronous PCM WAV playback engine using Windows winmm waveOut.

Uses an independent waveOut audio stream per playback so it mixes cleanly alongside
ETS2 engine audio, in-game radio, CarPlay/Spotify/browser audio without preempting
other sounds (unlike synchronous or shared PlaySound).

Supports:
- Preloaded file-backed WAV (backward compatible with v0.1 tests)
- In-memory PcmClip buffers (full clips and stitched Mandarin phrases from VoicePackManager)
- Race-free per-request active preemption:
    STOP (10) > NAV_EXIT (7) > GREENWAVE (5)
  Higher-priority events immediately abort lower-priority active playback via per-playback
  cancellation events + `waveOutReset`, without risking cancelling the newly queued higher-
  priority clip!
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import logging
from pathlib import Path
import queue
from contextlib import nullcontext
import sys
import threading
import time
from typing import Callable
import wave

from .voice_pack import PcmClip


logger = logging.getLogger(__name__)

PRIORITY_TOLL = 4
PRIORITY_GREENWAVE = 5
PRIORITY_SPEED_LIMIT = 6
PRIORITY_NAV_EXIT = 7
PRIORITY_STOP = 10


@dataclass
class AudioPlaybackResult:
    played: bool
    reason: str
    request_mono: float
    audio_start_mono: float | None = None
    dispatch_latency_ms: float | None = None
    duration_ms: float | None = None
    clip_label: str = ""
    priority: int = PRIORITY_STOP
    preempted: bool = False


@dataclass
class _LoadedWav:
    label: str
    channels: int
    sample_width: int
    frame_rate: int
    pcm_bytes: bytes
    duration_sec: float


@dataclass
class _PlayRequest:
    request_mono: float
    wav: _LoadedWav
    priority: int
    recheck_fn: Callable[[], bool] | None
    on_done: Callable[[AudioPlaybackResult], None] | None
    on_start: Callable[[float, str], None] | None = None
    tag: str = ""
    start_guard: object | None = None
    cancel_evt: threading.Event = field(default_factory=threading.Event)


if sys.platform == "win32":
    _winmm = ctypes.WinDLL("winmm")

    _HWAVEOUT = ctypes.c_void_p
    _LPHWAVEOUT = ctypes.POINTER(_HWAVEOUT)
    _WAVE_MAPPER = ctypes.c_uint(0xFFFFFFFF)
    _WAVE_FORMAT_PCM = 1
    _CALLBACK_NULL = 0x00000000
    _WHDR_DONE = 0x00000001

    class _WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_uint),
            ("nAvgBytesPerSec", ctypes.c_uint),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    class _WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", ctypes.c_uint),
            ("dwBytesRecorded", ctypes.c_uint),
            ("dwUser", ctypes.c_void_p),
            ("dwFlags", ctypes.c_uint),
            ("dwLoops", ctypes.c_uint),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_void_p),
        ]

    _winmm.waveOutOpen.argtypes = [
        _LPHWAVEOUT,
        ctypes.c_uint,
        ctypes.POINTER(_WAVEFORMATEX),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint,
    ]
    _winmm.waveOutOpen.restype = ctypes.c_uint

    _winmm.waveOutPrepareHeader.argtypes = [_HWAVEOUT, ctypes.POINTER(_WAVEHDR), ctypes.c_uint]
    _winmm.waveOutPrepareHeader.restype = ctypes.c_uint

    _winmm.waveOutWrite.argtypes = [_HWAVEOUT, ctypes.POINTER(_WAVEHDR), ctypes.c_uint]
    _winmm.waveOutWrite.restype = ctypes.c_uint

    _winmm.waveOutUnprepareHeader.argtypes = [_HWAVEOUT, ctypes.POINTER(_WAVEHDR), ctypes.c_uint]
    _winmm.waveOutUnprepareHeader.restype = ctypes.c_uint

    _winmm.waveOutReset.argtypes = [_HWAVEOUT]
    _winmm.waveOutReset.restype = ctypes.c_uint

    _winmm.waveOutClose.argtypes = [_HWAVEOUT]
    _winmm.waveOutClose.restype = ctypes.c_uint
else:
    _winmm = None


def _wav_from_pcm_clip(clip: PcmClip) -> _LoadedWav:
    return _LoadedWav(
        label=clip.resolved_label or clip.clip_id,
        channels=clip.channels,
        sample_width=clip.sample_width,
        frame_rate=clip.sample_rate,
        pcm_bytes=clip.pcm_bytes,
        duration_sec=clip.duration_ms / 1000.0,
    )


class VoiceAnnouncer:
    """Asynchronous, preloaded, priority-aware, race-free preemptable voice announcer."""

    def __init__(
        self,
        wav_path: Path | str,
        *,
        dry_run: bool = False,
        simulate_dry_run_duration: bool = False,
    ) -> None:
        self._wav_path = Path(wav_path)
        self._dry_run = dry_run
        self._simulate_dry_run_duration = simulate_dry_run_duration
        self._wav: _LoadedWav | None = None
        self._load_error: str = ""
        self._queue: queue.Queue[_PlayRequest] = queue.Queue(maxsize=4)
        self._stop_event = threading.Event()
        self._active_hwo: ctypes.c_void_p | None = None
        self._active_priority: int = 0
        self._active_tag: str = ""
        self._active_cancel_evt: threading.Event | None = None
        self._lock = threading.Lock()
        # The worker and synchronous auditions share one active waveOut handle.
        # Cancellation must remain possible while a clip owns this lock.
        self._playback_lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self.last_result: AudioPlaybackResult | None = None

        self.reload(self._wav_path)

    @property
    def busy(self) -> bool:
        return self._playback_lock.locked() or not self._queue.empty()

    @property
    def is_ready(self) -> bool:
        return self._wav is not None

    @property
    def load_error(self) -> str:
        return self._load_error

    @property
    def duration_ms(self) -> float:
        return (self._wav.duration_sec * 1000.0) if self._wav else 0.0

    def reload(self, wav_path: Path | str) -> bool:
        p = Path(wav_path)
        self._wav_path = p
        if not p.exists():
            self._wav = None
            self._load_error = f"audio_file_missing:{p.name}"
            logger.warning("Audio file missing (%s); voice disabled, probe/preview unaffected.", p)
            return False
        try:
            with wave.open(str(p), "rb") as wf:
                channels = wf.getnchannels()
                sample_width = wf.getsampwidth()
                frame_rate = wf.getframerate()
                n_frames = wf.getnframes()
                pcm_bytes = wf.readframes(n_frames)
            if sample_width not in (1, 2) or not pcm_bytes:
                self._wav = None
                self._load_error = "unsupported_or_empty_pcm_wav"
                return False
            self._wav = _LoadedWav(
                label=p.name,
                channels=channels,
                sample_width=sample_width,
                frame_rate=frame_rate,
                pcm_bytes=pcm_bytes,
                duration_sec=n_frames / float(frame_rate),
            )
            self._load_error = ""
            return True
        except Exception as exc:
            self._wav = None
            self._load_error = f"wav_load_error:{type(exc).__name__}"
            logger.warning("Failed to load audio %s: %s", p, exc)
            return False

    def load_pcm_clip_as_default(self, clip: PcmClip | None) -> bool:
        if clip is None:
            self._wav = None
            self._load_error = "clip_missing"
            return False
        self._wav = _wav_from_pcm_clip(clip)
        self._load_error = ""
        return True

    def start(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(target=self._run_worker, name="ETS2VoiceWorker", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self.cancel_pending()
        self._stop_event.set()
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=1.5)
        self._worker = None

    def cancel_pending(
        self,
        *,
        max_priority: int = 999,
        reason: str = "cancelled_before_play",
        abort_active: bool = True,
        include_audition: bool = True,
    ) -> None:
        """Clear queued audio with priority <= max_priority, and optionally abort active playback."""
        dropped: list[_PlayRequest] = []
        with self._lock:
            kept: list[_PlayRequest] = []
            while True:
                try:
                    req = self._queue.get_nowait()
                    if req.priority > max_priority:
                        kept.append(req)
                    else:
                        req.cancel_evt.set()
                        dropped.append(req)
                except queue.Empty:
                    break
            for req in kept:
                try:
                    self._queue.put_nowait(req)
                except queue.Full:
                    break

            if (
                abort_active
                and 0 < self._active_priority <= max_priority
                and (include_audition or self._active_tag != "audition")
            ):
                if self._active_cancel_evt is not None:
                    self._active_cancel_evt.set()
                if _winmm is not None and self._active_hwo is not None:
                    try:
                        _winmm.waveOutReset(self._active_hwo)
                    except Exception:
                        pass

        for req in dropped:
            res = AudioPlaybackResult(
                played=False,
                reason=reason,
                request_mono=req.request_mono,
                clip_label=req.wav.label,
                priority=req.priority,
                preempted=(reason == "preempted_by_higher_priority"),
            )
            self.last_result = res
            if req.on_done:
                try:
                    req.on_done(res)
                except Exception:
                    pass

    def cancel_by_tag(
        self,
        tag: str,
        *,
        reason: str = "cancelled_by_tag",
        abort_active: bool = True,
    ) -> int:
        """Cancel ONLY queued (and optionally active) audio requests matching `tag`, never touching other features."""
        if not tag:
            return 0
        dropped: list[_PlayRequest] = []
        with self._lock:
            kept: list[_PlayRequest] = []
            while True:
                try:
                    req = self._queue.get_nowait()
                    if req.tag == tag:
                        req.cancel_evt.set()
                        dropped.append(req)
                    else:
                        kept.append(req)
                except queue.Empty:
                    break
            for req in kept:
                try:
                    self._queue.put_nowait(req)
                except queue.Full:
                    break

            if abort_active and self._active_priority > 0 and self._active_tag == tag:
                if self._active_cancel_evt is not None:
                    self._active_cancel_evt.set()
                if _winmm is not None and self._active_hwo is not None:
                    try:
                        _winmm.waveOutReset(self._active_hwo)
                    except Exception:
                        pass

        for req in dropped:
            res = AudioPlaybackResult(
                played=False,
                reason=reason,
                request_mono=req.request_mono,
                clip_label=req.wav.label,
                priority=req.priority,
                preempted=False,
            )
            self.last_result = res
            if req.on_done:
                try:
                    req.on_done(res)
                except Exception:
                    pass
        return len(dropped)

    def trigger_async(
        self,
        *,
        request_mono: float | None = None,
        recheck_fn: Callable[[], bool] | None = None,
        on_done: Callable[[AudioPlaybackResult], None] | None = None,
        on_start: Callable[[float, str], None] | None = None,
        clip: PcmClip | None = None,
        priority: int = PRIORITY_STOP,
        tag: str = "",
        start_guard=None,
    ) -> bool:
        req_ts = time.monotonic() if request_mono is None else request_mono
        wav_obj = _wav_from_pcm_clip(clip) if clip is not None else self._wav
        if wav_obj is None:
            res = AudioPlaybackResult(
                played=False,
                reason=self._load_error or "audio_not_ready",
                request_mono=req_ts,
                priority=priority,
            )
            self.last_result = res
            if on_done:
                on_done(res)
            return False

        # Lower-priority request must NEVER preempt higher-priority active audio!
        with self._lock:
            if self._active_priority > priority:
                res = AudioPlaybackResult(
                    played=False,
                    reason="suppressed_by_higher_priority_audio",
                    request_mono=req_ts,
                    clip_label=wav_obj.label,
                    priority=priority,
                )
                self.last_result = res
                if on_done:
                    on_done(res)
                return False

        if self._worker is None or not self._worker.is_alive():
            self.start()

        # Preempt any queued/active lower-priority audio:
        # - STOP (10) preempts all queued & active audio (<= 10)
        # - NAV_EXIT (7) preempts active/queued GREENWAVE (< 7), drops equal queued NAV_EXIT, preserves STOP
        # - GREENWAVE (5) drops equal queued GREENWAVE, never preempts NAV_EXIT or STOP
        if priority >= PRIORITY_STOP:
            self.cancel_pending(max_priority=priority, reason="preempted_by_higher_priority")
        else:
            if priority >= PRIORITY_GREENWAVE:
                self.cancel_pending(max_priority=priority - 1, reason="preempted_by_higher_priority")
            # Drop only queued equal/lower priority requests while preserving higher-priority queued items
            kept: list[_PlayRequest] = []
            dropped_eq: list[_PlayRequest] = []
            with self._lock:
                while True:
                    try:
                        existing = self._queue.get_nowait()
                        if existing.priority > priority:
                            kept.append(existing)
                        else:
                            existing.cancel_evt.set()
                            dropped_eq.append(existing)
                    except queue.Empty:
                        break
                for k in kept:
                    try:
                        self._queue.put_nowait(k)
                    except queue.Full:
                        pass
            for dreq in dropped_eq:
                if dreq.on_done:
                    try:
                        dreq.on_done(
                            AudioPlaybackResult(
                                played=False,
                                reason="replaced_by_newer_same_priority",
                                request_mono=dreq.request_mono,
                                clip_label=dreq.wav.label,
                                priority=dreq.priority,
                            )
                        )
                    except Exception:
                        pass
            if kept:
                res = AudioPlaybackResult(
                    played=False,
                    reason="suppressed_by_queued_higher_priority",
                    request_mono=req_ts,
                    clip_label=wav_obj.label,
                    priority=priority,
                )
                self.last_result = res
                if on_done:
                    on_done(res)
                return False

        new_req = _PlayRequest(
            request_mono=req_ts,
            wav=wav_obj,
            priority=priority,
            recheck_fn=recheck_fn,
            on_done=on_done,
            on_start=on_start,
            tag=tag,
            start_guard=start_guard,
        )
        try:
            self._queue.put_nowait(new_req)
            return True
        except queue.Full:
            return False

    def play_blocking_test(self, clip: PcmClip | None = None) -> AudioPlaybackResult:
        """Play once synchronously (for CLI test-audio, UI audition, and latency measurement)."""
        req_ts = time.monotonic()
        wav_obj = _wav_from_pcm_clip(clip) if clip is not None else self._wav
        if wav_obj is None:
            return AudioPlaybackResult(
                played=False,
                reason=self._load_error or "audio_not_ready",
                request_mono=req_ts,
            )
        with self._playback_lock:
            res = self._play_pcm_now(
                req_ts,
                wav_obj,
                priority=PRIORITY_STOP,
                cancel_evt=threading.Event(),
                on_start=None,
                tag="audition",
            )
        self.last_result = res
        return res

    def _run_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                req = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue

            if req.cancel_evt.is_set() or self._stop_event.is_set():
                res = AudioPlaybackResult(
                    played=False,
                    reason="cancelled_before_play",
                    request_mono=req.request_mono,
                    clip_label=req.wav.label,
                    priority=req.priority,
                )
                self.last_result = res
                if req.on_done:
                    req.on_done(res)
                continue

            with self._playback_lock:
                if req.recheck_fn is not None and not req.recheck_fn():
                    res = AudioPlaybackResult(
                        played=False,
                        reason="recheck_failed_before_play",
                        request_mono=req.request_mono,
                        clip_label=req.wav.label,
                        priority=req.priority,
                    )
                else:
                    res = self._play_pcm_now(
                        req.request_mono,
                        req.wav,
                        priority=req.priority,
                        cancel_evt=req.cancel_evt,
                        on_start=req.on_start,
                        tag=req.tag,
                        start_guard=req.start_guard,
                        recheck=req.recheck_fn,
                    )
            self.last_result = res
            if req.on_done:
                req.on_done(res)

    def _play_pcm_now(
        self,
        request_mono: float,
        wav: _LoadedWav,
        *,
        priority: int,
        cancel_evt: threading.Event,
        on_start: Callable[[float, str], None] | None,
        tag: str = "",
        start_guard=None,
        recheck=None,
    ) -> AudioPlaybackResult:
        if self._dry_run or _winmm is None:
            with self._lock:
                self._active_priority = priority
                self._active_tag = tag
                self._active_cancel_evt = cancel_evt
            try:
                start_mono = time.monotonic()
                if on_start is not None:
                    try:
                        on_start(start_mono, wav.label)
                    except Exception:
                        pass
                was_preempted = False
                if self._simulate_dry_run_duration and wav.duration_sec > 0.0:
                    deadline = start_mono + wav.duration_sec
                    while time.monotonic() < deadline:
                        if cancel_evt.is_set() or self._stop_event.is_set():
                            was_preempted = True
                            break
                        time.sleep(0.005)
                return AudioPlaybackResult(
                    played=True,
                    reason="preempted" if was_preempted else ("dry_run_ok" if self._dry_run else "non_windows_noop"),
                    request_mono=request_mono,
                    audio_start_mono=start_mono,
                    dispatch_latency_ms=round((start_mono - request_mono) * 1000.0, 2),
                    duration_ms=round(wav.duration_sec * 1000.0, 1),
                    clip_label=wav.label,
                    priority=priority,
                    preempted=was_preempted,
                )
            finally:
                with self._lock:
                    if self._active_cancel_evt is cancel_evt:
                        self._active_priority = 0
                        self._active_tag = ""
                        self._active_cancel_evt = None

        wfx = _WAVEFORMATEX()
        wfx.wFormatTag = _WAVE_FORMAT_PCM
        wfx.nChannels = wav.channels
        wfx.nSamplesPerSec = wav.frame_rate
        wfx.wBitsPerSample = wav.sample_width * 8
        wfx.nBlockAlign = wav.channels * wav.sample_width
        wfx.nAvgBytesPerSec = wav.frame_rate * wfx.nBlockAlign
        wfx.cbSize = 0

        hwo = _HWAVEOUT()
        pcm_buf = ctypes.create_string_buffer(wav.pcm_bytes)
        hdr = _WAVEHDR()
        hdr.lpData = ctypes.cast(pcm_buf, ctypes.c_char_p)
        hdr.dwBufferLength = len(wav.pcm_bytes)

        # Register before opening the device so a STOP during open can still preempt.
        with self._lock:
            self._active_priority = priority
            self._active_tag = tag
            self._active_cancel_evt = cancel_evt

        try:
            rc = _winmm.waveOutOpen(ctypes.byref(hwo), _WAVE_MAPPER, ctypes.byref(wfx), None, None, _CALLBACK_NULL)
            if rc != 0:
                return AudioPlaybackResult(
                    played=False,
                    reason=f"waveOutOpen_failed_{rc}",
                    request_mono=request_mono,
                    clip_label=wav.label,
                    priority=priority,
                )
            with self._lock:
                self._active_hwo = hwo

            rc = _winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if rc != 0:
                return AudioPlaybackResult(
                    played=False,
                    reason=f"waveOutPrepareHeader_failed_{rc}",
                    request_mono=request_mono,
                    clip_label=wav.label,
                    priority=priority,
                )

            # Serialize final eligibility and successful submission with channel cancellation.
            with start_guard or nullcontext():
                if cancel_evt.is_set() or self._stop_event.is_set() or (start_guard and recheck and not recheck()):
                    _winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    return AudioPlaybackResult(
                        played=False,
                        reason="cancelled_before_write",
                        request_mono=request_mono,
                        clip_label=wav.label,
                        priority=priority,
                        preempted=True,
                    )

                start_mono = time.monotonic()
                rc = _winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                if rc != 0:
                    _winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    return AudioPlaybackResult(
                        played=False,
                        reason=f"waveOutWrite_failed_{rc}",
                        request_mono=request_mono,
                        clip_label=wav.label,
                        priority=priority,
                    )

                if on_start is not None:
                    try:
                        on_start(start_mono, wav.label)
                    except Exception:
                        pass
            was_preempted = False
            deadline = start_mono + wav.duration_sec + 1.0
            while not (hdr.dwFlags & _WHDR_DONE):
                if cancel_evt.is_set() or self._stop_event.is_set():
                    was_preempted = True
                    _winmm.waveOutReset(hwo)
                    break
                if time.monotonic() > deadline:
                    _winmm.waveOutReset(hwo)
                    break
                time.sleep(0.010)

            # A reset from another thread can set WHDR_DONE before the next poll.
            was_preempted = was_preempted or cancel_evt.is_set()
            _winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            return AudioPlaybackResult(
                played=True,
                reason="preempted" if was_preempted else "ok",
                request_mono=request_mono,
                audio_start_mono=start_mono,
                dispatch_latency_ms=round((start_mono - request_mono) * 1000.0, 2),
                duration_ms=round(wav.duration_sec * 1000.0, 1),
                clip_label=wav.label,
                priority=priority,
                preempted=was_preempted,
            )
        finally:
            with self._lock:
                if self._active_cancel_evt is cancel_evt:
                    self._active_hwo = None
                    self._active_priority = 0
                    self._active_tag = ""
                    self._active_cancel_evt = None
            if hwo.value:
                _winmm.waveOutClose(hwo)
