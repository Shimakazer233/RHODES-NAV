"""Offline v1.5.1 feasibility probe. Run from the repository root with Python 3.11."""
import argparse
import hashlib
import heapq
import json
import math
import re
import struct
import sys
import tempfile
import time
import wave
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median, quantiles
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from ets2_greenlight import map_builder as builder
from ets2_greenlight import scs_map_parser as parser
from ets2_greenlight.map_index import MapIndex
from ets2_greenlight.models import RouteNode
from ets2_greenlight.scs_archive import LayeredScsFs

DLC = "balkan_e balkan_w balt east fr greece iberia iceland it north polar".split()
STATIONS = (578167865197002753, 578126092744589312, 582175604209418241)
SHARED = 4809608953632597986
WEIGH = 5361385171379290113


def build_reference(game, folder, version):
    names = ["base", "base_share", "base_map", "def"] + ["dlc_" + s for s in DLC]
    archives = [game / (s + ".scs") for s in names]
    parts = [version, "", builder.INDEX_SCHEMA_VERSION, builder.PARSER_VERSION, [], [], []]
    parts.extend(builder._fingerprint_archive_entry(p) for p in archives)
    env = builder.DetectedEts2Env(
        game_dir=game, game_version=version, archives=archives,
        map_fingerprint=hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:20],
    )
    path = folder / "reference.sqlite"
    status = builder.MapIndexBuilder(path, diag_log_dir=folder / "diag").build_sync(env=env)
    if status.state != "ready":
        raise RuntimeError(status.error)
    return path, archives


def survey(archives):
    # Peek at type 34 in a separate cursor. The normal v907 parser still checks
    # every record and the final sector length. Only the probe process sees the hook.
    original = parser._parse_item
    actions = []
    members = {}

    def inspect_item(reader, *args, **kwargs):
        if struct.unpack_from("<I", reader.buf, reader.pos)[0] == 34:
            cursor = parser._BinReader(reader.buf)
            cursor.pos = reader.pos + 4
            uid = cursor.u64()
            cursor.skip(45)
            cursor.skip_u64_array()
            nodes = cursor.read_u64_array()
            for _ in range(cursor.u32()):
                action = parser.decode_token64(cursor.u64())
                actions.append((uid, action, nodes))
                overrides = cursor.i32()
                if overrides >= 0:
                    cursor.skip(4 * overrides)
                    for _ in range(cursor.u32()):
                        cursor.u64_str()
                    cursor.skip_u64_array()
                    cursor.skip(8)
        return original(reader, *args, **kwargs)

    with LayeredScsFs(archives) as fs, patch.object(parser, "_parse_item", inspect_item):
        commands = {}
        for name in fs.list_dir_merged("def/world")[1]:
            if name.startswith("trigger_action") and name.endswith(".sii"):
                source = fs.read_bytes("def/world/" + name).decode("utf-8", errors="replace")
                commands.update(re.findall(
                    r'trigger_action\s*:\s*trig_action\.(\w+)\s*\{[^}]*?command\s*:\s*"(\w+)"',
                    source,
                ))
        for name in fs.list_dir_merged("map/europe")[1]:
            if name.endswith(".base"):
                sector = parser.parse_sector_base(fs.read_bytes("map/europe/" + name))
                for pf in sector.prefabs:
                    split = -pf.origin_index
                    members[pf.uid] = pf.node_uids[split:] + pf.node_uids[:split]
    toll_commands = {"toll_start", "toll_end", "toll_onetime", "_pay_toll"}
    print("SII commands", Counter(commands.get(a) for _, a, _ in actions if a.startswith("toll")))
    assert all(a.startswith("toll") == (commands.get(a) in toll_commands) for _, a, _ in actions)
    return actions, members


def audit(db, members):
    index = MapIndex.load_sqlite(db, runtime=True)
    if not index.is_loaded:
        raise RuntimeError(index.load_error)
    sql = index._conn.execute
    rows = sql("""SELECT country_id, ppd_path, trust_flags, COUNT(*),
                  SUM(CASE WHEN kind_flags & 2 THEN 1 ELSE 0 END)
                  FROM prefab_attrs JOIN prefabs ON uid=prefab_uid
                  GROUP BY 1,2,3 ORDER BY 5 DESC,4 DESC""").fetchall()
    print(index.map_fingerprint, index.index_mode, len(rows), "groups",
          sum(r[4] for r in rows), "flagged", len({r[1] for r in rows if r[4]}), "paths")
    print("absent/blank", sql("""SELECT SUM(prefab_uid IS NULL), SUM(trim(ppd_path)='')
          FROM prefabs LEFT JOIN prefab_attrs ON uid=prefab_uid""").fetchone())
    counts = Counter()
    linked = defaultdict(set)
    flagged = {k for k, in sql("SELECT prefab_uid FROM prefab_attrs WHERE kind_flags & 2")}
    for node, back, front in sql("SELECT uid,bwd_item,fwd_item FROM nodes"):
        for item in (back, front):
            if item in flagged:
                linked[item].add(node)
    for uid, trust, ee in sql("""SELECT uid,trust_flags,entry_exit_json FROM prefabs
                                JOIN prefab_attrs ON uid=prefab_uid WHERE kind_flags & 2"""):
        counts["trust", trust] += 1
        known = index.get_prefab_members(uid)
        counts["members", len(known)] += 1
        if uid in members:
            raw = members[uid]
            counts["item set matches"] += linked[uid] == set(raw)
            counts["missing bindings"] += len(raw) - len(known)
            counts["affected"] += len(raw) != len(known)
            counts["index mismatch"] += any(raw[i] != n for i, n in known.items())
        for key in json.loads(ee):
            counts["bound" if all(int(i) in known for i in key.split("->")) else "lost"] += 1
    print(counts)
    index.close()


def associate(sql, actions):
    # A spatial cross-check of definitions only. Never use this as the route detector.
    cells = defaultdict(list)
    flags = {}
    for uid, x, z, kind in sql("SELECT uid,x,z,kind_flags FROM prefabs JOIN prefab_attrs ON uid=prefab_uid"):
        cells[x // 200, z // 200].append((uid, x, z))
        flags[uid] = kind
    tolls = [(u, a, nn) for u, a, nn in actions if a.startswith("toll")]
    unique = {u: (a, nn) for u, a, nn in tolls}
    print("actions", len(tolls), len(unique), Counter(a.split("_")[1] for a, _ in unique.values()))
    groups = defaultdict(list)
    for u, (action, nodes) in unique.items():
        points = [sql("SELECT x,z FROM nodes WHERE uid=?", (n,)).fetchone() for n in nodes]
        x, z = (sum(v) / len(v) for v in zip(*points))
        nearby = []
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                for k, px, pz in cells[x // 200 + i, z // 200 + j]:
                    nearby.append((math.hypot(x - px, z - pz), k))
        dist, closest = min(nearby, default=(math.inf, None))
        target = closest if dist < 200 else None
        groups[target].append((action, u, x, z))
    print("closest", Counter((bool(flags.get(k, 0) & 2), len(v)) for k, v in groups.items()))
    print("outside", Counter(a.split("_")[1] for k, v in groups.items()
                             if not flags.get(k, 0) & 2 for a, *_ in v))
    print("no trigger", Counter(Path(path).name for uid, path in sql(
        "SELECT prefab_uid,ppd_path FROM prefab_attrs WHERE kind_flags & 2") if uid not in groups))
    return groups


def make_graph(sql, members):
    edges = defaultdict(list)
    for a, b, d, r, l, rc, lc in sql("""SELECT start_uid,end_uid,length_m,
            right_lanes,left_lanes,right_class,left_class FROM roads
            JOIN road_attrs ON uid=road_uid WHERE trust_flags=0"""):
        if r and rc >= 2:
            edges[a].append((b, d, None))
        if l and lc >= 2:
            edges[b].append((a, d, None))
    for k, ee in sql("SELECT uid, entry_exit_json FROM prefabs WHERE trust_flags & 31 = 0"):
        for key, info in json.loads(ee).items():
            i, j = map(int, key.split("->"))
            edges[members[k][i]].append((members[k][j], info["curve_len_m"], k))
    return edges


def connect(edges, start, end, forbidden):
    queue = [(0, [start], None)]
    visited = set()
    while queue:
        dist, path, last = heapq.heappop(queue)
        node = path[-1]
        if node == end:
            return path, round(dist)
        if (node, last) in visited or dist > 4000:
            continue
        visited.add((node, last))
        for nxt, length, pf in edges[node]:
            if nxt in path or pf in forbidden or (pf and pf == last):
                continue
            heapq.heappush(queue, (dist + length, path + [nxt], pf))
    raise ValueError("No link in this map version")


def prefix(incoming, start, forbidden):
    # Pick a deterministic legal approach. This constructs test inputs only.
    queue = [(0, [start], None)]
    while queue:
        dist, path, last = heapq.heappop(queue)
        if dist >= 750:
            return path[::-1]
        for prev, length, pf in incoming[path[-1]]:
            if prev in path or pf in forbidden or (pf and pf == last):
                continue
            heapq.heappush(queue, (dist + length, path + [prev], pf))
    raise ValueError("No approach")


def routes(edges, members, tolls):
    incoming = defaultdict(list)
    for u, items in edges.items():
        for v, length, pf in items:
            incoming[v].append((u, length, pf))
    for order, directions in [(STATIONS, (1, 1, 0)), (STATIONS[::-1], (1, 0, 0))]:
        route = []
        for k, i in zip(order, directions):
            a, b = members[k][i], members[k][1 - i]
            if route:
                link, gap = connect(edges, route[-1], a, tolls)
                print("gap", gap)
                route.extend(link[1:])
            else:
                route = prefix(incoming, a, tolls)
            route.append(b)
            yield k, i, route.copy()
    for k in (SHARED, WEIGH):
        b, a = members[k]
        if k == WEIGH:
            yield k, 1, [5361202843893891072, a, b]
        else:
            yield k, 1, prefix(incoming, a, tolls) + [b]


def frame(index, path, meters):
    points = [index.get_node_xy(u) for u in path]
    remaining = [0.0] * len(path)
    for i in reversed(range(len(path) - 1)):
        arc, _ = index._segment_arc_length(path[i], *points[i], path[i+1], *points[i+1])
        remaining[i] = remaining[i+1] + arc
    target = meters + remaining[-2]
    i = next(i for i, d in enumerate(remaining[1:]) if d <= target)
    t = (remaining[i] - target) / (remaining[i] - remaining[i+1])
    x, z = points[i]
    dx, dz = points[i+1][0] - x, points[i+1][1] - z
    length = math.hypot(dx, dz)
    nodes = [RouteNode(u, d, d / 20) for u, d in zip(path, remaining)]
    return nodes, x + t * dx, z + t * dz, dx / length, dz / length


def generic(index, args, count=32):
    diag = index.project_ahead_intersections_detailed(
        *args, signalized_only=False, max_count=count, max_lookahead_m=2000)
    matches = []
    for p in diag.projections:
        uid = int(p.intersection_id[3:])
        attrs = index.get_prefab_attrs(uid)
        if attrs and attrs[0] & 2:
            matches.append((uid, p.entry_node_idx, p.exit_node_idx,
                            p.distance_along_route_m, p.distance_ref))
    return matches


def independent(index, args):
    if not index or len(args[0]) < 2:
        return [], "unavailable"
    window = index._project_truck_route_window(*args, track_key="toll_probe")
    if window.error_reason or window.best_lat > 12 or window.best_ang > 45:
        return [], window.error_reason or "pose"
    matches = []
    distance = 0.0
    coords = window.coords[window.best_local_i:]
    for step, (start, end) in enumerate(zip(coords, coords[1:])):
        _, a, x, z, _ = start
        _, b, nx, nz, _ = end
        arc, _ = index._segment_arc_length(a, x, z, b, nx, nz)
        if step == 0:
            arc *= 1 - window.proj_t
        if distance > 2000:
            break
        if window.safe_end_dist_m is not None and distance + arc > window.safe_end_dist_m + .01:
            return matches, "boundary"
        first, last = index.get_intersection_for_node(a), index.get_intersection_for_node(b)
        if any(hit and (not hit[0].is_topology_trusted or hit[1] < 0) for hit in (first, last)):
            return matches, "topology"
        if first and last and first[0].intersection_id == last[0].intersection_id:
            ix, entry = first
            exit_idx = last[1]
            if f"{entry}->{exit_idx}" not in (ix.entry_exit or {}):
                return matches, "direction"
            uid = int(ix.intersection_id[3:])
            attrs = index.get_prefab_attrs(uid)
            if step and attrs and attrs[0] & 2:
                matches.append((uid, entry, exit_idx, round(distance, 2)))
        else:
            road = index.get_directional_road_attrs(a, b)
            if not road or road[1] <= 0 or index.has_untrusted_road_between(a, b):
                return matches, "road_or_binding"
        distance += arc
    return matches, window.break_reason


def timing(index, k, i, path):
    # Constant 80 km/h, 10 Hz. Positive seconds count down to the entry.
    index.reset_tracking()
    first = None
    streak = 0
    triggers = {}
    for tick in range(315, -5, -1):
        lead = tick / 10
        args = frame(index, path, lead * 80 / 3.6)
        hits, _ = independent(index, args)
        present = any(row[:3] == (k, i, 1-i) for row in hits)
        if present and first is None:
            first = lead
        streak = streak + 1 if present else 0
        if streak < 2 or lead <= 0:
            continue
        for name, limit in [("500", 22.5), ("18s", 18), ("300", 13.5), ("12s", 12)]:
            if lead <= limit:
                triggers.setdefault(name, lead)
    print("lead", k, i, first, triggers)
    for free_at in (32, 9, -2):
        # Earliest scheduler start is one tick after confirmation.
        playable = {key: min(t - 0.1, free_at) for key, t in triggers.items()}
        print("free at", free_at, {k: round(t, 1) if t >= 5 else None for k, t in playable.items()})


def controls(index, path, edges):
    from dataclasses import replace

    nodes, x, z, dx, dz = frame(index, path, 150)
    approach = nodes[-3:]
    arm = next(n for n, _, pf in edges[path[4]] if n not in path and pf)
    branched = path[:5] + [arm]
    tests = {
        "opposite": (approach, x, z, -dx, -dz),
        "parallel 25m": (approach, x-25*dz, z+25*dx, dx, dz),
        "parallel 8m": (approach, x-8*dz, z+8*dx, dx, dz),
        "bridge same XZ": (approach, x, z, dx, dz),
        "branch": frame(index, branched, 20),
        "off route": (approach, x-100*dz, z+100*dx, dx, dz),
    }
    for name, args in tests.items():
        index.reset_tracking()
        print(name, generic(index, args), independent(index, args))

    # Use a real timing-only trust bit on the active map, then inject bad topology.
    fixture = [4193130600177270784, 4335979152638541824, 4335951592907145218]
    args = frame(index, fixture, 300)
    hit = index.get_intersection_for_node(fixture[1])
    print("timing", hit[0].trust_flags, independent(index, args))
    with patch.dict(index._prefab_by_node_cache, {
        fixture[1]: (replace(hit[0], trust_flags=8), hit[1])
    }):
        print("bad geometry", independent(index, args))
    with patch.object(index, "has_untrusted_road_between", return_value=True):
        print("bad road", independent(index, args))
    assert not independent(None, args)[0]
    assert not independent(index, ([], x, z, dx, dz))[0]
    args = frame(index, path, 500)
    args[0][-3] = RouteNode(0, 0, 0)
    print("missing node", independent(index, args))


def separation(edges, members, tolls, groups):
    small, large = 381877441177059329, 381781013964521473
    _, gap = connect(edges, members[small][0], members[large][1], tolls)
    points = [{row[1] for row in groups[k]} for k in (small, large)]
    assert all(points) and points[0].isdisjoint(points[1])
    print("separate trigger sets, French approach gap", gap, "merged by 600m rule", gap <= 600)


def transitions():
    # Abstract events, no audio backend. A confirmed pass ID survives temporary
    # cancellation. Only a verified new lap creates a different occurrence.
    def simulate(events):
        shown = pending = False
        spoken = set()
        pass_id = 1
        starts = cuts = 0
        for event in events.split():
            if event in ("off", "pause", "reverse", "reroute", "inside", "passed"):
                shown = pending = False
            elif event in ("load", "jump", "swap"):
                shown = pending = False
                spoken.add(pass_id)  # quarantine the current encounter
            elif event == "lap":
                pass_id += 1
                shown = pending = False
            elif event == "confirmed":
                shown = True
                pending = pass_id not in spoken
            elif event == "free" and pending and shown:
                starts += 1
                pending = False
                spoken.add(pass_id)
            elif event == "stop":
                cuts += int(pass_id in spoken and shown)
                pending = False
        return starts, cuts

    for events, expected in [
        ("confirmed free confirmed free reverse confirmed free confirmed free confirmed free", (1, 0)),
        ("confirmed free reroute confirmed free passed lap confirmed free", (2, 0)),
        ("confirmed reroute free", (0, 0)),
        ("confirmed pause free confirmed free", (1, 0)),
        ("confirmed free pause confirmed free", (1, 0)),
        ("inside free", (0, 0)),
        ("confirmed busy passed free", (0, 0)),
        ("confirmed off free", (0, 0)),
        ("confirmed free stop confirmed free", (1, 1)),
        ("confirmed load confirmed free", (0, 0)),
        ("confirmed jump confirmed free", (0, 0)),
        ("confirmed swap confirmed free", (0, 0)),
    ]:
        assert simulate(events) == expected, events
    print("12 transition cases OK")

def audio_check(folder):
    from ets2_greenlight.audio import VoiceAnnouncer
    from ets2_greenlight.config import AppConfig
    from ets2_greenlight.voice_pack import VoicePackManager

    legacy = AppConfig.from_dict({"map_compat_mode": True})
    assert legacy.effective_map_runtime_mode == "pure_sdk"
    packs = VoicePackManager(folder / "packs", auto_bootstrap_builtin=False)
    packs.create_pack("legacy", pack_id="legacy")
    assert packs.resolve_event("toll_ahead", pack_id="legacy") is None
    silent = folder / "silence.wav"
    with wave.open(str(silent), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        wav.writeframes(bytes(1600))
    player = VoiceAnnouncer(silent, dry_run=True)
    assert player.trigger_async(priority=7, tag="exit")
    assert not player.trigger_async(priority=6, tag="limit")
    assert not player.trigger_async(priority=4, tag="toll")
    assert player.cancel_by_tag("toll") == 0
    assert player.trigger_async(priority=7, tag="toll")
    assert player.cancel_by_tag("exit") == 0  # equal priorities displaced the exit
    assert player.trigger_async(priority=10, tag="stop")
    assert player.cancel_by_tag("toll") == 0
    assert player.cancel_by_tag("stop") == 1
    print("legacy config, absent clip and queue checks OK")


def bench(db, samples):
    def baseline(index, args):
        return (index.project_ahead_intersections_detailed(*args, signalized_only=True),
                index.project_ahead_highway_exits(*args))

    def enabled(index, args):
        result = baseline(index, args)
        independent(index, args)
        return result

    expected = None
    for fn in (generic, independent, baseline, enabled):
        index = MapIndex.load_sqlite(db)
        statements = []
        index._conn.set_trace_callback(statements.append)
        res = []
        for args in samples:
            index.reset_tracking()
            res.append(fn(index, args))
        if fn is baseline:
            expected = res, index._route_tracks.copy()
        if fn is enabled:
            tracks = {k: v for k, v in index._route_tracks.items() if k != "toll_probe"}
            assert (res, tracks) == expected
        cold = len(statements)
        statements.clear()
        costs = []
        for args in samples:
            index.reset_tracking()
            for _ in range(100):
                start = time.perf_counter_ns()
                fn(index, args)
                costs.append((time.perf_counter_ns() - start) / 1000)
        print(fn.__name__, "SQL cold/warm", cold, len(statements),
              "us median/P95", round(median(costs), 1), round(quantiles(costs, n=100)[94], 1))
        index.close()


def run_cases(db, cases, groups):
    index = MapIndex.load_sqlite(db)
    samples = []
    for k, i, path in cases:
        index.reset_tracking()
        distance = 20 if k == WEIGH else 500
        args = frame(index, path, distance)
        print(k, i, distance, generic(index, args, 2), generic(index, args), independent(index, args))
        if k not in STATIONS:
            continue
        samples.append(args)
        timing(index, k, i, path)
        x, z = index.get_node_xy(path[-2])
        nx, nz = index.get_node_xy(path[-1])
        dx, dz = nx - x, nz - z
        for action, uid, ax, az in groups[k]:
            if (az-z)*dx - (ax-x)*dz > 0:
                print(action, uid, "offset", round(((ax-x)*dx+(az-z)*dz)/math.hypot(dx,dz), 1))
        for meters in (20, -10):
            close = frame(index, path, meters)
            print(meters, generic(index, close), independent(index, close))
    bench(db, samples)
    index.close()


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--game", type=Path, required=True)
    local = ROOT / "data/map_index_v2.sqlite"
    env = builder.detect_ets2_environment(game_dir_override=str(cli.parse_args().game))
    if env.game_version != "1.62.4.2s":
        raise RuntimeError("Fixtures require ETS2 1.62.4.2s")
    index = MapIndex.load_runtime(local, env)
    if not index.is_loaded:
        raise RuntimeError(index.load_error)
    print(env.game_version, index.index_mode, index.unknown_override_risk, index.isolated_count)
    index.close()
    with tempfile.TemporaryDirectory(prefix="toll_reference_") as tmp:
        audio_check(Path(tmp))
        db, archives = build_reference(env.game_dir, Path(tmp), env.game_version)
        actions, members = survey(archives)
        audit(local, members)
        audit(db, members)
        ref = MapIndex.load_sqlite(db)
        sql = ref._conn.execute
        groups = associate(sql, actions)
        edges = make_graph(sql, members)
        tolls = {k for k, in sql("SELECT prefab_uid FROM prefab_attrs WHERE kind_flags & 2")}
        separation(edges, members, tolls, groups)
        cases = list(routes(edges, members, tolls))
        ref.close()
        current = MapIndex.load_sqlite(local)
        controls(current, cases[0][2], edges)
        current.close()
        transitions()
        for source in (db, local):
            run_cases(source, cases, groups)


if __name__ == "__main__":
    main()
