from pathlib import Path
import sys, sqlite3, tempfile, os, contextlib, zipfile, io, logging, time, json, argparse, shutil

sys.path[:0] = [str(Path.cwd() / "src"), str(Path.cwd() / "tests")]
from unittest.mock import patch, MagicMock
import test_map_compat_mode as mc
import test_partial_index_phase3a as pa
from ets2_greenlight import map_builder as b, cli, diagnostics
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.engine import CoreEngine
from ets2_greenlight.config import AppConfig
from ets2_greenlight.models import (
    ChannelStatus as S,
    RouteSnapshot,
    RouteNode,
    SemaphoreSnapshot,
    TrafficLightState as Light,
)
from ets2_greenlight.driving_hud import evaluate_hud_visibility
from ets2_greenlight.readers.telemetry_reader import TelemetryReader, build_scs_telemetry_bytes
from ets2_greenlight.win_shm import InMemorySharedMemory

if __name__ != "__main__":
    raise ImportError("Run audit_v140.py as a standalone offline test")

parser = argparse.ArgumentParser(description="T01–T50. Run in an isolated source copy with ETS2 stopped.")
parser.add_argument("--legacy-db", type=Path, required=True, help="Read-only source 2.2 index")
args = parser.parse_args()
logging.disable(logging.CRITICAL)
results = []


def check(n, ok, *facts):
    print(n, "PASS" if ok else "FAIL", *facts, flush=True)
    results.append((n, bool(ok)))


def sql(*stmts):
    with contextlib.closing(sqlite3.connect(db)) as c:
        for stmt in stmts:
            c.execute(stmt)
        c.commit()


def active(*names, prof="AuditAlpha"):
    log.write_text(
        "Euro Truck Simulator 2 init ver.1.62.4.2s\nSet profile finished: '"
        + prof
        + "'\n"
        + "".join("[mods] Active local mod " + x + " (name: Map)\n" for x in names),
        encoding="utf-8",
    )


def detect():
    return b.detect_ets2_environment(
        game_dir_override=str(game), docs_dir_override=str(docs), dlc_cache_path=root / "cache.json"
    )


def build(partial=False):
    return b.MapIndexBuilder(db, diag_log_dir=root / "logs").build_sync(env=detect(), allow_partial=partial)


def config(mode="standard"):
    return AppConfig(
        ets2_game_dir=str(game),
        ets2_docs_dir=str(docs),
        map_runtime_mode=mode,
        voice_enabled=False,
        recording_enabled=False,
        greenwave_use_map_timing=True,
        speed_assist_enabled=True,
        map_index_path=str(db),
        timing_cache_path=str(root / "timing.json"),
    )


def route():
    return RouteSnapshot(
        1,
        S.ONLINE,
        [RouteNode(1001, 600, 30), RouteNode(1002, 400, 20), RouteNode(1003, 0, 0)],
        route_hash="test",
    )


def engine(mode="standard", nav=False, auto=True, tel=None):
    return CoreEngine(
        config(mode),
        telemetry_reader=tel or mc._StubTelemetryReader(mc._make_tel(1, z=1)),
        semaphore_reader=mc._StubSemaphoreReader(
            SemaphoreSnapshot(1, S.ONLINE, [mc._make_sem(1, 0, -120, 0, Light.GREEN, 14)])
        ),
        route_reader=mc._StubRouteReader(route() if nav else RouteSnapshot(1, S.OFFLINE)),
        enable_recording=False,
        dry_run_audio=True,
        auto_detect_env=auto,
    )


@contextlib.contextmanager
def use(*a, **kw):
    e = engine(*a, **kw)
    try:
        yield e
    finally:
        e.stop()


def sync_summary():
    with contextlib.closing(sqlite3.connect(db)) as c:
        meta = dict(c.execute("SELECT key,value FROM meta"))
        isolated = c.execute("SELECT COUNT(*) FROM untrusted_sectors").fetchone()[0]
        summary = {k: meta[k] for k in ("index_mode", "unknown_override_risk", "speed_sign_integrity")}
        summary.update(
            sectors_total_discovered=1 + isolated,
            sectors_built=1,
            sectors_untrusted=isolated,
            prefabs_total=2,
            roads_total=4,
            tainted_resources_count=0,
            prefabs_timing_untrusted=0,
            prefabs_topo_untrusted=0,
            roads_untrusted=0,
            partial_policy="strict",
        )
        c.executemany(
            "INSERT OR REPLACE INTO meta VALUES (?,?)",
            [
                ("integrity_summary_json", json.dumps(summary)),
                ("sector_count", str(1 + isolated)),
                ("sectors_built_count", "1"),
                ("untrusted_sector_count", str(isolated)),
            ],
        )
        c.commit()


def fixture():
    db.unlink(missing_ok=True)
    mc._create_full_v22_fixture_db(db, fingerprint=detect().map_fingerprint)
    sql(
        "update meta set value='2' where key='prefab_count'",
        "insert or replace into meta values ('index_mode','complete')",
        "insert or replace into meta values ('unknown_override_risk','none')",
        "insert or replace into meta values ('speed_sign_integrity','complete')",
    )
    sync_summary()
    idx = MapIndex.load_runtime(db, detect())
    assert idx.is_loaded, idx.load_error
    idx.close()


def wait(e):
    e.map_builder._thread.join(10)
    assert not e.map_builder._thread.is_alive()
    return e.map_builder.status.state


with tempfile.TemporaryDirectory() as t:
    root = Path(t)
    game = root / "game"
    docs = root / "profile"
    mod = docs / "mod"
    log = docs / "game.log.txt"
    db = root / "a.sqlite"
    mod.mkdir(parents=True)
    game.mkdir()
    base, _ = pa._make_base_two_sector_world(game)
    active()
    assert detect().docs_dir == docs
    with zipfile.ZipFile(base) as z:
        sec = "map/europe/sec+0000+0000.base"
        clean = z.read(sec)
    pack = pa._create_zip_with_encrypted_entries
    pack(mod / "Good Map.scs", {sec: clean})
    for name in ["Beyond_sim", "Unlisted_Z7"]:
        pack(mod / (name + ".scs"), {sec: b"dummy"}, {sec})
    s = build()
    initial = detect().map_fingerprint
    with use() as e:
        f = e.step_once(1)
        check(
            1,
            s.state == "ready" and f.degradation.overall_mode == "full_map",
            s.index_mode,
            f.degradation.overall_mode,
        )
    active("Good Map")
    s = build()
    with use() as e:
        f = e.step_once(1)
        check(
            2,
            s.state == "ready"
            and f.degradation.overall_mode == "full_map"
            and len(detect().active_mods) == 1,
            s.index_mode,
            f.degradation.overall_mode,
        )
    for n, name in enumerate(["Beyond_sim", "Unlisted_Z7"], 3):
        active(name)
        strict = build()
        s = build(True)
        with use("smart_compat") as e:
            f = e.step_once(1)
            check(
                n,
                strict.state == "failed"
                and s.state == "ready"
                and s.untrusted_sector_count == 1
                and e.map_index.get_node_xy(1001) is None
                and f.degradation.overall_mode == "degraded_pure_sdk",
                strict.state,
                s.index_mode,
                f.degradation.overall_mode,
            )
    active("Good Map", "Unlisted_Z7")
    s = build(True)
    with use("smart_compat") as e:
        check(
            5,
            s.untrusted_sector_count == 1
            and e.map_index.get_node_xy(1001) is None
            and e.map_index.get_node_xy(1101) is not None,
            s.index_mode,
        )
    active("Unlisted_Z7", "Good Map")
    s = build()
    check(6, s.state == "ready" and s.index_mode == "complete", s.state, s.index_mode)
    active()
    db.write_bytes(b"invalid")
    with use() as e:
        reason = e.map_index.load_error
        started = e.maybe_auto_rebuild_map_index()
        state = wait(e)
        check(
            7,
            started and state == "ready" and e.map_index.is_loaded and not e.maybe_auto_rebuild_map_index(),
            reason,
            state,
        )
    active("Unlisted_Z7")
    with use() as e:
        check(
            8,
            not e.map_index.is_loaded and e.needs_map_index_rebuild()[0],
            e.map_index.load_error.split(":")[0],
        )
        assert e.maybe_auto_rebuild_map_index()
        state = wait(e)
        active()
        e.telemetry_reader.snap.teleport_or_reload = True
        e.step_once(2)
        e.telemetry_reader.snap.teleport_or_reload = False
        f = e.step_once(3)
        started = e.maybe_auto_rebuild_map_index()
        check(
            9,
            e.map_index.is_loaded or started,
            state,
            f.degradation.overall_mode,
            e.needs_map_index_rebuild(),
        )
    with use() as e:
        check(10, e.map_index.is_loaded, e.step_once(1).degradation.overall_mode)
        active("Unlisted_Z7", prof="AuditBeta")
        e.telemetry_reader.snap.teleport_or_reload = True
        e.step_once(2)
        e.telemetry_reader.snap.teleport_or_reload = False
        f = e.step_once(3)
        check(
            11,
            not e.map_index.is_loaded or e.map_index.map_fingerprint == detect().map_fingerprint,
            f.degradation.overall_mode,
            e.needs_map_index_rebuild(),
        )
    active()
    with use("pure_sdk", nav=True) as e:
        f = e.step_once(1)
        visible = evaluate_hud_visibility(
            f, e.cfg, edit_mode=False, currently_visible=False, now_mono=1, last_relevant_mono=None
        )[0]
        check(
            12,
            not e.map_index.is_loaded
            and not e.maybe_auto_rebuild_map_index()
            and visible
            and f.degradation.overall_mode == "forced_pure_sdk",
            visible,
            f.degradation.overall_mode,
        )
    shm = InMemorySharedMemory()
    tr = TelemetryReader(shm=shm, process_checker=lambda: True)
    with use(tel=tr) as e:
        states = []
        for i, buf in enumerate(
            [
                None,
                build_scs_telemetry_bytes(),
                build_scs_telemetry_bytes(),
                None,
                build_scs_telemetry_bytes(time_us=2000000),
            ]
        ):
            shm.set_bytes(buf)
            frame = e.step_once(1 + i * 2)
            states.append(frame.telemetry.status)
        check(13, states == [S.OFFLINE, S.ONLINE, S.STALE, S.OFFLINE, S.ONLINE], [x.name for x in states])
    active("AbsentMap")
    env = detect()
    s = build()
    check(
        14,
        env.map_fingerprint != initial and s.index_mode != "complete",
        env.notes,
        env.map_fingerprint == initial,
        s.state,
        s.index_mode,
    )
    (mod / "Broken.scs").write_bytes(b"bad archive")
    active("Broken")
    s = build()
    check(15, s.state != "ready" or s.index_mode != "complete", s.state, s.index_mode, len(s.warnings))
    pack(mod / "BadSector.scs", {sec: b"bad"})
    active("BadSector")
    s = build()
    check(
        16,
        s.state == "ready" and s.untrusted_sector_count == 1 and s.index_mode == "partial_isolated",
        s.state,
        s.index_mode,
    )
    active("Good Map")
    with log.open("a", encoding="utf-8") as w:
        w.write("Set profile finished: 'AuditBeta'\n[mods] Active local mod Unlisted_Z7 (name: Map)\n")
    env = detect()
    check(17, env.active_mods == ["local:Unlisted_Z7.scs"], env.active_profile, env.active_mods)
    active("Good Map")
    fp = detect().map_fingerprint
    p = mod / "Good Map.scs"
    st = p.stat()
    pack(p, {sec: b"x" * len(clean)})
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    check(18, fp != detect().map_fingerprint, "same fp", fp == detect().map_fingerprint)
    active()
    fixture()
    sql(
        "update meta set value='2.2' where key='schema_version'",
        "update meta set value='ets2_v907_ppd25_v5' where key='parser_version'",
        "update meta set value='old' where key='map_fingerprint'",
    )
    with use(nav=True) as e:
        e.route_reader.snap.nodes = [
            RouteNode(uid, d, d / 20)
            for uid, d in zip([1001, 1002, 1003, 1004, 1006], [760, 560, 160, 100, 0])
        ]
        for i in range(8):
            e.telemetry_reader.snap = mc._make_tel(1 + i / 10, z=-50 - i * 2, speed_kmh=80, limit_kmh=80)
            f = e.step_once(1 + i / 10)
        check(
            19,
            not e.map_index.is_loaded
            and not f.speed_assist.ahead_active
            and not f.highway_exit.active
            and not f.highway_exit.hud_visible,
            e.map_index.is_loaded,
            f.degradation.overall_mode,
            f.speed_assist.ahead_active,
            f.speed_assist.ahead_limit_kmh,
            f.highway_exit.active,
            f.highway_exit.hud_visible,
        )
    fixture()
    sql("delete from meta where key='map_fingerprint'")
    with use() as e:
        check(20, not e.map_index.is_loaded, e.map_index.is_loaded, e.needs_map_index_rebuild())
    fixture()
    sql("drop table nodes")
    with use(nav=True) as e:
        errors = []
        for i in range(4):
            try:
                e.step_once(1 + i / 10)
            except Exception as exc:
                errors.append(type(exc).__name__)
        check(
            21,
            not errors and not e.map_index.is_loaded,
            errors,
            e.latest_frame is None,
            e.needs_map_index_rebuild(),
        )
    fixture()
    sql("update meta set value='NaN' where key='node_count'")
    with use() as e:
        try:
            ok = not e.map_index.is_loaded
            msg = "validated"
        except Exception as exc:
            ok = False
            msg = type(exc).__name__
        check(22, ok, msg)
    fixture()
    sql(
        "insert or replace into meta values ('index_mode','partial_isolated')",
        "insert into untrusted_sectors values(0,0,'sector','unknown','encrypted_shadowed')",
    )
    sync_summary()
    with use("smart_compat") as e:
        with patch.object(
            e.map_index, "lookup_semaphore_timing_near", wraps=e.map_index.lookup_semaphore_timing_near
        ) as spy:
            f = e.step_once(1)
            timing = f.preview.current.timing_snapshot
            check(
                23,
                e.map_index.is_loaded
                and f.degradation.in_untrusted_sector
                and not f.degradation.static_timing_allowed
                and spy.call_count == 0,
                f.degradation.overall_mode,
                f.degradation.static_timing_allowed,
                spy.call_count,
                timing and timing.timing_source,
            )
    fixture()
    with use() as e:
        e.timing.register_verified_timing(
            "IX_A",
            mode="direct_verified",
            green_duration_sec=30,
            red_duration_sec=25,
            orange_to_red_sec=3,
            complete_cycles=3,
        )
    active(prof="AuditBeta")
    with use("pure_sdk") as e:
        rec = e.timing.get_verified_profile("IX_A")
        check(24, rec is None, rec and rec.green_duration_sec)
    fixture()
    with use("pure_sdk") as e:
        e.step_once(1)
        logs = root / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "app.log").write_text(
            r"C:\Users\AuditPerson\Documents\profiles\ABCD1234\foo 76561198012345678 AuditBeta",
            encoding="utf-8",
        )
        ok, dst, msg = diagnostics.export_diagnostics_bundle(
            root / "out.zip", engine=e, cfg=e.cfg, app_root=root, log_dir=logs
        )
        with zipfile.ZipFile(dst) as z:
            payload = "\n".join(z.read(p).decode("utf-8", errors="replace") for p in z.namelist())
            check(
                25,
                ok
                and "forced_pure_sdk" in payload
                and not any(
                    x in payload for x in ["AuditPerson", "ABCD1234", "76561198012345678", "AuditBeta"]
                ),
                z.namelist(),
            )
    with contextlib.redirect_stdout(io.StringIO()):
        cli._cmd_selfcheck(config(), report_file=str(root / "self.txt"))
    check(
        26,
        "AuditBeta" not in (root / "self.txt").read_text(encoding="utf-8"),
        "raw profile in report",
        "AuditBeta" in (root / "self.txt").read_text(encoding="utf-8"),
    )
    with patch.object(
        cli, "replay_session_file", wraps=cli.replay_session_file
    ) as replay, contextlib.redirect_stdout(io.StringIO()):
        cli._cmd_replay(config("pure_sdk"), "samples/synthetic_ab_demo.jsonl", None)
    check(
        27,
        replay.call_args.kwargs["map_index"] is None,
        "index passed",
        replay.call_args.kwargs["map_index"] is not None,
    )
    active("Unlisted_Z7")
    s = build(True)
    active()
    with use("smart_compat") as e:
        started = e.maybe_auto_rebuild_map_index()
        state = wait(e)
        f = e.step_once(1)
        check(
            28,
            started and state == "ready" and f.degradation.overall_mode == "full_map",
            state,
            f.degradation.overall_mode,
        )
    fixture()
    sql(
        "insert or replace into meta values ('index_mode','partial_isolated')",
        "insert or replace into meta values ('unknown_override_risk','cross_file_possible')",
    )
    sync_summary()
    with use(nav=True) as e:
        f = e.step_once(1)
        e.set_map_runtime_mode("smart_compat")
        f2 = e.step_once(2)
        check(
            29,
            f.degradation.overall_mode == "degraded_pure_sdk"
            and f2.degradation.cross_file_risk_preserved
            and f2.degradation.overall_mode != "full_map",
            f.degradation.overall_mode,
            f2.degradation.overall_mode,
        )
    fixture()
    sql(
        "insert or replace into meta values ('index_mode','partial_isolated')",
        "insert or replace into meta values ('untrusted_sector_count','1')",
        "drop table untrusted_sectors",
    )
    with use("smart_compat") as e:
        f = e.step_once(1)
        check(
            30,
            not e.map_index.is_loaded or not f.degradation.truck_sector_trusted,
            f.degradation.truck_sector_trusted,
            f.degradation.overall_mode,
        )
    sign = "def/world/sign.sii"
    pack(mod / "Custom.scs", {sign: b"dummy"}, {sign})
    active("Custom")
    s = build()
    smart = build(True)
    check(
        31,
        s.speed_sign_integrity != "complete" and smart.speed_sign_integrity == "untrusted",
        s.index_mode,
        s.speed_sign_integrity,
        smart.speed_sign_integrity,
        len(s.warnings),
    )
    from ets2_greenlight.ui import GreenLightWindow

    active("Unlisted_Z7")
    with use() as e:
        w = MagicMock()
        w.engine = e
        w.cfg = e.cfg
        w._last_map_build_state = "idle"
        w._map_notice_clear_mono = None
        GreenLightWindow._check_and_auto_rebuild_map_index(w)
        state = wait(e)
        GreenLightWindow._sync_map_build_notices(w, time.monotonic())
        check(32, w.root.after.called, state, w.root.after.called, w._map_notice_clear_mono)
    import threading

    active()
    db.unlink(missing_ok=True)
    for n in [33, 34]:
        active()
        with use() as e:
            enter = threading.Event()
            release = threading.Event()

            def progress(status):
                enter.set()
                release.wait(5)

            assert e.rebuild_map_index_async(on_progress=progress) and enter.wait(5)
            if n == 33:
                active("Unlisted_Z7")
                e.set_map_runtime_mode("standard")
            else:
                e.set_map_runtime_mode("pure_sdk")
            release.set()
            state = wait(e)
            f = e.step_once(4)
            check(
                n,
                not e.map_index.is_loaded,
                state,
                f.degradation.overall_mode,
                e.map_index.map_fingerprint == detect().map_fingerprint,
            )
    active()
    fixture()
    sql("drop table nodes")
    with use(nav=True) as e:
        with patch("ets2_greenlight.engine.logger.exception") as errs:
            e.start()
            time.sleep(0.65)
            count = errs.call_count
            check(35, count < 3 and e.latest_frame is not None, count, "no frame", e.latest_frame is None)
    active()
    fixture()
    with use() as e:
        f = e.step_once(1)
        e.set_map_runtime_mode("pure_sdk")
        f2 = e.step_once(2)
        check(
            36,
            f.preview.current.timing_snapshot.map_timing_available
            and not f2.preview.current.timing_snapshot.map_timing_available,
            f.degradation.overall_mode,
            f2.degradation.overall_mode,
        )
    active()
    fixture()
    sql(
        "insert or replace into meta values('index_mode','partial_isolated')",
        "insert or replace into meta values('unknown_override_risk','cross_file_possible')",
    )
    sync_summary()
    with use(nav=True) as e:
        with patch.object(
            e.map_index, "project_ahead_intersections_detailed", side_effect=AssertionError
        ), patch.object(e.map_index, "project_ahead_speed_limits", side_effect=AssertionError), patch.object(
            e.map_index, "project_ahead_highway_exits", side_effect=AssertionError
        ):
            for i in range(12):
                e.telemetry_reader.snap = mc._make_tel(1 + i / 10, speed_kmh=80, limit_kmh=50)
                f = e.step_once(1 + i / 10)
            check(
                37,
                e.map_index.is_loaded
                and f.speed_assist.current_limit_kmh == 50
                and f.speed_assist.overspeed_visual_active
                and not f.speed_assist.ahead_active
                and not f.highway_exit.active,
                f.degradation.overall_mode,
                f.speed_assist.overspeed_state,
            )
    fixture()
    sql(
        "insert or replace into meta values ('index_mode','partial_isolated')",
        "insert into untrusted_sectors values(0,0,'sector','unknown','encrypted_shadowed')",
        "update nodes set x=-10,z=30 where uid=1001",
        "update nodes set x=90,z=-70 where uid=1002",
        "update speed_signs set x=70,z=-50,fx=.7071,fz=-.7071",
    )
    sync_summary()
    idx = MapIndex.load_file(db)
    d = idx.project_ahead_speed_limits(route().nodes[:2], -10, 0, 30, 0.7071, -0.7071)
    check(
        38,
        not d.candidates and (d.truncated_by_integrity or not d.on_route),
        len(d.candidates),
        d.truncated_by_integrity,
        d.discard_reason,
    )
    idx.close()
    e = CoreEngine(config("pure_sdk"), enable_recording=False, dry_run_audio=True)
    try:
        frames = [e.step_once() for i in range(30)]
        check(
            39,
            all(
                f.telemetry.status != S.ONLINE
                and not f.decision.should_speak
                and not f.speed_assist.ahead_active
                and not f.highway_exit.active
                and not f.green_wave.active
                for f in frames
            ),
            len(frames),
            frames[-1].telemetry.status,
        )
    finally:
        e.stop()
    fixture()
    sql(
        "insert or replace into meta values ('index_mode','partial_isolated')",
        "insert into untrusted_sectors values(0,0,'sector','unknown','encrypted_shadowed')",
    )
    sync_summary()
    with use("smart_compat") as e:
        f1 = e.step_once(1)
        e.telemetry_reader.snap = mc._make_tel(1.1, z=-0.5)
        f2 = e.step_once(1.1)
        check(
            40,
            e.map_index.is_loaded and f2.degradation.preview_mode == "degraded_sdk",
            f1.degradation.overall_mode,
            f2.degradation.overall_mode,
            f2.preview.current.timing_snapshot.timing_source,
        )
    for n, old, new in [(47, "OldDriverToken", "NewDriverToken"), (48, "澜", "澜")]:
        active(prof=old)
        assert build().state == "ready"
        # Restore the historical identity field that new builds no longer write.
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('active_profile',?)", (old,))
            conn.commit()
        active(prof=new)
        with use() as e:
            e.step_once(1)
            ok, dst, msg = diagnostics.export_diagnostics_bundle(
                root / "profiles.zip", engine=e, cfg=e.cfg, app_root=root, log_dir=logs
            )
            with zipfile.ZipFile(dst) as z:
                payload = z.read("diagnostics_summary.json").decode("utf-8")
                all_text = "\n".join(z.read(p).decode("utf-8") for p in z.namelist())
                exposed = json.loads(payload)["map_index"]["meta"].get("active_profile") == old
                check(
                    n,
                    ok and old not in all_text and new not in all_text,
                    "meta.active_profile retained",
                    exposed,
                    e.map_index.is_loaded,
                )
    active()
    fixture()
    sql(
        "insert or replace into meta values ('index_mode','partial_isolated')",
        "insert or replace into meta values ('speed_sign_integrity','untrusted')",
    )
    sync_summary()
    with use("smart_compat", nav=True) as e:
        for i in range(12):
            f = e.step_once(1 + i / 10)
        check(
            49,
            e.map_index.is_loaded
            and not f.speed_assist.ahead_available_capability
            and f.degradation.speed_ahead_mode == "degraded_sdk"
            and f.speed_assist.current_limit_kmh == 60,
            f.degradation.speed_ahead_mode,
            f.speed_assist.current_limit_kmh,
        )
    active()
    fixture()
    with use("pure_sdk") as e:
        active("Unlisted_Z7")
        loaded, reason = e.set_map_runtime_mode("standard")
        ready = e.needs_map_index_rebuild()[0]
        active()
        restored, _ = e.set_map_runtime_mode("standard")
        check(50, not loaded and ready and restored, reason.split(":")[0], restored)
    db = Path("real/beyond.sqlite").resolve()
    with use("standard", auto=False) as e:
        f = e.step_once(1)
        check(41, f.degradation.overall_mode == "degraded_pure_sdk", f.degradation.preview_reason)
    with use("smart_compat", auto=False) as e:
        e.telemetry_reader.snap = mc._make_tel(1, x=36100, z=56100)
        f = e.step_once(1)
        check(
            42,
            f.degradation.in_untrusted_sector and f.degradation.overall_mode == "degraded_pure_sdk",
            f.degradation.truck_sector_id,
            f.degradation.overall_mode,
        )
    db = Path("vanilla/audit.sqlite").resolve()
    with use("standard", auto=False) as e:
        f = e.step_once(1)
        check(43, f.degradation.overall_mode == "full_map", f.degradation.overall_mode)
    db = Path("official/audit.sqlite").resolve()
    with use("standard", auto=False) as e:
        f = e.step_once(1)
        check(44, f.degradation.overall_mode == "full_map", f.degradation.overall_mode)
    db = Path("local/audit.sqlite").resolve()
    actual = b.detect_ets2_environment()
    game = actual.game_dir
    docs = actual.docs_dir
    with use("standard") as e:
        f = e.step_once(1)
        check(
            45,
            f.degradation.overall_mode == "partial_map_cautious"
            and e.map_index.integrity_summary["prefabs_timing_untrusted"] == 361,
            f.degradation.overall_mode,
            e.map_index.load_error.split(":")[0],
        )
    db = root / "legacy.sqlite"
    shutil.copyfile(args.legacy_db, db)
    with contextlib.closing(sqlite3.connect(db)) as c:
        assert dict(c.execute("SELECT key,value FROM meta"))["schema_version"] == "2.2"
    with use("standard") as e:
        f = e.step_once(1)
        check(
            46,
            not e.map_index.is_loaded,
            e.map_index.schema_version,
            f.degradation.overall_mode,
            e.needs_map_index_rebuild(),
        )
print(len(results), sum(x[1] for x in results), [x[0] for x in results if not x[1]])
assert sorted(n for n, _ in results) == list(range(1, 51))
sys.exit(int(not all(ok for _, ok in results)))
