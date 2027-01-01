"""Paired ablations and per-encounter outcomes. Synthetic clocks use seconds to entry."""
import math
import time
from collections import defaultdict
from statistics import median, quantiles

from position import PositionGate, Road, interpolate
from resources import base, unsigned
from routing import DirectedIndex, scan

METHODS = ("A2", "A32", "B", "B1", "B2", "B3")
SPLIT = 3632218471611629569
HOLDOUT = {"FR-small": 381877441177059329, "FR-large": 381781013964521473,
           "PT": 4335951595746689025, "PL": 11599704195348495, "IT-extra": 580344117527904257}


def inputs(index, members):
    edges = base.make_graph(index._conn.execute, members)
    tolls = {unsigned(k) for k, in index._conn.execute("SELECT prefab_uid FROM prefab_attrs WHERE kind_flags&2")}
    routes = list(base.routes(edges, members, tolls))
    names = ("S-out", "M-out", "E-out", "E-back", "M-back", "S-back", "shared", "weigh")
    cases = [(name, (k, i, 1-i), path) for name, (k, i, path) in zip(names, routes)]
    incoming = defaultdict(list)
    for a, items in edges.items():
        for b, d, pf in items:
            incoming[b].append((a, d, pf))
    for label, k in {**HOLDOUT, "ES": SPLIT}.items():
        pairs = ((0, 3), (0, 2), (1, 0), (2, 0)) if k == SPLIT else ((0, 1), (1, 0))
        for i,j in pairs:
            path = base.prefix(incoming, members[k][i], tolls) + [members[k][j]]
            cases.append((f"{label}-{i}{j}", (k,i,j), path))
    return cases, edges


def height(index, args):
    window = index._project_truck_route_window(*args, track_key="generator")
    return interpolate(index, window) if not window.error_reason else None


def filtered(hits, results):
    return [h for h in hits if h[:3] in results and results[h[:3]].eligible]


class Comparison:
    def __init__(self, index, results, grid):
        self.index = index
        self.results = results
        self.grid = grid
        self.gate = PositionGate()
        self.baselines = [base.MapIndex.load_sqlite(index._sqlite_path) for _ in range(3)]

    def close(self):
        for idx in self.baselines:
            idx.close()

    def reset(self):
        for idx in [*self.baselines, self.index]:
            idx.reset_tracking()
        self.gate.reset()

    def compare(self, args, y, extra=()):
        a, b, c = self.baselines
        h1 = base.generic(a, args, 2)
        h2 = base.generic(b, args, 32)
        original = base.independent(c, args)
        restored = scan(self.index, args)
        qualified = filtered(restored[0], self.results)
        reason = restored[1]
        if restored[0] and not qualified:
            item = self.results.get(restored[0][0][:3])
            reason = item.kind if item and item.kind != "all" else "scope"
        pose = self.gate.check(self.index, args, y, self.grid, extra)
        return [(h1, "cap_or_absent"), (h2, "absent"), original, restored, (qualified, reason),
                ([] if pose else qualified, reason or pose)]

    def passes(self, name, key, path):
        self.reset()
        index = self.index
        negative = name == "weigh"
        stats = [dict(first=None, confirm=None, at500=None, at300=None, reject="", alert=None,
                      late=False, errors=0, incomplete=0, streak=0, at_entry=False,
                      after_entry=False) for _ in METHODS]
        ticks = range(11 if negative else 315, -5, -1)
        for tick in ticks:
            lead = tick/10
            distance = lead*80/3.6
            args = base.frame(index, path, distance)
            y = height(index, args)
            for state, (hits, reason) in zip(stats, self.compare(args, y)):
                same = [row for row in hits if row[0] == key[0]]
                if same and state["first"] is None:
                    state["first"] = lead
                complete = any(row[:3] == key for row in same)
                if same and not complete:
                    state["incomplete"] += 1
                if same and tick == 0:
                    state["at_entry"] = True
                if same and tick < 0:
                    state["after_entry"] = True
                if same and (negative or lead < 0):
                    state["errors"] += 1
                if not complete and lead > 0 and not state["reject"]:
                    state["reject"] = "unbound" if same else reason or "absent"
                state["streak"] = state["streak"] + 1 if complete and lead > 0 else 0
                confirmed = state["streak"] >= 2
                if confirmed and state["confirm"] is None:
                    state["confirm"] = lead
                if tick in (225,135):
                    state["at500" if tick == 225 else "at300"] = int(confirmed)
                if confirmed and distance <= 500 and state["alert"] is None:
                    if lead >= 5.1:
                        state["alert"] = round(lead-.1, 1)
                    else:
                        state["late"] = True
        result = self.results[key]
        for method, state in zip(METHODS, stats):
            yield (name, *key, method, state["first"], state["confirm"], state["at500"],
                   state["at300"], state["reject"], result.kind, result.minimum, result.maximum,
                   state["alert"], int(state["late"]), int(state["errors"] > 0),
                   int(negative and state["alert"] is not None), state["incomplete"],
                   int(state["at_entry"]), int(state["after_entry"]))

    def paired(self, path, edges):
        # Reuse the S approach for the six historical counterexamples. For height and
        # parallel pairs the second road is a known competing segment in this fixture.
        idx = self.index
        arm = next(n for n, _, pf in edges[path[4]] if n not in path and pf)
        branched = path[:5] + [arm]
        a, b = (idx.get_node_xyz(n) for n in path[-3:-1])
        dx, dz = b[0]-a[0], b[2]-a[2]
        length = math.hypot(dx, dz)
        dx, dz = dx/length, dz/length

        def shift(p, off, rise):
            return p[0]-off*dz, p[1]+rise, p[2]+off*dx

        for label, off, rise in [("parallel8",8,0), ("parallel25",25,0), ("bridge",0,8),
                                 ("reverse",0,0), ("branch",0,0), ("offroute",100,0),
                                 ("identical",0,0), ("missing_y",0,0), ("lane",0,0),
                                 ("unmapped8",8,0)]:
            extra = ()
            if label in ("parallel8", "parallel25", "bridge", "identical"):
                extra = (Road((-1,-2), shift(a, off, rise), shift(b, off, rise)),)
            for positive in (True, False):
                if label == "lane" and not positive:
                    continue
                self.reset()
                streak = [0]*6
                seen = [False]*6
                first = [None]*6
                confirmed = [None]*6
                reject = [""]*6
                for tick in range(8):
                    args = base.frame(idx, path, 164-2*tick)
                    nodes,x,z,fx,fz = args
                    y = height(idx,args)
                    short = nodes[-3:]
                    if label == "lane":
                        x, y, z = shift((x,y,z), 5.5, 0)
                    if not positive:
                        x, y, z = shift((x,y,z), off, rise)
                        if label == "reverse":
                            fx, fz = -fx, -fz
                    if label == "missing_y":
                        y = None
                    sample = (short,x,z,fx,fz)
                    if label == "branch" and not positive:
                        sample = base.frame(idx,branched,20-tick)
                        y = height(idx,sample)
                    rows = self.compare(sample, y, extra)
                    for j,(hits,reason) in enumerate(rows):
                        if hits and first[j] is None:
                            first[j] = tick
                        if not hits and not reject[j]:
                            reject[j] = reason or "no_station"
                        seen[j] |= bool(hits)
                        streak[j] = streak[j]+1 if hits else 0
                        if streak[j] >= 2 and confirmed[j] is None:
                            confirmed[j] = tick
                for j,method in enumerate(METHODS):
                    would_alert = streak[j] >= 2
                    yield (label, int(positive), method, int(seen[j]), int(would_alert),
                           int(not positive and would_alert), int(positive and not would_alert),
                           reject[j], first[j], confirmed[j])


def bench(index, results, grid, paths):
    cases = [base.frame(index,p,500) for p in paths]
    ys = [height(index, args) for args in cases]
    baseline = None
    for name in (*METHODS, "original", "combined"):
        idx = DirectedIndex.load_sqlite(index._sqlite_path) if name in ("B1","B2","B3") else base.MapIndex.load_sqlite(index._sqlite_path)
        separate = DirectedIndex.load_sqlite(index._sqlite_path)
        separate.attach(index.side)
        if isinstance(idx, DirectedIndex):
            idx.attach(index.side)
        gate = PositionGate()

        def compute(args,y):
            if name in ("original","combined"):
                nodes,x,z,fx,fz = args
                result = (idx.project_ahead_intersections_detailed(*args, signalized_only=True),
                          idx.project_ahead_highway_exits(*args),
                          idx.project_ahead_speed_limits(nodes,x,y,z,fx,fz))
                if name == "original":
                    return result
            if name in ("A2","A32"):
                return base.generic(idx, args, 2 if name == "A2" else 32)
            if name == "B":
                return base.independent(idx,args)
            target = separate if name == "combined" else idx
            hits, _ = scan(target,args)
            if name == "B1":
                return hits
            qualified = filtered(hits,results)
            if name == "B2":
                return qualified
            reason = gate.check(target,args,y,grid)
            if name == "combined":
                return result
            return [] if reason else qualified

        queries = []
        for con in (idx._conn, separate._conn, index.side):
            con.set_trace_callback(queries.append)
        outputs = []
        for args,y in zip(cases,ys):
            idx.reset_tracking()
            outputs.append(compute(args,y))
        if name == "original":
            baseline = outputs, idx._route_tracks.copy()
        elif name == "combined":
            assert baseline == (outputs, idx._route_tracks)
        cold = len(queries)
        queries.clear()
        times = []
        for args,y in zip(cases,ys):
            idx.reset_tracking()
            gate.reset()
            for _ in range(100):
                start = time.perf_counter_ns()
                compute(args,y)
                times.append((time.perf_counter_ns()-start)/1000)
        index.side.set_trace_callback(None)
        idx.close()
        separate.close()
        yield name, cold, len(queries), round(median(times),1), round(quantiles(times,n=100)[94],1)
