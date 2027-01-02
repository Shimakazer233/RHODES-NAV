"""RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only
Extract trusted plaza movements from the effective resource layers, off the SDK thread.
"""

from __future__ import annotations
import json
import logging
import math
import re
import sqlite3
import struct
from collections import Counter, defaultdict
from dataclasses import dataclass
from . import scs_map_parser as parser
from .geometry import quat_norm, rotate_vec3_by_quat
from .map_builder import i64_to_u64 as unsigned, u64_to_i64 as signed
from .scs_archive import LayeredScsFs

logger = logging.getLogger(__name__)
# v5 retains the vertical component of trusted motorway node rotations.
SIDE_VERSION = 5
TOLL = {"toll_start", "toll_end", "toll_onetime", "_pay_toll"}
WEIGHT = {"weigh_req", "weigh_check"}
SCHEMA = """
CREATE TABLE identity(fingerprint TEXT, parser TEXT, schema_version TEXT, version INTEGER, members INTEGER, movements INTEGER);
CREATE TABLE node_tangent(node INTEGER PRIMARY KEY, tx REAL, ty REAL, tz REAL);
CREATE TABLE passage(prefab INTEGER, entry INTEGER, destination INTEGER, kind TEXT,
                     allowed INTEGER, all_allowed INTEGER, zones TEXT, paths TEXT, ordinary INTEGER,
                     PRIMARY KEY(prefab,entry,destination));
CREATE TABLE arm(prefab INTEGER, entry INTEGER, destination INTEGER, points TEXT,
                 PRIMARY KEY(prefab,entry,destination));
CREATE VIRTUAL TABLE vicinity USING rtree(uid,minx,maxx,minz,maxz);
CREATE TABLE source(id INTEGER PRIMARY KEY, layer INTEGER, path TEXT);
CREATE TABLE unavailable(path TEXT PRIMARY KEY);
CREATE TABLE prefab(uid INTEGER PRIMARY KEY, sector INTEGER, ppd INTEGER, origin INTEGER,
                    trust INTEGER, error REAL);
CREATE TABLE member(node INTEGER, prefab INTEGER, idx INTEGER,
                    PRIMARY KEY(node,prefab), UNIQUE(prefab,idx));
CREATE TABLE action_def(token TEXT PRIMARY KEY, command TEXT, source INTEGER, defaults TEXT);
CREATE TABLE zone(uid INTEGER PRIMARY KEY, source INTEGER, flags INTEGER, nodes TEXT,
                  xyz TEXT, radius REAL, shape TEXT);
CREATE TABLE action(uid INTEGER, ordinal INTEGER, token TEXT, overrides TEXT,
                    PRIMARY KEY(uid,ordinal));
"""


_STRING = r'"(?:\\.|[^"\\])*"'
_COMMENTS = re.compile(rf'{_STRING}|//[^\n]*|#[^\n]*|/\*[\s\S]*?\*/')
_ACTION_HEADER = re.compile(rf'{_STRING}|\btrigger_action\s*:\s*trig_action\.(\w+)\b')
_ACTION_BODY = re.compile(r'\s*\{((?:' + _STRING + r'|[^"{}])*)\}')
_COMMAND = re.compile(rf'{_STRING}|@include\b|\bcommand\s*:\s*(?:"(\w+)"(?=\s|$))?')


def parse_actions(raw):
    text = raw.decode("utf8", errors="replace")
    # Keep quoted display text opaque, including braces and comment markers.
    text = _COMMENTS.sub(lambda match: match[0] if match[0].startswith('"') else " ", text)
    for match in _ACTION_HEADER.finditer(text):
        token = match[1]
        if not token:
            continue
        block = _ACTION_BODY.match(text, match.end())
        if not block:
            yield token, None, "[]"
            continue
        body = block[1]
        commands = [m[1] for m in _COMMAND.finditer(body) if not m[0].startswith('"')]
        # Missing, multiple or indirectly included commands cannot establish pure HUD semantics.
        command = commands[0] if len(commands) == 1 else None
        defaults = re.findall(r"(?m)^\s*((?:num|str)_params)\[\]\s*:\s*([^\r\n]+)", body)
        yield token, command, json.dumps(defaults)


@dataclass(frozen=True)
class ActionDefinition:
    command: str | None
    source: int
    location: str
    defaults: str


def _load_actions(db, fs, effective):
    groups = defaultdict(list)
    for name in sorted(fs.list_dir_merged("def/world")[1]):
        if not (name.startswith("trigger_action") and name.endswith(".sii")):
            continue
        path = "def/world/" + name
        src, data, archive = effective(path)
        if data is None:
            continue
        location = f"{archive}/{path}"
        for token, command, defaults in parse_actions(data):
            groups[token].append(ActionDefinition(command, src, location, defaults))

    definitions = {}
    merged = []
    rejected = []
    for token, group in sorted(groups.items()):
        if len(group) > 1:
            sources = sorted(f"{item.location} ({item.command or 'unknown'})" for item in group)
            detail = f"{token}: {', '.join(sources)}"
            if not all(item.command == "hud_message" for item in group):
                rejected.append(detail)
                continue
            merged.append(detail)
        # Only the command affects toll classification. Preserve a reproducible
        # source/defaults pair for equivalent HUD definitions, even in one file.
        item = min(group, key=lambda entry: (entry.location, entry.defaults))
        if item.command is not None:
            definitions[token] = item.command
            db.execute(
                "INSERT INTO action_def VALUES(?,?,?,?)",
                (token, item.command, item.source, item.defaults),
            )

    if merged:
        logger.info("收费附表合并 %d 组重复动作，全部为纯 HUD 消息：%s", len(merged), " | ".join(merged))
    if rejected:
        raise ValueError("duplicate effective trigger action，拒绝非纯 HUD 或语义不明的重复定义：" + " | ".join(rejected))
    return definitions


def road_axes(dx, dz, length, start_rotation, end_rotation):
    """Orient the two yaw axes along the road, independent of storage order."""
    chord = math.hypot(dx, dz)
    if not 0 < chord <= length + 0.01 or length > min(3000, 2.5 * chord):
        return None
    axes = []
    for w, y in (start_rotation, end_rotation):
        if not 0.95 < math.hypot(w, y) < 1.05:
            return None
        yaw = 2 * math.atan2(y, w)
        tx, tz = math.sin(yaw), math.cos(yaw)
        along = tx * dx + tz * dz
        if abs(along) < 0.1 * chord:
            return None
        axes.append((tx, tz) if along > 0 else (-tx, -tz))
    return axes


def road_bounds(uid, x, z, u, v, length, aw, ay, bw, by):
    # A Hermite arc lies inside the hull of its four Bézier control points.
    # Endpoint-only bounds miss roads that bend into the search radius.
    axes = road_axes(u - x, v - z, length, (aw, ay), (bw, by))
    if not axes:
        return uid, min(x, u), max(x, u), min(z, v), max(z, v)
    (ax, az), (bx, bz) = axes
    xs = (x, u, x + ax * length / 3, u - bx * length / 3)
    zs = (z, v, z + az * length / 3, v - bz * length / 3)
    return uid, min(xs), max(xs), min(zs), max(zs)


def build_side(index, archives, dest, cancel, *, allow_partial=False):
    if dest.exists() or json.loads(index.meta["archives_json"]) != [p.name for p in archives]:
        raise ValueError("地图层序发生变化")
    with LayeredScsFs(archives, partial_policy="partial_isolate") as fs:
        if fs.failed_archives or len(fs.archives) != len(archives):
            raise ValueError("地图挂载不完整")
        db = sqlite3.connect(dest)
        try:
            with db:
                db.executescript(SCHEMA)
                stats = populate(db, index, fs, cancel)
                if stats.get("isolated") and not (allow_partial and index.is_partial_index):
                    raise ValueError("收费动作定义存在不可读覆盖")
                build_paths(index, db, fs, read_zones(db), cancel)
                movements = db.execute("SELECT count(*) FROM passage").fetchone()[0]
                db.execute(
                    "INSERT INTO identity VALUES(?,?,?,?,?,?)",
                    (
                        index.map_fingerprint,
                        index.parser_version,
                        index.schema_version,
                        SIDE_VERSION,
                        stats["members"],
                        movements,
                    ),
                )
                roads = index._conn.execute(
                    """SELECT roads.uid,a.x,a.z,b.x,b.z,length_m,a.qw,a.qy,b.qw,b.qy
                    FROM roads JOIN nodes a ON a.uid=start_uid JOIN nodes b ON b.uid=end_uid"""
                )
                while batch := roads.fetchmany(2048):
                    if cancel.is_set():
                        raise InterruptedError
                    db.executemany("INSERT INTO vicinity VALUES(?,?,?,?,?)", (road_bounds(*r) for r in batch))
        finally:
            db.close()


def populate(db, index, fs, cancel):
    stats = Counter()

    def effective(path):
        # Stop at the winning layer. Never substitute a lower readable archive.
        for layer in reversed(range(len(fs.archives))):
            arc = fs.archives[layer]
            if arc.exists(path):
                if arc.is_encrypted(path):
                    stats["isolated"] += 1
                    db.execute("INSERT INTO unavailable VALUES(?)", (path,))
                    return None, None, arc.path.name
                data = arc.read_bytes(path)
                if not data:
                    raise ValueError("empty effective resource")
                source = db.execute(
                    "INSERT INTO source(layer,path) VALUES(?,?)", (layer, path)
                ).lastrowid
                return source, data, arc.path.name
        raise ValueError("missing effective resource " + path)

    definitions = _load_actions(db, fs, effective)

    sql = index._conn.execute
    highway_nodes = {
        unsigned(node)
        for pair in sql(
            """SELECT start_uid,end_uid FROM roads JOIN road_attrs ON road_uid=uid
               WHERE trust_flags=0 AND ((right_class>=4 AND right_lanes>=2)
                                    OR (left_class>=4 AND left_lanes>=2))"""
        )
        for node in pair
    }
    attrs = {
        unsigned(u): (path, trust, model)
        for u, path, trust, model in sql(
            "SELECT uid,ppd_path,trust_flags,model_token FROM prefabs JOIN prefab_attrs ON uid=prefab_uid"
        )
    }
    blocked = {row[0] for row in sql("SELECT fname FROM untrusted_sectors")}
    ppds = {}
    seen = set()

    def observe(uid, flags, nodes, radius, items):
        uid = signed(uid)
        actions = [(uid, ordinal, token, json.dumps(params)) for ordinal, token, params in items]
        # Never infer the meaning of an unreadable definition from its name.
        # Unresolved actions can invalidate a nearby plaza, even with a readable toll token.
        unresolved = any(token not in definitions for _, _, token, _ in actions)
        if not unresolved and not any(definitions[row[2]] in TOLL | WEIGHT for row in actions):
            return
        xyz = [index.get_node_xyz(n) for n in nodes]
        shape = "unknown"
        if (
            xyz
            and all(xyz)
            and not any(index.is_world_point_in_untrusted_sector(x, z) for x, _, z in xyz)
        ):
            if len(nodes) == 1 and radius > 0:
                shape = "circle_model"
            elif len(nodes) >= 3:
                shape = "polygon_model"
        if unresolved or any(token.startswith("check_") for _, _, token, _ in actions):
            shape = "unknown"
        if not all(xyz) or not xyz:
            raise ValueError("unlocatable trigger")
        if any(
            index.first_untrusted_fraction(a[0], a[2], b[0], b[2]) is not None
            for a, b in zip(xyz, xyz[1:] + xyz[:1])
        ):
            shape = "unknown"
        if len(xyz) == 1 and radius > 0:
            x, _, z = xyz[0]
            if any(
                index.is_world_point_in_untrusted_sector(x + dx, z + dz)
                for dx in (-radius, radius)
                for dz in (-radius, radius)
            ):
                shape = "unknown"
        db.execute(
            "INSERT INTO zone VALUES(?,?,?,?,?,?,?)",
            (uid, sector_id, flags, json.dumps(nodes), json.dumps(xyz), radius, shape),
        )
        db.executemany("INSERT INTO action VALUES(?,?,?,?)", actions)

    for name in fs.list_dir_merged("map/europe")[1]:
        if not name.endswith(".base") or name in blocked:
            continue
        if cancel.is_set():
            raise InterruptedError
        sector_id, data, _ = effective("map/europe/" + name)
        if data is None:
            raise ValueError("unexpected unreadable sector")
        stats["sectors"] += 1
        sector = parser.parse_sector_base(data, on_trigger=observe)
        # A shared UID with multiple source records cannot supply a unique slope.
        tangents = []
        for node in sector.nodes:
            if node.uid not in highway_nodes:
                continue
            rotation = (node.qw, node.qx, node.qy, node.qz)
            norm = quat_norm(*rotation)
            axis = (None, None, None)
            if 0.99 <= norm <= 1.01:
                axis = rotate_vec3_by_quat(0, 0, 1, *(v / norm for v in rotation))
            tangents.append((signed(node.uid), *axis))
        db.executemany(
            """INSERT INTO node_tangent VALUES(?,?,?,?)
               ON CONFLICT(node) DO UPDATE SET tx=NULL,ty=NULL,tz=NULL""",
            tangents,
        )
        for pf in sector.prefabs:
            if pf.uid in seen:
                raise ValueError("duplicate prefab")
            seen.add(pf.uid)
            path, trust, model = attrs[pf.uid]
            if model != pf.model_token:
                raise ValueError("prefab model mismatch")
            if trust & 31:
                stats["blocked"] += 1
                continue
            if path not in ppds:
                src, raw, _ = effective(path)
                if raw is None:
                    raise ValueError("unverified PPD")
                ppds[path] = src, parser.parse_ppd(raw)
            ppd_id, ppd = ppds[path]
            count = len(ppd.nodes)
            if len(pf.node_uids) != count or len(set(pf.node_uids)) != count:
                raise ValueError("invalid member cardinality")
            coords = {}
            for n in pf.node_uids:
                if unsigned(signed(n)) != n:
                    raise ValueError("uid conversion")
                row = sql("SELECT x,z,qw,qy,0 FROM nodes WHERE uid=?", (signed(n),)).fetchone()
                if row:
                    coords[n] = row
            ok, error, reason = parser.verify_prefab_control_nodes_geometry(pf, ppd, coords)
            if not ok:
                raise ValueError(reason)
            db.execute(
                "INSERT INTO prefab VALUES(?,?,?,?,?,?)",
                (signed(pf.uid), sector_id, ppd_id, pf.origin_index, trust, error),
            )
            db.executemany(
                "INSERT INTO member VALUES(?,?,?)",
                [
                    (signed(n), signed(pf.uid), (i + pf.origin_index) % count)
                    for i, n in enumerate(pf.node_uids)
                ],
            )
    if seen != attrs.keys() or stats["sectors"] != int(index.meta["sectors_built_count"]):
        raise ValueError("index coverage mismatch")
    stats["prefabs"] = len(seen)
    stats["members"] = db.execute("SELECT COUNT(*) FROM member").fetchone()[0]
    stats["shared_nodes"] = db.execute(
        "SELECT COUNT(*) FROM (SELECT node FROM member GROUP BY node HAVING COUNT(*)>1)"
    ).fetchone()[0]
    return dict(stats)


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
    for uid, xyz, radius in side.execute("SELECT uid,xyz,radius FROM zone WHERE shape='unknown'"):
        points = tuple((p[0], p[2]) for p in json.loads(xyz))
        zones.setdefault(
            unsigned(uid), Zone(unsigned(uid), "unknown", "", "unknown", points, radius or 0)
        )
    return zones


def subtract(a, b):
    return a[0] - b[0], a[1] - b[1]


def cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def inside(p, vertices):
    x, z = p
    result = False
    for (u, v), (w, y) in zip(vertices, vertices[1:] + vertices[:1]):
        if (v > z) != (y > z) and x < u + (z - v) * (w - u) / (y - v):
            result = not result
    return result


def entry_fraction(a, b, zone):
    delta = subtract(b, a)
    if zone.shape == "circle_model":
        x, z = subtract(a, zone.points[0])
        c = x * x + z * z - zone.radius**2
        if c <= 0:
            return 0.0
        length2 = delta[0] ** 2 + delta[1] ** 2
        proj = x * delta[0] + z * delta[1]
        disc = proj**2 - length2 * c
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
    return -2 * (x * z + w * y), 2 * (x * x + y * y) - 1


def curve_points(raw, offset, curve, transform):
    start, end = curve.start_pos, curve.end_pos
    r1 = tangent(struct.unpack_from("<4f", raw, offset + 40))
    r2 = tangent(struct.unpack_from("<4f", raw, offset + 56))
    length = curve.length_m
    steps = max(1, math.ceil(length))
    points = []
    for j in range(steps + 1):
        t = j / steps
        s = 1 - t
        coords = []
        for axis, component in [(0, 0), (2, 1)]:
            value = (1 + 2 * t) * s * s * start[axis] + (1 + 2 * s) * t * t * end[axis]
            value += length * (t * s * s * r1[component] - t * t * s * r2[component])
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
            return distance + fraction * length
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
    # A nearby weight check is neither a plaza nor a veto on a separate toll action.
    # Require an actual toll contact on every ordinary directed path.
    if incomplete or not paths or any(z.shape == "unknown" for z in nearby):
        kind = "unknown"
    elif not any(z.command in TOLL for z in nearby):
        kind = "no_action"
    elif len(contact) == len(paths):
        kind = "all"
    elif contact:
        kind = "partial"
    else:
        kind = "bypass"
    # Prepaid actions alone do not prove a physical plaza.
    eligible = kind == "all" and all(z.command != "_pay_toll" for z in nearby if z.uid in used)
    return Result(
        kind,
        len(paths),
        len(contact),
        tuple(sorted(used)),
        min(contact, default=None),
        max(contact, default=None),
        eligible,
    )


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
    return (
        'rule: "actor_access"' in body
        and 'str_params[]: "escort_all"' in body
        and re.findall(r"num_params\[\]:\s*(\d+)", body) == ["1", "1", "1", "0"]
        and "traffic_rule.excl_nav" in body
    )


def build_paths(index, side, fs, zones, cancel):
    # Only explicitly dedicated lanes *inside* the plaza may be excluded.
    # Branch geometry outside the plaza always retains all alternatives.
    exclude_escort = ordinary_truck_rule(fs)
    cells = set()
    for uid, x, z in index._conn.execute(
        "SELECT uid,x,z FROM prefabs JOIN prefab_attrs ON uid=prefab_uid WHERE kind_flags&2"
    ):
        for i in range(math.floor(x / 1000) - 1, math.floor(x / 1000) + 2):
            for j in range(math.floor(z / 1000) - 1, math.floor(z / 1000) + 2):
                cells.add((i, j))
    for uid, origin, layer, name in side.execute(
        "SELECT uid,origin,layer,path FROM prefab JOIN source ON ppd=id"
    ):
        if cancel.is_set():
            raise InterruptedError
        k = unsigned(uid)
        x, z, ee = index._conn.execute(
            "SELECT x,z,entry_exit_json FROM prefabs WHERE uid=?", (uid,)
        ).fetchone()
        if (math.floor(x / 1000), math.floor(z / 1000)) not in cells:
            continue
        attrs = index.get_prefab_attrs(k)
        toll = bool(attrs and attrs[0] & 2)
        branching = {i for i, n in Counter(s.split("->")[0] for s in json.loads(ee)).items() if n > 1}
        if not toll and not branching:
            continue
        archive = fs.archives[layer]
        if archive.is_encrypted(name):
            raise ValueError("resource no longer available")
        raw = archive.read_bytes(name)
        ppd = parser.parse_ppd(raw)
        anchor = side.execute(
            "SELECT node FROM member WHERE prefab=? AND idx=?", (uid, origin)
        ).fetchone()[0]
        ref = index._conn.execute("SELECT x,z,qw,qy FROM nodes WHERE uid=?", (anchor,)).fetchone()
        node = ppd.nodes[origin]

        def transform(x, z):
            return parser.transform_ppd_point_to_world(x, z, *ref, node)[:2]

        header = struct.unpack_from("<24I", raw)
        rules = [
            parser.decode_token64(struct.unpack_from("<Q", raw, header[13] + 132 * c + 120)[0])
            for c in range(header[2])
        ]
        curves = [curve_points(raw, header[13] + 132 * c.index, c, transform) for c in ppd.nav_curves]
        paths, incomplete = directed_paths(ppd)
        if not toll:
            for (i, j), legs in paths.items():
                if str(i) not in branching or i in incomplete or len(legs) != 1:
                    continue
                leg = legs[0]
                if any(math.dist(curves[a][-1], curves[b][0]) > 0.25 for a, b in zip(leg, leg[1:])):
                    continue
                points = [p for c in leg for p in curves[c]]
                if not any(
                    index.first_untrusted_fraction(*a, *b) is not None
                    for a, b in zip(points, points[1:])
                ):
                    side.execute("INSERT INTO arm VALUES(?,?,?,?)", (uid, i, j, json.dumps(points)))
            continue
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
        for (i, j), legs in paths.items():
            lines = []
            ordinary = []
            for leg in legs:
                if any(math.dist(curves[a][-1], curves[b][0]) > 0.25 for a, b in zip(leg, leg[1:])):
                    incomplete.add(i)
                line = [p for c in leg for p in curves[c]]
                if any(
                    index.first_untrusted_fraction(*a, *b) is not None for a, b in zip(line, line[1:])
                ):
                    incomplete.add(i)
                lines.append(line)
                if not exclude_escort or not any(rules[c] == "escort_only" for c in leg):
                    ordinary.append(line)
            all_paths = classify(lines, nearby, i in incomplete)
            normal = classify(ordinary, nearby, i in incomplete)
            side.execute(
                "INSERT INTO passage VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    uid,
                    i,
                    j,
                    normal.kind,
                    int(normal.eligible),
                    int(all_paths.eligible),
                    json.dumps(normal.zones),
                    json.dumps(legs),
                    normal.paths,
                ),
            )
