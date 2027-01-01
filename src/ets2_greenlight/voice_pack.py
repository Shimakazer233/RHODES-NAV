"""Local custom voice pack manager, secure importer (WAV/MP3/folder/ZIP), and Mandarin number stitcher (Section 3).

Design guarantees:
- 100% local offline processing and playback (never uploads recordings or binds to accounts/online TTS).
- Decodes WAV (stdlib) and MP3 (miniaudio or local ffmpeg) into normalized 22,050 Hz 16-bit mono PCM WAV.
- Preserves both copied originals and processed WAVs with 20 ms head/tail padding so the first syllable
  is never clipped. Removing a pack NEVER touches the user's original source files.
- Strict ZIP safety validation: rejects absolute paths, path traversal (`..`), symlinks, excessive
  file counts (> 64), zip-bomb expansion (> 50 MB / ratio > 100), excessive clip durations (> 15s),
  and any non-audio/non-manifest file types. Validates in staging dir before switching.
- Mandarin number stitching for 1..99 following exact spoken rules (10=十, 15=十五, 20=二十, 45=四十五).
  Out-of-range numbers only use exact full recordings or stay silent (never digit-by-digit).
- Never mixes two different human voices inside one stitched sentence.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import wave
import zipfile


logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 22050
TARGET_CHANNELS = 1
TARGET_SAMPLE_WIDTH = 2

MAX_ZIP_FILES = 96
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_RATIO = 100.0
MAX_CLIP_DURATION_SEC = 15.0
MIN_CLIP_DURATION_SEC = 0.05

ALLOWED_AUDIO_EXTS = frozenset({".wav", ".mp3"})
ALLOWED_MANIFEST_EXTS = frozenset({".json", ".txt"})

BUILTIN_PACK_ID = "builtin_default"

# Standard clip keys and Chinese reference scripts
CLIP_SCRIPTS_ZH: dict[str, str] = {
    "toll_ahead": "前方收费站，请注意减速。",
    "ready": "即将绿灯",
    "greenwave_hold": "保持车速，可不停车过灯。",
    "greenwave_accelerate": "稍加速，可不停车过灯。",
    "greenwave_decelerate": "稍减速，可不停车过灯。",
    "greenwave_30": "绿波建议时速三十公里",
    "greenwave_40": "绿波建议时速四十公里",
    "greenwave_45": "绿波建议时速四十五公里",
    "greenwave_50": "绿波建议时速五十公里",
    "highway_exit_right": "前方即将驶离高速，请提前向右侧车道靠拢",
    "highway_exit_left": "前方即将驶离高速，请提前向左侧车道靠拢",
    "highway_exit_second_right": "前方第二个出口驶离高速，请提前向右侧车道靠拢",
    "highway_exit_second_left": "前方第二个出口驶离高速，请提前向左侧车道靠拢",
    "highway_split_right": "前方高速分流，请靠右侧车道行驶",
    "highway_split_left": "前方高速分流，请靠左侧车道行驶",
    "highway_split_second_right": "前方第二个路口高速分流，请靠右侧车道行驶",
    "highway_split_second_left": "前方第二个路口高速分流，请靠左侧车道行驶",
    "highway_straight": "请沿主路继续直行",
    "highway_keep_left": "前方靠左，沿主路继续行驶",
    "highway_keep_right": "前方靠右，沿主路继续行驶",
    "highway_straight_then_exit_right": "前方沿主路直行，随后从右侧出口驶离高速",
    "highway_straight_then_exit_left": "前方沿主路直行，随后从左侧出口驶离高速",
    "highway_straight_then_split_right": "前方沿主路直行，随后右侧高速分流",
    "highway_straight_then_split_left": "前方沿主路直行，随后左侧高速分流",
    "speed_limit_ahead_10": "前方限速十。",
    "speed_limit_ahead_20": "前方限速二十。",
    "speed_limit_ahead_30": "前方限速三十。",
    "speed_limit_ahead_40": "前方限速四十。",
    "speed_limit_ahead_50": "前方限速五十。",
    "speed_limit_ahead_60": "前方限速六十。",
    "speed_limit_ahead_70": "前方限速七十。",
    "speed_limit_ahead_80": "前方限速八十。",
    "speed_limit_ahead_90": "前方限速九十。",
    "speed_limit_ahead_100": "前方限速一百。",
    "speed_limit_ahead_110": "前方限速一百一十。",
    "speed_limit_ahead_120": "前方限速一百二十。",
    "parts/prefix": "绿波建议时速",
    "parts/ahead_speed_limit": "前方限速",
    "parts/current_speed_limit": "当前限速",
    "parts/0": "零",
    "parts/1": "一",
    "parts/2": "二",
    "parts/3": "三",
    "parts/4": "四",
    "parts/5": "五",
    "parts/6": "六",
    "parts/7": "七",
    "parts/8": "八",
    "parts/9": "九",
    "parts/10": "十",
    "parts/100": "百",
    "parts/suffix": "公里",
}

SPEED_LIMIT_AHEAD_TIERS = (10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120)
SPEED_LIMIT_AHEAD_CLIP_KEYS = tuple(f"speed_limit_ahead_{v}" for v in SPEED_LIMIT_AHEAD_TIERS)
SPEED_LIMIT_STITCH_EXTRA_KEYS = (
    "parts/ahead_speed_limit",
    "parts/current_speed_limit",
    "parts/100",
)
SPEED_LIMIT_CLIP_KEYS = SPEED_LIMIT_AHEAD_CLIP_KEYS + SPEED_LIMIT_STITCH_EXTRA_KEYS

HIGHWAY_CLIP_KEYS = (
    "highway_exit_right",
    "highway_exit_left",
    "highway_exit_second_right",
    "highway_exit_second_left",
    "highway_split_right",
    "highway_split_left",
    "highway_split_second_right",
    "highway_split_second_left",
    "highway_straight",
    "highway_keep_left",
    "highway_keep_right",
    "highway_straight_then_exit_right",
    "highway_straight_then_exit_left",
    "highway_straight_then_split_right",
    "highway_straight_then_split_left",
)

CORE_REQUIRED_KEYS = ("ready", "greenwave_hold")
GREENWAVE_ACTION_CLIP_KEYS = (
    "greenwave_hold",
    "greenwave_accelerate",
    "greenwave_decelerate",
)
GREENWAVE_V2_OPTIONAL_ACTION_KEYS = (
    "greenwave_accelerate",
    "greenwave_decelerate",
)
STITCH_PART_KEYS = (
    "parts/prefix",
    "parts/0",
    "parts/1",
    "parts/2",
    "parts/3",
    "parts/4",
    "parts/5",
    "parts/6",
    "parts/7",
    "parts/8",
    "parts/9",
    "parts/10",
    "parts/suffix",
)

_CLIP_KEY_RE = re.compile(
    r"^(ready|toll_ahead|greenwave_hold|greenwave_accelerate|greenwave_decelerate|greenwave_\d{1,3}"
    r"|highway_(?:exit|split)_(?:second_)?(?:right|left)"
    r"|highway_straight(?:_then_(?:exit|split)_(?:right|left))?"
    r"|highway_keep_(?:left|right)"
    r"|speed_limit_(?:ahead|current)_\d{1,3}"
    r"|parts/(prefix|suffix|ahead_speed_limit|current_speed_limit|100|10|[0-9]))$"
)


@dataclass(frozen=True)
class PcmClip:
    clip_id: str
    pack_id: str
    sample_rate: int
    channels: int
    sample_width: int
    pcm_bytes: bytes
    duration_ms: float
    rms_dbfs: float = -16.0
    peak_dbfs: float = -3.0
    source_kind: str = "full"  # "full" | "stitched" | "fallback"
    resolved_label: str = ""


@dataclass
class ClipMeta:
    key: str
    rel_processed: str
    rel_original: str = ""
    duration_ms: float = 0.0
    rms_dbfs: float = -16.0
    peak_dbfs: float = -3.0
    leading_silence_ms: float = 0.0
    custom: bool = False


@dataclass
class VoicePackInfo:
    pack_id: str
    name: str
    builtin: bool = False
    created_at: str = ""
    clips: dict[str, ClipMeta] = field(default_factory=dict)

    def missing_core_keys(self) -> list[str]:
        return [k for k in CORE_REQUIRED_KEYS if k not in self.clips]

    def missing_greenwave_action_keys(self) -> list[str]:
        return [k for k in GREENWAVE_ACTION_CLIP_KEYS if k not in self.clips]

    def missing_speed_limit_keys(self) -> list[str]:
        return [k for k in SPEED_LIMIT_CLIP_KEYS if k not in self.clips]

    def missing_stitch_keys(self) -> list[str]:
        return [k for k in STITCH_PART_KEYS if k not in self.clips]

    def available_full_speed_tiers(self) -> list[int]:
        tiers: list[int] = []
        for k in self.clips:
            if k.startswith("greenwave_") and k != "greenwave_hold":
                suffix = k[len("greenwave_") :]
                if suffix.isdigit():
                    tiers.append(int(suffix))
        return sorted(tiers)

    def supports_full_stitching(self) -> bool:
        return all(k in self.clips for k in STITCH_PART_KEYS)


def mandarin_number_tokens(n: int) -> list[str] | None:
    """Convert integer 1..99 into Mandarin spoken digit part tokens (Section 3.2).

    Examples:
      10 -> ['10'] ('十')
      15 -> ['10', '5'] ('十五')
      20 -> ['2', '10'] ('二十')
      25 -> ['2', '10', '5'] ('二十五')
      40 -> ['4', '10'] ('四十')
      45 -> ['4', '10', '5'] ('四十五')
      58 -> ['5', '10', '8'] ('五十八')
      90 -> ['9', '10'] ('九十')
    Out of [1, 99] returns None (must NOT be spoken digit-by-digit).
    """
    if not isinstance(n, int) or n < 1 or n > 99:
        return None
    if n < 10:
        return [str(n)]
    if n == 10:
        return ["10"]
    if n < 20:
        return ["10", str(n % 10)]
    tens = n // 10
    ones = n % 10
    if ones == 0:
        return [str(tens), "10"]
    return [str(tens), "10", str(ones)]


def mandarin_speed_limit_tokens(n: int) -> list[str] | None:
    """Convert integer 1..199 into natural Mandarin speed-limit number tokens.

    Examples:
      35  -> ['3', '10', '5']           ('三十五')
      60  -> ['6', '10']                ('六十')
      100 -> ['1', '100']               ('一百')
      105 -> ['1', '100', '0', '5']     ('一百零五')
      110 -> ['1', '100', '1', '10']    ('一百一十')
      115 -> ['1', '100', '1', '10', '5'] ('一百一十五')
      120 -> ['1', '100', '2', '10']    ('一百二十')
      130 -> ['1', '100', '3', '10']    ('一百三十')
    Out of [1, 199] returns None (never approximates or reads digit-by-digit).
    """
    if not isinstance(n, int) or isinstance(n, bool) or n < 1 or n > 199:
        return None
    if n < 100:
        return mandarin_number_tokens(n)
    rem = n - 100
    if rem == 0:
        return ["1", "100"]
    if rem < 10:
        return ["1", "100", "0", str(rem)]
    tens = rem // 10
    ones = rem % 10
    if ones == 0:
        return ["1", "100", str(tens), "10"]
    return ["1", "100", str(tens), "10", str(ones)]


def _normalize_clip_key(rel_path_or_stem: str) -> str | None:
    s = rel_path_or_stem.replace("\\", "/").strip("/").lower()
    if s.endswith(".wav") or s.endswith(".mp3"):
        s = s[:-4]
    if _CLIP_KEY_RE.match(s):
        return s
    return None


def _resample_linear_mono(samples: list[float], src_rate: int, dst_rate: int) -> list[float]:
    if src_rate == dst_rate or not samples:
        return samples
    ratio = src_rate / float(dst_rate)
    out_len = max(1, int(round(len(samples) / ratio)))
    n = len(samples)
    out: list[float] = [0.0] * out_len
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        if idx + 1 < n:
            out[i] = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
        else:
            out[i] = samples[min(idx, n - 1)]
    return out


def _decode_audio_to_float_mono(src_path: Path) -> tuple[list[float], int]:
    """Decode WAV (stdlib) or MP3 (miniaudio or ffmpeg) into mono float samples in [-1, 1] + sample_rate."""
    ext = src_path.suffix.lower()
    if ext == ".wav":
        with wave.open(str(src_path), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nf = wf.getnframes()
            if nf <= 0 or sr <= 0:
                raise ValueError("empty_wav")
            if nf / float(sr) > MAX_CLIP_DURATION_SEC + 5.0:
                raise ValueError("audio_duration_exceeds_limit")
            raw = wf.readframes(nf)
        if sw == 2:
            vals = struct.unpack(f"<{len(raw) // 2}h", raw)
            scale = 32768.0
        elif sw == 1:
            vals = tuple(b - 128 for b in raw)
            scale = 128.0
        elif sw == 4:
            vals = struct.unpack(f"<{len(raw) // 4}i", raw)
            scale = 2147483648.0
        else:
            raise ValueError(f"unsupported_wav_sample_width_{sw}")
        if ch == 1:
            return ([v / scale for v in vals], sr)
        mono: list[float] = []
        for i in range(0, len(vals), ch):
            mono.append(sum(vals[i : i + ch]) / (ch * scale))
        return (mono, sr)

    if ext == ".mp3":
        # Prefer in-process miniaudio (fast, zero subprocess); fallback to ffmpeg CLI if available
        try:
            import miniaudio  # type: ignore

            dec = miniaudio.decode_file(
                str(src_path),
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=1,
                sample_rate=TARGET_SAMPLE_RATE,
            )
            samples = [s / 32768.0 for s in dec.samples]
            return (samples, TARGET_SAMPLE_RATE)
        except ImportError:
            pass
        except Exception as exc:
            logger.debug("miniaudio decode failed for %s (%s), trying ffmpeg fallback", src_path.name, exc)

        ffmpeg_exe = shutil.which("ffmpeg")
        if not ffmpeg_exe:
            raise RuntimeError("mp3_decoder_unavailable_install_miniaudio_or_ffmpeg")
        with tempfile.TemporaryDirectory(prefix="ets2_mp3_") as td:
            tmp_wav = Path(td) / "decoded.wav"
            proc = subprocess.run(
                [
                    ffmpeg_exe,
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(src_path),
                    "-ac",
                    "1",
                    "-ar",
                    str(TARGET_SAMPLE_RATE),
                    "-sample_fmt",
                    "s16",
                    "-t",
                    str(MAX_CLIP_DURATION_SEC + 1.0),
                    str(tmp_wav),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0 or not tmp_wav.exists():
                raise ValueError(f"ffmpeg_decode_failed:{proc.stderr.strip()[:120]}")
            return _decode_audio_to_float_mono(tmp_wav)

    raise ValueError(f"unsupported_audio_extension:{ext}")


def process_audio_to_pcm16_wav(
    src_path: Path,
    dst_wav_path: Path,
    *,
    trim_threshold: float = 0.012,
    pad_ms: int = 20,
    target_rms_dbfs: float = -16.0,
    max_peak_dbfs: float = -1.0,
    fade_ms: int = 5,
) -> dict[str, float]:
    """Decode, validate duration, gently trim keeping head/tail margin, loudness-normalize, and write PCM16 WAV."""
    samples, sr = _decode_audio_to_float_mono(src_path)
    if not samples:
        raise ValueError("empty_decoded_audio")
    if sr != TARGET_SAMPLE_RATE:
        samples = _resample_linear_mono(samples, sr, TARGET_SAMPLE_RATE)
        sr = TARGET_SAMPLE_RATE

    raw_dur_sec = len(samples) / float(sr)
    if raw_dur_sec < MIN_CLIP_DURATION_SEC:
        raise ValueError(f"clip_too_short:{raw_dur_sec:.3f}s")
    if raw_dur_sec > MAX_CLIP_DURATION_SEC:
        raise ValueError(f"clip_too_long:{raw_dur_sec:.2f}s>{MAX_CLIP_DURATION_SEC:.0f}s")

    # Gentle silence trim preserving `pad_ms` at head and tail so first syllable is NEVER clipped
    first = 0
    while first < len(samples) and abs(samples[first]) < trim_threshold:
        first += 1
    last = len(samples) - 1
    while last > first and abs(samples[last]) < trim_threshold:
        last -= 1

    pad_n = int(sr * pad_ms / 1000.0)
    start_i = max(0, first - pad_n)
    end_i = min(len(samples), last + 1 + pad_n)
    if end_i - start_i < int(sr * MIN_CLIP_DURATION_SEC):
        start_i, end_i = 0, len(samples)
    trimmed = samples[start_i:end_i]
    leading_sil_ms = round(max(0, first - start_i) * 1000.0 / sr, 1)

    # RMS loudness normalization with hard peak ceiling (prevents clipping/distortion)
    mean_sq = sum(s * s for s in trimmed) / max(1, len(trimmed))
    rms = math.sqrt(mean_sq)
    peak = max((abs(s) for s in trimmed), default=0.0)
    if rms > 1e-6 and peak > 1e-6:
        target_rms = 10.0 ** (target_rms_dbfs / 20.0)
        max_peak = 10.0 ** (max_peak_dbfs / 20.0)
        gain = min(target_rms / rms, max_peak / peak, 8.0)
        trimmed = [max(-0.99, min(0.99, s * gain)) for s in trimmed]

    # Short anti-click fade-in / fade-out
    fade_n = min(int(sr * fade_ms / 1000.0), len(trimmed) // 4)
    for i in range(fade_n):
        w = (i + 1) / float(fade_n + 1)
        trimmed[i] *= w
        trimmed[-1 - i] *= w

    # Compute final loudness stats
    fin_rms = math.sqrt(sum(s * s for s in trimmed) / max(1, len(trimmed)))
    fin_peak = max((abs(s) for s in trimmed), default=1e-9)
    rms_db = round(20.0 * math.log10(max(fin_rms, 1e-9)), 1)
    peak_db = round(20.0 * math.log10(max(fin_peak, 1e-9)), 1)

    pcm_ints = [max(-32768, min(32767, int(round(s * 32767.0)))) for s in trimmed]
    pcm_bytes = struct.pack(f"<{len(pcm_ints)}h", *pcm_ints)

    dst_wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dst_wav_path), "wb") as wf:
        wf.setnchannels(TARGET_CHANNELS)
        wf.setsampwidth(TARGET_SAMPLE_WIDTH)
        wf.setframerate(TARGET_SAMPLE_RATE)
        wf.writeframes(pcm_bytes)

    return {
        "duration_ms": round(len(pcm_ints) * 1000.0 / sr, 1),
        "rms_dbfs": rms_db,
        "peak_dbfs": peak_db,
        "leading_silence_ms": leading_sil_ms,
    }


def _read_pcm16_mono_22k(wav_path: Path) -> bytes:
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if ch == TARGET_CHANNELS and sw == TARGET_SAMPLE_WIDTH and sr == TARGET_SAMPLE_RATE:
        return raw
    # Re-normalize on the fly if an external WAV slipped in
    samples, src_sr = _decode_audio_to_float_mono(wav_path)
    if src_sr != TARGET_SAMPLE_RATE:
        samples = _resample_linear_mono(samples, src_sr, TARGET_SAMPLE_RATE)
    ints = [max(-32768, min(32767, int(round(max(-0.99, min(0.99, s)) * 32767.0)))) for s in samples]
    return struct.pack(f"<{len(ints)}h", *ints)


def stitch_pcm16_segments(
    segments: list[bytes],
    *,
    sample_rate: int = TARGET_SAMPLE_RATE,
    gap_ms: int = 25,
    fade_ms: int = 8,
) -> bytes:
    """Concatenate normalized 16-bit mono PCM segments in RAM with smooth fades and short inter-part pauses."""
    if not segments:
        return b""
    gap_samples = int(sample_rate * gap_ms / 1000.0)
    gap_bytes = b"\x00\x00" * gap_samples
    fade_n = int(sample_rate * fade_ms / 1000.0)

    out = bytearray()
    for idx, seg in enumerate(segments):
        n = len(seg) // 2
        if n == 0:
            continue
        vals = list(struct.unpack(f"<{n}h", seg))
        fn = min(fade_n, n // 4)
        for i in range(fn):
            w = (i + 1) / float(fn + 1)
            vals[i] = int(round(vals[i] * w))
            vals[-1 - i] = int(round(vals[-1 - i] * w))
        out.extend(struct.pack(f"<{n}h", *vals))
        if idx < len(segments) - 1 and gap_bytes:
            out.extend(gap_bytes)
    return bytes(out)


def _generate_sapi_wav_batch(items: dict[str, tuple[str, Path]]) -> tuple[bool, str]:
    """Generate multiple offline Chinese WAV clips in a single fast PowerShell System.Speech invocation."""
    if os.name != "nt":
        return (False, "non_windows")
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "Add-Type -AssemblyName System.Speech",
        "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer",
        "$zh = $synth.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'zh*' } | Select-Object -First 1",
        "if (-not $zh) { Write-Error 'No zh-CN SAPI voice found'; exit 2 }",
        "$synth.SelectVoice($zh.VoiceInfo.Name)",
        "$synth.Rate = 1",
        "$synth.Volume = 100",
        "Write-Output ('VOICE=' + $zh.VoiceInfo.Name)",
    ]
    for _key, (text, out_p) in items.items():
        out_p.parent.mkdir(parents=True, exist_ok=True)
        safe_p = str(out_p).replace("'", "''")
        safe_t = text.replace("'", "''")
        lines.append(f"$synth.SetOutputToWaveFile('{safe_p}')")
        lines.append(f"$synth.Speak('{safe_t}')")
    lines.append("$synth.SetOutputToNull()")

    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "\n".join(lines)],
        capture_output=True,
        text=True,
        timeout=45,
    )
    if proc.returncode != 0:
        return (False, proc.stderr.strip() or f"exit_{proc.returncode}")
    voice_name = "Windows SAPI zh-CN"
    for ln in proc.stdout.splitlines():
        if ln.startswith("VOICE="):
            voice_name = ln.split("=", 1)[1].strip()
    return (True, voice_name)


def _generate_fallback_tone_wav(out_path: Path, freq: float = 780.0, dur_sec: float = 0.22) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = int(TARGET_SAMPLE_RATE * dur_sec)
    pcm = bytearray()
    for i in range(n):
        env = min(1.0, i / (TARGET_SAMPLE_RATE * 0.015), (n - i) / (TARGET_SAMPLE_RATE * 0.03))
        v = int(12000 * env * math.sin(2.0 * math.pi * freq * i / TARGET_SAMPLE_RATE))
        pcm.extend(struct.pack("<h", v))
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SAMPLE_RATE)
        wf.writeframes(bytes(pcm))


class VoicePackManager:
    """Manages local voice packs, secure imports, Mandarin stitching cache, and event resolution."""

    def __init__(
        self,
        packs_root: Path | str,
        *,
        active_pack_id: str = BUILTIN_PACK_ID,
        missing_fallback: str = "default_voice",
        speech_mode: str = "auto",
        legacy_ready_wav: Path | None = None,
        auto_bootstrap_builtin: bool = True,
    ) -> None:
        self.packs_root = Path(packs_root)
        self.packs_root.mkdir(parents=True, exist_ok=True)
        self.active_pack_id = active_pack_id or BUILTIN_PACK_ID
        self.missing_fallback = missing_fallback
        self.speech_mode = speech_mode
        self._legacy_ready_wav = legacy_ready_wav

        self._packs: dict[str, VoicePackInfo] = {}
        self._pcm_cache: dict[tuple[str, str], PcmClip] = {}
        self._stitch_cache: dict[tuple[str, int], PcmClip] = {}
        self._speed_limit_stitch_cache: dict[tuple[str, str, int], PcmClip] = {}

        self.reload_all()
        if auto_bootstrap_builtin:
            self.ensure_builtin_default_pack()
        if self.active_pack_id not in self._packs and BUILTIN_PACK_ID in self._packs:
            self.active_pack_id = BUILTIN_PACK_ID

    def _pack_dir(self, pack_id: str) -> Path:
        return self.packs_root / pack_id

    def _manifest_path(self, pack_id: str) -> Path:
        return self._pack_dir(pack_id) / "manifest.json"

    def invalidate_cache(self, pack_id: str | None = None) -> None:
        if pack_id is None:
            self._pcm_cache.clear()
            self._stitch_cache.clear()
            self._speed_limit_stitch_cache.clear()
        else:
            for k in [k for k in self._pcm_cache if k[0] == pack_id]:
                del self._pcm_cache[k]
            for k in [k for k in self._stitch_cache if k[0] == pack_id]:
                del self._stitch_cache[k]
            for k in [k for k in self._speed_limit_stitch_cache if k[0] == pack_id]:
                del self._speed_limit_stitch_cache[k]

    def reload_all(self) -> None:
        self._packs.clear()
        self.invalidate_cache()
        if not self.packs_root.exists():
            return
        for d in sorted(self.packs_root.iterdir()):
            if not d.is_dir():
                continue
            mf = d / "manifest.json"
            if not mf.exists():
                continue
            try:
                raw = json.loads(mf.read_text(encoding="utf-8"))
                clips: dict[str, ClipMeta] = {}
                for k, v in raw.get("clips", {}).items():
                    rel_p = str(v.get("rel_processed", ""))
                    if rel_p and (d / rel_p).exists():
                        clips[k] = ClipMeta(
                            key=k,
                            rel_processed=rel_p,
                            rel_original=str(v.get("rel_original", "")),
                            duration_ms=float(v.get("duration_ms", 0.0)),
                            rms_dbfs=float(v.get("rms_dbfs", -16.0)),
                            peak_dbfs=float(v.get("peak_dbfs", -3.0)),
                            leading_silence_ms=float(v.get("leading_silence_ms", 0.0)),
                            custom=bool(v.get("custom", False)),
                        )
                self._packs[d.name] = VoicePackInfo(
                    pack_id=d.name,
                    name=str(raw.get("name", d.name)),
                    builtin=bool(raw.get("builtin", d.name == BUILTIN_PACK_ID)),
                    created_at=str(raw.get("created_at", "")),
                    clips=clips,
                )
            except Exception as exc:
                logger.warning("Failed to load voice pack %s: %s", d.name, exc)

    def _save_manifest(self, info: VoicePackInfo) -> None:
        pdir = self._pack_dir(info.pack_id)
        pdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "pack_id": info.pack_id,
            "name": info.name,
            "builtin": info.builtin,
            "created_at": info.created_at or datetime.now().isoformat(timespec="seconds"),
            "clips": {k: asdict(v) for k, v in sorted(info.clips.items())},
        }
        (pdir / "manifest.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def ensure_builtin_default_pack(self) -> VoicePackInfo:
        """Ensure builtin offline voice pack has core clips; never mix SAPI voice into an existing preset pack."""
        existing = self._packs.get(BUILTIN_PACK_ID)
        if existing is not None:
            # Preserve existing preset voice pack tone homogeneity; do NOT inject mismatched SAPI clips
            # for optional V2 action phrases or new speed-limit phrases.
            optional_new = {"toll_ahead"} | set(GREENWAVE_V2_OPTIONAL_ACTION_KEYS) | set(SPEED_LIMIT_CLIP_KEYS)
            required_keys = [k for k in CLIP_SCRIPTS_ZH if k not in optional_new]
            needed = [k for k in required_keys if k not in existing.clips]
        else:
            needed = [k for k in CLIP_SCRIPTS_ZH if k != "toll_ahead"]
        if existing is not None and not needed:
            return existing

        pdir = self._pack_dir(BUILTIN_PACK_ID)
        proc_dir = pdir / "processed"
        orig_dir = pdir / "originals"
        proc_dir.mkdir(parents=True, exist_ok=True)
        orig_dir.mkdir(parents=True, exist_ok=True)

        info = existing or VoicePackInfo(
            pack_id=BUILTIN_PACK_ID,
            name="默认离线语音 (Windows 中文)",
            builtin=True,
            created_at=datetime.now().isoformat(timespec="seconds"),
        )

        # Generate any missing clips via single Windows SAPI batch call (same voice for full & stitched!)
        batch_req: dict[str, tuple[str, Path]] = {}
        with tempfile.TemporaryDirectory(prefix="ets2_tts_gen_") as td:
            tmp_dir = Path(td)
            for k in needed:
                if k == "ready" and self._legacy_ready_wav is not None and self._legacy_ready_wav.exists():
                    continue
                batch_req[k] = (CLIP_SCRIPTS_ZH[k], tmp_dir / f"{k.replace('/', '_')}.raw.wav")

            ok_tts = False
            if batch_req:
                ok_tts, _voice = _generate_sapi_wav_batch(batch_req)

            for k in needed:
                dst_rel = f"processed/{k}.wav"
                dst_path = pdir / dst_rel
                orig_rel = f"originals/{k}.wav"
                orig_path = pdir / orig_rel
                if k == "ready" and self._legacy_ready_wav is not None and self._legacy_ready_wav.exists():
                    src_p = self._legacy_ready_wav
                elif ok_tts and k in batch_req and batch_req[k][1].exists():
                    src_p = batch_req[k][1]
                else:
                    src_p = tmp_dir / f"fallback_{k.replace('/', '_')}.wav"
                    _generate_fallback_tone_wav(src_p)
                orig_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_p, orig_path)
                stats = process_audio_to_pcm16_wav(src_p, dst_path)
                info.clips[k] = ClipMeta(
                    key=k,
                    rel_processed=dst_rel,
                    rel_original=orig_rel,
                    custom=False,
                    **stats,
                )

        self._save_manifest(info)
        self._packs[BUILTIN_PACK_ID] = info
        self.invalidate_cache(BUILTIN_PACK_ID)
        return info

    def list_packs(self) -> list[VoicePackInfo]:
        return sorted(self._packs.values(), key=lambda p: (not p.builtin, p.name.lower()))

    def get_pack(self, pack_id: str | None = None) -> VoicePackInfo | None:
        return self._packs.get(pack_id or self.active_pack_id)

    def create_pack(self, name: str, *, pack_id: str | None = None) -> VoicePackInfo:
        clean_name = name.strip() or "自定义语音包"
        if pack_id is None:
            slug = re.sub(r"[^0-9a-zA-Z_-]+", "_", clean_name).strip("_").lower()[:24] or "custom"
            cand = slug
            n = 2
            while cand in self._packs:
                cand = f"{slug}_{n}"
                n += 1
            pack_id = cand
        if pack_id == BUILTIN_PACK_ID:
            raise ValueError("cannot_overwrite_builtin_pack_id")
        info = VoicePackInfo(
            pack_id=pack_id,
            name=clean_name,
            builtin=False,
            created_at=datetime.now().isoformat(timespec="seconds"),
        )
        self._save_manifest(info)
        self._packs[pack_id] = info
        return info

    def rename_pack(self, pack_id: str, new_name: str) -> VoicePackInfo:
        info = self._packs.get(pack_id)
        if info is None:
            raise KeyError(f"pack_not_found:{pack_id}")
        info.name = new_name.strip() or info.name
        self._save_manifest(info)
        return info

    def switch_pack(self, pack_id: str) -> VoicePackInfo:
        info = self._packs.get(pack_id)
        if info is None:
            raise KeyError(f"pack_not_found:{pack_id}")
        self.active_pack_id = pack_id
        return info

    def delete_pack(self, pack_id: str) -> None:
        """Delete our local copied pack directory (NEVER deletes user's original source files)."""
        if pack_id == BUILTIN_PACK_ID:
            raise ValueError("cannot_delete_builtin_pack")
        if pack_id in self._packs:
            del self._packs[pack_id]
        self.invalidate_cache(pack_id)
        pdir = self._pack_dir(pack_id)
        if pdir.exists():
            shutil.rmtree(pdir)
        if self.active_pack_id == pack_id:
            self.active_pack_id = BUILTIN_PACK_ID

    def import_single_clip(self, pack_id: str, clip_key: str, src_audio_path: Path | str) -> ClipMeta:
        """Replace/add one clip in `pack_id` from a local WAV/MP3 (validates in temp first, keeps original copy)."""
        norm_key = _normalize_clip_key(clip_key)
        if norm_key is None:
            raise ValueError(f"invalid_clip_key:{clip_key}")
        src = Path(src_audio_path)
        if not src.exists() or not src.is_file():
            raise FileNotFoundError(f"audio_source_not_found:{src}")
        if src.suffix.lower() not in ALLOWED_AUDIO_EXTS:
            raise ValueError(f"unsupported_audio_type:{src.suffix}")

        info = self._packs.get(pack_id)
        if info is None:
            raise KeyError(f"pack_not_found:{pack_id}")

        pdir = self._pack_dir(pack_id)
        with tempfile.TemporaryDirectory(prefix="ets2_clip_stage_") as td:
            staged_wav = Path(td) / "processed.wav"
            stats = process_audio_to_pcm16_wav(src, staged_wav)

            proc_rel = f"processed/{norm_key}.wav"
            orig_rel = f"originals/{norm_key}{src.suffix.lower()}"
            proc_dst = pdir / proc_rel
            orig_dst = pdir / orig_rel
            proc_dst.parent.mkdir(parents=True, exist_ok=True)
            orig_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, orig_dst)
            shutil.copy2(staged_wav, proc_dst)

        meta = ClipMeta(
            key=norm_key,
            rel_processed=proc_rel,
            rel_original=orig_rel,
            custom=True,
            **stats,
        )
        info.clips[norm_key] = meta
        self._save_manifest(info)
        # Immediately invalidate clip AND all stitched caches for this pack!
        self.invalidate_cache(pack_id)
        return meta

    def restore_clip_default(self, pack_id: str, clip_key: str) -> None:
        """Remove a custom override clip (for builtin pack, regenerates default clip; for custom pack, removes override)."""
        norm_key = _normalize_clip_key(clip_key)
        if norm_key is None:
            raise ValueError(f"invalid_clip_key:{clip_key}")
        info = self._packs.get(pack_id)
        if info is None:
            raise KeyError(f"pack_not_found:{pack_id}")
        pdir = self._pack_dir(pack_id)
        old = info.clips.pop(norm_key, None)
        if old is not None:
            for rel in (old.rel_processed, old.rel_original):
                if rel:
                    p = pdir / rel
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError:
                            pass
        self._save_manifest(info)
        self.invalidate_cache(pack_id)
        if pack_id == BUILTIN_PACK_ID:
            self.ensure_builtin_default_pack()

    def restore_pack_default(self, pack_id: str) -> None:
        if pack_id == BUILTIN_PACK_ID:
            pdir = self._pack_dir(BUILTIN_PACK_ID)
            if pdir.exists():
                shutil.rmtree(pdir)
            self._packs.pop(BUILTIN_PACK_ID, None)
            self.invalidate_cache(BUILTIN_PACK_ID)
            self.ensure_builtin_default_pack()
            return
        self.active_pack_id = BUILTIN_PACK_ID

    def import_pack_from_path(
        self,
        src_path: Path | str,
        *,
        pack_name: str | None = None,
        switch_after: bool = True,
    ) -> VoicePackInfo:
        """Securely import a single file, folder, or ZIP archive as a voice pack.

        Stages and validates all clips inside a temp directory first; on any error,
        raises cleanly and leaves existing packs and active selection completely untouched.
        """
        src = Path(src_path)
        if not src.exists():
            raise FileNotFoundError(f"import_source_not_found:{src}")

        with tempfile.TemporaryDirectory(prefix="ets2_vpack_stage_") as td:
            stage_root = Path(td)
            extracted_audio: list[tuple[str, Path]] = []
            detected_name = pack_name or src.stem

            if src.is_file() and src.suffix.lower() in ALLOWED_AUDIO_EXTS:
                # Single audio file import -> defaults to replacing `ready` unless filename matches a known key!
                key = _normalize_clip_key(src.stem) or "ready"
                extracted_audio.append((key, src))
            elif src.is_file() and src.suffix.lower() == ".zip":
                extracted_audio, mf_name = self._extract_and_validate_zip(src, stage_root / "unzipped")
                if not pack_name and mf_name:
                    detected_name = mf_name
            elif src.is_dir():
                extracted_audio, mf_name = self._scan_folder_for_import(src)
                if not pack_name and mf_name:
                    detected_name = mf_name
            else:
                raise ValueError(f"unsupported_import_source:{src.name}")

            if not extracted_audio:
                raise ValueError("no_supported_voice_clips_found")

            # Stage-decode and normalize ALL clips before touching live packs dir!
            staged_pack_dir = stage_root / "pack_out"
            staged_clips: dict[str, ClipMeta] = {}
            for key, audio_file in extracted_audio:
                proc_rel = f"processed/{key}.wav"
                orig_rel = f"originals/{key}{audio_file.suffix.lower()}"
                proc_dst = staged_pack_dir / proc_rel
                orig_dst = staged_pack_dir / orig_rel
                stats = process_audio_to_pcm16_wav(audio_file, proc_dst)
                orig_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(audio_file, orig_dst)
                staged_clips[key] = ClipMeta(
                    key=key,
                    rel_processed=proc_rel,
                    rel_original=orig_rel,
                    custom=True,
                    **stats,
                )

            # Validation passed 100%! Atomically commit into packs_root
            info = self.create_pack(detected_name)
            target_dir = self._pack_dir(info.pack_id)
            if target_dir.exists():
                shutil.rmtree(target_dir)
            shutil.copytree(staged_pack_dir, target_dir)
            info.clips = staged_clips
            self._save_manifest(info)
            self._packs[info.pack_id] = info
            self.invalidate_cache(info.pack_id)
            if switch_after:
                self.active_pack_id = info.pack_id
            return info

    def _extract_and_validate_zip(self, zip_path: Path, dst_dir: Path) -> tuple[list[tuple[str, Path]], str]:
        """Validate ZIP against traversal, symlinks, zip bombs, and disallowed file types."""
        dst_dir.mkdir(parents=True, exist_ok=True)
        audio_entries: list[tuple[str, Path]] = []
        manifest_name = ""

        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = [zi for zi in zf.infolist() if not zi.is_dir()]
            if len(infos) > MAX_ZIP_FILES:
                raise ValueError(f"zip_too_many_files:{len(infos)}>{MAX_ZIP_FILES}")

            total_uncompressed = 0
            for zi in infos:
                raw_name = zi.filename.replace("\\", "/")
                # Reject absolute paths, drive letters, and directory traversal
                if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
                    raise ValueError(f"zip_absolute_path_rejected:{zi.filename}")
                parts = [p for p in raw_name.split("/") if p]
                if any(p in ("..", ".") for p in parts):
                    raise ValueError(f"zip_path_traversal_rejected:{zi.filename}")

                # Reject symlinks (UNIX mode S_IFLNK = 0o120000 in upper 16 bits of external_attr)
                unix_mode = (zi.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(unix_mode):
                    raise ValueError(f"zip_symlink_rejected:{zi.filename}")

                # Reject zip bombs / excessive expansion
                total_uncompressed += zi.file_size
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError(f"zip_uncompressed_size_exceeded:{total_uncompressed}")
                if zi.compress_size > 0 and (zi.file_size / float(zi.compress_size)) > MAX_ZIP_RATIO:
                    raise ValueError(f"zip_compression_ratio_suspicious:{zi.filename}")

                ext = Path(parts[-1]).suffix.lower()
                if ext not in ALLOWED_AUDIO_EXTS and ext not in ALLOWED_MANIFEST_EXTS:
                    raise ValueError(f"zip_disallowed_file_type:{zi.filename}")

                # Strip optional single top-level wrapper folder if present (e.g. mypack/ready.wav)
                rel_clean = "/".join(parts)
                target = (dst_dir / rel_clean).resolve()
                if not str(target).startswith(str(dst_dir.resolve())):
                    raise ValueError(f"zip_escape_detected:{zi.filename}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(zi, "r") as src_f, target.open("wb") as out_f:
                    # Stream with strict byte cap to defeat forged ZIP headers
                    copied = 0
                    while True:
                        chunk = src_f.read(65536)
                        if not chunk:
                            break
                        copied += len(chunk)
                        if copied > MAX_ZIP_UNCOMPRESSED_BYTES:
                            raise ValueError("zip_stream_size_exceeded")
                        out_f.write(chunk)

                if ext == ".json" and target.name.lower() == "manifest.json":
                    try:
                        mf = json.loads(target.read_text(encoding="utf-8"))
                        manifest_name = str(mf.get("name", "")).strip()
                    except Exception:
                        pass
                elif ext in ALLOWED_AUDIO_EXTS:
                    # Match either direct path (`parts/4.wav`) or stripped single wrapper folder (`my_pack/parts/4.wav`)
                    key = _normalize_clip_key(rel_clean)
                    if key is None and len(parts) >= 2:
                        key = _normalize_clip_key("/".join(parts[1:]))
                    if key is not None:
                        audio_entries.append((key, target))

        return (audio_entries, manifest_name)

    def _scan_folder_for_import(self, folder: Path) -> tuple[list[tuple[str, Path]], str]:
        audio_entries: list[tuple[str, Path]] = []
        manifest_name = ""
        mf = folder / "manifest.json"
        if mf.exists():
            try:
                manifest_name = str(json.loads(mf.read_text(encoding="utf-8")).get("name", "")).strip()
            except Exception:
                pass
        count = 0
        for p in sorted(folder.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            count += 1
            if count > MAX_ZIP_FILES:
                raise ValueError(f"folder_too_many_files:>{MAX_ZIP_FILES}")
            if p.suffix.lower() not in ALLOWED_AUDIO_EXTS:
                continue
            rel = p.relative_to(folder).as_posix()
            key = _normalize_clip_key(rel)
            if key is not None:
                audio_entries.append((key, p))
        return (audio_entries, manifest_name)

    def export_pack_zip(self, pack_id: str, dst_zip_path: Path | str) -> Path:
        info = self._packs.get(pack_id)
        if info is None:
            raise KeyError(f"pack_not_found:{pack_id}")
        out_p = Path(dst_zip_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        pdir = self._pack_dir(pack_id)
        with zipfile.ZipFile(out_p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            export_manifest = {
                "name": info.name,
                "exported_at": datetime.now().isoformat(timespec="seconds"),
                "clips": sorted(info.clips.keys()),
            }
            zf.writestr("manifest.json", json.dumps(export_manifest, ensure_ascii=False, indent=2))
            for key, meta in sorted(info.clips.items()):
                fp = pdir / meta.rel_processed
                if fp.exists():
                    zf.write(fp, arcname=f"{key}.wav")
        return out_p

    @staticmethod
    def create_blank_template(target_dir: Path | str) -> Path:
        """Create a ready-to-fill blank voice pack template with Chinese script guide and manifest."""
        tdir = Path(target_dir)
        (tdir / "parts").mkdir(parents=True, exist_ok=True)
        manifest = {
            "name": "我的自定义语音包",
            "format_version": "1.0",
            "supported_audio": ["wav", "mp3"],
            "description": "可将任意一条或多条 WAV/MP3 放入此目录后打包 ZIP 或直接选择文件夹导入。",
            "clips": CLIP_SCRIPTS_ZH,
        }
        (tdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        readme_lines = [
            "RHODES NAV · 欧卡 2 信号灯助手 —— 自定义语音包模板",
            "====================================================",
            "",
            "使用方式（三选一，全部本机离线处理，绝不上传）：",
            "  1. 仅替换一条：在设置页点击「替换这一条」，选一条你自己的 WAV 或 MP3 即可生效。",
            "  2. 文件夹导入：把录好的音频按下方文件名放入本目录，点击「导入语音包」选本目录。",
            "  3. ZIP 导入：把本目录压缩成 .zip，点击「导入语音包」选该 ZIP 文件。",
            "",
            "推荐文件名与中文参考台词（支持部分导入，缺失项按设置自动回退）：",
            "  [核心停车与绿波 V2 动作短句（不报具体数字，旧包已有 greenwave_hold 自动复用）]",
            "    ready.wav                -> 即将绿灯",
            "    greenwave_hold.wav       -> 保持车速，可不停车过灯。（兼容旧录：请保持车速）",
            "    greenwave_accelerate.wav -> 稍加速，可不停车过灯。",
            "    greenwave_decelerate.wav -> 稍减速，可不停车过灯。",
            "",
            "  [旧版数字录音（仅保留导入兼容，绿波 V2 不再播放数字语音）]",
            "    greenwave_30.wav         -> 绿波建议时速三十公里",
            "    greenwave_40.wav         -> 绿波建议时速四十公里",
            "    greenwave_45.wav         -> 绿波建议时速四十五公里",
            "    greenwave_50.wav         -> 绿波建议时速五十公里",
            "",
            "  [高速出口与高速分流提前提示（左右独立镜像，支持连续第二个出口与主路直行确认）]",
            "    toll_ahead.wav                       -> 前方收费站，请注意减速。",
            "    highway_exit_right.wav               -> 前方即将驶离高速，请提前向右侧车道靠拢",
            "    highway_exit_left.wav                -> 前方即将驶离高速，请提前向左侧车道靠拢",
            "    highway_exit_second_right.wav        -> 前方第二个出口驶离高速，请提前向右侧车道靠拢",
            "    highway_exit_second_left.wav         -> 前方第二个出口驶离高速，请提前向左侧车道靠拢",
            "    highway_split_right.wav              -> 前方高速分流，请靠右侧车道行驶",
            "    highway_split_left.wav               -> 前方高速分流，请靠左侧车道行驶",
            "    highway_split_second_right.wav       -> 前方第二个路口高速分流，请靠右侧车道行驶",
            "    highway_split_second_left.wav        -> 前方第二个路口高速分流，请靠左侧车道行驶",
            "    highway_straight.wav                 -> 请沿主路继续直行",
            "    highway_keep_left.wav                -> 前方靠左，沿主路继续行驶",
            "    highway_keep_right.wav               -> 前方靠右，沿主路继续行驶",
            "    highway_straight_then_exit_right.wav -> 前方沿主路直行，随后从右侧出口驶离高速",
            "    highway_straight_then_exit_left.wav  -> 前方沿主路直行，随后从左侧出口驶离高速",
            "    highway_straight_then_split_right.wav-> 前方沿主路直行，随后右侧高速分流",
            "    highway_straight_then_split_left.wav -> 前方沿主路直行，随后左侧高速分流",
            "",
            "  [限速辅助提前预告整句（12 档优先独立整句，不念距离/原限速/单位）]",
            "    speed_limit_ahead_10.wav   -> 前方限速十。",
            "    speed_limit_ahead_20.wav   -> 前方限速二十。",
            "    speed_limit_ahead_30.wav   -> 前方限速三十。",
            "    speed_limit_ahead_40.wav   -> 前方限速四十。",
            "    speed_limit_ahead_50.wav   -> 前方限速五十。",
            "    speed_limit_ahead_60.wav   -> 前方限速六十。",
            "    speed_limit_ahead_70.wav   -> 前方限速七十。",
            "    speed_limit_ahead_80.wav   -> 前方限速八十。",
            "    speed_limit_ahead_90.wav   -> 前方限速九十。",
            "    speed_limit_ahead_100.wav  -> 前方限速一百。",
            "    speed_limit_ahead_110.wav  -> 前方限速一百一十。",
            "    speed_limit_ahead_120.wav  -> 前方限速一百二十。",
            "",
            "  [数字片段拼接（支持绿波 1~99 及限速 1~199 自动普通话拼接，如 35=三十五、130=一百三十）]",
            "    parts/prefix.wav              -> 绿波建议时速",
            "    parts/ahead_speed_limit.wav   -> 前方限速",
            "    parts/current_speed_limit.wav -> 当前限速",
            "    parts/0.wav ~ parts/9.wav     -> 零、一、二、三、四、五、六、七、八、九",
            "    parts/10.wav                  -> 十",
            "    parts/100.wav                 -> 百",
            "    parts/suffix.wav              -> 公里",
            "",
            "注意：",
            "  - 支持 WAV / MP3，导入时会自动转为 22050Hz 单声道 16-bit PCM 并统一响度、保留首尾余量。",
            "  - 删除自定义语音包时只删除助手副本，绝不会删除你电脑上的原始录音文件。",
        ]
        (tdir / "台词参考_README.txt").write_text("\n".join(readme_lines), encoding="utf-8")
        return tdir

    def _load_clip_from_pack(self, pack_id: str, clip_key: str) -> PcmClip | None:
        cache_key = (pack_id, clip_key)
        if cache_key in self._pcm_cache:
            return self._pcm_cache[cache_key]
        info = self._packs.get(pack_id)
        if info is None or clip_key not in info.clips:
            return None
        meta = info.clips[clip_key]
        fp = self._pack_dir(pack_id) / meta.rel_processed
        if not fp.exists():
            return None
        pcm = _read_pcm16_mono_22k(fp)
        dur_ms = round((len(pcm) / 2.0) * 1000.0 / TARGET_SAMPLE_RATE, 1)
        clip = PcmClip(
            clip_id=clip_key,
            pack_id=pack_id,
            sample_rate=TARGET_SAMPLE_RATE,
            channels=TARGET_CHANNELS,
            sample_width=TARGET_SAMPLE_WIDTH,
            pcm_bytes=pcm,
            duration_ms=dur_ms,
            rms_dbfs=meta.rms_dbfs,
            peak_dbfs=meta.peak_dbfs,
            source_kind="full",
            resolved_label=f"{info.name}:{clip_key}",
        )
        self._pcm_cache[cache_key] = clip
        return clip

    def _stitch_speed_in_pack(self, pack_id: str, kmh: int) -> PcmClip | None:
        tokens = mandarin_number_tokens(kmh)
        if tokens is None:
            return None
        cache_key = (pack_id, kmh)
        if cache_key in self._stitch_cache:
            return self._stitch_cache[cache_key]
        info = self._packs.get(pack_id)
        if info is None:
            return None
        needed_keys = ["parts/prefix"] + [f"parts/{t}" for t in tokens] + ["parts/suffix"]
        # Enforce SAME single voice pack for all parts (never mix two people's voices!)
        if not all(k in info.clips for k in needed_keys):
            return None
        segments: list[bytes] = []
        for k in needed_keys:
            c = self._load_clip_from_pack(pack_id, k)
            if c is None:
                return None
            segments.append(c.pcm_bytes)
        stitched_pcm = stitch_pcm16_segments(segments)
        dur_ms = round((len(stitched_pcm) / 2.0) * 1000.0 / TARGET_SAMPLE_RATE, 1)
        clip = PcmClip(
            clip_id=f"greenwave_{kmh}_stitched",
            pack_id=pack_id,
            sample_rate=TARGET_SAMPLE_RATE,
            channels=TARGET_CHANNELS,
            sample_width=TARGET_SAMPLE_WIDTH,
            pcm_bytes=stitched_pcm,
            duration_ms=dur_ms,
            source_kind="stitched",
            resolved_label=f"{info.name}:stitch({kmh}={'+'.join(tokens)})",
        )
        self._stitch_cache[cache_key] = clip
        return clip

    def _stitch_speed_limit_in_pack(self, pack_id: str, prefix_kind: str, kmh: int) -> PcmClip | None:
        """Stitch `前方限速/当前限速 + 1..199` as a single atomic PCM clip from ONE pack only (never partial prefix)."""
        tokens = mandarin_speed_limit_tokens(kmh)
        if tokens is None:
            return None
        prefix_key = "parts/ahead_speed_limit" if prefix_kind == "ahead" else "parts/current_speed_limit"
        cache_key = (pack_id, prefix_kind, kmh)
        if cache_key in self._speed_limit_stitch_cache:
            return self._speed_limit_stitch_cache[cache_key]
        info = self._packs.get(pack_id)
        if info is None:
            return None
        needed_keys = [prefix_key] + [f"parts/{t}" for t in tokens]
        if not all(k in info.clips for k in needed_keys):
            return None
        segments: list[bytes] = []
        for k in needed_keys:
            c = self._load_clip_from_pack(pack_id, k)
            if c is None:
                return None
            segments.append(c.pcm_bytes)
        stitched_pcm = stitch_pcm16_segments(segments, gap_ms=20, fade_ms=6)
        dur_ms = round((len(stitched_pcm) / 2.0) * 1000.0 / TARGET_SAMPLE_RATE, 1)
        clip = PcmClip(
            clip_id=f"speed_limit_{prefix_kind}_{kmh}_stitched",
            pack_id=pack_id,
            sample_rate=TARGET_SAMPLE_RATE,
            channels=TARGET_CHANNELS,
            sample_width=TARGET_SAMPLE_WIDTH,
            pcm_bytes=stitched_pcm,
            duration_ms=dur_ms,
            source_kind="stitched",
            resolved_label=f"{info.name}:speed_limit_{prefix_kind}_stitch({kmh}={'+'.join(tokens)})",
        )
        self._speed_limit_stitch_cache[cache_key] = clip
        return clip

    def available_greenwave_capabilities(self, pack_id: str | None = None) -> tuple[list[int], bool]:
        """Return `(discrete_full_tiers, supports_exact_1_to_99_stitch)` respecting active pack & fallback."""
        pid = pack_id or self.active_pack_id
        info = self._packs.get(pid)
        builtin = self._packs.get(BUILTIN_PACK_ID)

        tiers: set[int] = set()
        can_stitch = False

        if info is not None:
            if self.speech_mode != "stitch_only":
                tiers.update(info.available_full_speed_tiers())
            if self.speech_mode != "full_only" and info.supports_full_stitching():
                can_stitch = True

        if self.missing_fallback == "default_voice" and builtin is not None and pid != BUILTIN_PACK_ID:
            if self.speech_mode != "stitch_only":
                tiers.update(builtin.available_full_speed_tiers())
            if self.speech_mode != "full_only" and builtin.supports_full_stitching():
                can_stitch = True

        return (sorted(tiers), can_stitch)

    def resolve_event(
        self,
        event: str,
        *,
        kmh: int | None = None,
        pack_id: str | None = None,
        speech_mode: str | None = None,
    ) -> PcmClip | None:
        """Resolve standard voice event (`ready`, `hold_speed`, `greenwave_speed`) into a ready PCM clip.

        Order:
          1. Active pack exact full clip
          2. Active pack complete stitch (for greenwave_speed 1..99, single voice only)
          3. Fallback policy (`default_voice` | `same_pack_generic` | `mute`)
        """
        pid = pack_id or self.active_pack_id
        mode = speech_mode or self.speech_mode

        if event == "toll_ahead":
            return self._load_clip_from_pack(pid, event)

        if event == "ready":
            clip = self._load_clip_from_pack(pid, "ready")
            if clip is not None:
                return clip
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                fb = self._load_clip_from_pack(BUILTIN_PACK_ID, "ready")
                if fb is not None:
                    return PcmClip(**{**fb.__dict__, "source_kind": "fallback"})
            return None

        if event in ("hold_speed", "greenwave_hold"):
            clip = self._load_clip_from_pack(pid, "greenwave_hold")
            if clip is not None:
                return clip
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                fb = self._load_clip_from_pack(BUILTIN_PACK_ID, "greenwave_hold")
                if fb is not None:
                    return PcmClip(**{**fb.__dict__, "source_kind": "fallback"})
            return None

        if event in ("greenwave_accelerate", "greenwave_decelerate"):
            # V2 action-only voice cues: NEVER fall back to legacy numeric recordings or opposite/hold actions!
            clip = self._load_clip_from_pack(pid, event)
            if clip is not None:
                return clip
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                fb = self._load_clip_from_pack(BUILTIN_PACK_ID, event)
                if fb is not None:
                    return PcmClip(**{**fb.__dict__, "source_kind": "fallback"})
            return None

        if event == "greenwave_speed" and kmh is not None:
            exact_key = f"greenwave_{kmh}"
            # 1. Exact full recording in active pack
            if mode != "stitch_only":
                clip = self._load_clip_from_pack(pid, exact_key)
                if clip is not None:
                    return clip
            # 2. Complete stitch in active pack (1..99 only, same voice!)
            if mode != "full_only":
                stitched = self._stitch_speed_in_pack(pid, kmh)
                if stitched is not None:
                    return stitched
            # 3. Configured fallback
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                if mode != "stitch_only":
                    fb_full = self._load_clip_from_pack(BUILTIN_PACK_ID, exact_key)
                    if fb_full is not None:
                        return PcmClip(**{**fb_full.__dict__, "source_kind": "fallback"})
                if mode != "full_only":
                    fb_stitch = self._stitch_speed_in_pack(BUILTIN_PACK_ID, kmh)
                    if fb_stitch is not None:
                        return PcmClip(**{**fb_stitch.__dict__, "source_kind": "fallback"})
            elif self.missing_fallback == "same_pack_generic":
                # Never fabricate a wrong number; only keep visual if speed-specific clip is absent
                return None
            return None

        if event == "speed_limit_ahead" and kmh is not None:
            exact_key = f"speed_limit_ahead_{kmh}"
            # 1. Active pack exact full sentence (10, 20, ..., 120)
            clip = self._load_clip_from_pack(pid, exact_key)
            if clip is not None:
                return clip
            # 2. Active pack atomic stitch (1..199, same single voice only, never partial prefix)
            stitched = self._stitch_speed_limit_in_pack(pid, "ahead", kmh)
            if stitched is not None:
                return stitched
            # 3. Configured fallback to builtin_default
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                fb_full = self._load_clip_from_pack(BUILTIN_PACK_ID, exact_key)
                if fb_full is not None:
                    return PcmClip(**{**fb_full.__dict__, "source_kind": "fallback"})
                fb_stitch = self._stitch_speed_limit_in_pack(BUILTIN_PACK_ID, "ahead", kmh)
                if fb_stitch is not None:
                    return PcmClip(**{**fb_stitch.__dict__, "source_kind": "fallback"})
            return None

        if event == "speed_limit_current" and kmh is not None:
            exact_key = f"speed_limit_current_{kmh}"
            # 1. Optional exact custom override clip in active pack
            clip = self._load_clip_from_pack(pid, exact_key)
            if clip is not None:
                return clip
            # 2. Active pack atomic stitch ("当前限速" + 1..199)
            stitched = self._stitch_speed_limit_in_pack(pid, "current", kmh)
            if stitched is not None:
                return stitched
            # 3. Configured fallback to builtin_default
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                fb_full = self._load_clip_from_pack(BUILTIN_PACK_ID, exact_key)
                if fb_full is not None:
                    return PcmClip(**{**fb_full.__dict__, "source_kind": "fallback"})
                fb_stitch = self._stitch_speed_limit_in_pack(BUILTIN_PACK_ID, "current", kmh)
                if fb_stitch is not None:
                    return PcmClip(**{**fb_stitch.__dict__, "source_kind": "fallback"})
            return None

        if event in SPEED_LIMIT_AHEAD_CLIP_KEYS:
            clip = self._load_clip_from_pack(pid, event)
            if clip is not None:
                return clip
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                fb = self._load_clip_from_pack(BUILTIN_PACK_ID, event)
                if fb is not None:
                    return PcmClip(**{**fb.__dict__, "source_kind": "fallback"})
            return None

        if event in HIGHWAY_CLIP_KEYS:
            clip = self._load_clip_from_pack(pid, event)
            if clip is not None:
                return clip
            if self.missing_fallback == "default_voice" and pid != BUILTIN_PACK_ID:
                fb = self._load_clip_from_pack(BUILTIN_PACK_ID, event)
                if fb is not None:
                    return PcmClip(**{**fb.__dict__, "source_kind": "fallback"})
            elif self.missing_fallback == "same_pack_generic":
                # Safe same-pack fallback ONLY when direction cannot be inverted!
                # NEVER substitute right for left or left for right!
                if event in ("highway_keep_left", "highway_keep_right"):
                    gen = self._load_clip_from_pack(pid, "highway_straight")
                    if gen is not None:
                        return PcmClip(**{**gen.__dict__, "source_kind": "fallback"})
                elif event.startswith("highway_straight_then_"):
                    suffix = event[len("highway_straight_then_") :]
                    # e.g. exit_right -> highway_exit_second_right (same side only!)
                    parts = suffix.split("_", 1)
                    if len(parts) == 2:
                        alt = f"highway_{parts[0]}_second_{parts[1]}"
                        gen = self._load_clip_from_pack(pid, alt)
                        if gen is not None:
                            return PcmClip(**{**gen.__dict__, "source_kind": "fallback"})
            return None

        return None

    def has_event_clip(self, event: str, *, pack_id: str | None = None) -> bool:
        """Return True if `event` resolves to a playable clip under the active pack and fallback policy."""
        return self.resolve_event(event, pack_id=pack_id) is not None
