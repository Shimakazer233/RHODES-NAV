"""Fresh map controls and isolated performance comparisons."""

from collections import defaultdict
from contextlib import closing
from itertools import pairwise
from statistics import median, quantiles
from time import perf_counter_ns
import math
import tracemalloc

from experiments import inputs, filtered
from location import CurvedIndex, TestGate
from map_cases import search
from policy import Frame, Shadow
from resources import base, members_from
from routing import scan
from ets2_greenlight.green_wave import GreenWindow, evaluate_green_wave_math

GREEK = (5962819252942941451, 5962819256935910615, 5962819257237900505)


def physical(index, path, d):
    nodes, x, z, fx, fz = base.frame(index, path, d)
    target = nodes[-2].distance_to_end_m + d
    i = next(i for i, n in enumerate(nodes[1:]) if n.distance_to_end_m <= target)
    start, end = [n.distance_to_end_m for n in nodes[i : i + 2]]
    t = (start - target) / (start - end)
    edge = tuple(path[i : i + 2])
    a, b = (index.get_node_xyz(n) for n in edge)
    y = a[1] + t * (b[1] - a[1])
    if edge in index.lines:
        (p, q), lo, hi = next(piece for piece in index.lines[edge] if piece[2] >= t - 1e-9)
        x, z = [u + (v - u) * (t - lo) / (hi - lo) for u, v in zip(p, q)]
        fx, fz = [(v - u) / math.dist(p, q) for u, v in zip(p, q)]
    return (nodes, x, z, fx, fz), y


def observe(index, grid, results, gate, args, y):
    reason = gate.check(index, args, y, grid)
    matches = filtered(scan(index, args)[0], results)
    return {} if reason else {m[:3]: m[3] for m in matches}


def prepare(index, paths):
    index.prepare([dict(nodes_snapshot=[(n,) for n in path]) for path in paths])
    index.reset_tracking()


def regressed(index, grid, results, fs, mode, tables):
    members = members_from(index.side)
    cases, edges = inputs(index, members)
    if mode == "official":
        search(index, fs, grid, results, members, edges, tables)
    incoming = defaultdict(list)
    for a, items in edges.items():
        for b, d, k in items:
            incoming[b].append((a, d, k))
    forbidden = {k for k, _, _ in results}
    checks = cases[:6] + [row for row in cases if row[0].startswith("PL-")]
    for uid in GREEK:
        for i in (0, 1):
            path = base.prefix(incoming, members[uid][i], forbidden) + [members[uid][1 - i]]
            checks.append(("GR", (uid, i, 1 - i), path))
    with closing(CurvedIndex.load_sqlite(index._sqlite_path)) as test:
        test.attach(index.side)
        prepare(test, [p for _, _, p in checks])
        for label, key, path in checks:
            gate = TestGate(True, True)
            test.reset_tracking()
            streak = 0
            result = results[key]
            for tick in range(10, -1, -1):
                gate.now = (10 - tick) / 10
                args, y = physical(test, path, 500 + tick * 80 / 36)
                selected = observe(test, grid, results, gate, args, y)
                streak = streak + 1 if key in selected else 0
            tables["topology"].append(
                dict(
                    map=mode,
                    case=label,
                    station=key[0],
                    entry=key[1],
                    exit=key[2],
                    confirmed500=int(streak >= 2),
                    projection_m=selected.get(key),
                    category=result.kind,
                    first_action_m=result.minimum,
                    last_action_m=result.maximum,
                    barrier="unknown",
                    ticket="unknown",
                    payment="unknown",
                )
            )
        small, large = [
            next((key, p) for name, key, p in cases if name == s + "-10")
            for s in ("FR-small", "FR-large")
        ]
        link, gap = base.connect(edges, small[1][-1], large[1][-2], forbidden)
        path = small[1] + link[1:] + [large[1][-1]]
        prepare(test, [path])
        length = sum(
            test._segment_arc_length(a, *test.get_node_xy(a), b, *test.get_node_xy(b))[0]
            for a, b in pairwise(path[len(small[1]) - 2 : -1])
        )
        controller = Shadow()
        gate = TestGate(True, True)
        for tick in range(math.ceil((710 + length) * 36 / 80)):
            t = tick / 10
            gate.now = t
            d = 700 + length - tick * 80 / 36
            args, y = physical(test, path, d)
            selected = observe(test, grid, results, gate, args, y)
            if selected:
                key = min(selected, key=selected.get)
                occurrence = path.index(members[key[0]][key[1]])
                f = Frame(t, selected[key], 80 / 3.6, (*key, occurrence), highway=True)
            else:
                f = Frame(t, None, 80 / 3.6, (), False)
            before = len(controller.spoken)
            controller.step(f)
            if len(controller.spoken) > before:
                tables["france"].append(
                    dict(map=mode, net_gap=gap, station=f.target[0], start_m=f.m, start_s=t)
                )
    performance(index, grid, results, cases, edges, mode, tables)


def long_path(edges, start):
    stack = [([start], None)]
    while stack:
        path, prior = stack.pop()
        if len(path) >= 601:
            return path
        for node, d, k in sorted(edges.get(path[-1], ()), key=lambda item: item[1]):
            if node not in path and not (k and k == prior):
                stack.append((path + [node], k))
    raise ValueError("no long path")


def reference(index, args, y):
    nodes, x, z, fx, fz = args
    advice = evaluate_green_wave_math(
        dist_a_m=nodes[0].distance_to_end_m,
        windows_a=[GreenWindow(20, 70, "next")],
        speed_limit_kmh=80,
        current_speed_kmh=65,
    )
    return (
        index.project_ahead_intersections_detailed(*args, signalized_only=True),
        index.project_ahead_highway_exits(*args),
        index.project_ahead_speed_limits(nodes, x, y, z, fx, fz),
        advice,
    )


def performance(index, grid, results, cases, edges, mode, tables):
    for group, paths in (
        ("six", [p for _, _, p in cases[:6]]),
        ("long", [long_path(edges, cases[0][2][0])]),
    ):
        with closing(CurvedIndex.load_sqlite(index._sqlite_path)) as test, closing(
            base.MapIndex.load_sqlite(index._sqlite_path)
        ) as control, closing(base.MapIndex.load_sqlite(index._sqlite_path)) as combined:
            test.attach(index.side)
            sql = 0

            def trace(query):
                nonlocal sql
                sql += 1

            for db in (test._conn, test.side):
                db.set_trace_callback(trace)
            tracemalloc.start()
            prepare(test, paths)
            prep = tracemalloc.get_traced_memory()[0]
            # Synthesize poses on a separate instance, without warming the timed connection.
            with closing(CurvedIndex.load_sqlite(index._sqlite_path)) as generator:
                generator.lines = test.lines
                samples = [physical(generator, path, 500) for path in paths]
            controller = Shadow()
            gate = TestGate(True, True)

            def compute(args, y):
                data = observe(test, grid, results, gate, args, y)
                key = min(data, key=data.get) if data else ()
                controller.step(Frame(gate.now, data.get(key), 20.0, key, bool(key)))

            for args, y in samples:
                original = reference(control, args, y)
                gate.now += 0.1
                compute(args, y)
                assert original == reference(combined, args, y)
                assert combined._route_tracks == control._route_tracks
            cold = sql
            sql = 0
            for _ in range(10):
                for args, y in samples:
                    gate.now += 0.1
                    compute(args, y)
            warm = tracemalloc.get_traced_memory()[0]
            for _ in range(20):
                for args, y in samples:
                    gate.now += 0.1
                    compute(args, y)
            live, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            sql = 0
            times = []
            for args, y in samples:
                for _ in range(100):
                    gate.now += 0.1
                    start = perf_counter_ns()
                    compute(args, y)
                    times.append((perf_counter_ns() - start) / 1000)
            for db in (test._conn, test.side):
                db.set_trace_callback(None)
            tables["performance"].append(
                dict(
                    map=mode,
                    group=group,
                    nodes=sum(map(len, paths)),
                    cold_frames=len(samples),
                    cold_sql=cold,
                    warm_frames=len(times),
                    hot_sql=sql,
                    median_us=median(times),
                    p95_us=quantiles(times, n=100)[94],
                    curves=len(test.lines),
                    member_cache=len(test.bindings),
                    prep_bytes=prep,
                    warm_bytes=warm,
                    delta_bytes=live - warm,
                    peak_bytes=peak,
                    matched=len(samples),
                )
            )
