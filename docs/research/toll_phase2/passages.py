"""Directional PPD path intersections. Shapes are explicit offline hypotheses."""
import json
import math
import re
import struct
from collections import Counter, defaultdict
from dataclasses import dataclass

from resources import LayeredScsFs, TOLL, WEIGHT, parser, unsigned


@dataclass(frozen=True)
class Zone:
    uid: int
    command: str
    token: str
    shape: str
    points: tuple
    radius: float


def read_zones(side):
    zones = {}
    conditional = {u for u, in side.execute("SELECT uid FROM action WHERE token LIKE 'check_%'")}
    for uid, shape, xyz, radius, token, cmd in side.execute("""
        SELECT uid,shape,xyz,radius,token,command FROM zone JOIN action USING(uid)
        JOIN action_def USING(token) ORDER BY uid,ordinal"""):
        if cmd not in TOLL | WEIGHT:
            continue
        if uid in conditional:
            shape = "unknown"
        points = tuple((p[0], p[2]) for p in json.loads(xyz) if p)
        item = Zone(unsigned(uid), cmd, token, shape, points, radius or 0)
        if item.uid in zones and zones[item.uid] != item:
            raise ValueError("conflicting actions on one zone")
        zones[item.uid] = item
    return zones


def subtract(a, b):
    return a[0] - b[0], a[1] - b[1]


def cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def inside(p, vertices):
    x, z = p
    result = False
    for (u, v), (w, y) in zip(vertices, vertices[1:] + vertices[:1]):
        if (v > z) != (y > z) and x < u + (z-v) * (w-u) / (y-v):
            result = not result
    return result


def entry_fraction(a, b, zone):
    delta = subtract(b, a)
    if zone.shape == "circle_model":
        x, z = subtract(a, zone.points[0])
        c = x*x + z*z - zone.radius**2
        if c <= 0:
            return 0.0
        length2 = delta[0]**2 + delta[1]**2
        proj = x*delta[0] + z*delta[1]
        disc = proj**2 - length2*c
        if length2 > 0 and disc >= 0:
            t = (-proj - math.sqrt(disc)) / length2
            if 0 <= t <= 1:
                return t
    elif zone.shape == "polygon_model":
        if inside(a, zone.points):
            return 0.0
        hits = []
        for c, d in zip(zone.points, zone.points[1:] + zone.points[:1]):
            edge = subtract(d, c)
            det = cross(delta, edge)
            if abs(det) < 1e-10:
                continue
            offset = subtract(c, a)
            t, u = cross(offset, edge) / det, cross(offset, delta) / det
            if 0 <= t <= 1 and 0 <= u <= 1:
                hits.append(t)
        if hits:
            return min(hits)
    return None


def tangent(quat):
    w, x, y, z = quat
    return -2*(x*z+w*y), 2*(x*x+y*y)-1


def curve_points(raw, offset, curve, transform, linear=False):
    start, end = curve.start_pos, curve.end_pos
    if linear:
        return [transform(start[0], start[2]), transform(end[0], end[2])]
    r1 = tangent(struct.unpack_from("<4f", raw, offset + 40))
    r2 = tangent(struct.unpack_from("<4f", raw, offset + 56))
    length = curve.length_m
    steps = max(1, math.ceil(length))
    points = []
    for j in range(steps + 1):
        t = j / steps
        s = 1-t
        coords = []
        for axis, component in [(0, 0), (2, 1)]:
            value = (1+2*t)*s*s*start[axis] + (1+2*s)*t*t*end[axis]
            value += length * (t*s*s*r1[component] - t*t*s*r2[component])
            coords.append(value)
        points.append(transform(*coords))
    return points


def directed_paths(ppd):
    exits = {c: j for j, n in enumerate(ppd.nodes) for c in n.output_lanes}
    paths = defaultdict(list)
    incomplete = set()
    for i, node in enumerate(ppd.nodes):
        stack = [(c, ()) for c in node.input_lanes]
        visited = 0
        while stack:
            c, prefix = stack.pop()
            visited += 1
            if visited > 20000:
                incomplete.add(i)
                break
            if c in prefix or not 0 <= c < len(ppd.nav_curves):
                incomplete.add(i)
                continue
            leg = prefix + (c,)
            if c in exits:
                paths[i, exits[c]].append(leg)
            else:
                stack.extend((n, leg) for n in ppd.nav_curves[c].next_lines if n >= 0)
    return paths, incomplete


def first_contact(points, zone):
    distance = 0.0
    for p, q in zip(points, points[1:]):
        fraction = entry_fraction(p, q, zone)
        length = math.dist(p, q)
        if fraction is not None:
            return distance + fraction*length
        distance += length
    return None


@dataclass(frozen=True)
class Result:
    kind: str
    paths: int
    touched: int
    zones: tuple
    minimum: float | None
    maximum: float | None
    eligible: bool


def classify(paths, nearby, incomplete=False):
    used = set()
    contact = []
    for path in paths:
        hits = []
        for z in nearby:
            if z.command not in TOLL or z.shape == "unknown":
                continue
            d = first_contact(path, z)
            if d is not None:
                used.add(z.uid)
                hits.append(d)
        if hits:
            contact.append(min(hits))
    if incomplete or not paths or any(z.shape == "unknown" and z.command in TOLL for z in nearby):
        kind = "unknown"
    elif not any(z.command in TOLL for z in nearby):
        kind = "no_action"
    elif len(contact) == len(paths):
        kind = "all"
    elif contact:
        kind = "partial"
    else:
        kind = "bypass"
    # Limit the experiment to start/end/one-time physical plazas.
    eligible = kind == "all" and all(z.command != "_pay_toll" for z in nearby if z.uid in used)
    return Result(kind, len(paths), len(contact), tuple(sorted(used)),
                  min(contact, default=None), max(contact, default=None), eligible)


def ordinary_truck_rule(fs):
    path = "def/world/traffic_rules.sii"
    arc = next(a for a in reversed(fs.archives) if a.exists(path))
    if arc.is_encrypted(path):
        return False
    text = arc.read_bytes(path).decode("utf8", "replace")
    block = re.search(r"traffic_rule_data\s*:\s*traffic_rule\.escort_only\s*\{([^}]*)}", text)
    if not block:
        return False
    body = block[1]
    return ('rule: "actor_access"' in body and 'str_params[]: "escort_all"' in body
            and re.findall(r"num_params\[\]:\s*(\d+)", body) == ["1", "1", "1", "0"]
            and "traffic_rule.excl_nav" in body)


def analyse(index, side, archives, zones, linear=False):
    results = {}
    unrestricted = {}
    details = {}
    with LayeredScsFs(archives, partial_policy="partial_isolate") as fs:
        exclude_escort = ordinary_truck_rule(fs)
        for uid, origin, layer, name in side.execute(
                "SELECT uid,origin,layer,path FROM prefab JOIN source ON ppd=id"):
            k = unsigned(uid)
            attrs = index.get_prefab_attrs(k)
            if not attrs or not attrs[0] & 2:
                continue
            archive = fs.archives[layer]
            if archive.is_encrypted(name):
                raise ValueError("resource no longer available")
            raw = archive.read_bytes(name)
            ppd = parser.parse_ppd(raw)
            anchor = side.execute("SELECT node FROM member WHERE prefab=? AND idx=?", (uid, origin)).fetchone()[0]
            ref = index._conn.execute("SELECT x,z,qw,qy FROM nodes WHERE uid=?", (anchor,)).fetchone()
            node = ppd.nodes[origin]

            def transform(x, z):
                return parser.transform_ppd_point_to_world(x, z, *ref, node)[:2]

            header = struct.unpack_from("<24I", raw)
            rules = [parser.decode_token64(struct.unpack_from("<Q", raw, header[13]+132*c+120)[0])
                     for c in range(header[2])]
            internal = Counter(parser.decode_token64(struct.unpack_from("<Q", raw, header[21]+48*n+4)[0])
                               for n in range(header[9]))
            curves = [curve_points(raw, header[13]+132*c.index, c, transform, linear)
                      for c in ppd.nav_curves]
            paths, incomplete = directed_paths(ppd)
            center = index._conn.execute("SELECT x,z FROM prefabs WHERE uid=?", (uid,)).fetchone()
            radius = max((math.dist(p, center) for curve in curves for p in curve), default=0)
            nearby = []
            for zone in zones.values():
                if not zone.points:
                    continue
                # Bounding discs only prune impossible intersections; never classify by proximity.
                reach = max(math.dist(p, zone.points[0]) for p in zone.points) + zone.radius
                if math.dist(center, zone.points[0]) <= radius + reach + 1:
                    nearby.append(zone)
            details[k] = internal, nearby
            for (i, j), legs in paths.items():
                lines = []
                ordinary = []
                for leg in legs:
                    if any(math.dist(curves[a][-1], curves[b][0]) > .25 for a, b in zip(leg, leg[1:])):
                        incomplete.add(i)
                    line = [p for c in leg for p in curves[c]]
                    if any(index.first_untrusted_fraction(*a, *b) is not None for a, b in zip(line, line[1:])):
                        incomplete.add(i)
                    lines.append(line)
                    if not exclude_escort or not any(rules[c] == "escort_only" for c in leg):
                        ordinary.append(line)
                unrestricted[k, i, j] = classify(lines, nearby, i in incomplete)
                results[k, i, j] = classify(ordinary, nearby, i in incomplete)
    return results, details, unrestricted
