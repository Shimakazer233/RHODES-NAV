"""Build isolated T41–45 fixtures from the operator's installed files, without editing the game."""

import argparse
import contextlib
import logging
from pathlib import Path
import sys
import time
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path.cwd() / "src"))
from ets2_greenlight.map_builder import DetectedEts2Env, MapIndexBuilder, detect_ets2_environment
from ets2_greenlight.map_index import MapIndex


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parts", nargs=5, type=Path, help="Five local Beyond archives in mount order")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    env = detect_ets2_environment()
    if env.errors or not env.game_dir:
        raise RuntimeError("An identifiable game installation and a complete game log are required")
    official = [p for p in env.archives if p.parent == env.game_dir]
    if len(official) != 15 or len(set(args.parts)) != 5:
        raise ValueError("Expected four base files, eleven map DLCs and five distinct packages")
    original_open = zipfile.ZipFile.open
    blocked = []

    def guarded_open(archive, name, *args, **kwargs):
        info = name if isinstance(name, zipfile.ZipInfo) else archive.getinfo(name)
        if info.flag_bits & 1 or info.compress_type == 99:
            blocked.append(1)
            raise AssertionError("Attempt to read protected content")
        return original_open(archive, name, *args, **kwargs)

    def build(folder, files, *, partial=False, expect_failure=False):
        dest = Path(folder)
        dest.mkdir(exist_ok=True)
        db = dest / ("beyond.sqlite" if folder == "real" else "audit.sqlite")
        if db.exists():
            raise FileExistsError("Use a fresh isolated test copy")
        snapshot = (
            env
            if folder == "local"
            else DetectedEts2Env(
                game_dir=env.game_dir,
                game_version=env.game_version,
                archives=files,
                map_fingerprint={"real": "real_audit", "vanilla": "vanilla_audit", "official": "official"}[
                    folder
                ],
                active_mods=[p.name for p in files if p.parent != env.game_dir],
            )
        )
        start = time.perf_counter()
        status = MapIndexBuilder(db, diag_log_dir=dest / "logs").build_sync(
            env=snapshot, allow_partial=partial
        )
        print(folder, status.state, round(time.perf_counter() - start, 3), "s", flush=True)
        if blocked:
            raise AssertionError("Protected content accessed")
        if expect_failure:
            assert status.state == "failed" and not db.exists() and "加密" in status.error
            return
        assert status.state == "ready"
        with contextlib.closing(MapIndex.load_runtime(db, snapshot)) as index:
            assert index.is_loaded, index.load_error
            summary = index.integrity_summary
            counts = tuple(
                summary[k] for k in ("sectors_total_discovered", "sectors_built", "sectors_untrusted")
            )
            print(counts, summary["prefabs_timing_untrusted"], flush=True)
            if folder == "real":
                assert counts == (1620, 1143, 477)
                assert (summary["sectors_encrypted_shadowed"], summary["sectors_encrypted_new"]) == (5, 472)
            elif folder == "vanilla":
                assert counts == (282, 282, 0)
            else:
                assert counts == (1148, 1148, 0)

    with patch.object(zipfile.ZipFile, "open", guarded_open):
        build("vanilla", official[:4])
        build("official", official)
        build("local", env.archives)
        build("real", official + args.parts, expect_failure=True)
        build("real", official + args.parts, partial=True)


if __name__ == "__main__":
    main()
