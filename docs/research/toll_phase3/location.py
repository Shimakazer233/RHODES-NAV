"""RHODES-NAV • SPDX-License-Identifier: GPL-3.0-only
Small independent experiments on top of the phase-two road matcher.
"""

import math
from resources import signed

from curve_replay import CurvedIndex, junction_line
from position import PositionGate
from ets2_greenlight.geometry import angle_between_xz_deg


def tangent(a, b):
    return b[0] - a[0], b[1] - a[1]


class SeamIndex(CurvedIndex):
    def prepare_local(self, frames, fs):
        self.prepare(frames)
        self.seams = {}
        for row in frames:
            nodes = [n[0] for n in row.get("nodes_snapshot", ())]
            for prior, a, b in zip(nodes, nodes[1:], nodes[2:]):
                road = self.lines.get((prior, a))
                move, reason = self.movement(a, b)
                if not road or not move or reason or move[3]:
                    continue
                lane = junction_line(self, fs, move)
                if not lane or len(lane) < 2:
                    continue
                start = lane[0]
                axis = tangent(*road[-1][0])
                if (
                    math.dist(start, self.get_node_xy(a)) <= 4
                    and angle_between_xz_deg(*axis, *tangent(*lane[:2])) <= 5
                    and self.first_untrusted_fraction(*lane[0], *lane[1]) is None
                ):
                    self.seams[prior, a, b] = start, axis

    def _match_truck_in_slots(self, slots, truck_x, truck_z, forward_x, forward_z, last_abs_idx):
        match = super()._match_truck_in_slots(
            slots, truck_x, truck_z, forward_x, forward_z, last_abs_idx
        )
        i, pos, t, lat, ang, score = match
        if i > 0 and t <= 0.1 and last_abs_idx in (pos - 1, pos):
            seam = self.seams.get(tuple(n[1] for n in slots[i - 1 : i + 2]))
            if seam and math.dist(seam[0], (truck_x, truck_z)) <= 2:
                ang = angle_between_xz_deg(forward_x, forward_z, *seam[1])
        return i, pos, t, lat, ang, score


def single_exit(index, a, b):
    move, reason = index.movement(a, b)
    if reason or not move or move[3]:
        return False
    exits = index.owners(a)[move[0]][2]
    return sum(key.startswith(f"{move[1]}->") for key in exits) == 1


def continuation(index, key, i, other, last, x, z):
    """Only suppress the outbound road duplicate at a single-exit connector."""
    if not last or last[0] != i or i + 2 >= len(key) or other.key != key[i + 1 : i + 3]:
        return False
    a, b, c = key[i : i + 3]
    if any(key.count(n) != 1 for n in (a, b, c)) or not single_exit(index, a, b):
        return False
    if index.movement(b, c) != (None, "") or len(index.owners(b)) != 1:
        return False
    p, q, r = (index.get_node_xy(n) for n in (a, b, c))
    if (
        math.dist(q, (x, z)) > 12
        or angle_between_xz_deg(*tangent(p, q), *tangent(q, r)) > 35
        or index.first_untrusted_fraction(*p, *q) is not None
        or index.first_untrusted_fraction(*q, *r) is not None
    ):
        return False
    # Check the junction has no additional physical outgoing road, even outside the route.
    uid = signed(b)
    roads = index._conn.execute(
        "SELECT start_uid,end_uid FROM roads WHERE start_uid=? OR end_uid=?", (uid, uid)
    ).fetchall()
    return len(roads) == 1 and signed(c) in roads[0]


class TestGate(PositionGate):
    def __init__(self, anchor=False, merge=False):
        self.anchor = anchor
        self.merge = merge
        self.now = 0.0
        super().__init__()

    def reset(self):
        super().reset()
        self.hint = None

    def check(self, index, args, y, grid, extra=()):
        nodes, x, z, fx, fz = args
        key = tuple(n.node_uid for n in nodes)
        last, road, hint = self.last, self.previous_road, self.hint
        same = self.route == key
        if (
            self.merge
            and same
            and last
            and y is not None
            and any(
                road.key == key[last[0] + 1 : last[0] + 3] and road.error(x, y, z, fx, fz) <= 13.5
                for road in grid.nearby(x, z)
            )
        ):
            # The duplicate must be the *only* road removed. All other competitors survive.
            source = grid

            class LocalGrid:
                def nearby(_, x, z):
                    for other in source.nearby(x, z):
                        if (
                            other.key == key[last[0] + 1 : last[0] + 3]
                            and other.error(x, y, z, fx, fz) <= 13.5
                            and continuation(index, key, last[0], other, last, x, z)
                        ):
                            continue
                        yield other

            # Use the current projected occurrence, never just the last index.
            index._route_tracks["seam_check"] = index._route_tracks.get("pose", ("", None))
            window = index._project_truck_route_window(*args, track_key="seam_check")
            if not window.error_reason and window.best_abs_idx == last[0]:
                grid = LocalGrid()
        reason = super().check(index, args, y, grid, extra)
        if self.anchor and reason in ("pose", "competing") and same and road and last:
            self.hint = (self.now, key, last, road)
        elif self.anchor and reason == "cold" and hint and self.last:
            stamp, route, previous, edge = hint
            pos = self.last[0]
            if (
                route == key
                and self.now - stamp <= 0.6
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
        return reason
