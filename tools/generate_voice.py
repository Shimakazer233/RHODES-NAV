"""Generate local Chinese voice WAV ('即将绿灯') using Windows offline TTS and trim silence.

Uses built-in Windows SAPI Chinese voice (Microsoft Huihui Desktop) via PowerShell,
then trims leading and trailing silence in pure Python so audio onset latency is minimal.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import wave


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = PROJECT_ROOT / "assets" / "audio" / "green_soon_zh.wav"
DEFAULT_PROVENANCE = PROJECT_ROOT / "assets" / "audio" / "AUDIO_PROVENANCE.json"


def trim_pcm16_wav(in_path: Path, out_path: Path, threshold: int = 380, pad_ms: int = 12) -> dict[str, float]:
    """Trim leading and trailing silence from a 16-bit PCM WAV file."""
    with wave.open(str(in_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sampwidth != 2:
        raise ValueError(f"Expected 16-bit PCM WAV, got {sampwidth * 8}-bit")

    total_samples = len(raw) // 2
    samples = struct.unpack(f"<{total_samples}h", raw)

    # Frame amplitude = max abs across channels
    frame_peaks = []
    for i in range(0, total_samples, channels):
        peak = max(abs(samples[i + c]) for c in range(channels))
        frame_peaks.append(peak)

    first = 0
    while first < len(frame_peaks) and frame_peaks[first] < threshold:
        first += 1
    last = len(frame_peaks) - 1
    while last > first and frame_peaks[last] < threshold:
        last -= 1

    pad_frames = int(framerate * pad_ms / 1000.0)
    start_frame = max(0, first - pad_frames)
    end_frame = min(len(frame_peaks), last + 1 + pad_frames)

    if start_frame >= end_frame:
        start_frame, end_frame = 0, len(frame_peaks)

    trimmed_samples = samples[start_frame * channels : end_frame * channels]
    trimmed_bytes = struct.pack(f"<{len(trimmed_samples)}h", *trimmed_samples)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(framerate)
        wf.writeframes(trimmed_bytes)

    return {
        "sample_rate": float(framerate),
        "channels": float(channels),
        "original_ms": round(len(frame_peaks) * 1000.0 / framerate, 1),
        "leading_trimmed_ms": round(start_frame * 1000.0 / framerate, 1),
        "final_duration_ms": round((end_frame - start_frame) * 1000.0 / framerate, 1),
    }


def generate_fallback_chime(out_path: Path, sample_rate: int = 22050) -> dict[str, float]:
    """Generate a gentle two-tone chime WAV as fallback if Chinese TTS is unavailable."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tones = [(659.25, 0.14), (880.0, 0.22)]
    pcm = bytearray()
    for freq, dur in tones:
        n = int(sample_rate * dur)
        for i in range(n):
            env = min(1.0, i / (sample_rate * 0.015), (n - i) / (sample_rate * 0.03))
            val = int(14000 * env * math.sin(2.0 * math.pi * freq * i / sample_rate))
            pcm.extend(struct.pack("<h", val))
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(pcm))
    return {"sample_rate": float(sample_rate), "channels": 1.0, "final_duration_ms": 360.0}


def generate_zh_voice(text: str = "即将绿灯", out_path: Path = DEFAULT_OUT) -> dict[str, object]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw_tmp = out_path.with_suffix(".raw.wav")

    ps_script = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$zhVoice = $synth.GetInstalledVoices() | Where-Object {{ $_.VoiceInfo.Culture.Name -like 'zh*' }} | Select-Object -First 1
if (-not $zhVoice) {{
    Write-Error 'No zh-CN SAPI voice found'
    exit 2
}}
$synth.SelectVoice($zhVoice.VoiceInfo.Name)
$synth.Rate = 1
$synth.Volume = 100
$synth.SetOutputToWaveFile('{str(raw_tmp).replace("'", "''")}')
$synth.Speak('{text}')
$synth.SetOutputToNull()
Write-Output ("VOICE=" + $zhVoice.VoiceInfo.Name)
"""
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=20,
    )

    if proc.returncode == 0 and raw_tmp.exists():
        voice_name = "Windows SAPI zh-CN"
        for line in proc.stdout.splitlines():
            if line.startswith("VOICE="):
                voice_name = line.split("=", 1)[1].strip()
        stats = trim_pcm16_wav(raw_tmp, out_path)
        try:
            raw_tmp.unlink()
        except OSError:
            pass
        meta = {
            "text": text,
            "kind": "chinese_tts_wav",
            "generator": f"Windows Offline System.Speech ({voice_name})",
            "license_note": "Generated locally on user machine via built-in Windows OS TTS.",
            "file": out_path.name,
            **stats,
        }
    else:
        stats = generate_fallback_chime(out_path)
        meta = {
            "text": "(fallback chime - Chinese TTS missing)",
            "kind": "fallback_chime",
            "generator": "Python pure-stdlib sine chime",
            "warning": "No zh-CN voice available; replace with Chinese WAV before final acceptance.",
            "file": out_path.name,
            **stats,
        }

    DEFAULT_PROVENANCE.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


if __name__ == "__main__":
    info = generate_zh_voice()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    sys.exit(0)
