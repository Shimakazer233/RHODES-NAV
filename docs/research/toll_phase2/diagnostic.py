"""Read-only truck/route diagnostic. No UI, audio, input injection or persistent map edits."""
import argparse
import json
import math
import struct
import tempfile
import time
from pathlib import Path

from resources import base, build_side, read_side
from routing import DirectedIndex, scan
from passages import analyse, read_zones
from position import PositionGate, RoadGrid, interpolate
from ets2_greenlight.geometry import heading_turns_to_forward_xz
from ets2_greenlight.readers.route_reader import RouteReader
from ets2_greenlight.readers.telemetry_reader import TelemetryReader, build_scs_telemetry_bytes


class Observer:
    def __init__(self, index, grid, results):
        self.index = index
        self.grid = grid
        self.results = results
        self.gate = PositionGate()
        self.last = None

    def observe(self, truck, route):
        idx = self.index
        nodes = route.nodes
        key = tuple(n.node_uid for n in nodes)
        row = dict(mono=truck.timestamp_mono, xyz=(truck.world_x, truck.world_y, truck.world_z),
                   speed=truck.speed_kmh, heading=truck.heading_turns, gear=truck.gear,
                   paused=truck.paused, reload=truck.teleport_or_reload, route_hash=route.route_hash,
                   route_status=route.status.value, rerouted=route.rerouted, count=len(nodes),
                   changed=key != self.last, projection=None, candidates=[], reject="")
        if row["changed"] or route.rerouted:
            self.last = key
            idx.reset_tracking()
            self.gate.reset()
            row["nodes_snapshot"] = [(n.node_uid,n.distance_to_end_m,n.time_to_end_sec) for n in nodes]
        if not truck.is_valid_driving_data or truck.is_reversing or len(nodes) < 2:
            self.gate.reset()
            row["reject"] = "invalid_truck_or_route"
            return row
        args = (nodes, truck.world_x, truck.world_z, *heading_turns_to_forward_xz(truck.heading_turns))
        w = idx._project_truck_route_window(*args, track_key="diagnostic")
        if not w.error_reason:
            row["projection"] = dict(segment=w.best_abs_idx, lat=w.best_lat, angle=w.best_ang,
                                     road_y=interpolate(idx,w), boundary=w.safe_end_dist_m,
                                     reason=w.break_reason)
        hits, reason = scan(idx,args)
        pose = self.gate.check(idx,args,truck.world_y,self.grid)
        for hit in hits:
            result = self.results.get(hit[:3])
            row["candidates"].append((hit, result.kind if result else "unknown",
                                      result.zones if result else (), bool(result and result.eligible)))
        eligible = any(c[-1] for c in row["candidates"])
        row["reject"] = pose or ("" if eligible else reason or "no_required_plaza")
        return row


class Fixture:
    def __init__(self, raw):
        self.raw = raw

    def read_snapshot(self):
        return self.raw, ""

    def close(self):
        pass


def selfcheck(observer):
    idx = observer.index
    a,b,c = 4193130600177270784, 4335979152638541824, 4335951592907145218
    x,y,z = idx.get_node_xyz(a)
    u,v,w = idx.get_node_xyz(b)
    heading = math.atan2(x-u,z-w)/(2*math.pi)
    raw = build_scs_telemetry_bytes(world_x=(x+u)/2, world_y=(y+v)/2, world_z=(z+w)/2,
                                    speed_mps=15, heading_turns=heading)
    route = RouteReader(Fixture(b"".join(struct.pack("<Qff", n, 500-i*200, 10-i) for i,n in enumerate((a,b,c)))))
    telemetry = TelemetryReader(Fixture(raw), process_checker=lambda: True)
    frames = []
    for i in range(4):
        clock = 1+i/10
        frames.append(observer.observe(telemetry.read(clock), route.read(clock)))
    assert len(frames[0]["nodes_snapshot"]) == 3 and "nodes_snapshot" not in frames[1]
    assert frames[0]["reject"] == "cold" and frames[-1]["projection"]["segment"] == 0
    assert frames[-1]["candidates"] and frames[-1]["mono"] == 1.3
    assert frames[-1]["xyz"][1] == (y+v)/2
    json.dumps(frames, allow_nan=False)
    print("diagnostic selfcheck OK", frames[-1]["reject"] or "eligible")


def capture(observer, dest, seconds):
    # Only explicit live runs write a new local diagnostic, outside the repository.
    if dest.resolve().is_relative_to(base.ROOT.resolve()):
        raise ValueError("Choose a fresh path outside the repository")
    index = observer.index
    telemetry = TelemetryReader()
    route = RouteReader()
    try:
        with dest.open("x", encoding="utf-8") as stream:
            print(json.dumps({"fingerprint":index.map_fingerprint, "parser":index.parser_version,
                              "mode":index.index_mode, "game":index.game_version}), file=stream)
            print("READY - diagnostic only", flush=True)
            start = time.monotonic()
            while time.monotonic()-start < seconds:
                clock = time.monotonic()
                if index.file_changed():
                    raise RuntimeError("index changed; restart diagnostic")
                row = observer.observe(telemetry.read(clock), route.read(clock))
                print(json.dumps(row, allow_nan=False), file=stream, flush=True)
                time.sleep(max(0,.1-(time.monotonic()-clock)))
    finally:
        telemetry.close()
        route.close()


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--capture", type=Path)
    cli.add_argument("--seconds", type=int, default=300)
    opts = cli.parse_args()
    env = base.builder.detect_ets2_environment()
    idx = DirectedIndex.load_runtime(base.ROOT / "data/map_index_v2.sqlite",env)
    if not idx.is_loaded:
        raise ValueError(idx.load_error)
    with tempfile.TemporaryDirectory(prefix="toll_diag_") as tmp:
        path = Path(tmp)/"probe.sqlite"
        build_side(idx,env.archives,path)
        side = read_side(path,idx)
        try:
            idx.attach(side)
            results,_,_ = analyse(idx,side,env.archives,read_zones(side))
            observer = Observer(idx,RoadGrid(idx),results)
            if opts.capture:
                capture(observer,opts.capture,opts.seconds)
            else:
                selfcheck(observer)
        finally:
            side.close()
            idx.close()


if __name__ == "__main__":
    main()
