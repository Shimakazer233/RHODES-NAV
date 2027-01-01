"""Install verified builtin test audio into a clean source copy from a local portable ZIP."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import wave
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ets2_greenlight import __version__
from ets2_greenlight.voice_pack import CLIP_SCRIPTS_ZH, GREENWAVE_ACTION_CLIP_KEYS


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--sha256", required=True, help="Expected SHA-256 from the matching release record")
    args = parser.parse_args()
    target = ROOT / "data/voice_packs/builtin_default"
    if target.exists():
        raise FileExistsError("Use a clean test copy. The builtin pack already exists.")
    prefix = f"RHODES_NAV_v{__version__}_win64/data/voice_packs/builtin_default/"
    with args.archive.open("rb") as source:
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
        if digest.hexdigest() != args.sha256.lower():
            raise ValueError("Unexpected portable ZIP digest")
        source.seek(0)
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(source) as archive, tempfile.TemporaryDirectory(dir=target.parent) as work:
            pack = Path(work) / "builtin_default"
            (pack / "processed").mkdir(parents=True)
            for name in ("manifest.json", "AUDIO_PROVENANCE.json"):
                (pack / name).write_bytes(archive.read(prefix + name))
            provenance = json.loads((pack / "AUDIO_PROVENANCE.json").read_text(encoding="utf-8"))
            clips = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))["clips"]
            actions = {item["key"] for item in provenance["greenwave_v2_clips"]}
            if set(clips) != set(CLIP_SCRIPTS_ZH) or provenance["total_clips"] != len(clips):
                raise ValueError("Incomplete builtin clip inventory")
            if actions != set(GREENWAVE_ACTION_CLIP_KEYS):
                raise ValueError("Incorrect green wave provenance")
            for key in CLIP_SCRIPTS_ZH:
                name = f"processed/{key}.wav"
                if clips[key]["rel_processed"] != name:
                    raise ValueError(f"Unexpected clip path for {key}")
                (pack / name).parent.mkdir(parents=True, exist_ok=True)
                (pack / name).write_bytes(archive.read(prefix + name))
                with wave.open(str(pack / name), "rb") as wav:
                    if wav.getnframes() == 0:
                        raise ValueError(f"Empty audio for {key}")
            pack.rename(target)
    print(f"Verified {len(clips)} builtin clips and AUDIO_PROVENANCE.json")


if __name__ == "__main__":
    main()
