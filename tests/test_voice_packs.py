"""P3 tests: Custom voice pack import, ZIP security, Mandarin number rules, stitching cache, and audio priority."""

from __future__ import annotations

import math
from pathlib import Path
import struct
import tempfile
import time
import unittest
import wave
import zipfile

from ets2_greenlight.audio import PRIORITY_GREENWAVE, PRIORITY_STOP, VoiceAnnouncer
from ets2_greenlight.voice_pack import (
    BUILTIN_PACK_ID,
    VoicePackManager,
    mandarin_number_tokens,
)


def _write_test_wav(path: Path, *, freq: float = 660.0, dur_sec: float = 0.25, sr: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(sr * dur_sec)
    pcm = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2.0 * math.pi * freq * i / sr))
        pcm.extend(struct.pack("<h", v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return path


class TestVoicePacksAndStitching(unittest.TestCase):
    def test_mandarin_number_rules_all_required_cases(self) -> None:
        expected = {
            1: ["1"],
            9: ["9"],
            10: ["10"],
            15: ["10", "5"],
            20: ["2", "10"],
            25: ["2", "10", "5"],
            40: ["4", "10"],
            45: ["4", "10", "5"],
            58: ["5", "10", "8"],
            90: ["9", "10"],
            99: ["9", "10", "9"],
        }
        for num, toks in expected.items():
            self.assertEqual(mandarin_number_tokens(num), toks, msg=f"Failed for {num}")

        # Out-of-range MUST return None (never digit-by-digit!)
        for bad in (0, -5, 100, 120):
            self.assertIsNone(mandarin_number_tokens(bad))

    def test_single_clip_replace_preserves_original_and_invalidates_stitch_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            packs_dir = root / "packs"
            src_dir = root / "user_originals"

            vm = VoicePackManager(packs_dir, auto_bootstrap_builtin=False)
            # Create builtin & custom packs using pure synthetic WAVs (fast, offline)
            p_builtin = vm.create_pack("内置测试", pack_id="custom_base")
            user_wav = _write_test_wav(src_dir / "my_ready.wav", freq=520.0, dur_sec=0.30)
            vm.import_single_clip(p_builtin.pack_id, "ready", user_wav)

            # Build full stitch parts in a custom pack
            for part_k, freq in [
                ("parts/prefix", 440.0),
                ("parts/4", 500.0),
                ("parts/5", 550.0),
                ("parts/10", 600.0),
                ("parts/suffix", 660.0),
            ]:
                fp = _write_test_wav(src_dir / f"{part_k.replace('/', '_')}.wav", freq=freq, dur_sec=0.18)
                vm.import_single_clip(p_builtin.pack_id, part_k, fp)

            vm.switch_pack(p_builtin.pack_id)
            c45_v1 = vm.resolve_event("greenwave_speed", kmh=45, speech_mode="stitch_only")
            self.assertIsNotNone(c45_v1)
            self.assertEqual(c45_v1.source_kind, "stitched")
            orig_bytes = c45_v1.pcm_bytes

            # Replace parts/5 with a longer clip -> stitch cache MUST invalidate immediately!
            new_5 = _write_test_wav(src_dir / "new_5.wav", freq=880.0, dur_sec=0.45)
            vm.import_single_clip(p_builtin.pack_id, "parts/5", new_5)
            c45_v2 = vm.resolve_event("greenwave_speed", kmh=45, speech_mode="stitch_only")
            self.assertIsNotNone(c45_v2)
            self.assertNotEqual(c45_v2.pcm_bytes, orig_bytes)
            self.assertGreater(c45_v2.duration_ms, c45_v1.duration_ms + 100.0)

            # Deleting custom pack MUST NOT delete user's original source files!
            vm.delete_pack(p_builtin.pack_id)
            self.assertTrue(user_wav.exists())
            self.assertTrue(new_5.exists())

    def test_zip_security_rejections_preserve_previous_active_pack(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            good_wav = _write_test_wav(root / "ready.wav", freq=500.0, dur_sec=0.2)
            good_pack = vm.import_pack_from_path(good_wav, pack_name="SafePack", switch_after=True)
            self.assertEqual(vm.active_pack_id, good_pack.pack_id)

            # 1. Path traversal `../evil.wav`
            z_trav = root / "traversal.zip"
            with zipfile.ZipFile(z_trav, "w") as zf:
                zf.write(good_wav, arcname="../evil.wav")
            with self.assertRaises(ValueError):
                vm.import_pack_from_path(z_trav)
            self.assertEqual(vm.active_pack_id, good_pack.pack_id)

            # 2. Absolute path `/abs/ready.wav` (using ZipInfo so leading slash is preserved in header)
            z_abs = root / "abs.zip"
            with zipfile.ZipFile(z_abs, "w") as zf:
                zf.writestr(zipfile.ZipInfo("/abs/ready.wav"), good_wav.read_bytes())
            with self.assertRaises(ValueError):
                vm.import_pack_from_path(z_abs)
            self.assertEqual(vm.active_pack_id, good_pack.pack_id)

            # 3. Disallowed script file `.bat`
            z_script = root / "script.zip"
            with zipfile.ZipFile(z_script, "w") as zf:
                zf.write(good_wav, arcname="ready.wav")
                zf.writestr("run.bat", "echo hack")
            with self.assertRaises(ValueError):
                vm.import_pack_from_path(z_script)
            self.assertEqual(vm.active_pack_id, good_pack.pack_id)

            # 4. Symlink entry inside ZIP
            z_sym = root / "symlink.zip"
            with zipfile.ZipFile(z_sym, "w") as zf:
                zi = zipfile.ZipInfo("ready.wav")
                zi.external_attr = (0o120777 << 16)
                zf.writestr(zi, "/tmp/target.wav")
            with self.assertRaises(ValueError):
                vm.import_pack_from_path(z_sym)
            self.assertEqual(vm.active_pack_id, good_pack.pack_id)

            # 5. Valid partial ZIP pack imports cleanly, persists across reload, and respects missing fallback!
            z_ok = root / "partial_ok.zip"
            with zipfile.ZipFile(z_ok, "w") as zf:
                zf.write(good_wav, arcname="my_voice/ready.wav")
                zf.writestr("my_voice/manifest.json", '{"name": "单条导入包"}')
            imported = vm.import_pack_from_path(z_ok, switch_after=True)
            self.assertEqual(imported.name, "单条导入包")
            self.assertIn("ready", imported.clips)
            self.assertEqual(imported.missing_core_keys(), ["greenwave_hold"])

            # With missing_fallback='mute', missing hold_speed returns None (never mixes voices!)
            vm.missing_fallback = "mute"
            self.assertIsNone(vm.resolve_event("hold_speed"))

            # Reload from disk preserves imported pack
            vm2 = VoicePackManager(root / "packs", active_pack_id=imported.pack_id, auto_bootstrap_builtin=False)
            self.assertIsNotNone(vm2.get_pack(imported.pack_id))
            self.assertIn("ready", vm2.get_pack(imported.pack_id).clips)

    def test_selection_order_and_never_mix_two_voices_in_stitch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            # Create builtin with complete stitch parts + full 40
            bp = vm.create_pack("Default", pack_id="tmp_def")
            # Rename internally to simulate builtin
            w = _write_test_wav(root / "s.wav", freq=440.0, dur_sec=0.2)
            for k in ("ready", "greenwave_40", "parts/prefix", "parts/4", "parts/5", "parts/10", "parts/suffix"):
                vm.import_single_clip(bp.pack_id, k, w)

            # Exact full 40 wins in auto mode over stitch
            c40_auto = vm.resolve_event("greenwave_speed", kmh=40, pack_id=bp.pack_id, speech_mode="auto")
            self.assertEqual(c40_auto.source_kind, "full")
            self.assertEqual(c40_auto.clip_id, "greenwave_40")

            # 45 has no full clip -> stitches cleanly from same pack!
            c45_auto = vm.resolve_event("greenwave_speed", kmh=45, pack_id=bp.pack_id, speech_mode="auto")
            self.assertEqual(c45_auto.source_kind, "stitched")

            # Custom pack with ONLY parts/4 (missing prefix/10/suffix) MUST NOT mix with another pack!
            partial = vm.create_pack("PartialOnly4")
            vm.import_single_clip(partial.pack_id, "parts/4", w)
            vm.missing_fallback = "mute"
            self.assertIsNone(vm.resolve_event("greenwave_speed", kmh=45, pack_id=partial.pack_id))

    def test_stop_priority_preempts_greenwave_audio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = _write_test_wav(Path(td) / "ready.wav", freq=500.0, dur_sec=0.2)
            ann = VoiceAnnouncer(w, dry_run=True)
            results = []
            # Queue a greenwave clip, then immediately preempt with stop priority!
            ann._active_priority = PRIORITY_STOP
            ok_gw = ann.trigger_async(priority=PRIORITY_GREENWAVE, on_done=lambda r: results.append(r))
            self.assertFalse(ok_gw)
            self.assertEqual(results[0].reason, "suppressed_by_higher_priority_audio")
            ann._active_priority = 0
            ann.stop()

    def test_v2_greenwave_action_phrases_and_no_numeric_fallback(self) -> None:
        """V2 voice compatibility: reuse greenwave_hold, play new accel/decel clips, never fall back to numbers."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vm = VoicePackManager(root / "packs", auto_bootstrap_builtin=False)
            w_hold = _write_test_wav(root / "hold.wav", freq=440.0, dur_sec=0.2)
            w_num40 = _write_test_wav(root / "gw40.wav", freq=520.0, dur_sec=0.2)
            w_acc = _write_test_wav(root / "acc.wav", freq=620.0, dur_sec=0.2)
            w_dec = _write_test_wav(root / "dec.wav", freq=380.0, dur_sec=0.2)

            # Legacy pack with only greenwave_hold + numeric greenwave_40 + stitch parts (no V2 accel/decel)
            legacy = vm.create_pack("LegacyNumericPack")
            vm.import_single_clip(legacy.pack_id, "greenwave_hold", w_hold)
            vm.import_single_clip(legacy.pack_id, "greenwave_40", w_num40)
            for k in ("parts/prefix", "parts/4", "parts/10", "parts/suffix"):
                vm.import_single_clip(legacy.pack_id, k, w_num40)

            vm.switch_pack(legacy.pack_id)
            vm.missing_fallback = "default_voice"
            # Semantically matching hold clip is reused
            c_hold = vm.resolve_event("hold_speed")
            self.assertIsNotNone(c_hold)
            self.assertEqual(c_hold.clip_id, "greenwave_hold")
            # Missing new V2 action clips stay silent (never fall back to numeric clips or hold)
            self.assertIsNone(vm.resolve_event("greenwave_accelerate"))
            self.assertIsNone(vm.resolve_event("greenwave_decelerate"))
            self.assertEqual(
                legacy.missing_greenwave_action_keys(),
                ["greenwave_accelerate", "greenwave_decelerate"],
            )

            # Pack with new V2 action clips resolves them cleanly
            v2pack = vm.create_pack("V2ActionPack")
            vm.import_single_clip(v2pack.pack_id, "greenwave_hold", w_hold)
            vm.import_single_clip(v2pack.pack_id, "greenwave_accelerate", w_acc)
            vm.import_single_clip(v2pack.pack_id, "greenwave_decelerate", w_dec)
            vm.switch_pack(v2pack.pack_id)
            self.assertEqual(vm.resolve_event("greenwave_accelerate").clip_id, "greenwave_accelerate")
            self.assertEqual(vm.resolve_event("greenwave_decelerate").clip_id, "greenwave_decelerate")
            self.assertEqual(v2pack.missing_greenwave_action_keys(), [])

    def test_builtin_default_pack_has_all_36_hachimic_clips_and_provenance(self) -> None:
        """Verify workspace builtin_default contains all 36 clips including all 3 V2 action clips & provenance."""
        import json as _json
        from ets2_greenlight.voice_pack import CLIP_SCRIPTS_ZH, GREENWAVE_ACTION_CLIP_KEYS

        packs_root = Path(__file__).resolve().parents[1] / "data" / "voice_packs"
        builtin_dir = packs_root / BUILTIN_PACK_ID
        if not builtin_dir.exists():
            self.skipTest("builtin_default pack not present in clean source checkout")

        vm = VoicePackManager(packs_root, active_pack_id=BUILTIN_PACK_ID, auto_bootstrap_builtin=False)
        info = vm.get_pack(BUILTIN_PACK_ID)
        self.assertIsNotNone(info)
        self.assertEqual(info.missing_greenwave_action_keys(), [])
        self.assertEqual(info.missing_core_keys(), [])
        self.assertEqual(len(info.clips), len(CLIP_SCRIPTS_ZH))

        for ev, expected_clip in (
            ("greenwave_accelerate", "greenwave_accelerate"),
            ("greenwave_decelerate", "greenwave_decelerate"),
            ("hold_speed", "greenwave_hold"),
            ("greenwave_hold", "greenwave_hold"),
        ):
            clip = vm.resolve_event(ev)
            self.assertIsNotNone(clip, f"Expected clip for event {ev}")
            self.assertEqual(clip.clip_id, expected_clip)
            self.assertEqual(clip.sample_rate, 22050)
            self.assertEqual(clip.channels, 1)
            self.assertEqual(clip.sample_width, 2)
            self.assertGreater(clip.duration_ms, 1000.0)
            self.assertLess(clip.duration_ms, 4000.0)

        prov_path = builtin_dir / "AUDIO_PROVENANCE.json"
        self.assertTrue(prov_path.exists())
        prov = _json.loads(prov_path.read_text(encoding="utf-8"))
        self.assertEqual(prov.get("total_clips"), len(CLIP_SCRIPTS_ZH))
        v2_keys = {entry["key"] for entry in prov.get("greenwave_v2_clips", [])}
        self.assertEqual(v2_keys, set(GREENWAVE_ACTION_CLIP_KEYS))


if __name__ == "__main__":
    unittest.main()
