"""RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only
Independent read-only plaza projection and generation-bound side database.
"""

from __future__ import annotations
from bisect import bisect_left
import json
import logging
import math
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from functools import lru_cache
from itertools import accumulate, pairwise
from .map_index import MapIndex
from .geometry import angle_between_xz_deg
from .toll_data import signed, unsigned, SIDE_VERSION, build_side, road_axes

logger = logging.getLogger(__name__)

DISPLAY_TRACKING = frozenset({"lateral", "lateral_diverging", "reacquiring", "grade_drift"})
TRACKING_ONLY = DISPLAY_TRACKING | {"height_drift"}
TRACKING_HEIGHT_LIMIT_M = 2.5


def resolve(first, last, road):
    common = set(first) & set(last)
    if len(common) > 1 or (common and road):
        return None, "ambiguous"
    if not common:
        return None, "" if road else "road_or_binding"
    (key,) = common
    i, trust, ee, flagged = first[key]
    j = last[key][0]
    if trust & 31 or min(i, j) < 0:
        return None, "topology"
    if f"{i}->{j}" not in ee:
        return None, "direction"
    return (key, i, j, flagged), ""


def road_line(index, a, b, length):
    """Orient endpoint yaw axes along travel, independent of road storage order."""
    points = [index.get_node_xy(n) for n in (a, b)]
    dx, dz = (v - u for u, v in zip(*points))
    rotations = [
        index._conn.execute("SELECT qw,qy FROM nodes WHERE uid=?", (signed(n),)).fetchone()
        for n in (a, b)
    ]
    axes = road_axes(dx, dz, length, *rotations)
    if not axes:
        return None
    steps = math.ceil(length)
    line = []
    for j in range(steps + 1):
        t = j / steps
        s = 1 - t
        line.append(
            tuple(
                start + t * t * (1 + 2 * s) * delta + length * t * s * (s * u - t * v)
                for start, delta, u, v in zip(points[0], (dx, dz), *axes)
            )
        )
    return line


def road_height(index, a, b, p, q, fraction):
    """Interpolate the road centre, without fitting the curve to the truck."""
    linear = p[1] + (q[1] - p[1]) * fraction
    if index.side is None:
        return linear
    profile = index.grade(a, b)
    if profile is None:
        return linear
    pieces, rise_in, rise_out = profile
    # The route matcher reports horizontal arc fraction, whereas the Hermite
    # samples in road_line are equally spaced in the curve parameter.
    i = min(bisect_left(pieces, fraction, key=lambda piece: piece[2]), len(pieces) - 1)
    _, lo, hi = pieces[i]
    t = (i + (fraction - lo) / (hi - lo)) / len(pieces)
    s = 1 - t
    return p[1] + t * t * (1 + 2 * s) * (q[1] - p[1]) + t * s * (s * rise_in - t * rise_out)


def interpolate(index, window):
    a, b = window.coords[window.best_local_i : window.best_local_i + 2]
    p, q = index.get_node_xyz(a[1]), index.get_node_xyz(b[1])
    if not p or not q:
        return None
    return road_height(index, a[1], b[1], p, q, window.proj_t)


@dataclass(frozen=True)
class Road:
    key: tuple
    start: tuple
    end: tuple

    def error(self, x, y, z, fx, fz, *, index=None):
        best = self._chord_error(x, y, z, fx, fz)
        if index is None or index.side is None:
            return best
        pieces = index.line(*self.key, index.get_road_length_between(*self.key))
        if not pieces:
            return best
        # Keep existing chord vetoes. Also check the actual curve and its
        # local direction, without projecting past either end of the road.
        for ((sx, sz), (ex, ez)), lo, hi in pieces:
            dx, dz = ex - sx, ez - sz
            length_sq = dx * dx + dz * dz
            along = (x - sx) * dx + (z - sz) * dz
            if not 0 <= along <= length_sq or fx * dx + fz * dz < 0.8 * math.sqrt(length_sq):
                continue
            t = along / length_sq
            lateral = math.hypot(x - sx - t * dx, z - sz - t * dz)
            if lateral < best:
                expected = road_height(index, *self.key, self.start, self.end, lo + t * (hi - lo))
                if abs(y - expected) <= 2:
                    best = lateral
        return best

    def _chord_error(self, x, y, z, fx, fz):
        sx, sy, sz = self.start
        dx, dy, dz = (b - a for a, b in zip(self.start, self.end))
        length = math.hypot(dx, dz)
        if length < 0.1 or (fx * dx + fz * dz) < 0.8 * length:
            return math.inf
        t = ((x - sx) * dx + (z - sz) * dz) / length**2
        if not 0 <= t <= 1 or abs(y - sy - t * dy) > 2:
            return math.inf
        return math.hypot(x - sx - t * dx, z - sz - t * dz)


def tangent(a, b):
    return b[0] - a[0], b[1] - a[1]


def single_exit(index, a, b):
    move, reason = index.movement(a, b)
    if reason or not move or move[3]:
        return False
    exits = index.owners(a)[move[0]][2]
    return sum(key.startswith(f"{move[1]}->") for key in exits) == 1


def road_seam_aligned(index, nodes, points):
    """Use the same sampled curves as vehicle projection at an ordinary road seam."""
    a, b, c = nodes
    p, q, r = points
    incoming = index.line(a, b, index.get_road_length_between(a, b))
    outgoing = index.line(b, c, index.get_road_length_between(b, c))
    if incoming == () or outgoing == ():
        return False  # A curve crosses an untrusted sector.
    if incoming and outgoing:
        # About 10 m on each side. The first metre alone shares the node yaw,
        # whereas whole-road chords exaggerate the turn on long curved ramps.
        (p, _), _, _ = incoming[-min(10, len(incoming))]
        (_, r), _, _ = outgoing[min(10, len(outgoing)) - 1]
    return angle_between_xz_deg(*tangent(p, q), *tangent(q, r)) <= 35


def connector_aligned(index, nodes, points, leaving, last, position, forward):
    """Check a single-exit connector against the road's local direction of travel."""
    a, b, c = nodes
    p, q, r = points
    if angle_between_xz_deg(*tangent(p, q), *tangent(q, r)) <= 35:
        return True
    # A long curved road's chord can point away from the connector. Require
    # independent agreement of curve, truck heading and forward motion.
    edge = (b, c) if leaving else (a, b)
    attrs = index.get_directional_road_attrs(*edge)
    if not forward or not attrs or attrs[1] < 1:
        return False
    line = index.line(*edge, attrs[3])
    if not line:
        return False
    span = min(10, len(line))
    if leaving:
        (_, r), _, _ = line[span - 1]
    else:
        (p, _), _, _ = line[-span]
    incoming, outgoing = tangent(p, q), tangent(q, r)
    if angle_between_xz_deg(*incoming, *outgoing) > 35:
        return False
    # While straddling the seam, the truck may still follow the incoming
    # leg. Heading and measured displacement must agree on the same leg.
    motion = tangent(last[1:], position)
    return any(
        angle_between_xz_deg(*forward, *leg) <= 12 and angle_between_xz_deg(*motion, *leg) <= 12
        for leg in (incoming, outgoing)
    )


def continuation(index, key, i, other, last, x, z, *, forward=None):
    """Recognize two projections of one continuous path at a shared endpoint."""
    if not last:
        return False
    if other.key == key[i + 1 : i + 3]:
        start = i
    elif i > 0 and other.key == key[i - 1 : i + 1]:
        start = i - 1
    else:
        return False
    a, b, c = key[start : start + 3]
    if last[0] not in (start, i) or any(key.count(n) != 1 for n in (a, b, c)):
        return False
    p, q, r = (index.get_node_xy(n) for n in (a, b, c))
    if (
        math.dist(q, (x, z)) > 12
        or index.first_untrusted_fraction(*p, *q) is not None
        or index.first_untrusted_fraction(*q, *r) is not None
    ):
        return False
    # Check the junction has no additional physical outgoing road, even outside the route.
    uid = signed(b)
    roads = index._conn.execute(
        "SELECT start_uid,end_uid FROM roads WHERE start_uid=? OR end_uid=?", (uid, uid)
    ).fetchall()
    owners = index.owners(b)
    if owners:
        if len(owners) != 1 or len(roads) != 1 or last[0] != start:
            return False
        if start == i:
            # Leaving the connector: the next road also projects onto the truck.
            connected = (
                signed(c) in roads[0]
                and index.movement(b, c) == (None, "")
                and single_exit(index, a, b)
            )
        else:
            # Entering the connector: only the road matched last frame can overlap.
            connected = (
                signed(a) in roads[0]
                and index.movement(a, b) == (None, "")
                and single_exit(index, b, c)
            )
        return connected and connector_aligned(
            index, (a, b, c), (p, q, r), start == i, last, (x, z), forward
        )
    # Ordinary road seams have exactly two incident roads, in either storage order.
    return (
        len(roads) == 2
        and {u if v == uid else v for u, v in roads} == {signed(a), signed(c)}
        and index.movement(a, b) == (None, "")
        and index.movement(b, c) == (None, "")
        and road_seam_aligned(index, (a, b, c), (p, q, r))
    )


class PositionGate:
    def __init__(self):
        # Snapshot the attempted projection even when rejection resets the
        # tracking state. These diagnostics never participate in admission.
        self.projection = {}
        self.reset()

    def reset(self):
        self.route = None
        self.last = None
        self.count = 0
        self.previous_road = None
        self.hint = None
        self.window = None
        self.lateral_anchor = None
        self.height_delta = None
        self.expected_height = None

    def _can_track_approach(self, index, previous, edge, attrs):
        """Only follow a small excursion on the same unique, directed motorway curve."""
        w = self.window
        if (
            not previous or previous.best_abs_idx != w.best_abs_idx
            or self.previous_road != edge or not attrs or attrs[0] < 4 or attrs[1] < 2
            or w.proj_t <= previous.proj_t or w.best_ang > 12
            or any(self.route.count(node) != 1 for node in edge)
            or not index.line(*edge, attrs[3])
        ):
            return False
        if self.lateral_anchor is None:
            if self.count < 3 or previous.best_lat > 12:
                return False
            self.lateral_anchor = previous.best_lat
        return w.best_lat - self.lateral_anchor <= 1.2 and w.best_lat - previous.best_lat <= 0.4

    def check(self, index, args, y, now, *, track_display=False, track_audio=False):
        self.projection = {}
        hint, last, road = self.hint, self.last, self.previous_road
        nodes, x, z, fx, fz = args
        key = tuple(n.node_uid for n in nodes)
        if self.route != key:
            self.reset()
            self.route = key
            last = road = None
            index.reset_tracking("pose")
        if len(key) < 2 or y is None or not math.isfinite(y):
            self.reset()
            return "missing_pose"
        previous = self.window
        w = index._project_truck_route_window(*args, track_key="pose")
        self.window = w
        self.projection = {
            "projection_error": w.error_reason,
            "lateral_m": w.best_lat if math.isfinite(w.best_lat) else None,
            "heading_error_deg": w.best_ang if math.isfinite(w.best_ang) else None,
            "road": key[w.best_abs_idx : w.best_abs_idx + 2] if w.coords else None,
        }
        if w.in_untrusted_sector:
            self.reset()
            return "untrusted_sector"
        if w.error_reason or not math.isfinite(w.best_lat) or not 0 <= w.best_ang <= 45:
            return self.reject(now, key, last, road, "pose")
        expected = interpolate(index, w)
        if expected is None or not math.isfinite(expected):
            self.reset()
            return "height"
        delta = y - expected
        self.projection["height_error_m"] = delta
        height_drift = abs(delta) > 2
        follow_grade = False
        if height_drift:
            # Only an existing lock may follow a smoothly changing residual
            # on a descent. A step in elevation could indicate another deck.
            follow_grade = (
                track_display and self.height_delta is not None
                and abs(delta - self.height_delta) <= 0.25
                and previous.best_abs_idx == w.best_abs_idx
                and expected < self.expected_height
            )
            # Otherwise suspend the icon. The same directed-road checks below
            # still apply before retaining a recovery anchor or active audio.
            if not (track_display or track_audio) or abs(delta) > TRACKING_HEIGHT_LIMIT_M or w.best_lat > 12:
                self.reset()
                return "height"
        i = w.best_abs_idx
        edge = key[i : i + 2]
        attrs = index.get_directional_road_attrs(*edge)
        tracking = height_drift or w.best_lat > 12 or self.lateral_anchor is not None
        if tracking and (
            not (track_display or track_audio) or not self._can_track_approach(index, previous, edge, attrs)
        ):
            return self.reject(now, key, last, road, "height" if height_drift else "pose")
        if self.last is not None:
            last_i, lx, lz = self.last
            if not 0 <= i - last_i <= 2 or math.hypot(x - lx, z - lz) > 12:
                self.reset()
                return "jump"
        for other in index.nearby(x, z, radius=max(14, w.best_lat + 1.5)):
            if other is None:
                self.reset()
                return "untrusted_neighbor"
            if other.key == edge:
                continue
            if other.error(x, y, z, fx, fz, index=index) <= w.best_lat + 1.5:
                if not tracking and continuation(index, key, i, other, self.last, x, z, forward=(fx, fz)):
                    continue
                self.projection["competing_road"] = other.key
                return self.reject(now, key, last, road, "competing")
        if self.previous_road and self.previous_road != edge:
            old_end = self.previous_road[1]
            if old_end not in key[: i + 1]:
                self.reset()
                return "discontinuous"
        self.last = (i, x, z)
        self.height_delta = delta
        self.expected_height = expected
        if height_drift or w.best_lat > 12:
            # A continuation sample cannot authorize a new reminder.
            self.count = 0
            if height_drift:
                return "grade_drift" if follow_grade else "height_drift"
            if w.best_lat > previous.best_lat and w.best_ang >= previous.best_ang:
                return "lateral_diverging"
            return "lateral"
        if attrs:
            self.previous_road = edge
        self.count += 1
        if self.count >= 3 and self.previous_road:
            self.lateral_anchor = None
            return ""
        if tracking:
            return "reacquiring"
        if hint and self.last:
            stamp, route, previous, edge = hint
            pos = self.last[0]
            if (
                route == key
                and now - stamp <= 0.6
                and pos == previous[0] + 1
                and key[pos - 1 : pos + 1] == edge
                and key.count(edge[1]) == 1
                and math.dist(previous[1:], (x, z)) <= 12
                and index.movement(*key[pos : pos + 2])[0]
            ):
                if self.count >= 3:
                    self.previous_road = edge
                    self.hint = None
                    return ""
                self.hint = hint
        return "cold"

    def reject(self, now, key, last, road, reason):
        same = self.route == key
        self.reset()
        if same and road and last:
            self.hint = (now, key, last, road)
        return reason


@dataclass(frozen=True)
class Approach:
    station: tuple
    occurrence: int
    distance: float
    highway: bool
    reason: str = ""
    branch: str = ""


class TollIndex(MapIndex):
    side = None

    def validate(self, path, allow_partial=False):
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("附表损坏")
            identity = db.execute("SELECT * FROM identity").fetchall()
            members = db.execute("SELECT count(*) FROM member").fetchone()[0]
            count = db.execute("SELECT count(*) FROM passage").fetchone()[0]
            if identity != [
                (
                    self.map_fingerprint,
                    self.parser_version,
                    self.schema_version,
                    SIDE_VERSION,
                    members,
                    count,
                )
            ]:
                raise ValueError("收费附表版本或地图不匹配")
            if db.execute("SELECT 1 FROM unavailable LIMIT 1").fetchone() and not (
                allow_partial and self.is_partial_index
            ):
                raise ValueError("不可读资源要求智能兼容")
            roads = self._conn.execute("SELECT count(*) FROM roads").fetchone()[0]
            if db.execute("SELECT count(*) FROM vicinity").fetchone()[0] != roads:
                raise ValueError("竞争道路索引不完整")
            if db.execute(
                """SELECT 1 FROM passage p LEFT JOIN prefab f ON f.uid=p.prefab
                    LEFT JOIN source s ON s.id=f.ppd WHERE p.allowed AND
                    (s.id IS NULL OR f.trust & 31 OR p.ordinary<1 OR p.zones='[]') LIMIT 1"""
            ).fetchone():
                raise ValueError("收费通路来源缺失")
            db.execute("SELECT points FROM arm LIMIT 1")
            db.execute("SELECT node,tx,ty,tz FROM node_tangent LIMIT 1")
            db.execute("SELECT uid FROM vicinity WHERE minx<=0 LIMIT 1")
            db.execute("SELECT allowed,zones FROM passage LIMIT 1")
        finally:
            db.close()

    def attach(self, path):
        self.side_path = path
        self.stamp = self.side_stamp()
        self.side = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False
        )
        self.bindings = {}
        self.line = lru_cache(96)(self._line)
        self.grade = lru_cache(96)(self._grade)
        self.roads = lru_cache(256)(self._roads)
        self.arms = lru_cache(16)(self._arms)
        self.reset_pose()

    def reset_pose(self):
        self.gate = PositionGate()
        self.reset_tracking()
        self.fork = None
        self.choice = None
        self.observations = 0
        self.observed_at = None

    def side_stamp(self):
        s = self.side_path.stat()
        return s.st_ino, s.st_size, s.st_mtime_ns

    def close(self):
        if self.side is not None:
            self.side.close()
            self.side = None
            for cache in (self.line, self.grade, self.roads, self.arms):
                cache.cache_clear()
        super().close()

    def _roads(self, uid):
        row = self._conn.execute(
            """SELECT start_uid,end_uid,right_lanes,left_lanes,trust_flags
          FROM roads JOIN road_attrs ON road_uid=roads.uid WHERE roads.uid=?""",
            (uid,),
        ).fetchone()
        a, b, right, left, trust = row
        a, b = unsigned(a), unsigned(b)
        p, q = self.get_node_xyz(a), self.get_node_xyz(b)
        if trust or not p or not q:
            return None
        result = []
        if right:
            result.append(Road((a, b), p, q))
        if left:
            result.append(Road((b, a), q, p))
        return result

    def nearby(self, x, z, *, radius=14):
        for (uid,) in self.side.execute(
            """SELECT uid FROM vicinity WHERE minx<=? AND maxx>=?
            AND minz<=? AND maxz>=?""",
            (x + radius, x - radius, z + radius, z - radius),
        ):
            roads = self.roads(uid)
            if roads is None:
                yield None
            else:
                yield from roads

    def owners(self, node):
        if node not in self.bindings:
            result = {}
            for raw, i, trust in self.side.execute(
                "SELECT prefab,idx,trust FROM member JOIN prefab ON uid=prefab WHERE node=?",
                (signed(node),),
            ):
                uid = unsigned(raw)
                row = self._conn.execute(
                    "SELECT entry_exit_json FROM prefabs WHERE uid=?", (raw,)
                ).fetchone()
                attrs = self.get_prefab_attrs(uid)
                result[uid] = i, trust, json.loads(row[0]), bool(attrs and attrs[0] & 2)
            if len(self.bindings) >= 1024:
                self.bindings.clear()
            self.bindings[node] = result
        return self.bindings[node]

    def movement(self, a, b):
        road = self.get_directional_road_attrs(a, b)
        if self.has_untrusted_road_between(a, b):
            return None, "road_trust"
        return resolve(self.owners(a), self.owners(b), road and road[1] > 0)

    def _is_valid_contiguous_step(self, a, x, z, b, nx, nz):
        ok, reason = super()._is_valid_contiguous_step(a, x, z, b, nx, nz)
        if reason == "disconnected_route_gap":
            move, error = self.movement(a, b)
            if move and not error:
                return True, ""
        return ok, reason

    def _grade(self, a, b):
        attrs = self.get_directional_road_attrs(a, b)
        if not attrs or attrs[0] < 4 or attrs[1] < 2:
            return None
        length = attrs[3]
        pieces = self.line(a, b, length)
        if not pieces or len(pieces) != math.ceil(length):
            return None
        dx, dz = tangent(self.get_node_xy(a), self.get_node_xy(b))
        chord = math.hypot(dx, dz)
        rises = []
        for node in (a, b):
            axis = self.side.execute(
                "SELECT tx,ty,tz FROM node_tangent WHERE node=?", (signed(node),)
            ).fetchone()
            if not axis or None in axis or not 0.99 <= math.hypot(*axis) <= 1.01:
                return None
            tx, ty, tz = axis
            along = tx * dx + tz * dz
            if abs(ty) > 0.2 or abs(along) < 0.1 * chord:
                return None
            rises.append(length * (ty if along > 0 else -ty))
        return pieces, rises[0], rises[1]

    def _line(self, a, b, length):
        if not length or length > 3000 or self.movement(a, b) != (None, ""):
            return None
        points = road_line(self, a, b, length)
        if not points:
            return None
        pairs = [(p, q) for p, q in pairwise(points) if math.dist(p, q) > 0.001]
        distances = list(accumulate((math.dist(p, q) for p, q in pairs), initial=0.0))
        if not pairs or abs(distances[-1] - length) > max(0.25, 0.01 * length):
            return None
        if any(self.first_untrusted_fraction(*p, *q) is not None for p, q in pairs):
            return ()  # A known boundary must never fall back to the chord.
        fractions = [d / distances[-1] for d in distances]
        return list(zip(pairs, fractions, fractions[1:]))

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
            length = self.get_road_length_between(a, b)
            if math.dist(p, (truck_x, truck_z)) > (length or math.dist(p, q)) + 66:
                continue
            pieces = self.line(a, b, length)
            if pieces is None:
                pieces = [((p, q), 0.0, 1.0)]
            for (u, v), lo, hi in pieces:
                # Outside the base matcher's 65 m radius a piece cannot be accepted.
                if (
                    max(u[0], v[0]) < truck_x - 65
                    or min(u[0], v[0]) > truck_x + 65
                    or max(u[1], v[1]) < truck_z - 65
                    or min(u[1], v[1]) > truck_z + 65
                ):
                    continue
                mapping[len(expanded)] = i, lo, hi
                expanded.extend(((pos, a, u, d), (nxt, b, v, e), (nxt, b, None, e)))
        slot, absolute, t, lat, ang, score = super()._match_truck_in_slots(
            expanded, truck_x, truck_z, forward_x, forward_z, last_abs_idx
        )
        if slot < 0:
            return slot, absolute, t, lat, ang, score
        original, lo, hi = mapping[slot]
        return original, absolute, lo + t * (hi - lo), lat, ang, score

    def _arms(self, uid, entry):
        return {
            dst: json.loads(points)
            for dst, points in self.side.execute(
                "SELECT destination,points FROM arm WHERE prefab=? AND entry=?", (signed(uid), entry)
            )
        }

    def branch(self, now, move, exits, position, occurrence):
        uid, entry, dest, _ = move
        identity = (uid, entry, dest, occurrence)
        arms = self.arms(uid, entry)
        if set(arms) != exits:
            return "unknown_arm"
        distances = sorted((line_distance(position, line), k) for k, line in arms.items())
        near, choice = distances[0]
        if near > 4 or distances[1][0] - near <= 1.5:
            choice = None
        if (
            self.fork != identity
            or self.choice != choice
            or not 0 < now - self.observed_at <= 0.20000001
        ):
            self.observations = 0
        self.fork, self.choice, self.observed_at = identity, choice, now
        self.observations += 1
        if choice is not None and choice != dest:
            return "branch_conflict"
        return "" if choice == dest and self.observations >= 3 else "branch_wait"

    def locate(self, now, args, y, *, track_display=False, track_audio=False):
        reason = self.gate.check(self, args, y, now, track_display=track_display, track_audio=track_audio)
        if reason in TRACKING_ONLY:
            # Re-scan the live corridor, including topology, isolation and fork checks.
            hit, blocked = self.scan(self.gate.window, now, args[1:3])
            if blocked or not hit or hit.branch:
                self.reset_pose()
                return None, blocked or "branch_wait"
            return hit, reason
        if reason:
            self.fork = None
            return None, reason
        return self.scan(self.gate.window, now, args[1:3])

    def scan(self, window, now, position):
        # A multi-exit approach is unresolved until the selected arm is proven.
        # Internal parallel lanes for one directed pair are classified at build time.
        distance = 0.0
        branch = ""
        evidence = ""
        coords = window.coords[window.best_local_i :]
        highway = False
        for step, (start, end) in enumerate(pairwise(coords)):
            occurrence, a, x, z, _ = start
            _, b, nx, nz, _ = end
            if step >= 96:
                return None, "budget"
            if distance > 2000:
                return None, "outside"
            arc, _ = self._segment_arc_length(a, x, z, b, nx, nz)
            if not step:
                arc *= 1 - window.proj_t
            if window.safe_end_dist_m is not None and distance + arc > window.safe_end_dist_m + 0.01:
                return None, "boundary"
            move, reason = self.movement(a, b)
            if reason or self.has_untrusted_outgoing_road_from_node(a):
                return None, reason or "unknown_road"
            if (
                not move
                and self._untrusted_sectors
                and self.line(a, b, self.get_road_length_between(a, b)) == ()
            ):
                return None, "boundary"
            if not step:
                attrs = self.get_directional_road_attrs(a, b)
                highway = bool(attrs and attrs[0] >= 4)
            if move:
                uid, i, j, flag = move
                exits = {int(k.split("->")[1]) for k in self.owners(a)[uid][2] if k.startswith(f"{i}->")}
                if flag:
                    row = self.side.execute(
                        "SELECT allowed,zones FROM passage WHERE prefab=? AND entry=? AND destination=?",
                        (signed(uid), i, j),
                    ).fetchone()
                    if not row or not row[0]:
                        return None, "no_plaza_action"
                    station = (tuple(json.loads(row[1])), uid, i, j)
                    if len(exits) > 1:
                        siblings = self.side.execute(
                            "SELECT destination,allowed,zones FROM passage WHERE prefab=? AND entry=?",
                            (signed(uid), i),
                        )
                        if {k for k, ok, zones in siblings if ok and zones == row[1]} != exits:
                            branch = "unknown_exit"
                    if not step:
                        return Approach(station, occurrence, 0.0, False, "inside"), "inside"
                    return (
                        Approach(station, occurrence, round(distance, 2), highway, branch, evidence),
                        branch,
                    )
                if len(exits) > 1:
                    evidence = f"{uid}:{i}->{j}"
                    if step:
                        branch = "branch_wait"
                    else:
                        branch = self.branch(now, move, exits, position, occurrence)
                        evidence += f" {self.choice}/{self.observations}"
            distance += arc
        return None, window.break_reason or "no_plaza"


def line_distance(pos, line):
    best = math.inf
    for (x, z), (u, v) in pairwise(line):
        dx, dz = u - x, v - z
        length = dx * dx + dz * dz
        if length > 0:
            t = max(0.0, min(1.0, ((pos[0] - x) * dx + (pos[1] - z) * dz) / length))
            best = min(best, math.hypot(pos[0] - x - t * dx, pos[1] - z - t * dz))
    return best


class TollStore:
    """One cancellable worker per generation. Publication shares the engine lock."""

    def __init__(self, lock, detect):
        self.lock = lock
        self.detect = detect
        self.workers = set()
        self.cancel = None
        self.index = None
        self.state = "waiting"

    def reset(self):
        if self.cancel:
            self.cancel.set()
        self.cancel = None
        if self.index:
            self.index.close()
            self.index = None
        self.state = "waiting"

    def fail(self):
        self.reset()
        self.state = "failed"

    def ensure(self, main, env, allow_partial):
        if self.state == "waiting" and main.is_loaded and main._sqlite_path and env:
            self.cancel = threading.Event()
            self.state = "checking"
            worker = threading.Thread(
                target=self._prepare,
                args=(main._sqlite_path, env, self.cancel, allow_partial),
                name="TollIndex",
                daemon=True,
            )
            self.workers.add(worker)
            worker.start()
        if self.index and (self.index.file_changed() or self.index.side_stamp() != self.index.stamp):
            self.fail()
        return self.index

    def _prepare(self, path, env, cancel, allow_partial):
        index = None
        dest = path.with_suffix(".toll.sqlite")
        temp = dest.with_name(dest.name + "." + uuid.uuid4().hex + ".tmp")
        stage = "主地图校验"
        try:
            index = TollIndex.load_runtime(path, env)
            if not index.is_loaded:
                raise ValueError(f"主地图校验失败 {index.load_error}")
            stage = "缓存校验"
            try:
                index.validate(dest, allow_partial)
            except (sqlite3.Error, ValueError, OSError) as exc:
                with self.lock:
                    if cancel.is_set():
                        return
                    self.state = "building"
                if dest.exists():
                    logger.info("收费附表缓存校验失败，重新构建 %s: %s", type(exc).__name__, exc)
                stage = "构建临时库"
                build_side(index, env.archives, temp, cancel, allow_partial=allow_partial)
                stage = "临时库校验"
                index.validate(temp, allow_partial)
            if cancel.is_set():
                return
            stage = "环境复核"
            current = self.detect()
            with self.lock:
                if cancel.is_set():
                    return
                if (
                    current.errors
                    or current.map_fingerprint != env.map_fingerprint
                    or index.file_changed()
                ):
                    self.state = "stale"
                    return
                if temp.exists():
                    stage = "发布"
                    temp.replace(dest)
                stage = "只读挂载"
                index.attach(dest)
                self.index = index
                index = None
                self.state = "ready"
        except Exception as exc:
            with self.lock:
                if not cancel.is_set():
                    self.state = "failed"
                    logger.warning("收费附表加载失败 %s [%s] %s", type(exc).__name__, stage, exc)
        finally:
            if index:
                index.close()
            try:
                temp.unlink(missing_ok=True)
            finally:
                with self.lock:
                    self.workers.discard(threading.current_thread())
