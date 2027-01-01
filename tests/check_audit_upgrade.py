"""Simulate in-process installation changes with real files, T41–45 fixtures and stub telemetry."""

import argparse
import contextlib
import logging
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd() / "src"))
import test_map_compat_mode as mc
from ets2_greenlight.config import AppConfig
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.map_builder import DetectedEts2Env, detect_ets2_environment
from ets2_greenlight.models import ChannelStatus, RouteSnapshot, SemaphoreSnapshot


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-db", required=True, type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    local = detect_ets2_environment()
    official = [p for p in local.archives if p.parent == local.game_dir]
    assert len(official) == 15 and not local.errors
    with tempfile.TemporaryDirectory() as work:
        db = Path(work) / "upgrade.sqlite"
        shutil.copyfile(args.legacy_db, db)
        with contextlib.closing(sqlite3.connect(db)) as conn:
            assert dict(conn.execute("SELECT key,value FROM meta"))["schema_version"] == "2.2"
        cfg = AppConfig(
            map_runtime_mode="smart_compat",
            map_index_path=str(db),
            timing_cache_path=str(Path(work) / "timing.json"),
            voice_enabled=False,
        )
        telemetry = mc._StubTelemetryReader(mc._make_tel(1, z=-10))
        clean = DetectedEts2Env(
            game_dir=local.game_dir,
            game_version=local.game_version,
            archives=official,
            map_fingerprint="official",
        )
        with patch("ets2_greenlight.engine.detect_ets2_environment", return_value=clean) as detect:
            engine = CoreEngine(
                cfg,
                telemetry_reader=telemetry,
                dry_run_audio=True,
                enable_recording=False,
                route_reader=mc._StubRouteReader(RouteSnapshot(1, ChannelStatus.OFFLINE)),
                semaphore_reader=mc._StubSemaphoreReader(SemaphoreSnapshot(1, ChannelStatus.ONLINE_EMPTY)),
            )

            def rebuild():
                assert engine.maybe_auto_rebuild_map_index()
                engine.map_builder.wait(150)
                assert engine.map_builder.status.state == "ready"
                assert engine.map_index.is_loaded and engine.map_index.schema_version == "2.3"
                assert engine.map_index.map_fingerprint == clean.map_fingerprint
                assert engine.step_once().degradation.overall_mode == "full_map"

            try:
                assert not engine.map_index.is_loaded
                rebuild()
                print("2.2 -> 2.3", engine.map_builder.status.state, flush=True)
                # Switch to the offline protected combination and install its validated fixture.
                detect.return_value = DetectedEts2Env(
                    game_dir=local.game_dir, game_version=local.game_version, map_fingerprint="real_audit"
                )
                engine.refresh_environment()
                assert not engine.map_index.is_loaded
                shutil.copyfile("real/beyond.sqlite", db)
                assert engine.set_map_runtime_mode("smart_compat")[0]
                telemetry.snap = mc._make_tel(2, x=36100, z=56100)
                assert engine.step_once(2).degradation.in_untrusted_sector
                for k in range(1, 26):
                    t = 2 + k / 10
                    telemetry.snap = mc._make_tel(t, x=100, z=-60 - k * 2.5, speed_kmh=90)
                    frame = engine.step_once(t)
                    if k < 20:
                        assert frame.degradation.overall_mode == "degraded_pure_sdk"
                        assert not frame.degradation.static_timing_allowed
                assert frame.degradation.overall_mode == "partial_map_cautious"
                print("no navigation: isolated -> held -> cautious", flush=True)
                detect.return_value = clean
                engine.refresh_environment()
                assert not engine.map_index.is_loaded
                rebuild()
                print("removal -> full_map", flush=True)
            finally:
                engine.stop()


if __name__ == "__main__":
    main()
