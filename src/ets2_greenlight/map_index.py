"""Local ETS2 map topology index resolving Local\\ETS2LARoute node UIDs to intersections.

Supports two backends seamlessly:
1. SQLite cache (`data/map_index.sqlite`) built locally from legal ETS2 base/DLC/mod archives
   via `MapIndexBuilder` (O(1) indexed queries per route node, zero full-map scans).
2. In-memory / JSON fixtures (for unit tests and synthetic scenarios).

Enforces strict cache compatibility validation (`schema_version`, `parser_version`,
`game_version`, `map_fingerprint`): mismatched caches are refused and never used.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import math
from pathlib import Path
import sqlite3
import threading
from typing import Any

from .geometry import angle_between_xz_deg, signed_turn_angle_deg
from .map_builder import (
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    i64_to_u64,
    u64_to_i64,
)
from .models import DirectionHint, RouteNode


@dataclass(frozen=True)
class MapIntersection:
    intersection_id: str
    node_uids: tuple[int, ...]
    world_x: float
    world_z: float
    radius_m: float = 35.0
    has_traffic_light: bool = True
    name: str = ""
    semaphores: tuple[dict[str, Any], ...] = ()
    entry_exit: dict[str, dict[str, Any]] | None = None


@dataclass(frozen=True)
class RouteIntersectionProjection:
    intersection_id: str
    world_x: float
    world_z: float
    radius_m: float
    distance_along_route_m: float
    entry_forward_x: float
    entry_forward_z: float
    turn_hint: str
    has_traffic_light: bool
    name: str = ""
    distance_ref: str = "路口入口"  # "停止线估算" | "路口入口"
    distance_error_m: float = 12.0
    entry_node_idx: int | None = None
    exit_node_idx: int | None = None
    bound_semaphore_ids: tuple[int, ...] = ()
    bound_semaphore_positions: tuple[tuple[int, float, float], ...] = ()
    bound_semaphore_timing: tuple[float, float, float, float] | None = None
    bound_semaphore_profile: str = ""
    route_node_hit_ratio: float = 1.0
    match_reason: str = "route_indexed"


@dataclass
class RouteProjectionDiagnostics:
    projections: list[RouteIntersectionProjection]
    matched_segment_index: int | None = None
    lateral_error_m: float | None = None
    heading_error_deg: float | None = None
    route_node_hit_ratio: float = 0.0
    discard_reason: str = ""
    on_route: bool = False
    skipped_non_signalized_count: int = 0


class MapIndex:
    """Fast read-only map topology index backed by SQLite or in-memory fixtures."""

    def __init__(
        self,
        *,
        game_version: str = "",
        map_fingerprint: str = "",
        parser_version: str = PARSER_VERSION,
        schema_version: str = INDEX_SCHEMA_VERSION,
        nodes: dict[int, tuple[float, float]] | None = None,
        intersections: list[MapIntersection] | None = None,
        road_lengths: dict[tuple[int, int], float] | None = None,
        sqlite_path: Path | None = None,
        meta: dict[str, str] | None = None,
        load_error: str = "",
    ) -> None:
        self.game_version = game_version
        self.map_fingerprint = map_fingerprint
        self.parser_version = parser_version
        self.schema_version = schema_version
        self.meta: dict[str, str] = dict(meta or {})
        self.load_error = load_error

        # In-memory tables (used for JSON/test fixtures)
        self.nodes: dict[int, tuple[float, float]] = dict(nodes or {})
        self.intersections: list[MapIntersection] = list(intersections or [])
        self._road_lengths: dict[tuple[int, int], float] = dict(road_lengths or {})
        self._uid_to_intersection: dict[int, tuple[MapIntersection, int]] = {}
        for ix in self.intersections:
            for idx, uid in enumerate(ix.node_uids):
                self._uid_to_intersection[uid] = (ix, idx)

        # SQLite backend
        self._sqlite_path: Path | None = sqlite_path
        self._conn: sqlite3.Connection | None = None
        self._db_lock = threading.RLock()
        if sqlite_path is not None and sqlite_path.exists():
            # Open read-only URI so we never mutate or lock against readers
            uri = f"file:{sqlite_path.resolve().as_posix()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._conn.execute("PRAGMA query_only = ON;")

        # Small bounded per-instance caches for SQLite lookups (microsecond per-frame updates!)
        self._node_cache: dict[int, tuple[float, float] | None] = {}
        self._prefab_by_node_cache: dict[int, tuple[MapIntersection, int] | None] = {}
        self._road_len_cache: dict[tuple[int, int], float | None] = {}
        self._sem_timing_cache: dict[tuple[int, int, int], tuple[tuple[float, float, float, float], str] | None] = {}

        # Previous-frame route continuity tracking (for parallel roads / ramps / overpasses / switchbacks)
        self._last_route_hash: str = ""
        self._last_seg_idx: int | None = None

    @property
    def is_loaded(self) -> bool:
        if self._conn is not None and not self.load_error:
            return int(self.meta.get("node_count", "0")) > 0
        return bool(self.nodes and self.intersections)

    @property
    def backend_kind(self) -> str:
        if self._conn is not None:
            return "sqlite"
        if self.nodes:
            return "memory"
        return "none"

    @property
    def index_version_tag(self) -> str:
        if not self.is_loaded:
            return "unloaded"
        gv = self.game_version or "unknown"
        fp = (self.map_fingerprint or "nofp")[:8]
        return f"{self.schema_version}:{gv}:{fp}"

    def reset_tracking(self) -> None:
        self._last_route_hash = ""
        self._last_seg_idx = None

    def close(self) -> None:
        with self._db_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @classmethod
    def load_sqlite(
        cls,
        path: Path | str,
        *,
        expected_version: str = "",
        expected_fingerprint: str = "",
    ) -> "MapIndex":
        p = Path(path)
        if not p.exists():
            return cls(load_error="sqlite_index_missing")
        try:
            uri = f"file:{p.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            try:
                rows = conn.execute("SELECT key, value FROM meta").fetchall()
                meta = {str(k): str(v) for k, v in rows}
            finally:
                conn.close()
        except Exception as exc:
            return cls(load_error=f"sqlite_open_error:{type(exc).__name__}")

        schema_v = meta.get("schema_version", "")
        parser_v = meta.get("parser_version", "")
        game_v = meta.get("game_version", "")
        fp = meta.get("map_fingerprint", "")

        if schema_v != INDEX_SCHEMA_VERSION:
            return cls(meta=meta, load_error=f"schema_mismatch:{schema_v}!={INDEX_SCHEMA_VERSION}")
        if parser_v != PARSER_VERSION:
            return cls(meta=meta, load_error=f"parser_mismatch:{parser_v}!={PARSER_VERSION}")
        if expected_version and game_v and game_v != expected_version:
            return cls(meta=meta, load_error=f"game_version_mismatch:{game_v}!={expected_version}")
        if expected_fingerprint and fp and fp != expected_fingerprint:
            return cls(meta=meta, load_error=f"map_fingerprint_mismatch:{fp}!={expected_fingerprint}")

        return cls(
            game_version=game_v,
            map_fingerprint=fp,
            parser_version=parser_v,
            schema_version=schema_v,
            sqlite_path=p,
            meta=meta,
        )

    @classmethod
    def load_file(
        cls,
        path: Path | str,
        expected_version: str = "",
        expected_fingerprint: str = "",
    ) -> "MapIndex":
        """Auto-detect SQLite (.sqlite/.db) or JSON map index file."""
        p = Path(path)
        if p.suffix.lower() in (".sqlite", ".db"):
            return cls.load_sqlite(
                p,
                expected_version=expected_version,
                expected_fingerprint=expected_fingerprint,
            )
        if not p.exists():
            # Also try sibling .sqlite if configured path pointed to legacy .json
            alt = p.with_suffix(".sqlite")
            if alt.exists():
                return cls.load_sqlite(
                    alt,
                    expected_version=expected_version,
                    expected_fingerprint=expected_fingerprint,
                )
            return cls(load_error="map_index_file_missing")

        with p.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        version = str(raw.get("game_version", ""))
        fp = str(raw.get("map_fingerprint", ""))
        if expected_version and version and version != expected_version:
            return cls(load_error=f"game_version_mismatch:{version}!={expected_version}")
        if expected_fingerprint and fp and fp != expected_fingerprint:
            return cls(load_error=f"map_fingerprint_mismatch:{fp}!={expected_fingerprint}")

        nodes = {int(k): (float(v[0]), float(v[1])) for k, v in raw.get("nodes", {}).items()}
        intersections = [
            MapIntersection(
                intersection_id=str(item["intersection_id"]),
                node_uids=tuple(int(u) for u in item.get("node_uids", [])),
                world_x=float(item["world_x"]),
                world_z=float(item["world_z"]),
                radius_m=float(item.get("radius_m", 35.0)),
                has_traffic_light=bool(item.get("has_traffic_light", True)),
                name=str(item.get("name", "")),
            )
            for item in raw.get("intersections", [])
        ]
        return cls(
            game_version=version,
            map_fingerprint=fp,
            nodes=nodes,
            intersections=intersections,
        )

    def save_file(self, path: Path | str) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "game_version": self.game_version,
            "map_fingerprint": self.map_fingerprint,
            "nodes": {str(k): [v[0], v[1]] for k, v in self.nodes.items()},
            "intersections": [
                {
                    "intersection_id": ix.intersection_id,
                    "node_uids": list(ix.node_uids),
                    "world_x": ix.world_x,
                    "world_z": ix.world_z,
                    "radius_m": ix.radius_m,
                    "has_traffic_light": ix.has_traffic_light,
                    "name": ix.name,
                }
                for ix in self.intersections
            ],
        }
        with p.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    def get_node_xy(self, uid: int) -> tuple[float, float] | None:
        if self._conn is None:
            return self.nodes.get(uid)
        if uid in self._node_cache:
            return self._node_cache[uid]
        with self._db_lock:
            row = self._conn.execute(
                "SELECT x, z FROM nodes WHERE uid = ?", (u64_to_i64(uid),)
            ).fetchone()
        res = (float(row[0]), float(row[1])) if row else None
        if len(self._node_cache) > 16000:
            self._node_cache.clear()
        self._node_cache[uid] = res
        return res

    def get_intersection_for_node(self, uid: int) -> tuple[MapIntersection, int] | None:
        if self._conn is None:
            return self._uid_to_intersection.get(uid)
        if uid in self._prefab_by_node_cache:
            return self._prefab_by_node_cache[uid]
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT p.uid, p.x, p.z, p.radius_m, p.has_traffic_light, p.model_token,
                       p.semaphores_json, p.entry_exit_json, pn.node_idx
                FROM prefab_nodes pn
                JOIN prefabs p ON p.uid = pn.prefab_uid
                WHERE pn.node_uid = ?
                """,
                (u64_to_i64(uid),),
            ).fetchone()
        if row is None:
            res = None
        else:
            pf_uid = i64_to_u64(int(row[0]))
            sems = tuple(json.loads(row[6])) if row[6] else ()
            ee = json.loads(row[7]) if row[7] else {}
            ix = MapIntersection(
                intersection_id=f"PF_{pf_uid}",
                node_uids=(),
                world_x=float(row[1]),
                world_z=float(row[2]),
                radius_m=float(row[3]),
                has_traffic_light=bool(row[4]),
                name=str(row[5]),
                semaphores=sems,
                entry_exit=ee,
            )
            res = (ix, int(row[8]))
        if len(self._prefab_by_node_cache) > 8000:
            self._prefab_by_node_cache.clear()
        self._prefab_by_node_cache[uid] = res
        return res

    def get_road_length_between(self, uid_a: int, uid_b: int) -> float | None:
        key = (uid_a, uid_b) if uid_a <= uid_b else (uid_b, uid_a)
        if self._conn is None:
            return self._road_lengths.get(key)
        if key in self._road_len_cache:
            return self._road_len_cache[key]
        ia, ib = u64_to_i64(uid_a), u64_to_i64(uid_b)
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT length_m FROM roads
                WHERE (start_uid = ? AND end_uid = ?) OR (start_uid = ? AND end_uid = ?)
                LIMIT 1
                """,
                (ia, ib, ib, ia),
            ).fetchone()
        res = float(row[0]) if row else None
        if len(self._road_len_cache) > 12000:
            self._road_len_cache.clear()
        self._road_len_cache[key] = res
        return res

    def lookup_semaphore_timing_near(
        self,
        world_x: float,
        world_z: float,
        lamp_id: int,
        *,
        radius_m: float = 10.0,
    ) -> tuple[tuple[float, float, float, float], str] | None:
        """Look up map-defined `(green, orange_to_red, red, orange_to_green)` near a live semaphore."""
        if not self.is_loaded:
            return None
        cache_key = (int(round(world_x)), int(round(world_z)), int(lamp_id))
        if cache_key in self._sem_timing_cache:
            return self._sem_timing_cache[cache_key]

        best: tuple[float, tuple[float, float, float, float], str] | None = None
        if self._conn is not None:
            pad = max(radius_m, 65.0)
            with self._db_lock:
                rows = self._conn.execute(
                    """
                    SELECT semaphores_json FROM prefabs
                    WHERE has_traffic_light = 1
                      AND x BETWEEN ? AND ?
                      AND z BETWEEN ? AND ?
                    """,
                    (world_x - pad, world_x + pad, world_z - pad, world_z + pad),
                ).fetchall()
            for (sjson,) in rows:
                if not sjson:
                    continue
                for sm in json.loads(sjson):
                    iv = sm.get("iv")
                    if not iv or len(iv) != 4:
                        continue
                    if int(sm.get("id", -1)) != lamp_id:
                        continue
                    d = math.hypot(world_x - float(sm["x"]), world_z - float(sm["z"]))
                    if d <= radius_m and (best is None or d < best[0]):
                        best = (d, (float(iv[0]), float(iv[1]), float(iv[2]), float(iv[3])), str(sm.get("prof", "")))
        else:
            for ix in self.intersections:
                if not ix.has_traffic_light or not ix.semaphores:
                    continue
                for sm in ix.semaphores:
                    iv = sm.get("iv")
                    if not iv or len(iv) != 4 or int(sm.get("id", -1)) != lamp_id:
                        continue
                    d = math.hypot(world_x - float(sm["x"]), world_z - float(sm["z"]))
                    if d <= radius_m and (best is None or d < best[0]):
                        best = (d, (float(iv[0]), float(iv[1]), float(iv[2]), float(iv[3])), str(sm.get("prof", "")))

        res = (best[1], best[2]) if best is not None else None
        if len(self._sem_timing_cache) > 4000:
            self._sem_timing_cache.clear()
        self._sem_timing_cache[cache_key] = res
        return res

    def _segment_arc_length(self, uid1: int, x1: float, z1: float, uid2: int, x2: float, z2: float) -> tuple[float, bool]:
        """Return `(arc_length_m, is_exact_road_length)` between two consecutive route nodes."""
        rd_len = self.get_road_length_between(uid1, uid2)
        chord = math.hypot(x2 - x1, z2 - z1)
        if rd_len is not None and rd_len >= chord * 0.85 and rd_len <= max(chord * 2.5, chord + 40.0):
            return (rd_len, True)
        return (chord, False)

    def project_ahead_intersections_detailed(
        self,
        route_nodes: list[RouteNode],
        truck_x: float,
        truck_z: float,
        forward_x: float,
        forward_z: float,
        *,
        max_count: int = 2,
        route_hash: str = "",
        max_lookahead_m: float = 2000.0,
        signalized_only: bool = False,
    ) -> RouteProjectionDiagnostics:
        """Project truck onto route polyline using heading + progress continuity, returning A/B + diagnostics."""
        if not self.is_loaded:
            return RouteProjectionDiagnostics(projections=[], discard_reason=self.load_error or "map_index_unloaded")
        if len(route_nodes) < 2:
            return RouteProjectionDiagnostics(projections=[], discard_reason="route_too_short")

        if route_hash and route_hash != self._last_route_hash:
            self._last_seg_idx = None
            self._last_route_hash = route_hash

        # Resolve route node coordinates (bounded scan of prefix up to reasonable limit for speed)
        scan_limit = min(len(route_nodes), 400)
        coords: list[tuple[int, int, float, float, float]] = []  # (route_idx, uid, x, z, dist_to_end)
        for idx in range(scan_limit):
            rn = route_nodes[idx]
            xy = self.get_node_xy(rn.node_uid)
            if xy is not None:
                coords.append((idx, rn.node_uid, xy[0], xy[1], rn.distance_to_end_m))

        hit_ratio = len(coords) / float(scan_limit)
        if len(coords) < 2:
            return RouteProjectionDiagnostics(
                projections=[],
                route_node_hit_ratio=round(hit_ratio, 3),
                discard_reason="route_nodes_not_in_map_index",
            )

        # Match truck onto best segment with direction alignment + continuity bonus (prevents ramp/parallel jumps)
        best_seg_i = 0
        best_score = float("inf")
        best_proj_t = 0.0
        best_lat = float("inf")
        best_ang = 180.0

        for i in range(len(coords) - 1):
            _, _, x1, z1, _ = coords[i]
            _, _, x2, z2, _ = coords[i + 1]
            sx, sz = x2 - x1, z2 - z1
            seg_len = math.hypot(sx, sz)
            if seg_len < 1e-3:
                continue
            t = max(0.0, min(1.0, ((truck_x - x1) * sx + (truck_z - z1) * sz) / (seg_len * seg_len)))
            px, pz = x1 + t * sx, z1 + t * sz
            lateral_dist = math.hypot(truck_x - px, truck_z - pz)
            ang = angle_between_xz_deg(forward_x, forward_z, sx / seg_len, sz / seg_len)

            # Penalize opposing direction heavily (protects divided highways / opposite carriageways)
            dir_penalty = 0.0 if ang <= 75.0 else (500.0 + ang * 2.0)

            # Continuity preference: favor segments near previous progress index (prevents overpass/switchback jump)
            cont_penalty = 0.0
            if self._last_seg_idx is not None:
                delta_i = i - self._last_seg_idx
                if delta_i < -2:
                    cont_penalty = min(80.0, abs(delta_i) * 8.0)
                elif delta_i > 8:
                    cont_penalty = min(60.0, (delta_i - 8) * 3.0)

            score = lateral_dist + dir_penalty + cont_penalty
            if score < best_score:
                best_score = score
                best_seg_i = i
                best_proj_t = t
                best_lat = lateral_dist
                best_ang = ang

        # Off-route / wrong-way guard
        if best_lat > 65.0 or best_ang > 95.0:
            return RouteProjectionDiagnostics(
                projections=[],
                matched_segment_index=best_seg_i,
                lateral_error_m=round(best_lat, 2),
                heading_error_deg=round(best_ang, 1),
                route_node_hit_ratio=round(hit_ratio, 3),
                discard_reason="off_route_or_opposite_heading",
            )

        self._last_seg_idx = best_seg_i

        # Compute cumulative along-road arc distance from truck's projection point
        _, u1, sx1, sz1, _ = coords[best_seg_i]
        _, u2, sx2, sz2, _ = coords[best_seg_i + 1]
        seg0_arc, seg0_exact = self._segment_arc_length(u1, sx1, sz1, u2, sx2, sz2)
        cum_dist = (1.0 - best_proj_t) * seg0_arc
        any_chord_approx = not seg0_exact

        seen_ix: set[str] = set()
        results: list[RouteIntersectionProjection] = []
        skipped_non_signalized = 0

        def _build_projection(
            ix: MapIntersection,
            entry_ci: int,
            entry_node_idx: int,
            last_same_ci: int,
            exit_node_idx: int | None,
            scan_ci: int,
            dist_to_entry_m: float,
            chord_approx: bool,
        ) -> tuple[RouteIntersectionProjection, float]:
            """Build projection and return `(projection, raw_signed_stop_line_dist_m)`."""
            _, _, cx, cz, _ = coords[entry_ci]
            if entry_ci > 0:
                _, _, prev_x, prev_z, _ = coords[entry_ci - 1]
                in_dx, in_dz = cx - prev_x, cz - prev_z
            elif last_same_ci > entry_ci:
                _, _, nx, nz, _ = coords[entry_ci + 1]
                in_dx, in_dz = nx - cx, nz - cz
            else:
                in_dx, in_dz = forward_x, forward_z
            in_len = math.hypot(in_dx, in_dz)
            if in_len < 1e-3:
                entry_fx, entry_fz = forward_x, forward_z
            else:
                entry_fx, entry_fz = in_dx / in_len, in_dz / in_len

            # Determine turn intent from entry vector to exit vector; UNKNOWN if route ends inside prefab
            turn_hint = DirectionHint.UNKNOWN.value
            if scan_ci < len(coords):
                _, _, ex_x, ex_z, _ = coords[scan_ci]
                _, _, ref_x, ref_z, _ = coords[last_same_ci]
                out_dx, out_dz = ex_x - ref_x, ex_z - ref_z
                if math.hypot(out_dx, out_dz) < 1.0:
                    out_dx, out_dz = ex_x - cx, ex_z - cz
                if math.hypot(out_dx, out_dz) >= 1.0:
                    turn_deg = signed_turn_angle_deg(entry_fx, entry_fz, out_dx, out_dz)
                    if turn_deg <= -30.0:
                        turn_hint = DirectionHint.LEFT.value
                    elif turn_deg >= 30.0:
                        turn_hint = DirectionHint.RIGHT.value
                    else:
                        turn_hint = DirectionHint.STRAIGHT.value

            # Resolve bound semaphore IDs, timing intervals, and stop-line distance estimate from PPD topology
            bound_ids: tuple[int, ...] = ()
            bound_pos: list[tuple[int, float, float]] = []
            bound_timing: tuple[float, float, float, float] | None = None
            bound_prof = ""
            raw_stop_dist = dist_to_entry_m
            dist_ref = "路口入口"
            dist_err = 12.0 if not chord_approx else 18.0

            if ix.entry_exit and exit_node_idx is not None:
                ee_key = f"{entry_node_idx}->{exit_node_idx}"
                ee_info = ix.entry_exit.get(ee_key)
                if ee_info and ee_info.get("semaphore_ids"):
                    bound_ids = tuple(int(s) for s in ee_info["semaphore_ids"])

            if ix.semaphores:
                iv_candidates: list[tuple[tuple[float, float, float, float], str]] = []
                for sm in ix.semaphores:
                    sid = int(sm["id"])
                    if bound_ids and sid not in bound_ids:
                        continue
                    bound_pos.append((sid, float(sm["x"]), float(sm["z"])))
                    iv = sm.get("iv")
                    if iv and len(iv) == 4:
                        iv_candidates.append(
                            ((float(iv[0]), float(iv[1]), float(iv[2]), float(iv[3])), str(sm.get("prof", "")))
                        )
                if iv_candidates:
                    unique_ivs = {c[0] for c in iv_candidates}
                    if len(unique_ivs) == 1:
                        bound_timing, bound_prof = iv_candidates[0]
                if bound_pos:
                    # Estimate stop-line offset along entry vector relative to entry control node
                    # Large prefabs (e.g. 95m T-junctions) place stop-line semaphores up to ~40m inside entry node
                    offsets = [
                        (sx - cx) * entry_fx + (sz - cz) * entry_fz
                        for _, sx, sz in bound_pos
                    ]
                    max_inside_offset = max(45.0, ix.radius_m * 0.85)
                    near_offsets = [o for o in offsets if -8.0 <= o <= max_inside_offset]
                    if near_offsets:
                        est_shift = min(near_offsets)
                        raw_stop_dist = dist_to_entry_m + est_shift
                        dist_ref = "停止线估算"
                        dist_err = 4.5 if not chord_approx else 10.0

            proj = RouteIntersectionProjection(
                intersection_id=ix.intersection_id,
                world_x=ix.world_x,
                world_z=ix.world_z,
                radius_m=ix.radius_m,
                distance_along_route_m=round(max(0.0, raw_stop_dist), 2),
                entry_forward_x=entry_fx,
                entry_forward_z=entry_fz,
                turn_hint=turn_hint,
                has_traffic_light=ix.has_traffic_light,
                name=ix.name,
                distance_ref=dist_ref,
                distance_error_m=dist_err,
                entry_node_idx=entry_node_idx,
                exit_node_idx=exit_node_idx,
                bound_semaphore_ids=bound_ids,
                bound_semaphore_positions=tuple(bound_pos),
                bound_semaphore_timing=bound_timing,
                bound_semaphore_profile=bound_prof,
                route_node_hit_ratio=round(hit_ratio, 3),
                match_reason="ppd_bound" if bound_ids else "route_prefab",
            )
            return (proj, raw_stop_dist)

        ci = best_seg_i + 1

        # Handle case where truck is currently traveling INSIDE a prefab's internal segment (entry -> exit):
        # NEVER treat the exit node as a fresh entry with `exit_node_idx=None`!
        # Instead, keep the true entry->exit binding while still before the stop line, and cleanly promote
        # to the next intersection once past the stop line.
        cur_start_hit = self.get_intersection_for_node(u1)
        cur_end_hit = self.get_intersection_for_node(u2)
        if (
            cur_start_hit is not None
            and cur_end_hit is not None
            and cur_start_hit[0].intersection_id == cur_end_hit[0].intersection_id
        ):
            cur_ix, cur_entry_idx = cur_start_hit
            # Walk back to the first contiguous node of cur_ix (in case prefab spans >2 nodes)
            entry_ci = best_seg_i
            dist_traveled_in_pf = best_proj_t * seg0_arc
            while entry_ci > 0:
                prev_hit = self.get_intersection_for_node(coords[entry_ci - 1][1])
                if prev_hit is not None and prev_hit[0].intersection_id == cur_ix.intersection_id:
                    _, pu, px, pz, _ = coords[entry_ci - 1]
                    _, cu, cx2, cz2, _ = coords[entry_ci]
                    parc, _ = self._segment_arc_length(pu, px, pz, cu, cx2, cz2)
                    dist_traveled_in_pf += parc
                    entry_ci -= 1
                    cur_entry_idx = prev_hit[1]
                else:
                    break

            # Walk forward to the last contiguous node of cur_ix
            cur_exit_idx: int | None = cur_end_hit[1]
            last_same_ci = best_seg_i + 1
            scan_ci = best_seg_i + 2
            while scan_ci < len(coords):
                sub_hit = self.get_intersection_for_node(coords[scan_ci][1])
                if sub_hit is not None and sub_hit[0].intersection_id == cur_ix.intersection_id:
                    cur_exit_idx = sub_hit[1]
                    last_same_ci = scan_ci
                    scan_ci += 1
                else:
                    break

            seen_ix.add(cur_ix.intersection_id)
            if signalized_only and not cur_ix.has_traffic_light:
                skipped_non_signalized += 1
            else:
                proj_in, raw_stop_dist = _build_projection(
                    cur_ix,
                    entry_ci,
                    cur_entry_idx,
                    last_same_ci,
                    cur_exit_idx,
                    scan_ci,
                    -dist_traveled_in_pf,
                    any_chord_approx,
                )
                # Keep cur_ix only while truck has NOT yet passed its stop line (-3.0m grace)
                if raw_stop_dist >= -3.0:
                    results.append(proj_in)

            # Advance ci past all remaining internal nodes of cur_ix while preserving exact cumulative distance
            while ci < last_same_ci:
                _, pu, px, pz, _ = coords[ci]
                _, cu, cx2, cz2, _ = coords[ci + 1]
                arc, exact = self._segment_arc_length(pu, px, pz, cu, cx2, cz2)
                cum_dist += arc
                if not exact:
                    any_chord_approx = True
                ci += 1
            ci += 1

        while ci < len(coords) and len(results) < max_count:
            if ci > best_seg_i + 1:
                _, pu, px, pz, _ = coords[ci - 1]
                _, cu, cx, cz, _ = coords[ci]
                arc, exact = self._segment_arc_length(pu, px, pz, cu, cx, cz)
                cum_dist += arc
                if not exact:
                    any_chord_approx = True

            if cum_dist > max_lookahead_m:
                break

            _, uid, cx, cz, _ = coords[ci]
            ix_hit = self.get_intersection_for_node(uid)
            if ix_hit is None:
                ci += 1
                continue

            ix, entry_node_idx = ix_hit
            if ix.intersection_id in seen_ix:
                ci += 1
                continue

            # Advance across all contiguous nodes belonging to the SAME prefab to find exit node!
            exit_node_idx: int | None = None
            last_same_ci = ci
            scan_ci = ci + 1
            while scan_ci < len(coords):
                _, suid, _, _, _ = coords[scan_ci]
                sub_hit = self.get_intersection_for_node(suid)
                if sub_hit is not None and sub_hit[0].intersection_id == ix.intersection_id:
                    exit_node_idx = sub_hit[1]
                    last_same_ci = scan_ci
                    scan_ci += 1
                else:
                    break

            # When signalized_only=True, skip non-signalized prefabs from display candidates ONLY,
            # while strictly preserving route traversal and cumulative along-road arc distance!
            if signalized_only and not ix.has_traffic_light:
                seen_ix.add(ix.intersection_id)
                skipped_non_signalized += 1
                while ci < last_same_ci:
                    _, pu, px, pz, _ = coords[ci]
                    _, cu, cx2, cz2, _ = coords[ci + 1]
                    arc, exact = self._segment_arc_length(pu, px, pz, cu, cx2, cz2)
                    cum_dist += arc
                    if not exact:
                        any_chord_approx = True
                    ci += 1
                ci += 1
                continue

            proj, _ = _build_projection(
                ix,
                ci,
                entry_node_idx,
                last_same_ci,
                exit_node_idx,
                scan_ci,
                cum_dist,
                any_chord_approx,
            )
            seen_ix.add(ix.intersection_id)
            results.append(proj)
            if len(results) >= max_count:
                break

            # Advance past internal nodes of this prefab while keeping accurate cumulative distance
            while ci < last_same_ci:
                _, pu, px, pz, _ = coords[ci]
                _, cu, cx2, cz2, _ = coords[ci + 1]
                arc, exact = self._segment_arc_length(pu, px, pz, cu, cx2, cz2)
                cum_dist += arc
                if not exact:
                    any_chord_approx = True
                ci += 1
            ci += 1

        empty_reason = (
            "no_signalized_intersections_ahead_on_route"
            if signalized_only
            else "no_intersections_ahead_on_route"
        )
        return RouteProjectionDiagnostics(
            projections=results,
            matched_segment_index=best_seg_i,
            lateral_error_m=round(best_lat, 2),
            heading_error_deg=round(best_ang, 1),
            route_node_hit_ratio=round(hit_ratio, 3),
            discard_reason="" if results else empty_reason,
            on_route=True,
            skipped_non_signalized_count=skipped_non_signalized,
        )

    def project_ahead_intersections(
        self,
        route_nodes: list[RouteNode],
        truck_x: float,
        truck_z: float,
        forward_x: float,
        forward_z: float,
        max_count: int = 2,
        *,
        route_hash: str = "",
    ) -> list[RouteIntersectionProjection]:
        """Backward-compatible wrapper returning the projected intersection list."""
        diag = self.project_ahead_intersections_detailed(
            route_nodes,
            truck_x,
            truck_z,
            forward_x,
            forward_z,
            max_count=max_count,
            route_hash=route_hash,
        )
        return diag.projections
