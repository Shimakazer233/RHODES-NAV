"""Offline comparison of the two S-exit arms, independent of the active GPS choice."""
import argparse
import json
import math
import tempfile
from contextlib import closing
from itertools import pairwise
from pathlib import Path

from curve_replay import junction_line
from resources import LayeredScsFs, base, build_side, read_side
from routing import DirectedIndex


FORK = 578127444200718648
EXITS = {"left": 578127443302089014, "right": 578127442386682167}


def path_error(x, z, points):
    best = math.inf
    for (ax, az), (bx, bz) in pairwise(points):
        dx, dz = bx-ax, bz-az
        norm = dx*dx + dz*dz
        if norm < 1e-6:
            continue
        t = max(0, min(1, ((x-ax)*dx + (z-az)*dz) / norm))
        best = min(best, math.hypot(x-ax-t*dx, z-az-t*dz))
    return best


def classify(frames, lines, margin):
    # Mark the first frame of a consistent three-frame run retrospectively.
    # Only the third frame is available as a causal decision.
    previous = None
    streak = 0
    for i, row in enumerate(frames):
        x, _, z = row["xyz"]
        errors = {arm: path_error(x, z, line) for arm, line in lines.items()}
        arm = min(errors, key=errors.get)
        if (row["paused"] or row["reload"] or errors[arm] > 4 or
                max(errors.values()) - errors[arm] <= margin):
            previous = None
            streak = 0
            continue
        streak = streak+1 if previous == arm and row["mono"]-frames[i-1]["mono"] <= .2 else 1
        previous = arm
        if streak == 3:
            return arm, i-2, i
    raise ValueError("no unambiguous passage through the fork")


def review(frames, lines, margin):
    arm, first, confirmed = classify(frames, lines, margin)
    start = frames[0]["mono"]
    update = next((i for i in range(first, len(frames)) if frames[i]["rerouted"]), None)
    hits = []
    for i in range(first, len(frames)):
        row = frames[i]
        if row["reject"]:
            continue
        for hit, _, _, ok in row["candidates"]:
            if ok and hit[:3] == [base.STATIONS[1], 1, 0]:
                hits.append((i, hit[3]))
    return dict(arm=arm, margin=margin, first=first+1, confirmed=confirmed+1,
                first_s=round(frames[first]["mono"]-start, 3),
                confirmed_s=round(frames[confirmed]["mono"]-start, 3),
                reroute_frame=update+1 if update is not None else None,
                reroute_delay=round(frames[update]["mono"]-frames[first]["mono"], 3)
                if update is not None else None,
                eligible_frames=len(hits), after_confirmation=sum(i >= confirmed for i, _ in hits),
                closest_m=min((d for _, d in hits), default=None),
                last_frame=hits[-1][0]+1 if hits else None,
                consecutive_inside_500=any(j == i+1 and d <= 500
                                           for (i, _), (j, d) in pairwise(hits)))


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("captures", nargs="+", type=Path)
    cli.add_argument("--side", type=Path)
    args = cli.parse_args()
    env = base.builder.detect_ets2_environment()
    path = base.ROOT / "data/map_index_v2.sqlite"
    with closing(DirectedIndex.load_runtime(path, env)) as idx, tempfile.TemporaryDirectory() as temp:
        if not idx.is_loaded:
            raise ValueError(idx.load_error)
        side_path = args.side or Path(temp)/"side.sqlite"
        if not args.side:
            build_side(idx, env.archives, side_path)
        with closing(read_side(side_path, idx)) as side, LayeredScsFs(
                env.archives, partial_policy="partial_isolate") as fs:
            idx.attach(side)
            lines = {}
            for arm, end in EXITS.items():
                move, reason = idx.movement(FORK, end)
                if reason or not move:
                    raise ValueError("unverified arm")
                lines[arm] = junction_line(idx, fs, move)
                if not lines[arm]:
                    raise ValueError("ambiguous arm geometry")
        for source in args.captures:
            with source.open(encoding="utf8") as stream:
                header = json.loads(next(stream))
                if header != dict(fingerprint=idx.map_fingerprint, parser=idx.parser_version,
                                  mode=idx.index_mode, game=idx.game_version):
                    raise ValueError("map mismatch")
                frames = [json.loads(line) for line in stream]
            # Stop at the first standstill after leaving the fork vicinity.
            x, z = idx.get_node_xy(FORK)
            passed = False
            for i, row in enumerate(frames):
                distance = math.hypot(row["xyz"][0]-x, row["xyz"][2]-z)
                passed |= distance < 10
                if passed and distance > 200 and abs(row["speed"]) < .2:
                    frames = frames[:i+1]
                    break
            for margin in (1.5, 2, 3):
                print(json.dumps(review(frames, lines, margin)))


if __name__ == "__main__":
    main()
