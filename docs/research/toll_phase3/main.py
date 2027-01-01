"""Run from the repository root with Python 3.11, -B -X utf8."""

import argparse
from collections import defaultdict
from contextlib import closing
import csv
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
PREVIOUS = HERE.parent / "toll_phase2"
sys.path.insert(0, str(PREVIOUS))
import run as phase2
from resources import LayeredScsFs, base, build_side, read_side
from routing import DirectedIndex
from passages import analyse, read_zones
from position import RoadGrid
from field import replay
from checks import regressed
from trials import DISTANCES, LAGS, kinematics, matrix, queue_trials, timing_rows

EXPECTED = {"official": "e2096b38298f21dced82", "active": "54842faefcd0fc9c2f0c"}


def verify(db, counts):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("side integrity")
    if db.execute("SELECT count(*) FROM member").fetchone()[0] != counts["members"]:
        raise ValueError("side member count")
    if db.execute(
        """SELECT 1 FROM member LEFT JOIN prefab ON prefab.uid=member.prefab
                     LEFT JOIN source ON ppd=source.id WHERE source.id IS NULL LIMIT 1"""
    ).fetchone():
        raise ValueError("unbound member")
    if db.execute("""SELECT 1 FROM action LEFT JOIN zone USING(uid)
                     WHERE zone.uid IS NULL LIMIT 1""").fetchone():
        raise ValueError("orphan action")


def suite(root, args):
    cmd = [sys.executable, "-B", "-X", "utf8", *args]
    done = subprocess.run(
        cmd,
        cwd=root,
        env={**os.environ, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        encoding="utf8",
    )
    report = done.stderr
    if done.returncode or not re.search(r"^OK\b", report, re.M):
        raise RuntimeError((done.stdout + report)[-4000:])
    n = int(re.search(r"Ran (\d+) tests", report)[1])
    skip = re.search(r"skipped=(\d+)", report)
    skipped = int(skip[1]) if skip else 0
    print("suite", n, skipped, flush=True)
    return dict(passed=n - skipped, skipped=skipped, failed=0)


def maps(opts, tmp, summary, tables):
    env = base.builder.detect_ets2_environment()
    if env.game_version != "1.62.4.2s" or env.map_fingerprint != EXPECTED["active"]:
        raise ValueError("fixed controls require matching game and active fingerprint")
    before = time.perf_counter()
    db, official = base.build_reference(env.game_dir, tmp, env.game_version)
    summary["reference_s"] = round(time.perf_counter() - before, 3)
    old_reports, old_data = {}, {}
    for mode, path, archives in (
        ("official", db, official),
        ("active", base.ROOT / "data/map_index_v2.sqlite", env.archives),
    ):
        opened = (
            DirectedIndex.load_runtime(path, env)
            if mode == "active"
            else DirectedIndex.load_sqlite(path, runtime=True)
        )
        with closing(opened) as index:
            if (
                not index.is_loaded
                or index.map_fingerprint != EXPECTED[mode]
                or index.schema_version != "2.3"
                or index.parser_version != "ets2_v907_ppd25_v6"
            ):
                raise ValueError(index.load_error or "fixed map changed")
            dest = tmp / (mode + ".db")
            before = time.perf_counter()
            counts = build_side(index, archives, dest)
            counts.update(seconds=round(time.perf_counter() - before, 3), bytes=dest.stat().st_size)
            print(mode, counts, flush=True)
            with closing(read_side(dest, index)) as side:
                verify(side, counts)
                index.attach(side)
                old_data[mode] = {}
                old = phase2.investigate(mode, index, archives, side, old_data[mode])
                old_reports[mode] = old
                summary[mode] = dict(
                    side=counts,
                    fingerprint=index.map_fingerprint,
                    schema=index.schema_version,
                    parser=index.parser_version,
                    game=index.game_version,
                    risk=index.meta["unknown_override_risk"],
                    audit=old["audit"],
                    weigh=old["weigh"],
                    french=old["french_pair"],
                )
                for name in ("passes", "pairs"):
                    fields = phase2.HEADERS[name].split()
                    for row in old_data[mode][name]:
                        record = dict(zip(fields, row, strict=True))
                        if record["method"] == "B3":
                            tables["legacy_" + name].append(dict(map=mode, **record))
                results, _, _ = analyse(index, side, archives, read_zones(side))
                grid = RoadGrid(index)
                with LayeredScsFs(archives, partial_policy="partial_isolate") as fs:
                    regressed(index, grid, results, fs, mode, tables)
                    if mode == "active" and not opts.maps_only:
                        summary["captures"] = replay(
                            index, fs, results, grid, opts.captures, tables
                        )
                if index.file_changed():
                    raise RuntimeError("map changed during run")
                del grid
    if base.builder.detect_ets2_environment().map_fingerprint != env.map_fingerprint:
        raise ValueError("environment changed")
    # Reuse the original test file verbatim, binding its relative table reads to this run.
    copy = tmp / "legacy"
    copy.mkdir()
    for script in PREVIOUS.glob("*.py"):
        shutil.copyfile(script, copy / script.name)
    shutil.copyfile(HERE.parent / "toll_probe.py", tmp / "toll_probe.py")
    phase2.export(copy / "results", old_reports, old_data)
    shutil.copytree(base.ROOT / "src", copy / "src", ignore=shutil.ignore_patterns("__pycache__"))
    summary["phase2"] = suite(copy, ["test_phase2.py", "-v"])


def write(out, summary, tables):
    out.mkdir(parents=True, exist_ok=False)
    for name, rows in tables.items():
        columns = dict.fromkeys(k for row in rows for k in row)
        with (out / (name + ".tsv")).open("x", encoding="utf8", newline="") as stream:
            writer = csv.DictWriter(
                stream, fieldnames=list(columns), delimiter="\t", lineterminator="\n"
            )
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {k: round(v, 3) if isinstance(v, float) else v for k, v in row.items()}
                )
    (out / "summary.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf8"
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, required=True, help="new directory for sanitized tables")
    group = cli.add_mutually_exclusive_group()
    group.add_argument(
        "--captures", nargs=2, type=Path, help="two original JSONL files, verified by digest"
    )
    group.add_argument(
        "--maps-only", action="store_true", help="maps and synthetic experiments without captures"
    )
    group.add_argument(
        "--synthetic", action="store_true", help="local artificial graph and timing only"
    )
    cli.add_argument(
        "--suite", action="store_true", help="also run the Windows suite in a disposable copy"
    )
    opts = cli.parse_args()
    if not __debug__ or opts.out.exists():
        cli.error("enable assertions and choose a fresh output directory")
    tables = defaultdict(list)
    summary = dict(
        python=platform.python_version(),
        system=platform.system(),
        distances=DISTANCES,
        lag_s=LAGS,
        lag_origin="third sample",
        step_s=0.1,
        artificial_speed_mps=20,
        connector="z=18*u^2*(3-2*u), u=x/60, x=0..60, step 1m",
        map_speed_mps=15,
        old_states=12,
    )
    with tempfile.TemporaryDirectory(prefix="rn_toll3_") as folder:
        root = Path(folder)
        tmp = root / "research"
        tmp.mkdir()
        if opts.suite:
            sys.path.insert(0, str(base.ROOT / "tests/portable_update"))
            from accept import sources

            sources(root / "suite")
            summary["windows"] = suite(
                root / "suite", ["-m", "unittest", "discover", "-s", "tests", "-v"]
            )
        if not opts.synthetic:
            maps(opts, tmp, summary, tables)
        else:
            base.transitions()
        tables["matrix"] = list(matrix())
        tables["queue"] = list(queue_trials())
        for name in ("cruise", "ramp", "queue", "jitter", "crawl"):
            tables["timing"].extend(timing_rows(name, list(kinematics(name))))
        write(opts.out, summary, tables)
        summary["phase3"] = suite(HERE, ["test_phase3.py", str(opts.out.resolve())])
        (opts.out / "summary.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf8"
        )
        print("validated", dict((k, len(v)) for k, v in tables.items()))


if __name__ == "__main__":
    main()
