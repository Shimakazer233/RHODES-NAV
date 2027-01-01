"""B1 changes only the membership lookup, including proof at long internal steps."""
import json
from collections import Counter, defaultdict

from resources import base, bind, signed, unsigned


def resolve(first, last, road):
    common = set(first) & set(last)
    if len(common) > 1 or (common and road):
        return None, "ambiguous"
    if not common:
        return None, "" if road else "road_or_binding"
    key, = common
    i, trust, ee, flagged = first[key]
    j = last[key][0]
    if trust & 31 or min(i, j) < 0:
        return None, "topology"
    if f"{i}->{j}" not in ee:
        return None, "direction"
    return (key, i, j, flagged), ""


class DirectedIndex(base.MapIndex):
    def attach(self, side):
        bind(side, self)
        self.side = side
        self.bindings = {}

    def owners(self, node):
        if node not in self.bindings:
            result = {}
            for raw, i, trust in self.side.execute(
                "SELECT prefab,idx,trust FROM member JOIN prefab ON uid=prefab WHERE node=?",
                (signed(node),)
            ):
                uid = unsigned(raw)
                row = self._conn.execute("SELECT entry_exit_json FROM prefabs WHERE uid=?", (raw,)).fetchone()
                attrs = self.get_prefab_attrs(uid)
                result[uid] = i, trust, json.loads(row[0]), bool(attrs and attrs[0] & 2)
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


def scan(index, args, trace=None):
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
        move, reason = index.movement(a, b)
        if trace is not None:
            trace.append((a, b, move, reason, arc))
        if reason:
            return matches, reason
        if step and move and move[3]:
            matches.append((*move[:3], round(distance, 2)))
        distance += arc
    return matches, window.break_reason


def audit(index, members):
    counts = Counter()
    rows = []
    links = defaultdict(set)
    flags = {unsigned(u) for u, in index._conn.execute(
        "SELECT prefab_uid FROM prefab_attrs WHERE kind_flags & 2")}
    for n, back, front in index._conn.execute("SELECT uid,bwd_item,fwd_item FROM nodes"):
        for item in (back, front):
            if unsigned(item) in flags:
                links[unsigned(item)].add(unsigned(n))
    for uid in sorted(flags):
        saved = index.get_prefab_members(uid)
        raw = members.get(uid, [])
        if set(raw) != links[uid] or any(raw[i] != n for i, n in saved.items()):
            raise ValueError("node/item disagreement")
        if len(raw) != len(saved):
            counts["affected"] += 1
        for i, n in enumerate(raw):
            if i not in saved:
                counts["lost_members"] += 1
                outcome = "restored" if index.owners(n)[uid][0] == i else "missing"
                counts["member_" + outcome] += 1
                rows.append((uid, "member", i, n, outcome))
        ee = index._conn.execute("SELECT entry_exit_json FROM prefabs WHERE uid=?", (signed(uid),)).fetchone()[0]
        for key in json.loads(ee):
            i, j = map(int, key.split("->"))
            a, b = raw[i], raw[j]
            move, error = index.movement(a, b)
            if index.first_untrusted_fraction(*index.get_node_xy(a), *index.get_node_xy(b)) is not None:
                error = "boundary"
            if not error and (not move or move[:3] != (uid, i, j)):
                error = "missing"
            if i not in saved or j not in saved:
                counts["lost_" + (error or "restored")] += 1
                rows.append((uid, "connection", key, "", error or "restored"))
            else:
                counts["prior_" + (error or "complete")] += 1
    return dict(counts), rows


def first_break(index, args):
    trace = []
    scan(index, args, trace)
    for a, b, move, reason, arc in trace:
        if move:
            old = [index.get_intersection_for_node(n) for n in (a, b)]
            ids = [h[0].intersection_id[3:] if h else "-" for h in old]
            if ids[0] != ids[1] and not index.get_directional_road_attrs(a, b):
                return (a, b, *ids, move[0], round(arc, 2))
    return ()
