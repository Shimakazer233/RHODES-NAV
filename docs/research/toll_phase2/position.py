"""B3 pose history and competing road checks. Never feed the label into the gate."""
import math
from collections import defaultdict
from dataclasses import dataclass

from resources import unsigned


def interpolate(index, window):
    a, b = window.coords[window.best_local_i:window.best_local_i+2]
    p, q = index.get_node_xyz(a[1]), index.get_node_xyz(b[1])
    if not p or not q:
        return None
    return p[1] + (q[1]-p[1])*window.proj_t


@dataclass(frozen=True)
class Road:
    key: tuple
    start: tuple
    end: tuple

    def error(self, x, y, z, fx, fz):
        sx, sy, sz = self.start
        dx, dy, dz = (b-a for a, b in zip(self.start, self.end))
        length = math.hypot(dx, dz)
        if length < .1 or (fx*dx+fz*dz) < .8*length:
            return math.inf
        t = ((x-sx)*dx+(z-sz)*dz) / length**2
        if not 0 <= t <= 1 or abs(y-sy-t*dy) > 2:
            return math.inf
        return math.hypot(x-sx-t*dx, z-sz-t*dz)


class RoadGrid:
    def __init__(self, index):
        self.cells = defaultdict(list)
        for a, b, x, y, z, u, v, w, r, l in index._conn.execute("""
            SELECT a.uid,b.uid,a.x,a.y,a.z,b.x,b.y,b.z,right_lanes,left_lanes
            FROM roads JOIN nodes a ON a.uid=start_uid JOIN nodes b ON b.uid=end_uid
            JOIN road_attrs ON road_uid=roads.uid WHERE trust_flags=0"""):
            p, q = (x, y, z), (u, v, w)
            if r:
                self.add(Road((unsigned(a), unsigned(b)), p, q))
            if l:
                self.add(Road((unsigned(b), unsigned(a)), q, p))

    def add(self, road):
        x, _, z = road.start
        u, _, w = road.end
        for i in range(math.floor((min(x,u)-15)/100), math.floor((max(x,u)+15)/100)+1):
            for j in range(math.floor((min(z,w)-15)/100), math.floor((max(z,w)+15)/100)+1):
                self.cells[i,j].append(road)

    def nearby(self, x, z):
        return self.cells.get((math.floor(x/100), math.floor(z/100)), ())


class PositionGate:
    def __init__(self):
        self.reset()

    def reset(self):
        self.route = None
        self.last = None
        self.count = 0
        self.previous_road = None

    def check(self, index, args, y, grid, extra=()):
        nodes, x, z, fx, fz = args
        key = tuple(n.node_uid for n in nodes)
        if self.route != key:
            self.reset()
            self.route = key
            index.reset_tracking("pose")
        if len(key) < 2 or y is None or not math.isfinite(y):
            self.reset()
            return "missing_pose"
        w = index._project_truck_route_window(*args, track_key="pose")
        if w.error_reason or w.best_lat > 12 or w.best_ang > 45:
            self.reset()
            return "pose"
        expected = interpolate(index, w)
        if expected is None or not math.isfinite(expected) or abs(y-expected) > 2:
            self.reset()
            return "height"
        i = w.best_abs_idx
        edge = key[i:i+2]
        if self.last is not None:
            last_i, lx, lz = self.last
            if not 0 <= i-last_i <= 2 or math.hypot(x-lx, z-lz) > 12:
                self.reset()
                return "jump"
        for other in (*grid.nearby(x,z), *extra):
            if other.key == edge:
                continue
            if other.error(x,y,z,fx,fz) <= w.best_lat + 1.5:
                self.reset()
                return "competing"
        if self.previous_road and self.previous_road != edge:
            old_end = self.previous_road[1]
            if old_end not in key[:i+1]:
                self.reset()
                return "discontinuous"
        self.last = (i,x,z)
        if index.get_directional_road_attrs(*edge):
            self.previous_road = edge
        self.count += 1
        return "" if self.count >= 3 and self.previous_road else "cold"
