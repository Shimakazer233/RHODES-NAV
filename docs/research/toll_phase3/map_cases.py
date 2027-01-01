"""Select reachable forks from readable data before constructing paired positions."""

from collections import defaultdict
from itertools import pairwise
import math

from curve_replay import junction_line
from policy import Arms, Frame, Journal, Shadow, MODES, score
from position import PositionGate
from resources import base
from routing import scan
from trials import walk, project, residual


def extend(edges, start, minimum, forbidden, skip):
    stack = [(start, 0.0, [start], skip)]
    while stack:
        node, d, path, prior = stack.pop()
        if d >= minimum:
            return path
        for v, length, k in edges.get(node, ()):
            if v in path or k in forbidden or k and k == prior:
                continue
            stack.append((v, d + length, path + [v], k))


def forks(index, fs, results, members, edges):
    incoming = defaultdict(list)
    for a, items in edges.items():
        for b, d, k in items:
            incoming[b].append((a, d, k))
    forbidden = {k for k, _, _ in results}
    for key, result in sorted(results.items()):
        if not result.eligible:
            continue
        k, i, j = key
        goal = members[k][i]
        stack = [(goal, 0.0, [goal], k)]
        while stack:
            node, d, path, prior = stack.pop()
            for a, length, pf in incoming[node]:
                total = d + length
                if a in path or pf in forbidden or pf and prior == pf or total > 550:
                    continue
                options = [v for v, _, owner in edges[a] if owner == pf]
                if not pf or len(options) < 2:
                    stack.append((a, total, [a] + path, pf))
                    continue
                if len(options) != 2 or total < 50:
                    continue
                other = next(v for v in options if v != node)
                approach = extend(incoming, a, 150, forbidden, pf)
                detour = extend(edges, other, total + 50, forbidden, pf)
                if not approach or not detour or set(detour) & set(path):
                    continue
                route = approach[::-1] + path + [members[k][j]]
                alt = approach[::-1] + detour
                if any(index.movement(u, v)[1] for p in (route, alt) for u, v in pairwise(p)):
                    continue
                lines = {
                    arm: junction_line(index, fs, index.movement(a, v)[0])
                    for arm, v in (("main", node), ("ramp", other))
                }
                if not all(lines.values()):
                    continue
                if any(
                    index.first_untrusted_fraction(*p, *q) is not None
                    for line in lines.values()
                    for p, q in pairwise(line)
                ):
                    continue
                yield total, key, route, alt, a, lines


def route_nodes(index, path):
    nodes, _, _, _, _ = base.frame(index, path, 0)
    return nodes


def sample(index, grid, case, bypass):
    total, key, route, alt, a, lines = case
    idx = route.index(a)
    arm = "ramp" if bypass else "main"
    path = alt if bypass else route
    start = index.get_node_xy(route[idx - 1])
    origin = index.get_node_xy(a)
    # Shared approach on the final edge, then the chosen lane and downstream road chords.
    pre = min(60.0, math.dist(start, origin))
    if pre < 10:
        return
    selected = lines[arm]
    prefix = [start, origin]
    tail = [index.get_node_xy(uid) for uid in path[idx + 2 :]]
    if not bypass:
        tail = tail[:-1]
    line = [origin] + selected + tail
    size = sum(math.dist(p, q) for p, q in pairwise(line))
    tracker, labels = Arms(), Journal()
    main = route_nodes(index, route)
    gate = PositionGate()
    index.reset_tracking()
    rows = []
    confirmed = None
    crossing = None
    for tick in range(math.ceil((pre + size) / 1.5) + 1):
        t = tick / 10
        progress = min(size, 1.5 * tick - pre)
        if progress < 0:
            xy, angle = walk(prefix, math.dist(start, origin) + progress)
        else:
            xy, angle = walk(line, max(0.0, min(progress, size - 0.00001)))
        observed, choice = tracker.observe(t, {k: project(xy, v)[0][0] for k, v in lines.items()})
        if choice and confirmed is None:
            confirmed = t

        # Y is interpolated on the chosen physical branch, independently of GPS.
        def physical_edge(u, v):
            p, q = index.get_node_xyz(u), index.get_node_xyz(v)
            (err, d, _), length = project(xy, [p[::2], q[::2]])
            return err, p[1] + (q[1] - p[1]) * d / max(0.001, length)

        y = min(physical_edge(u, v) for u, v in pairwise(path[idx - 1 :]))[1]
        args = main, *xy, math.cos(angle), math.sin(angle)
        reason = gate.check(index, args, y, grid)
        hits = [h for h in scan(index, args)[0] if h[:3] == key]
        valid = not reason and len(hits) == 1
        m = hits[0][3] if hits else None
        end = progress >= size - 0.00001 and not bypass
        if end:
            crossing = t
        f = Frame(
            t,
            m,
            15.0,
            (*key, len(route) - 2),
            valid,
            choice != "main",
            observed == "ramp" or choice == "ramp",
            "passed" if end else "",
        )
        rows.append((f, progress))
        if progress >= 0:
            labels.mark("fork", f, True)
        if observed:
            labels.mark("separation", f, True)
        if choice:
            labels.mark("confirm", f, True)
        if end:
            labels.mark("passage", f)
    for mode in MODES:
        controller = Shadow(mode)
        for f, _ in rows:
            controller.step(f)
        yield dict(
            station=key[0],
            entry=key[1],
            exit=key[2],
            fork_node=a,
            graph_m=total,
            route="bypass" if bypass else "through",
            mode=mode,
            choice=tracker.confirmed,
            **(residual(rows, confirmed) if bypass else {}),
            **score(controller, labels, crossing, bypass)
        )


def search(index, fs, grid, results, members, edges, tables):
    cases = list(forks(index, fs, results, members, edges))
    for goal in range(100, 501, 100):
        group = [c for c in cases if goal - 50 <= c[0] < goal + 50]
        for case in sorted(group, key=lambda c: abs(c[0] - goal)):
            if (
                math.dist(
                    *[index.get_node_xy(n) for n in case[2][case[2].index(case[4]) - 1 :][:2]]
                )
                < 10
            ):
                continue
            for bypass in (False, True):
                tables["map_forks"].extend(
                    dict(bin_m=goal, **row) for row in sample(index, grid, case, bypass)
                )
            break
        tables["search"].append(
            dict(
                bin_m=goal,
                qualified=len(group),
                tested=sum(r["bin_m"] == goal and r["mode"] == "D0" for r in tables["map_forks"]),
            )
        )
