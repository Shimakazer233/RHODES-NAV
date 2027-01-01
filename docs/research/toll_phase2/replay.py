"""Offline timing and rejected-state checks, using the same B3 gate as diagnostics."""
import json
from dataclasses import dataclass

from experiments import base, filtered, height, scan, PositionGate
from ets2_greenlight.geometry import heading_turns_to_forward_xz


def historic(index, grid):
    paths = list((base.ROOT/"logs/sessions").glob("*.jsonl"))
    paths.extend((base.ROOT/"dist").glob("**/logs/sessions/*.jsonl"))
    frames = snapshots = broken = missing = 0
    samples = []
    accepted = []
    gate = PositionGate()
    for path in paths:
        routes = {}
        index.reset_tracking()
        gate.reset()
        with path.open(encoding="utf8") as stream:
            for line in stream:
                try:
                    frame = json.loads(line)
                except ValueError:
                    broken += 1
                    continue
                t = frame.get("telemetry")
                if not t:
                    continue
                r = frame["route"]
                key = r["route_hash"]
                if r.get("nodes_snapshot"):
                    routes[key] = [base.RouteNode(*n) for n in r["nodes_snapshot"]]
                    snapshots += 1
                if not t["sdk_active"] or t["paused"]:
                    gate.reset()
                    continue
                frames += 1
                if t.get("world_y") is None:
                    missing += 1
                    continue
                if not key or key not in routes:
                    gate.reset()
                    continue
                args = (routes[key], t["world_x"], t["world_z"], *heading_turns_to_forward_xz(t["heading_turns"]))
                reason = gate.check(index,args,t["world_y"],grid)
                w = index._project_truck_route_window(*args,route_hash=key,track_key="history")
                if w.error_reason or w.best_lat>12 or w.best_ang>45:
                    continue
                a,b = w.coords[w.best_local_i:w.best_local_i+2]
                road = index.get_directional_road_attrs(a[1],b[1])
                if not road or not road[1] or road[3]<=0:
                    continue
                p,q = index.get_node_xyz(a[1]), index.get_node_xyz(b[1])
                dy = q[1]-p[1]
                residual = t["world_y"]-(p[1]+dy*w.proj_t)
                samples.append((w.best_lat, residual, abs(dy)/road[3], abs(residual),
                                t["speed_kmh"], a[1], b[1], road[1]))
                if not reason:
                    accepted.append(samples[-1])

    def summary(rows):
        if not rows:
            return {}
        data = {"n":len(rows), "segments":len({r[5:7] for r in rows}),
                "over5":sum(r[0]>5 for r in rows), "over7":sum(r[0]>7 for r in rows)}
        for name,values in zip(("lat","dy","grade","abs_dy"),zip(*rows)):
            values = sorted(values)
            data[name] = [round(values[int((len(values)-1)*q)],3) for q in (0,.05,.5,.95,1)]
        return data

    return {"frames":frames, "snapshots":snapshots, "invalid":broken, "missingY":missing,
            "all":summary(samples), "slope":summary([r for r in samples if r[2]>=.02]),
            "moving":summary([r for r in samples if r[4]>5]),
            "two_lane":summary([r for r in samples if r[7]==2]),
            "two_lane_accepted":summary([r for r in accepted if r[7]==2]),
            "accepted":summary(accepted)}


@dataclass
class Encounter:
    streak: int = 0
    pending: bool = False
    spoken: bool = False
    passed: bool = False

    def step(self, valid, distance, speed, busy):
        if distance <= 0:
            self.passed = True
        if self.passed or not valid:
            self.pending = False
            self.streak = 0
            return False
        self.streak += 1
        if self.spoken or self.streak < 2:
            return False
        if self.pending and not busy and speed > 0 and distance/speed >= 5:
            self.spoken = True
            self.pending = False
            return True
        self.pending = distance <= 500
        return False


def drive(index, results, grid, path, scenario):
    index.reset_tracking()
    gate = PositionGate()
    event = Encounter()
    starts = []
    distance = 700
    stop_ticks = 0
    last_distance = distance
    for tick in range(2400):
        speed = 80/3.6
        if scenario in ("ramp", "queue"):
            speed = min(speed, max(6, 6 + distance/30))
        if scenario == "queue" and distance <= 260 and stop_ticks < 100:
            stop_ticks += 1
            speed = 0
        if distance <= 0:
            crossing = (tick-1+last_distance/(last_distance-distance))/10
            assert not event.step(True,distance,speed,False)
            assert not event.step(True,1,1,False)
            return round(crossing,2), [round(crossing-t,2) for t in starts]
        args = base.frame(index,path,distance)
        if scenario == "reroute" and distance <= 420:
            args = (args[0][1:], *args[1:])
        y = height(index,args)
        pose = gate.check(index,args,y,grid)
        hits = filtered(scan(index,args)[0], results)
        valid = len(hits) == 1 and not pose
        measured = hits[0][3] if valid else distance
        busy = scenario == "blocked" or (scenario == "exit_limit" and distance > 200)
        if event.step(valid,measured,speed,busy):
            starts.append(tick/10)
        last_distance = distance
        distance -= speed/10
    raise ValueError("did not cross")


def deviations(index, results, grid, path, edges):
    # Old route continues while a truck gradually departs then rejoins the approach.
    # The first four indistinguishable frames precede the first measurable departure.
    gate = PositionGate()
    event = Encounter()
    actions = []
    index.reset_tracking()
    offsets = [0]*4 + [2,5,8,11,14,18,22,25,18,12,8,4,2,0,0,0,0,0,0]
    for t,lateral in enumerate(offsets):
        nodes,x,z,fx,fz = base.frame(index,path,180-2*t)
        args = (nodes[-3:],x-fz*lateral,z+fx*lateral,fx,fz)
        y = height(index,(nodes[-3:],x,z,fx,fz))
        reason = gate.check(index,args,y,grid)
        valid = not reason and bool(filtered(scan(index,args)[0],results))
        start = event.step(valid,180-2*t,20,False)
        actions.append((t,valid,start,reason))
    arm = next(n for n,_,pf in edges[path[4]] if n not in path and pf)
    corrected = base.frame(index,path[:5]+[arm],20)
    assert not filtered(scan(index,corrected)[0],results)
    # At a fork the old plan can be bit-for-bit identical before a delayed route change.
    delayed = {}
    for lag in (0,2,5,10):
        gate.reset()
        event = Encounter()
        starts = []
        for tick in range(12):
            args = base.frame(index,path,180-2*tick) if tick < lag else corrected
            reason = gate.check(index,args,height(index,args),grid)
            hits = filtered(scan(index,args)[0],results)
            if event.step(not reason and bool(hits),180-2*tick,20,False):
                starts.append(tick)
        delayed[lag] = starts
    return {"valid_ticks":[i for i,v,_,_ in actions if v], "starts":[i for i,_,v,_ in actions if v],
            "delayed_branch_starts":delayed}
