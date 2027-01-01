"""Paired directed synthetic networks and independent queue/kinematic controls."""

from dataclasses import replace
from itertools import pairwise
import math

from policy import Arms, Frame, Journal, MODES, TIMINGS, Shadow, score

DISTANCES = (100, 200, 300, 400, 500, 806)
LAGS = (0.0, 0.2, 0.5, 1.0, 1.422, 2.0, None)
TARGET = ("plaza", 1, 0, 1)


def unavoidable(graph, node, goal, visited=frozenset()):
    if node == goal:
        return True
    exits = graph.get(node)
    if not exits or node in visited or len(visited) >= 64:
        return False
    return all(unavoidable(graph, end, goal, visited | {node}) for end in exits)


def project(position, line):
    x, z = position
    best = (math.inf, 0.0, 0.0)
    length = 0.0
    for (a, b), (c, d) in pairwise(line):
        dx, dz = c - a, d - b
        size = math.hypot(dx, dz)
        if size < 0.001:
            continue
        u = max(0.0, min(1.0, ((x - a) * dx + (z - b) * dz) / size**2))
        error = math.hypot(x - a - u * dx, z - b - u * dz)
        best = min(best, (error, length + u * size, math.atan2(dz, dx)))
        length += size
    return best, length


def network(distance):
    # Cubic diverging connector, zero derivative at both joins.
    turn = [(i, 18 * (i / 60) ** 2 * (3 - 2 * i / 60)) for i in range(61)]
    edges = {
        ("up", "fork"): [(-900, 0), (0, 0)],
        ("fork", "main"): [(0, 0), (60, 0)],
        ("fork", "ramp"): turn,
        ("main", "entry"): [(60, 0), (distance, 0)],
        ("ramp", "away"): [(60, 18), (distance + 100, 18)],
    }
    graph = {}
    for start, end in edges:
        graph.setdefault(start, []).append(end)
    assert not unavoidable(graph, "fork", "entry") and unavoidable(graph, "main", "entry")
    return edges, graph


def walk(line, along):
    for a, b in pairwise(line):
        size = math.dist(a, b)
        if along <= size:
            x, z = (u + (v - u) * along / size for u, v in zip(a, b))
            return (x, z), math.atan2(b[1] - a[1], b[0] - a[0])
        along -= size
    raise ValueError("trajectory ended")


def residual(rows, confirmed):
    old = [
        (f, progress)
        for f, progress in rows
        if confirmed is not None and f.t >= confirmed and f.valid
    ]
    if not old:
        return dict(old_frames=0, old_s=0, old_m=0)
    return dict(
        old_frames=len(old),
        old_s=round(old[-1][0].t - confirmed, 3),
        old_m=round(old[-1][1] - old[0][1], 3),
        closest_m=round(min(f.m for f, _ in old), 2),
    )


def paired(distance, bypass, lag, busy=False):
    edges, graph = network(distance)
    arms = {k: edges["fork", k] for k in graph["fork"]}
    route = edges["up", "fork"] + arms["main"][1:] + edges["main", "entry"][1:]
    actual = edges["up", "fork"] + arms["ramp"][1:] + edges["ramp", "away"][1:] if bypass else route
    tracker, labels = Arms(), Journal()
    pending_choice = False
    confirmed = update = crossing = None
    rows = []
    speed = 20.0
    for tick in range((distance + 700) // 2 + 1):
        t = tick / 10
        along = 200 + 2 * tick
        xy, heading = walk(actual, along)
        (lat, progress, yaw), length = project(xy, route)
        m = length - progress
        observed, choice = tracker.observe(t, {k: project(xy, v)[0][0] for k, v in arms.items()})
        if observed:
            pending_choice = observed != "main"
        if choice and confirmed is None:
            confirmed = t
        if (
            confirmed is not None
            and lag is not None
            and t - confirmed >= lag - 1e-8
            and update is None
        ):
            update = t
        # New navigation follows the observed arm. A straight-through refresh keeps the same occurrence.
        navigation = update is None or choice == "main"
        competing = xy[0] >= 60 and abs(xy[1] - 18) <= lat + 1.5
        valid = (
            navigation
            and lat <= 12
            and abs(heading - yaw) <= math.pi / 4
            and not competing
            and m > 0
        )
        unresolved = not unavoidable(graph, choice or "fork", "entry")
        f = Frame(
            t,
            m,
            speed,
            TARGET,
            valid,
            unresolved,
            pending_choice or choice == "ramp",
            busy="exit" if busy and (confirmed is None or t <= confirmed) else "",
            highway=True,
            revision=int(update is not None),
        )
        rows.append((f, along))
        if along == 900:
            labels.mark("fork", f)
        if observed:
            labels.mark("separation", f, True)
        if t == confirmed:
            labels.mark("confirm", f)
        if t == update:
            labels.mark("refresh", f)
        if xy == route[-1]:
            labels.mark("passage", f)
            crossing = t
    return rows, labels, crossing, residual(rows, confirmed) if bypass else {}


def matrix():
    for distance in DISTANCES:
        for lag in LAGS:
            for busy in (False, True):
                prefix = None
                for bypass in (False, True):
                    rows, labels, crossing, old = paired(distance, bypass, lag, busy)
                    shared = [f for f, p in rows if p <= 900]
                    if prefix is not None:
                        assert prefix == shared
                    prefix = shared
                    for mode in MODES:
                        controller = Shadow(mode)
                        for f, _ in rows:
                            controller.step(f)
                        yield dict(
                            distance=distance,
                            lag="never" if lag is None else lag,
                            route="bypass" if bypass else "through",
                            mode=mode,
                            busy="exit" if busy else "idle",
                            **old,
                            **score(controller, labels, crossing, bypass)
                        )


def kinematics(case):
    distance = 700.0
    stop = 0
    tick = 0
    while distance > 0:
        speed = 80 / 3.6
        if case in ("ramp", "queue"):
            speed = min(speed, 6 + distance / 30)
        if case == "queue" and distance <= 260 and stop < 100:
            speed = 0.0
            stop += 1
        if case == "jitter":
            speed += math.sin(tick * 1.25) * 1.2
        if case == "crawl":
            speed = 1.5 if distance > 120 else 6.0
        yield Frame(
            tick / 10, distance, speed, TARGET, highway=case not in ("ramp", "queue", "crawl")
        )
        last = distance
        distance -= speed / 10
        tick += 1
    yield Frame((tick - 1 + last / (last - distance)) / 10, 0.0, speed, TARGET, event="passed")


def timing_rows(case, frames, crossing=None):
    labels = Journal()
    if crossing is None:
        crossing = next(f.t for f in frames if f.event == "passed")
    labels.mark("passage", Frame(crossing, 0.0, 0.0, ()))
    for timing in TIMINGS:
        controller = Shadow("D3", timing)
        for f in frames:
            controller.step(f)
        yield dict(case=case, timing=timing, **score(controller, labels, crossing))


def queue_trials():
    for case in (
        "idle",
        "exit",
        "limit",
        "blocked",
        "stop",
        "reverse",
        "pause",
        "load",
        "jump",
        "swap",
        "off",
        "reroute",
        "far_same",
        "return",
        "no_nav",
        "queue_divert",
        "loop",
        "continuous",
        "speed_jump",
        "untrusted",
        "inside",
        "jitter",
        "before_split",
    ):
        for mode, timing in (("D2", "500m"), ("D3", "500m"), ("D3", "dynamic")):
            controller, labels = Shadow(mode, timing), Journal()
            for i in range(121):
                f = Frame(i / 10, 200 - i * 2, 20.0, TARGET, highway=True)
                if case in ("loop", "continuous") and i >= 105:
                    target = ("plaza", 1, 0, 2) if case == "loop" else ("next", 1, 0, 1)
                    f = replace(f, m=280 - 2 * (i - 105), target=target)
                elif case in ("exit", "limit", "blocked"):
                    f = replace(f, busy=case if i < (110 if case == "blocked" else 35) else "")
                elif case in ("reverse", "pause", "load", "jump", "swap", "off", "inside"):
                    if 2 <= i < 7 or (case in ("inside", "off") and i >= 7):
                        f = replace(f, event=case)
                elif case == "stop" and 3 <= i <= 12:
                    f = replace(f, busy="STOP")
                elif case in ("reroute", "far_same") and i >= 2:
                    f = replace(f, revision=1)
                    if case == "far_same":
                        f = replace(f, m=13630 - 2 * i, target=(*TARGET[:3], 56))
                elif case == "return":
                    f = replace(f, conflict=5 <= i < 15, valid=not 10 <= i < 15)
                elif case == "no_nav":
                    f = replace(f, valid=False, m=None)
                elif case == "untrusted":
                    f = replace(f, trusted=False)
                elif case == "queue_divert":
                    f = replace(
                        f,
                        speed=0 if i < 35 else 10,
                        m=200 - max(0, i - 35),
                        unresolved=i < 38,
                        conflict=i >= 36,
                        busy="exit" if i < 37 else "",
                    )
                elif case == "before_split":
                    f = replace(f, unresolved=i < 20)
                elif case == "speed_jump" and i >= 2:
                    f = replace(f, speed=9.0)
                elif case == "jitter":
                    f = replace(f, m=360 + (-1) ** i * 3 if i < 20 else 360 - 2 * (i - 20))
                if f.m == 0:
                    labels.mark("passage", f)
                if i in (2, 5, 7, 15, 35, 36, 38, 105):
                    labels.mark("probe", f)
                controller.step(f)
            yield dict(case=case, mode=mode, timing=timing, **score(controller, labels, None))
