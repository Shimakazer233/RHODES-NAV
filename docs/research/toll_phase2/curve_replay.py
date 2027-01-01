"""Offline geometry experiment. Replay captured SDK snapshots without opening the SDK."""
import argparse
import csv
import json
import math
import struct
import tempfile
from collections import Counter
from contextlib import closing, nullcontext
from itertools import accumulate, pairwise
from pathlib import Path

from diagnostic import Observer, analyse, read_zones
from passages import curve_points, directed_paths
from position import PositionGate, Road, RoadGrid
from resources import LayeredScsFs, base, build_side, parser, read_side, signed
from routing import DirectedIndex, scan
from ets2_greenlight.geometry import heading_turns_to_forward_xz
from ets2_greenlight.models import ChannelStatus, RouteSnapshot, TelemetrySnapshot


def road_line(index, a, b, length):
    """Orient endpoint yaw axes along travel, independent of road storage order."""
    points = [index.get_node_xy(n) for n in (a, b)]
    dx, dz = (v - u for u, v in zip(*points))
    chord = math.hypot(dx, dz)
    if not 0 < chord <= length + .01 or length > 2.5 * chord:
        return None
    axes = []
    for node in (a, b):
        w, y = index._conn.execute("SELECT qw,qy FROM nodes WHERE uid=?", (signed(node),)).fetchone()
        if not .95 < math.hypot(w, y) < 1.05:
            return None
        yaw = 2 * math.atan2(y, w)
        tx, tz = math.sin(yaw), math.cos(yaw)
        along = tx * dx + tz * dz
        if abs(along) < .1 * chord:
            return None
        axes.append((tx, tz) if along > 0 else (-tx, -tz))
    steps = math.ceil(length)
    line = []
    for j in range(steps + 1):
        t = j / steps
        s = 1 - t
        line.append(tuple(start + t*t*(1+2*s)*delta + length*t*s*(s*u-t*v)
                          for start, delta, u, v in zip(points[0], (dx, dz), *axes)))
    return line


def junction_line(index, fs, move):
    """Only replace a junction chord if its directed PPD path is unique and complete."""
    uid, entry, exit_idx, toll = move
    if toll:
        return None
    origin, layer, path = index.side.execute(
        "SELECT origin,layer,path FROM prefab JOIN source ON ppd=id WHERE uid=?", (signed(uid),)
    ).fetchone()
    archive = fs.archives[layer]
    if archive.is_encrypted(path):
        raise ValueError("unavailable junction geometry")
    raw = archive.read_bytes(path)
    ppd = parser.parse_ppd(raw)
    paths, incomplete = directed_paths(ppd)
    legs = paths[entry, exit_idx]
    if entry in incomplete or len(legs) != 1:
        return None
    anchor = index.side.execute("SELECT node FROM member WHERE prefab=? AND idx=?",
                                (signed(uid), origin)).fetchone()
    ref = index._conn.execute("SELECT x,z,qw,qy FROM nodes WHERE uid=?", anchor).fetchone()

    def transform(x, z):
        return parser.transform_ppd_point_to_world(x, z, *ref, ppd.nodes[origin])[:2]

    offset = struct.unpack_from("<24I", raw)[13]
    line = []
    for i in legs[0]:
        piece = curve_points(raw, offset + 132*i, ppd.nav_curves[i], transform)
        if line and math.dist(line[-1], piece[0]) > .25:
            return None
        line.extend(piece)
    return line


class CurvedIndex(DirectedIndex):
    def prepare(self, frames, fs=None):
        self.lines = {}
        edges = set()
        for row in frames:
            snapshot = row.get("nodes_snapshot", [])
            edges.update(pairwise(n[0] for n in snapshot))
        for a, b in sorted(edges):
            if a == b or not self.get_node_xy(a) or not self.get_node_xy(b):
                continue
            move, reason = self.movement(a, b)
            if reason:
                continue
            if move:
                if fs is None:
                    continue
                points = junction_line(self, fs, move)
                length = self.owners(a)[move[0]][2][f"{move[1]}->{move[2]}"]["curve_len_m"]
            else:
                length = self.get_road_length_between(a, b)
                points = road_line(self, a, b, length)
            if not points:
                continue
            pairs = [(p, q) for p, q in pairwise(points) if math.dist(p, q) > .001]
            distances = list(accumulate((math.dist(p, q) for p, q in pairs), initial=0.0))
            if not pairs or abs(distances[-1] - length) > max(.25, .01 * length):
                continue
            if any(self.first_untrusted_fraction(*p, *q) is not None for p, q in pairs):
                continue
            fractions = [d / distances[-1] for d in distances]
            self.lines[a, b] = list(zip(pairs, fractions, fractions[1:]))

    def _match_truck_in_slots(self, slots, truck_x, truck_z, forward_x, forward_z, last_abs_idx):
        # Score sampled pieces with the original matcher. A missing slot separates
        # distinct edges, so lane offsets can never introduce phantom connectors.
        expanded = []
        mapping = {}
        for i, (start, end) in enumerate(pairwise(slots)):
            pos, a, p, d = start
            nxt, b, q, e = end
            if p is None or q is None or not self._is_valid_contiguous_step(a, *p, b, *q)[0]:
                continue
            pieces = self.lines.get((a, b), [((p, q), 0., 1.)])
            for (u, v), lo, hi in pieces:
                # Outside the base matcher's 65 m radius a piece cannot be accepted.
                if (max(u[0], v[0]) < truck_x-65 or min(u[0], v[0]) > truck_x+65 or
                        max(u[1], v[1]) < truck_z-65 or min(u[1], v[1]) > truck_z+65):
                    continue
                mapping[len(expanded)] = i, lo, hi
                expanded.extend(((pos, a, u, d), (nxt, b, v, e), (nxt, b, None, e)))
        slot, absolute, t, lat, ang, score = super()._match_truck_in_slots(
            expanded, truck_x, truck_z, forward_x, forward_z, last_abs_idx)
        if slot < 0:
            return slot, absolute, t, lat, ang, score
        original, lo, hi = mapping[slot]
        return original, absolute, lo + t*(hi-lo), lat, ang, score


def snapshots(frames):
    nodes = []
    previous = -math.inf
    for row in frames:
        now = row["mono"]
        if now <= previous:
            raise ValueError("non-monotonic capture")
        previous = now
        if "nodes_snapshot" in row:
            nodes = [base.RouteNode(*n) for n in row["nodes_snapshot"]]
        if len(nodes) != row["count"] or (row["changed"] and "nodes_snapshot" not in row):
            raise ValueError("missing route snapshot")
        route = RouteSnapshot(now, ChannelStatus(row["route_status"]), nodes,
                              row["route_hash"], row["rerouted"])
        x, y, z = row["xyz"]
        # This capture has no independent SDK heartbeat field. Require exact
        # baseline reproduction before interpreting any experimental difference.
        truck = TelemetrySnapshot(now, ChannelStatus.ONLINE, sdk_active=True, heartbeat_alive=True,
                                  world_x=x, world_y=y, world_z=z, heading_turns=row["heading"],
                                  speed_mps=row["speed"]/3.6, speed_kmh=row["speed"], gear=row["gear"],
                                  paused=row["paused"], teleport_or_reload=row["reload"])
        yield truck, route


def measure(grid, row, route):
    p = row["projection"]
    stats = {"reject": row["reject"], "eligible": ""}
    if not p:
        return stats
    x, y, z = row["xyz"]
    i = p["segment"]
    edge = tuple(n.node_uid for n in route.nodes[i:i+2])
    fx, fz = heading_turns_to_forward_xz(row["heading"])
    # Evaluate competing roads even when pose would have short-circuited the gate.
    others = ((road.error(x, y, z, fx, fz), road.key)
              for road in grid.nearby(x, z) if road.key != edge)
    nearest = min(others, default=None)
    stats.update(segment=i, lat=p["lat"], angle=p["angle"], dy=abs(y-p["road_y"]),
                 competing=bool(nearest and nearest[0] <= p["lat"] + 1.5))
    if nearest and math.isfinite(nearest[0]):
        stats.update(other_m=nearest[0], adjacent=nearest[1] in [
            tuple(n.node_uid for n in route.nodes[j:j+2]) for j in (i-1, i+1) if j >= 0])
    if not row["reject"]:
        stats["eligible"] = ",".join(f"{hit[0]}/{hit[1]}/{hit[2]}@{hit[3]}"
                                     for hit, _, _, ok in row["candidates"] if ok)
    return stats


def controls(index, grid, frames, output):
    """Perturb only recovered lateral failures. Cold-start every disjoint block."""
    for trial in ("recorded", "high", "reverse", "right25", "right8", "known8"):
        counts = Counter()
        gate = PositionGate()
        previous = None
        for r, (truck, route) in zip(output, snapshots(frames), strict=True):
            if r.get("baseline_lat", 0) <= 12 or not r["road_eligible"]:
                continue
            if previous != r["frame"] - 1:
                index.reset_tracking()
                gate.reset()
            previous = r["frame"]
            x, y, z = truck.world_x, truck.world_y, truck.world_z
            fx, fz = heading_turns_to_forward_xz(truck.heading_turns)
            extra = ()
            if trial == "high":
                y += 8
            elif trial == "reverse":
                fx, fz = -fx, -fz
            elif trial in ("right25", "right8", "known8"):
                shift = 25 if trial == "right25" else 8
                x, z = x - shift*fz, z + shift*fx
                if trial == "known8":
                    extra = (Road((-1, -2), (x-10*fx, y, z-10*fz), (x+10*fx, y, z+10*fz)),)
            args = route.nodes, x, z, fx, fz
            reject = gate.check(index, args, y, grid, extra)
            hits, reason = scan(index, args)
            counts[reject or ("candidate" if hits else reason or "absent")] += 1
        print(trial, counts, flush=True)


def replay(source, dest, side_path):
    with source.open(encoding="utf8") as stream:
        header = json.loads(next(stream))
        frames = [json.loads(line) for line in stream]
    env = base.builder.detect_ets2_environment()
    path = base.ROOT / "data/map_index_v2.sqlite"
    with closing(DirectedIndex.load_runtime(path, env)) as original:
        if not original.is_loaded or header != dict(fingerprint=original.map_fingerprint,
                parser=original.parser_version, mode=original.index_mode, game=original.game_version):
            raise ValueError("capture and runtime map differ")
        if not side_path.exists():
            build_side(original, env.archives, side_path)
        with closing(read_side(side_path, original)) as side:
            original.attach(side)
            results, _, _ = analyse(original, side, env.archives, read_zones(side))
            grid = RoadGrid(original)
            output = [dict(frame=i+1, seconds=round(r["mono"]-frames[0]["mono"], 4))
                      for i, r in enumerate(frames)]
            for mode in ("baseline", "road", "combined"):
                context = nullcontext(original) if mode == "baseline" else closing(CurvedIndex.load_runtime(path, env))
                with context as idx:
                    if not idx.is_loaded or idx.map_fingerprint != header["fingerprint"]:
                        raise ValueError("runtime map changed")
                    if mode != "baseline":
                        idx.attach(side)
                        if mode == "road":
                            idx.prepare(frames)
                        else:
                            with LayeredScsFs(env.archives, partial_policy="partial_isolate") as fs:
                                idx.prepare(frames, fs)
                        print(mode, len(idx.lines), "curved edges", flush=True)
                    observer = Observer(idx, grid, results)
                    counts = Counter()
                    for record, row, (truck, route) in zip(output, frames, snapshots(frames), strict=True):
                        result = observer.observe(truck, route)
                        if mode == "baseline" and json.loads(json.dumps(result)) != row:
                            raise ValueError(f"baseline mismatch at frame {record['frame']}")
                        for key, value in measure(grid, result, route).items():
                            record[mode+"_"+key] = value
                        counts[result["reject"]] += 1
                    print(mode, counts, flush=True)
                    if mode == "road":
                        controls(idx, grid, frames, output)
            fields = dict.fromkeys(key for r in output for key in r)
            with dest.open("x", encoding="utf8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(fields), delimiter="\t")
                writer.writeheader()
                writer.writerows(output)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("source", type=Path)
    cli.add_argument("dest", type=Path)
    cli.add_argument("--side", type=Path)
    opts = cli.parse_args()
    if any(p and p.resolve().is_relative_to(base.ROOT.resolve()) for p in (opts.dest, opts.side)):
        cli.error("keep frame-level output and side database outside the repository")
    with tempfile.TemporaryDirectory(prefix="toll_replay_") as temp:
        replay(opts.source, opts.dest, opts.side or Path(temp)/"side.sqlite")
