"""Capture fixtures and scoring. Frame numbers and station IDs only label test cases."""

from collections import Counter
from dataclasses import replace
from contextlib import closing
from hashlib import sha256
from itertools import groupby, pairwise
import json
import math
from pathlib import Path
import tempfile

from curve_replay import CurvedIndex, snapshots, junction_line, heading_turns_to_forward_xz
from diagnostic import Observer
from fork_review import FORK, EXITS, path_error, review
from location import SeamIndex, TestGate
from position import Road
from resources import base
from routing import DirectedIndex, scan
from policy import Arms, Frame, Journal, MODES, Shadow, score
from trials import residual, timing_rows

S, M = [(uid, 1, 0) for uid in base.STATIONS[:2]]
WINDOWS = [[("S", S, 833, 1204), ("M", M, 1586, 1931)], [("S", S, 535, 873)]]
CURVES = [[(1029, 1147), (1587, 1605), (1641, 1659)], [(716, 820)]]
DIGESTS = [
    "840fa5edffb83cab524a117346765893008a9dd3e4ab8e131592b228da987f45",
    "c4612f2b91f2a587b9b1456fb606a196c8ee998bf084b2f830f7eeb9593a15e0",
]


def captures(paths, index):
    if not paths:
        tmp = Path(tempfile.gettempdir())
        paths = [*tmp.glob("toll-diag-*.jsonl"), *tmp.glob("replay-*/bypass.jsonl")]
    found = {}
    for path in paths:
        digest = sha256(path.read_bytes()).hexdigest()
        if digest in DIGESTS:
            found[digest] = path
    for trip, digest in enumerate(DIGESTS):
        if digest not in found:
            raise ValueError("capture missing, specify --captures or --maps-only")
        with found[digest].open(encoding="utf8") as stream:
            header = json.loads(next(stream))
            rows = [json.loads(line) for line in stream]
        if header != dict(
            fingerprint=index.map_fingerprint,
            parser=index.parser_version,
            mode=index.index_mode,
            game=index.game_version,
        ):
            raise ValueError("capture identity mismatch")
        passed = False
        origin = index.get_node_xy(FORK)
        for i, row in enumerate(rows, 1):
            d = math.dist(origin, row["xyz"][::2])
            passed |= d < 10
            if passed and d > 200 and abs(row["speed"]) < 0.2:
                break
        assert i == (2342, 1614)[trip]
        yield trip, rows, i, dict(
            **header,
            sha256=digest,
            frames=len(rows),
            stop=i,
            elapsed=round(rows[-1]["mono"] - rows[0]["mono"], 3),
            paused=sum(r["paused"] for r in rows),
            snapshots=[
                (j, r["count"], r["route_hash"])
                for j, r in enumerate(rows, 1)
                if "nodes_snapshot" in r
            ],
        )


def hits(row):
    return {tuple(h[:3]): h[3] for h, _, _, ok in row["candidates"] if ok and not row["reject"]}


def spans(sequence):
    cursor = 0
    for value, items in groupby(sequence):
        end = cursor + sum(1 for _ in items)
        if value:
            yield cursor, end
        cursor = end


def metrics(trip, version, rows, outputs):
    times = [r["mono"] - rows[0]["mono"] for r in rows]
    for name, key, start, end in WINDOWS[trip]:
        valid = [hits(r).get(key) for r in outputs]
        entry = end - 1
        auto = next(
            i
            for i in range(1, end)
            if valid[i] is not None and valid[i] <= 500 and valid[i - 1] is not None
        )
        for window, lo in (("fixed", start - 1), ("detected", auto)):
            subset = outputs[lo:end]
            gaps = list(spans([v is None for v in valid[lo:end]]))
            errors = [r["projection"] for r in subset if r["projection"]]
            reasons = Counter(r["reject"] or "absent" for r in subset if key not in hits(r))
            durations = [times[min(lo + b, end)] - times[lo + a] for a, b in gaps]
            yield dict(
                trip=trip + 1,
                version=version,
                station=name,
                window=window,
                first=lo + 1,
                last=end,
                total=end - lo,
                valid=sum(d is not None for d in valid[lo:end]),
                confirmed=sum(
                    valid[i - 1] is not None and valid[i] is not None for i in range(lo, end)
                ),
                lead_s=round(times[entry] - times[lo], 3),
                interruptions=len(gaps),
                max_s=max(durations, default=0),
                recover_s="|".join(f"{v:.3f}" for v in durations),
                rejects=json.dumps(reasons),
                lat=max(p["lat"] for p in errors),
                angle=max(p["angle"] for p in errors),
                dy=max(
                    abs(r["xyz"][1] - r["projection"]["road_y"]) for r in subset if r["projection"]
                ),
                wrong_direction=sum(
                    any(k[0] == key[0] and k != key for k in hits(r)) for r in subset
                ),
                after_entry=sum(key in hits(r) for r in outputs[end:]),
            )


def controls(index, grid, rows, trip, results, version):
    samples = list(snapshots(rows))
    for trial in (
        "actual",
        "high",
        "reverse",
        "right25",
        "missing8",
        "known8",
        "missing_y",
        "offset5.5",
    ):
        for block, (a, b) in enumerate(CURVES[trip], 1):
            gate = TestGate(anchor=version != "road", merge=version != "road")
            index.reset_tracking()
            controller = Shadow("D0")
            dynamic = Shadow()
            restricted = Shadow()
            counts = Counter()
            for truck, route in samples[a - 1 : b]:
                gate.now = truck.timestamp_mono
                x, y, z = truck.world_x, truck.world_y, truck.world_z
                fx, fz = heading_turns_to_forward_xz(truck.heading_turns)
                extra = ()
                if trial == "high":
                    y += 8
                elif trial == "reverse":
                    fx, fz = -fx, -fz
                elif trial == "missing_y":
                    y = None
                else:
                    shift = {"offset5.5": 5.5, "right25": 25, "missing8": 8, "known8": 8}.get(
                        trial, 0
                    )
                    x, z = x - shift * fz, z + shift * fx
                    if trial == "known8":
                        extra = (
                            Road(
                                (-1, -2),
                                (x - 10 * fx, y, z - 10 * fz),
                                (x + 10 * fx, y, z + 10 * fz),
                            ),
                        )
                args = route.nodes, x, z, fx, fz
                reason = gate.check(index, args, y, grid, extra)
                selected = [
                    h
                    for h in scan(index, args)[0]
                    if results.get(h[:3]) and results[h[:3]].eligible
                ]
                ok = bool(selected and not reason)
                counts["candidate" if ok else reason or "absent"] += 1
                item = selected[0] if selected else (None, None, None, None)
                frame = Frame(gate.now, item[3], truck.speed_mps, (*item[:3], 1), ok)
                controller.step(frame)
                dynamic.step(frame)
                # Global risk is independent of the hidden perturbation label.
                restricted.step(
                    Frame(
                        gate.now,
                        item[3],
                        truck.speed_mps,
                        (*item[:3], 1),
                        ok,
                        trusted=index.meta["unknown_override_risk"] == "none",
                    )
                )
            yield dict(
                trip=trip + 1,
                version=version,
                trial=trial,
                block=block,
                total=b - a + 1,
                candidates=counts["candidate"],
                starts=len(controller.log.events["start"]),
                icons=len(controller.log.events["show"]),
                reasons=json.dumps(counts),
                dynamic_starts=len(dynamic.log.events["start"]),
                dynamic_icons=len(dynamic.log.events["show"]),
                restricted_starts=len(restricted.log.events["start"]),
                restricted_icons=len(restricted.log.events["show"]),
            )


def route_info(index, route, key):
    nodes = [n.node_uid for n in route.nodes]
    branches = []
    for i, (a, b) in enumerate(pairwise(nodes)):
        move, reason = index.movement(a, b)
        if reason:
            branches.append(i)
        if move and move[:3] == key:
            return i, branches
        if move:
            exits = index.owners(a)[move[0]][2]
            if sum(k.startswith(f"{move[1]}->") for k in exits) > 1:
                branches.append(i)
    return None, branches


def drives(index, trip, rows, lines, tables, version):
    start = rows[0]["mono"]
    for key, name in ((S, "S"), (M, "M")):
        branch = Arms()
        journal = Journal()
        history = []
        revision = 0
        travel = 0
        confirmed = None
        for i, (r, (_, route)) in enumerate(zip(rows, snapshots(rows))):
            t = r["mono"] - start
            if i:
                travel += math.dist(rows[i - 1]["xyz"][::2], r["xyz"][::2])
            if r["changed"] or r["rerouted"]:
                occurrence, branches = route_info(index, route, key)
                revision += 1
                branch = Arms()
            if r["paused"] or r["reload"]:
                branch = Arms()
            errors = (
                {k: path_error(*r["xyz"][::2], v) for k, v in lines.items()} if key == M else {}
            )
            observed, choice = branch.observe(t, errors if not r["paused"] else {})
            p = r["projection"]
            seg = p["segment"] if p else -1
            ahead = [b for b in branches if b >= seg]
            if key == M and choice == "left":
                ahead = [b for b in ahead if route.nodes[b].node_uid != FORK]
            meters = hits(r).get(key)
            valid = meters is not None and occurrence is not None and r["route_status"] == "online"
            event = "load" if r["reload"] else "pause" if r["paused"] else ""
            if p and occurrence is not None and seg >= occurrence:
                event = "passed"
            attrs = (
                index.get_directional_road_attrs(*[n.node_uid for n in route.nodes[seg : seg + 2]])
                if p
                else None
            )
            f = Frame(
                t,
                meters,
                r["speed"] / 3.6,
                (*key, occurrence),
                valid,
                bool(ahead),
                observed == "right" or choice == "right",
                event,
                highway=bool(attrs and attrs[0] >= 4),
                revision=revision,
            )
            if observed:
                journal.mark("separation", f, True)
            if choice and confirmed is None:
                journal.mark("confirm", f)
                confirmed = t
            if r["rerouted"] and confirmed is not None:
                journal.mark("refresh", f)
            history.append((f, travel))
        bypass = trip == 1 and key == M
        crossing = None
        if not bypass:
            # Nearest-node reference for evaluation only.
            entry = next(end for _, k, _, end in WINDOWS[trip] if k == key)
            crossing = history[entry - 1][0].t
            journal.mark("passage", Frame(crossing, 0.0, 0.0, ()))
        if version == "simple" and not bypass:
            frames = [f for f, _ in history]
            for row in timing_rows(f"drive{trip+1}-{name}", frames, crossing):
                tables["field_timing"].append(row)
        for mode in (*MODES, "guarded"):
            controller = Shadow("D3" if mode == "guarded" else mode)
            for frame, _ in history:
                if mode == "guarded":
                    frame = replace(frame, trusted=index.meta["unknown_override_risk"] == "none")
                controller.step(frame)
            tables["drives"].append(
                dict(
                    trip=trip + 1,
                    station=name,
                    version=version,
                    mode=mode,
                    **(residual(history, confirmed) if bypass else {}),
                    **score(controller, journal, crossing, bypass),
                )
            )


def replay(index, fs, results, grid, paths, tables):
    lines = {k: junction_line(index, fs, index.movement(FORK, v)[0]) for k, v in EXITS.items()}
    metadata = []
    for trip, rows, stop, meta in captures(paths, index):
        metadata.append(meta)
        for label, key, _, end in WINDOWS[trip]:
            match = next(h for h in rows[end - 1]["candidates"] if tuple(h[0][:3]) == key)
            result = results[tuple(match[0][:3])]
            tables["actions"].append(
                dict(
                    trip=trip + 1,
                    station=label,
                    entry_s=rows[end - 1]["mono"] - rows[0]["mono"],
                    min_m=result.minimum,
                    max_m=result.maximum,
                    barrier="unknown",
                    ticket="unknown",
                    payment="unknown",
                )
            )
        for margin in (1.5, 2.0, 3.0):
            tables["fork"].append(dict(trip=trip + 1, **review(rows[:stop], lines, margin)))
        if trip:
            route = [n[0] for n in rows[1083]["nodes_snapshot"]]
            segments = list(pairwise(route))
            pos = next(
                i for i, (a, b) in enumerate(segments) if (index.movement(a, b)[0] or ())[:3] == M
            )
            meta["far_m"] = round(
                sum(
                    index._segment_arc_length(a, *index.get_node_xy(a), b, *index.get_node_xy(b))[0]
                    for a, b in segments[:pos]
                ),
                2,
            )
        for version in (
            "baseline",
            "road",
            "combined",
            "local",
            "anchor",
            "merge",
            "simple",
            "joint",
        ):
            cls = (
                DirectedIndex
                if version == "baseline"
                else SeamIndex if version in ("local", "joint") else CurvedIndex
            )
            with closing(
                cls.load_sqlite(index._sqlite_path, expected_fingerprint=index.map_fingerprint)
            ) as idx:
                idx.attach(index.side)
                idx.reset_tracking()
                if cls is SeamIndex:
                    idx.prepare_local(rows, fs)
                elif cls is CurvedIndex:
                    idx.prepare(rows, fs if version == "combined" else None)
                observer = Observer(idx, grid, results)
                gate = TestGate(
                    version in ("anchor", "joint", "simple"),
                    version in ("merge", "joint", "simple"),
                )
                if version not in ("baseline", "road", "combined"):
                    observer.gate = gate
                out = []
                for n, (truck, route) in enumerate(snapshots(rows), 1):
                    gate.now = truck.timestamp_mono
                    result = observer.observe(truck, route)
                    if version == "baseline" and json.loads(json.dumps(result)) != rows[n - 1]:
                        raise ValueError(f"baseline mismatch {trip+1}/{n}")
                    out.append(result)
                if version == "road":
                    road = out
                ref = rows if version in ("baseline", "road") else road
                lost = [bool(hits(a).keys() - hits(b).keys()) for a, b in zip(ref, out)]
                gained = [bool(hits(b).keys() - hits(a).keys()) for a, b in zip(ref, out)]
                restored = sum(
                    bool(hits(out[i])) and not hits(rows[i])
                    for a, b in CURVES[trip]
                    for i in range(a - 1, b)
                )
                tables["ablation"].append(
                    dict(
                        trip=trip + 1,
                        version=version,
                        all_valid=sum(bool(hits(r)) for r in out),
                        stop_valid=sum(bool(hits(r)) for r in out[:stop]),
                        gained=sum(gained),
                        lost=sum(lost),
                        target_restored=restored,
                        lost_reasons=json.dumps(
                            Counter(r["reject"] or "other" for r, bad in zip(out, lost) if bad)
                        ),
                        lost_spans="|".join(f"{a+1}-{b}" for a, b in spans(lost)),
                    )
                )
                tables["windows"].extend(metrics(trip, version, rows[:stop], out[:stop]))
                if version in ("road", "simple", "joint"):
                    tables["controls"].extend(controls(idx, grid, rows, trip, results, version))
                if version in ("baseline", "road", "joint", "simple"):
                    drives(idx, trip, out[:stop], lines, tables, version)
                for n in (
                    (969, 970, 971, 974, 1911, 1912)
                    if not trip
                    else (670, 671, 674, 1068, 1070, 1080, 1081, 1084)
                ):
                    r = out[n - 1]
                    p = r["projection"] or {}
                    tables["seams"].append(
                        dict(
                            trip=trip + 1,
                            version=version,
                            frame=n,
                            reason=r["reject"],
                            segment=p.get("segment"),
                            angle=p.get("angle"),
                            lat=p.get("lat"),
                            M_m=hits(r).get(M),
                        )
                    )
            print("drive", trip + 1, version, tables["ablation"][-1]["stop_valid"], flush=True)
    return metadata
