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
    DetectedEts2Env,
    _init_sqlite_schema,
    INDEX_SCHEMA_VERSION,
    PARSER_VERSION,
    i64_to_u64,
    u64_to_i64,
)
from .models import DirectionHint, HighwayExitKind, HighwayExitSide, RouteNode
from .scs_map_parser import (
    PREFAB_TOPO_UNTRUSTED_MASK,
    PrefabKindFlags,
    PrefabTrustFlags,
    RoadAttrFlags,
    RoadClass,
    RoadTrustFlags,
)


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
    trust_flags: int = 0

    @property
    def is_topology_trusted(self) -> bool:
        return (int(self.trust_flags) & PREFAB_TOPO_UNTRUSTED_MASK) == 0

    @property
    def is_timing_trusted(self) -> bool:
        return (int(self.trust_flags) & int(PrefabTrustFlags.TIMING_UNTRUSTED)) == 0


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
    timing_trusted: bool = True
    trust_flags: int = 0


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
    corridor_safe_dist_m: float | None = None
    corridor_break_reason: str = ""
    truncated_by_integrity: bool = False
    in_untrusted_sector: bool = False


@dataclass(frozen=True)
class HighwayForkProjection:
    prefab_id: str
    model_token: str
    ppd_path: str
    world_x: float
    world_z: float
    world_distance_m: float
    gps_distance_m: float | None
    kind: str  # HighwayExitKind value
    side: str  # HighwayExitSide value
    entry_node_idx: int
    exit_node_idx: int
    in_road_class: int
    in_lanes: int
    chosen_road_class: int
    chosen_lanes: int
    chosen_local_ang: float
    sibling_road_class: int
    sibling_lanes: int
    sibling_local_ang: float
    country_id: int = 0
    intermediate_same_side_exits: int = 0
    intermediate_same_side_services: int = 0
    ambiguous_intermediate_count: int = 0
    reason: str = ""
    # Phase 2 extended provenance & lane-correspondence diagnostics
    raw_in_road_class: int = 0
    road_class_inference_reason: str = ""
    upstream_road_class: int = 0
    upstream_hw_len_m: float = 0.0
    lane_lat_chosen: float | None = None
    lane_lat_sibling: float | None = None
    in_reach_chosen: int = 0
    in_reach_sibling: int = 0
    recommended_lane_count: int = 0
    side_basis: str = ""
    nearby_tl_300m: int = 0
    chosen_hits_tl_near: bool = False
    fork_route_node_idx: int | None = None
    # Phase 3 mainline lane-continuity & straight-pass guidance metadata
    mainline_lanes_continuous: bool = True
    keep_side: str = ""  # "" | "left" | "right"
    upstream_mainline_lanes: int = 0
    widened_approach_len_m: float = 0.0

    @property
    def exit_key(self) -> str:
        return f"{self.prefab_id}:{self.entry_node_idx}->{self.exit_node_idx}"


@dataclass
class HighwayExitProjectionDiagnostics:
    forks: list[HighwayForkProjection]
    matched_segment_index: int | None = None
    lateral_error_m: float | None = None
    heading_error_deg: float | None = None
    route_node_hit_ratio: float = 0.0
    discard_reason: str = ""
    on_route: bool = False
    current_road_class: int = 0
    current_road_lanes: int = 0
    current_one_way: bool = False
    corridor_safe_dist_m: float | None = None
    corridor_break_reason: str = ""
    truncated_by_integrity: bool = False
    in_untrusted_sector: bool = False


@dataclass(frozen=True)
class MapSpeedSign:
    uid: int
    x: float
    y: float
    z: float
    fx: float
    fz: float
    limit_kmh: int
    raw_limit: int = 0
    is_imperial: bool = False
    country_id: int = 0
    rule_kind: str = "speed_sign"
    model_token: str = ""


@dataclass(frozen=True)
class SpeedLimitProjection:
    zone_key: str
    limit_kmh: int
    raw_limit: int
    is_imperial: bool
    country_id: int
    distance_along_route_m: float
    world_x: float
    world_y: float
    world_z: float
    lateral_m: float
    heading_diff_deg: float
    rule_kind: str
    model_token: str
    source: str = "map_speed_sign"


@dataclass
class SpeedLimitProjectionDiagnostics:
    candidates: list[SpeedLimitProjection]
    on_route: bool = False
    matched_segment_index: int | None = None
    lateral_error_m: float | None = None
    heading_error_deg: float | None = None
    discard_reason: str = ""
    speed_signs_available: bool = False
    corridor_safe_dist_m: float | None = None
    corridor_break_reason: str = ""
    truncated_by_integrity: bool = False
    in_untrusted_sector: bool = False


@dataclass(frozen=True)
class _ProjectedCorridor:
    coords: list[tuple[int, int, float, float, float]]
    best_local_i: int
    best_abs_idx: int
    proj_t: float
    best_lat: float
    best_ang: float
    hit_ratio: float
    error_reason: str
    safe_end_dist_m: float | None = None
    break_reason: str = ""
    in_untrusted_sector: bool = False


@lru_cache(maxsize=1)
def _required_columns() -> dict[str, set[str]]:
    conn = sqlite3.connect(":memory:")
    try:
        _init_sqlite_schema(conn)
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        return {name: {row[1] for row in conn.execute(f"PRAGMA table_info({name})")} for (name,) in tables}
    finally:
        conn.close()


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
        speed_signs: list[MapSpeedSign] | None = None,
        node_ys: dict[int, float] | None = None,
        country_speed_limits: dict[int, dict[str, Any]] | None = None,
    ) -> None:
        self.game_version = game_version
        self.map_fingerprint = map_fingerprint
        self.parser_version = parser_version
        self.schema_version = schema_version
        self.meta: dict[str, str] = dict(meta or {})
        self.load_error = load_error

        # In-memory tables (used for JSON/test fixtures)
        self.nodes: dict[int, tuple[float, float]] = dict(nodes or {})
        self._node_ys: dict[int, float] = dict(node_ys or {})
        self._mem_speed_signs: list[MapSpeedSign] = list(speed_signs or [])
        self._country_speed_limits: dict[int, dict[str, Any]] = dict(country_speed_limits or {})
        self.intersections: list[MapIntersection] = list(intersections or [])
        self._road_lengths: dict[tuple[int, int], float] = dict(road_lengths or {})
        self._uid_to_intersection: dict[int, tuple[MapIntersection, int]] = {}
        for ix in self.intersections:
            for idx, uid in enumerate(ix.node_uids):
                self._uid_to_intersection[uid] = (ix, idx)

        # SQLite backend
        self._disk_stamp: tuple[int, int, int] | None = None
        self._sqlite_path: Path | None = sqlite_path
        self._conn: sqlite3.Connection | None = None
        self._db_lock = threading.RLock()
        if sqlite_path is not None and sqlite_path.exists():
            # Open read-only URI so we never mutate or lock against readers
            uri = sqlite_path.resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._conn.execute("PRAGMA query_only = ON;")

        # Small bounded per-instance caches for SQLite lookups (microsecond per-frame updates!)
        self._node_cache: dict[int, tuple[float, float] | None] = {}
        self._node_xyz_cache: dict[int, tuple[float, float, float] | None] = {}
        self._prefab_by_node_cache: dict[int, tuple[MapIntersection, int] | None] = {}
        self._road_len_cache: dict[tuple[int, int], float | None] = {}
        self._road_dir_cache: dict[tuple[int, int], tuple[int, int, int, float, int] | None] = {}
        self._road_trust_cache: dict[tuple[int, int], int] = {}
        self._node_untrusted_out_cache: dict[int, bool] = {}
        self._prefab_attrs_cache: dict[int, tuple[int, int, dict[str, Any], str] | None] = {}
        self._prefab_members_cache: dict[int, dict[int, int]] = {}
        self._sem_timing_cache: dict[tuple[int, int, int], tuple[tuple[float, float, float, float], str] | None] = {}
        self._nearby_tl_cache: dict[tuple[int, int, int], int] = {}
        self._upstream_ctx_cache: dict[int, tuple[int, float, int]] = {}
        self._has_v21_tables: bool = False
        self._has_speed_signs: bool = bool(self._mem_speed_signs)
        self._has_v23_trust: bool = False
        self._untrusted_sectors: dict[tuple[int, int], str] = {}
        self._integrity_summary: dict[str, Any] = {}
        if self.meta.get("integrity_summary_json"):
            try:
                parsed_sum = json.loads(self.meta["integrity_summary_json"])
                if isinstance(parsed_sum, dict):
                    self._integrity_summary = parsed_sum
            except Exception:
                self._integrity_summary = {}
        if self._conn is not None:
            try:
                tbls = {
                    r[0]
                    for r in self._conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name IN ('road_attrs','prefab_attrs','speed_signs','country_speed_limits','untrusted_sectors','tainted_resources')"
                    ).fetchall()
                }
                self._has_v21_tables = ("road_attrs" in tbls) and ("prefab_attrs" in tbls)
                self._has_speed_signs = "speed_signs" in tbls
                pf_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(prefabs)").fetchall()}
                ra_cols = (
                    {r[1] for r in self._conn.execute("PRAGMA table_info(road_attrs)").fetchall()}
                    if "road_attrs" in tbls
                    else set()
                )
                self._has_v23_trust = ("trust_flags" in pf_cols) and ("trust_flags" in ra_cols)
                if "untrusted_sectors" in tbls:
                    for srow in self._conn.execute(
                        "SELECT sec_x, sec_z, reason FROM untrusted_sectors"
                    ).fetchall():
                        self._untrusted_sectors[(int(srow[0]), int(srow[1]))] = str(srow[2])
                if "country_speed_limits" in tbls:
                    for crow in self._conn.execute(
                        "SELECT country_id, slug, imperial_units, truck_local_limit, "
                        "truck_local_urban, truck_expressway_limit, truck_motorway_limit "
                        "FROM country_speed_limits"
                    ).fetchall():
                        self._country_speed_limits[int(crow[0])] = {
                            "country_id": int(crow[0]),
                            "slug": str(crow[1]),
                            "imperial_units": bool(crow[2]),
                            "truck_local_limit": int(crow[3]),
                            "truck_local_urban": int(crow[4]),
                            "truck_expressway_limit": int(crow[5]),
                            "truck_motorway_limit": int(crow[6]),
                        }
            except Exception:
                self._has_v21_tables = False
                self._has_speed_signs = False
                self._has_v23_trust = False

        # Per-consumer route continuity tracking (for parallel roads / ramps / overpasses / switchbacks)
        # Maps track_key -> (last_route_hash, last_abs_route_idx)
        self._route_tracks: dict[str, tuple[str, int | None]] = {}
        self._last_route_hash: str = ""
        self._last_seg_idx: int | None = None

    @property
    def is_loaded(self) -> bool:
        if self._conn is not None and not self.load_error:
            return int(self.meta.get("node_count", "0")) > 0
        return bool(self.nodes and (self.intersections or self._mem_speed_signs))

    @property
    def has_speed_signs(self) -> bool:
        return bool(self._has_speed_signs)

    @property
    def index_mode(self) -> str:
        return self.meta.get("index_mode", "complete")

    @property
    def is_partial_index(self) -> bool:
        return self.index_mode != "complete"

    @property
    def speed_sign_integrity(self) -> str:
        return self.meta.get("speed_sign_integrity", "complete")

    @property
    def unknown_override_risk(self) -> str:
        return self.meta.get("unknown_override_risk", "none")

    @property
    def untrusted_sectors(self) -> dict[tuple[int, int], str]:
        return dict(self._untrusted_sectors)

    @property
    def integrity_summary(self) -> dict[str, Any]:
        return dict(self._integrity_summary)

    @property
    def isolated_count(self) -> int:
        return len(self._untrusted_sectors)

    def sector_reason(self, x: int, z: int) -> str | None:
        return self._untrusted_sectors.get((x, z))

    def first_untrusted_fraction(self, x1: float, z1: float, x2: float, z2: float) -> float | None:
        """Walk crossed 4 km cells in order. A corner touch alone has no interior length."""
        if not self._untrusted_sectors:
            return None
        if not all(math.isfinite(v) for v in (x1, z1, x2, z2)):
            return 0.0
        sx, sz = math.floor(x1 / 4000), math.floor(z1 / 4000)
        dx, dz = x2 - x1, z2 - z1
        step_x = 1 if dx > 0 else -1
        step_z = 1 if dz > 0 else -1
        if (sx, sz) in self._untrusted_sectors:
            return 0.0
        # Bound work even for implausible coordinates in a damaged database.
        if abs(dx) + abs(dz) > 4000 * 1024:
            return 0.0
        while True:
            tx = ((sx + (dx > 0)) * 4000 - x1) / dx if dx else math.inf
            tz = ((sz + (dz > 0)) * 4000 - z1) / dz if dz else math.inf
            t = min(tx, tz)
            if t >= 1:
                return 1.0 if self.is_world_point_in_untrusted_sector(x2, z2) else None
            if tx == t:
                sx += step_x
            if tz == t:
                sz += step_z
            if (sx, sz) in self._untrusted_sectors:
                return max(0.0, t)

    def is_world_point_in_untrusted_sector(self, world_x: float, world_z: float) -> bool:
        if not self._untrusted_sectors:
            return False
        sx = math.floor(world_x / 4000.0)
        sz = math.floor(world_z / 4000.0)
        return (sx, sz) in self._untrusted_sectors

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

    def reset_tracking(self, track_key: str | None = None) -> None:
        if track_key is None:
            self._route_tracks.clear()
            self._last_route_hash = ""
            self._last_seg_idx = None
        else:
            self._route_tracks.pop(track_key, None)
            if track_key == "preview":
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
    def load_runtime(cls, path: Path | str, env: DetectedEts2Env | None) -> "MapIndex":
        """The only disk admission path for live use. Offline readers can inspect older formats."""
        if not env or not env.game_dir or not env.game_version or not env.map_fingerprint or env.errors:
            return cls(load_error="map_environment_unverified")
        index = cls.load_sqlite(
            path, expected_version=env.game_version, expected_fingerprint=env.map_fingerprint, runtime=True,
        )
        if index.is_loaded and (
            (index.index_mode == "unverified_mods") != bool(env.ignored_mods)
            or index.integrity_summary.get("ignored_mods", []) != env.ignored_mods
            or (env.ignored_mods and index.meta.get("archives_json") != json.dumps(
                [p.name for p in env.archives], ensure_ascii=False
            ))
        ):
            index.close()
            return cls(load_error="mod_approval_mismatch")
        return index

    def _file_stamp(self) -> tuple[int, int, int] | None:
        if self._sqlite_path is None:
            return None
        info = self._sqlite_path.stat()
        return info.st_ino, info.st_size, info.st_mtime_ns

    def file_changed(self) -> bool:
        if self._disk_stamp is None:
            return False
        try:
            return self._file_stamp() != self._disk_stamp
        except OSError:
            return True

    def _validate_runtime(self) -> None:
        conn = self._conn
        if conn is None:
            raise ValueError("missing_connection")
        # Use the builder's schema as the contract, including all trust columns.
        for table, columns in _required_columns().items():
            present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not columns <= present:
                raise ValueError(f"schema_incomplete_{table}")
        if dict(conn.execute("SELECT key,value FROM meta")) != self.meta:
            raise ValueError("index_changed_during_open")
        summary = self._integrity_summary
        for key, allowed in (
            ("index_mode", {"complete", "partial_isolated", "unverified_mods"}),
            ("unknown_override_risk", {"none", "same_file_shadowed", "cross_file_possible"}),
            ("speed_sign_integrity", {"complete", "partial", "untrusted"}),
        ):
            if self.meta[key] not in allowed or self.meta[key] != summary[key]:
                raise ValueError(f"inconsistent_{key}")
        for table, key in (
            ("nodes", "node_count"), ("roads", "road_count"), ("prefabs", "prefab_count"),
            ("speed_signs", "speed_sign_count"), ("untrusted_sectors", "untrusted_sector_count"),
        ):
            count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if int(self.meta[key]) != count:
                raise ValueError(f"invalid_{key}")
        if not self.is_loaded or not self._has_v23_trust:
            raise ValueError("index_unusable")
        isolated = len(self._untrusted_sectors)
        built = int(self.meta["sectors_built_count"])
        if (summary["sectors_untrusted"] != isolated or built <= 0
                or built + isolated != int(self.meta["sector_count"])
                or built != summary["sectors_built"]):
            raise ValueError("invalid_sector_counts")
        # SQLite permits text inside numeric columns, including in otherwise healthy files.
        if conn.execute("""
            SELECT 1 FROM nodes WHERE NOT (abs(x) <= 1e8 AND abs(y) <= 1e8 AND abs(z) <= 1e8)
                OR typeof(x) != 'real' OR typeof(y) != 'real' OR typeof(z) != 'real' LIMIT 1
        """).fetchone():
            raise ValueError("invalid_coordinates")
        if conn.execute("""
            SELECT 1 FROM roads WHERE typeof(length_m) != 'real' OR length_m NOT BETWEEN 0 AND 1e8
            UNION ALL SELECT 1 FROM speed_signs WHERE typeof(limit_kmh) != 'integer' OR limit_kmh <= 0
            UNION ALL SELECT 1 FROM untrusted_sectors WHERE typeof(sec_x) != 'integer'
                OR typeof(sec_z) != 'integer' OR trim(reason) = ''
            UNION ALL SELECT 1 FROM prefabs WHERE typeof(trust_flags) != 'integer' OR trust_flags NOT BETWEEN 0 AND 63
            UNION ALL SELECT 1 FROM road_attrs WHERE typeof(trust_flags) != 'integer' OR trust_flags NOT BETWEEN 0 AND 3
            LIMIT 1
        """).fetchone():
            raise ValueError("invalid_map_values")
        if (summary["sectors_total_discovered"] != built + isolated
                or summary["prefabs_total"] != int(self.meta["prefab_count"])
                or summary["roads_total"] != int(self.meta["road_count"])
                or summary["tainted_resources_count"] != conn.execute("SELECT count(*) FROM tainted_resources").fetchone()[0]
                or int(self.meta["traffic_light_prefab_count"]) != conn.execute(
                    "SELECT count(*) FROM prefabs WHERE has_traffic_light=1"
                ).fetchone()[0]):
            raise ValueError("inconsistent_summary")
        if not self.is_partial_index and (
            isolated or self.unknown_override_risk != "none" or self.speed_sign_integrity != "complete"
            or conn.execute("SELECT 1 FROM tainted_resources LIMIT 1").fetchone()
            or conn.execute("SELECT 1 FROM prefabs WHERE trust_flags != 0 LIMIT 1").fetchone()
            or conn.execute("SELECT 1 FROM road_attrs WHERE trust_flags != 0 LIMIT 1").fetchone()
        ):
            raise ValueError("inconsistent_complete_index")
        for table, column, kind in (
            ("prefabs", "semaphores_json", "array"), ("prefabs", "entry_exit_json", "object"),
            ("prefab_attrs", "arms_json", "object"),
        ):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE NOT json_valid({column}) OR json_type({column}) != ? LIMIT 1",
                (kind,),
            ).fetchone():
                raise ValueError(f"invalid_{column}")
        for table, column in (("prefabs", "semaphores_json"), ("prefabs", "entry_exit_json"), ("prefab_attrs", "arms_json")):
            if conn.execute(
                f"SELECT 1 FROM {table}, json_each({column}) AS j WHERE j.type != 'object' LIMIT 1"
            ).fetchone():
                raise ValueError(f"invalid_member_{column}")
        if conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("sqlite_integrity")

    @classmethod
    def load_sqlite(
        cls,
        path: Path | str,
        *,
        expected_version: str = "",
        expected_fingerprint: str = "",
        runtime: bool = False,
    ) -> "MapIndex":
        p = Path(path)
        if not p.exists():
            return cls(load_error="sqlite_index_missing")
        try:
            uri = p.resolve().as_uri() + "?mode=ro"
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

        if schema_v not in (INDEX_SCHEMA_VERSION, "2.2", "2.1"):
            return cls(load_error="schema_mismatch")
        if parser_v not in (PARSER_VERSION, "ets2_v907_ppd25_v5", "ets2_v907_ppd25_v4"):
            return cls(load_error="parser_mismatch")
        if expected_version and game_v != expected_version:
            return cls(load_error="game_version_mismatch")
        if expected_fingerprint and fp != expected_fingerprint:
            return cls(load_error="map_fingerprint_mismatch")

        if (runtime or expected_fingerprint) and (schema_v != INDEX_SCHEMA_VERSION or parser_v != PARSER_VERSION):
            return cls(load_error="legacy_index_rebuild_required")
        index = None
        try:
            if int(meta["node_count"]) <= 0:
                raise ValueError("empty_index")
            index = cls(
                game_version=game_v, map_fingerprint=fp, parser_version=parser_v,
                schema_version=schema_v, sqlite_path=p, meta=meta,
            )
            if runtime:
                index._validate_runtime()
                index._disk_stamp = index._file_stamp()
            return index
        except (sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
            if index is not None:
                index.close()
            return cls(load_error=f"sqlite_invalid:{type(exc).__name__}")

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
        if expected_fingerprint and fp != expected_fingerprint:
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
        if len(self._node_cache) > 24000:
            self._node_cache.clear()
        self._node_cache[uid] = res
        return res

    def get_node_xyz(self, uid: int) -> tuple[float, float, float] | None:
        if self._conn is None:
            xy = self.nodes.get(uid)
            if xy is None:
                return None
            return (xy[0], float(self._node_ys.get(uid, 0.0)), xy[1])
        if uid in self._node_xyz_cache:
            return self._node_xyz_cache[uid]
        with self._db_lock:
            row = self._conn.execute(
                "SELECT x, y, z FROM nodes WHERE uid = ?", (u64_to_i64(uid),)
            ).fetchone()
        res = (float(row[0]), float(row[1]), float(row[2])) if row else None
        if len(self._node_xyz_cache) > 24000:
            self._node_xyz_cache.clear()
        self._node_xyz_cache[uid] = res
        return res

    def get_country_speed_info(self, country_id: int) -> dict[str, Any] | None:
        return self._country_speed_limits.get(int(country_id))

    def _query_speed_signs_bbox(
        self,
        min_x: float,
        max_x: float,
        min_z: float,
        max_z: float,
    ) -> list[MapSpeedSign]:
        if self._conn is not None:
            if not self._has_speed_signs:
                return []
            with self._db_lock:
                rows = self._conn.execute(
                    """
                    SELECT uid, x, y, z, fx, fz, limit_kmh, raw_limit, is_imperial,
                           country_id, rule_kind, model_token
                    FROM speed_signs
                    WHERE x BETWEEN ? AND ? AND z BETWEEN ? AND ?
                    """,
                    (min_x, max_x, min_z, max_z),
                ).fetchall()
            return [
                MapSpeedSign(
                    uid=i64_to_u64(int(r[0])),
                    x=float(r[1]),
                    y=float(r[2]),
                    z=float(r[3]),
                    fx=float(r[4]),
                    fz=float(r[5]),
                    limit_kmh=int(r[6]),
                    raw_limit=int(r[7]),
                    is_imperial=bool(r[8]),
                    country_id=int(r[9]),
                    rule_kind=str(r[10]),
                    model_token=str(r[11]),
                )
                for r in rows
            ]
        return [
            s
            for s in self._mem_speed_signs
            if min_x <= s.x <= max_x and min_z <= s.z <= max_z
        ]

    def project_ahead_speed_limits(
        self,
        route_nodes: list[RouteNode],
        truck_x: float,
        truck_y: float,
        truck_z: float,
        forward_x: float,
        forward_z: float,
        *,
        route_hash: str = "",
        max_distance_m: float = 380.0,
        max_lateral_m: float = 15.0,
        max_heading_diff_deg: float = 35.0,
        max_height_diff_m: float = 4.5,
    ) -> SpeedLimitProjectionDiagnostics:
        """Project directional speed-limit signs strictly along the active navigation route.

        Excludes parallel frontage roads/ramps (lateral > 15m), opposite carriageways
        (sign heading diff > 35 deg), and overpass/underpass layers (|dy| > 4.5m).
        """
        if not self.is_loaded or not self._has_speed_signs:
            return SpeedLimitProjectionDiagnostics(
                candidates=[],
                on_route=False,
                discard_reason="speed_signs_unavailable",
                speed_signs_available=False,
            )
        if self.speed_sign_integrity == "untrusted":
            return SpeedLimitProjectionDiagnostics(
                candidates=[],
                on_route=False,
                discard_reason="speed_sign_integrity_untrusted",
                speed_signs_available=False,
                corridor_safe_dist_m=0.0,
                corridor_break_reason="speed_sign_integrity_untrusted",
                truncated_by_integrity=True,
            )
        if len(route_nodes) < 2:
            return SpeedLimitProjectionDiagnostics(
                candidates=[],
                on_route=False,
                discard_reason="no_active_route",
                speed_signs_available=True,
            )

        corr = self._project_truck_route_window(
            route_nodes,
            truck_x,
            truck_z,
            forward_x,
            forward_z,
            route_hash=route_hash,
            track_key="speed_assist",
            lookahead_nodes=120,
        )
        coords = corr.coords
        best_local_i = corr.best_local_i
        best_abs_i = corr.best_abs_idx
        proj_t = corr.proj_t
        best_lat = corr.best_lat
        best_ang = corr.best_ang
        err = corr.error_reason
        if err or best_lat > 18.0 or best_ang > 50.0 or len(coords) < 2:
            return SpeedLimitProjectionDiagnostics(
                candidates=[],
                on_route=False,
                matched_segment_index=best_abs_i if not err else None,
                lateral_error_m=round(best_lat, 2) if math.isfinite(best_lat) else None,
                heading_error_deg=round(best_ang, 1) if math.isfinite(best_ang) else None,
                discard_reason=err or "off_route_or_heading_mismatch",
                speed_signs_available=True,
                corridor_safe_dist_m=0.0 if corr.in_untrusted_sector else corr.safe_end_dist_m,
                corridor_break_reason=corr.break_reason or (err if corr.in_untrusted_sector else ""),
                truncated_by_integrity=bool(corr.in_untrusted_sector or corr.break_reason),
                in_untrusted_sector=corr.in_untrusted_sector,
            )

        raw_hits: list[SpeedLimitProjection] = []
        acc_dist = 0.0
        safe_dist = corr.safe_end_dist_m
        break_reason = corr.break_reason

        for i in range(best_local_i, len(coords) - 1):
            _, uid1, x1, z1, _ = coords[i]
            _, uid2, x2, z2, _ = coords[i + 1]
            # Do NOT project ahead speed limits across or past untrusted road segments!
            if self.has_untrusted_road_between(uid1, uid2):
                cur_break_d = round(max(0.0, acc_dist), 2)
                if safe_dist is None or cur_break_d < safe_dist:
                    safe_dist = cur_break_d
                    break_reason = "untrusted_road_attrs"
                break
            dx, dz = x2 - x1, z2 - z1
            chord = math.hypot(dx, dz)
            if chord < 0.5:
                continue
            arc_len, _ = self._segment_arc_length(uid1, x1, z1, uid2, x2, z2)
            p1_xyz = self.get_node_xyz(uid1)
            p2_xyz = self.get_node_xyz(uid2)
            y1 = p1_xyz[1] if p1_xyz is not None else truck_y
            y2 = p2_xyz[1] if p2_xyz is not None else truck_y

            seg_start_s = acc_dist - (proj_t * arc_len if i == best_local_i else 0.0)
            pad = max_lateral_m + 3.0
            min_x, max_x = min(x1, x2) - pad, max(x1, x2) + pad
            min_z, max_z = min(z1, z2) - pad, max(z1, z2) + pad
            signs = self._query_speed_signs_bbox(min_x, max_x, min_z, max_z)

            ux_seg, uz_seg = dx / chord, dz / chord
            for sg in signs:
                if sg.limit_kmh <= 0:
                    continue
                u = ((sg.x - x1) * dx + (sg.z - z1) * dz) / (chord * chord)
                if u < -0.05 or u > 1.05:
                    continue
                u_c = max(0.0, min(1.0, u))
                px, pz = x1 + u_c * dx, z1 + u_c * dz
                py = y1 + u_c * (y2 - y1)
                if abs(sg.y - py) > max_height_diff_m:
                    continue
                lat = math.hypot(sg.x - px, sg.z - pz)
                if lat > max_lateral_m:
                    continue
                ang = angle_between_xz_deg(sg.fx, sg.fz, ux_seg, uz_seg)
                if ang > max_heading_diff_deg:
                    continue
                dist_along = seg_start_s + u_c * arc_len
                if dist_along <= 1.0 or dist_along > max_distance_m:
                    continue
                dir_bucket = int(round((math.atan2(sg.fx, sg.fz) + math.pi) / (math.pi / 4.0))) % 8
                zkey = f"{sg.rule_kind}:{int(round(px / 18.0))}:{int(round(pz / 18.0))}:d{dir_bucket}:l{sg.limit_kmh}"
                raw_hits.append(
                    SpeedLimitProjection(
                        zone_key=zkey,
                        limit_kmh=sg.limit_kmh,
                        raw_limit=sg.raw_limit or sg.limit_kmh,
                        is_imperial=sg.is_imperial,
                        country_id=sg.country_id,
                        distance_along_route_m=round(dist_along, 2),
                        world_x=sg.x,
                        world_y=sg.y,
                        world_z=sg.z,
                        lateral_m=round(lat, 2),
                        heading_diff_deg=round(ang, 1),
                        rule_kind=sg.rule_kind,
                        model_token=sg.model_token,
                        source="map_city_start" if sg.rule_kind == "city_start" else "map_speed_sign",
                    )
                )

            acc_dist += arc_len * (1.0 - proj_t if i == best_local_i else 1.0)
            if acc_dist > max_distance_m + 30.0:
                break

        # Merge paired left/right signs placed side-by-side for the same limit (< 15m apart)
        raw_hits.sort(key=lambda c: c.distance_along_route_m)
        merged: list[SpeedLimitProjection] = []
        for cand in raw_hits:
            if (
                merged
                and merged[-1].limit_kmh == cand.limit_kmh
                and abs(cand.distance_along_route_m - merged[-1].distance_along_route_m) <= 15.0
            ):
                continue
            merged.append(cand)

        trunc = bool(break_reason) and (safe_dist is not None and safe_dist <= max_distance_m)
        return SpeedLimitProjectionDiagnostics(
            candidates=merged,
            on_route=True,
            matched_segment_index=best_abs_i,
            lateral_error_m=round(best_lat, 2),
            heading_error_deg=round(best_ang, 1),
            discard_reason="" if merged or not trunc else f"corridor_truncated:{break_reason}",
            speed_signs_available=True,
            corridor_safe_dist_m=round(safe_dist, 2) if safe_dist is not None else None,
            corridor_break_reason=break_reason,
            truncated_by_integrity=trunc,
            in_untrusted_sector=False,
        )

    def get_intersection_for_node(self, uid: int) -> tuple[MapIntersection, int] | None:
        if self._conn is None:
            return self._uid_to_intersection.get(uid)
        if uid in self._prefab_by_node_cache:
            return self._prefab_by_node_cache[uid]
        with self._db_lock:
            if self._has_v23_trust:
                row = self._conn.execute(
                    """
                    SELECT p.uid, p.x, p.z, p.radius_m, p.has_traffic_light, p.model_token,
                           p.semaphores_json, p.entry_exit_json, pn.node_idx, p.trust_flags
                    FROM prefab_nodes pn
                    JOIN prefabs p ON p.uid = pn.prefab_uid
                    WHERE pn.node_uid = ?
                    """,
                    (u64_to_i64(uid),),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT p.uid, p.x, p.z, p.radius_m, p.has_traffic_light, p.model_token,
                           p.semaphores_json, p.entry_exit_json, pn.node_idx, 0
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
            trust_flags = int(row[9])
            # Strictly require `has_traffic_light == 1` (NEVER `bool(-1)` -> True for UNKNOWN!)
            ix = MapIntersection(
                intersection_id=f"PF_{pf_uid}",
                node_uids=(),
                world_x=float(row[1]),
                world_z=float(row[2]),
                radius_m=float(row[3]),
                has_traffic_light=(int(row[4]) == 1 and (trust_flags & PREFAB_TOPO_UNTRUSTED_MASK) == 0),
                name=str(row[5]),
                semaphores=sems,
                entry_exit=ee,
                trust_flags=trust_flags,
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
                if self._has_v23_trust:
                    rows = self._conn.execute(
                        """
                        SELECT semaphores_json FROM prefabs
                        WHERE has_traffic_light = 1
                          AND trust_flags = 0
                          AND x BETWEEN ? AND ?
                          AND z BETWEEN ? AND ?
                        """,
                        (world_x - pad, world_x + pad, world_z - pad, world_z + pad),
                    ).fetchall()
                else:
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

    def get_road_trust_flags_between(self, uid_a: int, uid_b: int) -> int:
        """Return Schema v2.3 `road_attrs.trust_flags` for the road connecting `(uid_a, uid_b)` (0 if trusted or not a road)."""
        if self._conn is None or not self._has_v23_trust:
            return 0
        key = (uid_a, uid_b) if uid_a <= uid_b else (uid_b, uid_a)
        if key in self._road_trust_cache:
            return self._road_trust_cache[key]
        ia, ib = u64_to_i64(uid_a), u64_to_i64(uid_b)
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT a.trust_flags
                FROM roads r
                JOIN road_attrs a ON a.road_uid = r.uid
                WHERE (r.start_uid = ? AND r.end_uid = ?) OR (r.start_uid = ? AND r.end_uid = ?)
                LIMIT 1
                """,
                (ia, ib, ib, ia),
            ).fetchone()
        res = int(row[0]) if row else 0
        if len(self._road_trust_cache) > 16000:
            self._road_trust_cache.clear()
        self._road_trust_cache[key] = res
        return res

    def has_untrusted_road_between(self, uid_a: int, uid_b: int) -> bool:
        return self.get_road_trust_flags_between(uid_a, uid_b) != 0

    def has_untrusted_outgoing_road_from_node(self, node_uid: int) -> bool:
        """Return True if ANY road incident to `node_uid` has `road_attrs.trust_flags != 0`."""
        if self._conn is None or not self._has_v23_trust:
            return False
        if node_uid in self._node_untrusted_out_cache:
            return self._node_untrusted_out_cache[node_uid]
        iu = u64_to_i64(node_uid)
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT 1
                FROM roads r
                JOIN road_attrs a ON a.road_uid = r.uid
                WHERE (r.start_uid = ? OR r.end_uid = ?) AND a.trust_flags != 0
                LIMIT 1
                """,
                (iu, iu),
            ).fetchone()
        res = row is not None
        if len(self._node_untrusted_out_cache) > 16000:
            self._node_untrusted_out_cache.clear()
        self._node_untrusted_out_cache[node_uid] = res
        return res

    def _resolve_route_slots(
        self,
        route_nodes: list[RouteNode],
        start_idx: int,
        end_idx: int,
    ) -> tuple[list[tuple[int, int, tuple[float, float] | None, float]], int, int]:
        """Resolve `(route_idx, uid, xy_or_None, dist_to_end)` WITHOUT skipping missing nodes.

        Preserving `None` slots guarantees missing sectors/nodes can NEVER be silently bridged
        by a synthetic straight chord connecting upstream and downstream endpoints.
        Returns `(slots, checked_count, resolved_count)`.
        """
        s = max(0, start_idx)
        e = min(len(route_nodes), end_idx)
        slots: list[tuple[int, int, tuple[float, float] | None, float]] = []
        checked = 0
        resolved = 0
        prev_uid: int | None = None
        for idx in range(s, e):
            rn = route_nodes[idx]
            if rn.node_uid == prev_uid:
                continue
            prev_uid = rn.node_uid
            checked += 1
            xy = self.get_node_xy(rn.node_uid)
            if xy is not None:
                resolved += 1
            slots.append((idx, rn.node_uid, xy, rn.distance_to_end_m))
        return (slots, checked, resolved)

    def _is_valid_contiguous_step(
        self,
        uid1: int,
        x1: float,
        z1: float,
        uid2: int,
        x2: float,
        z2: float,
    ) -> tuple[bool, str]:
        """Verify that consecutive resolved route nodes `(uid1 -> uid2)` do not jump across an untrusted sector or disconnected gap."""
        if self.first_untrusted_fraction(x1, z1, x2, z2) is not None:
            return (False, "crossed_untrusted_sector")
        # On SQLite indices (where all map roads are indexed), reject long synthetic chords (>250m)
        # that have neither a connecting road nor shared prefab membership.
        if self._conn is not None:
            chord = math.hypot(x2 - x1, z2 - z1)
            if chord > 250.0 and self.get_road_length_between(uid1, uid2) is None:
                pf1 = self.get_intersection_for_node(uid1)
                pf2 = self.get_intersection_for_node(uid2)
                same_pf = (
                    pf1 is not None
                    and pf2 is not None
                    and pf1[0].intersection_id == pf2[0].intersection_id
                )
                if not same_pf:
                    return (False, "disconnected_route_gap")
        return (True, "")

    def _match_truck_in_slots(
        self,
        slots: list[tuple[int, int, tuple[float, float] | None, float]],
        truck_x: float,
        truck_z: float,
        forward_x: float,
        forward_z: float,
        last_abs_idx: int | None,
    ) -> tuple[int, int, float, float, float, float]:
        """Match truck strictly onto contiguous valid slot pairs `(slots[i], slots[i+1])`.

        Returns `(best_slot_i, best_abs_idx, proj_t, lateral_m, heading_err_deg, score)`.
        `best_slot_i == -1` when no valid contiguous segment exists.
        """
        best_slot_i = -1
        best_abs_idx = 0
        best_score = float("inf")
        best_proj_t = 0.0
        best_lat = float("inf")
        best_ang = 180.0

        for i in range(len(slots) - 1):
            abs_i, u1, xy1, _ = slots[i]
            _, u2, xy2, _ = slots[i + 1]
            if xy1 is None or xy2 is None:
                continue
            x1, z1 = xy1
            x2, z2 = xy2
            if self.is_world_point_in_untrusted_sector(x1, z1):
                continue
            step_ok, _ = self._is_valid_contiguous_step(u1, x1, z1, u2, x2, z2)
            if not step_ok:
                continue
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
            if last_abs_idx is not None:
                delta_i = abs_i - last_abs_idx
                if delta_i < -2:
                    cont_penalty = min(80.0, abs(delta_i) * 8.0)
                elif delta_i > 8:
                    cont_penalty = min(60.0, (delta_i - 8) * 3.0)

            score = lateral_dist + dir_penalty + cont_penalty
            if score < best_score:
                best_score = score
                best_slot_i = i
                best_abs_idx = abs_i
                best_proj_t = t
                best_lat = lateral_dist
                best_ang = ang

        return (best_slot_i, best_abs_idx, best_proj_t, best_lat, best_ang, best_score)

    def _extract_contiguous_corridor(
        self,
        slots: list[tuple[int, int, tuple[float, float] | None, float]],
        best_slot_i: int,
        proj_t: float,
    ) -> tuple[list[tuple[int, int, float, float, float]], int, float | None, str]:
        """Extract strictly unbroken corridor around `best_slot_i`, hard-truncating at the first missing node or gap.

        Returns `(coords, new_local_seg_i, safe_end_dist_m, break_reason)`.
        """
        # Keep up to 6 contiguous backward slots behind `best_slot_i` (for entry tangent & inside-prefab backtrack)
        back_coords: list[tuple[int, int, float, float, float]] = []
        b_cur = best_slot_i
        for _ in range(6):
            if b_cur <= 0:
                break
            p_abs, pu, pxy, pd = slots[b_cur - 1]
            _, cu, cxy, _ = slots[b_cur]
            if pxy is None or cxy is None:
                break
            if self.is_world_point_in_untrusted_sector(pxy[0], pxy[1]):
                break
            ok_b, _ = self._is_valid_contiguous_step(pu, pxy[0], pxy[1], cu, cxy[0], cxy[1])
            if not ok_b:
                break
            back_coords.append((p_abs, pu, pxy[0], pxy[1], pd))
            b_cur -= 1
        back_coords.reverse()

        a0, u0, xy0, d0 = slots[best_slot_i]
        a1, u1, xy1, d1 = slots[best_slot_i + 1]
        assert xy0 is not None and xy1 is not None
        coords: list[tuple[int, int, float, float, float]] = list(back_coords)
        new_local_seg_i = len(coords)
        coords.append((a0, u0, xy0[0], xy0[1], d0))
        coords.append((a1, u1, xy1[0], xy1[1], d1))

        seg0_arc, _ = self._segment_arc_length(u0, xy0[0], xy0[1], u1, xy1[0], xy1[1])
        acc_dist = (1.0 - proj_t) * seg0_arc
        safe_end_dist_m: float | None = None
        break_reason = ""

        prev_u, prev_x, prev_z = u1, xy1[0], xy1[1]
        for k in range(best_slot_i + 2, len(slots)):
            ak, uk, xyk, dk = slots[k]
            if xyk is None:
                safe_end_dist_m = round(max(0.0, acc_dist), 2)
                break_reason = "missing_route_node"
                break
            step_ok, step_err = self._is_valid_contiguous_step(prev_u, prev_x, prev_z, uk, xyk[0], xyk[1])
            if not step_ok:
                if step_err == "crossed_untrusted_sector":
                    fraction = self.first_untrusted_fraction(prev_x, prev_z, xyk[0], xyk[1])
                    length, _ = self._segment_arc_length(prev_u, prev_x, prev_z, uk, xyk[0], xyk[1])
                    acc_dist += length * (fraction or 0.0)
                safe_end_dist_m = round(max(0.0, acc_dist), 2)
                break_reason = step_err
                break
            arc_k, _ = self._segment_arc_length(prev_u, prev_x, prev_z, uk, xyk[0], xyk[1])
            acc_dist += arc_k
            coords.append((ak, uk, xyk[0], xyk[1], dk))
            prev_u, prev_x, prev_z = uk, xyk[0], xyk[1]

        return (coords, new_local_seg_i, safe_end_dist_m, break_reason)

    def _project_truck_route_window(
        self,
        route_nodes: list[RouteNode],
        truck_x: float,
        truck_z: float,
        forward_x: float,
        forward_z: float,
        *,
        route_hash: str = "",
        track_key: str = "preview",
        lookahead_nodes: int = 240,
    ) -> _ProjectedCorridor:
        """Match truck onto an arbitrarily long route (up to 6000 nodes) with slot-preserving hard-break truncation."""
        n_total = len(route_nodes)
        prev_hash, last_abs_idx = self._route_tracks.get(track_key, ("", None))
        if route_hash and route_hash != prev_hash:
            last_abs_idx = None
            prev_hash = route_hash
            self._route_tracks[track_key] = (route_hash, None)
            if track_key == "preview":
                self._last_route_hash = route_hash
                self._last_seg_idx = None

        if self.is_world_point_in_untrusted_sector(truck_x, truck_z):
            return _ProjectedCorridor(
                coords=[],
                best_local_i=0,
                best_abs_idx=0,
                proj_t=0.0,
                best_lat=float("inf"),
                best_ang=180.0,
                hit_ratio=0.0,
                error_reason="in_untrusted_sector",
                safe_end_dist_m=0.0,
                break_reason="in_untrusted_sector",
                in_untrusted_sector=True,
            )

        # Fast path for short/medium routes (<= 400 nodes): resolve entire route preserving missing-node slots
        if n_total <= 400:
            slots, checked, resolved = self._resolve_route_slots(route_nodes, 0, n_total)
            hit_ratio = resolved / float(max(1, checked))
            if resolved < 2:
                return _ProjectedCorridor(
                    [], 0, 0, 0.0, float("inf"), 180.0, hit_ratio, "route_nodes_not_in_map_index",
                    safe_end_dist_m=0.0, break_reason="missing_route_node",
                )
            slot_i, abs_i, proj_t, lat, ang, _ = self._match_truck_in_slots(
                slots, truck_x, truck_z, forward_x, forward_z, last_abs_idx
            )
            if slot_i < 0:
                return _ProjectedCorridor(
                    [], 0, 0, 0.0, float("inf"), 180.0, hit_ratio, "route_nodes_not_in_map_index",
                    safe_end_dist_m=0.0, break_reason="missing_route_node",
                )
            if lat > 65.0 or ang > 95.0:
                return _ProjectedCorridor(
                    [], 0, abs_i, proj_t, lat, ang, hit_ratio, "off_route_or_opposite_heading"
                )
            coords, loc_i, safe_d, b_rsn = self._extract_contiguous_corridor(slots, slot_i, proj_t)
            self._route_tracks[track_key] = (route_hash or prev_hash, abs_i)
            if track_key == "preview":
                self._last_seg_idx = abs_i
            return _ProjectedCorridor(coords, loc_i, abs_i, proj_t, lat, ang, hit_ratio, "", safe_d, b_rsn)

        # Long-haul route (> 400 nodes):
        # 1. Warm tracking anchor sliding window
        if last_abs_idx is not None:
            win_start = max(0, last_abs_idx - 25)
            win_end = min(n_total, last_abs_idx + max(lookahead_nodes, 200))
            slots, checked, resolved = self._resolve_route_slots(route_nodes, win_start, win_end)
            hit_ratio = resolved / float(max(1, checked))
            if resolved >= 2:
                slot_i, abs_i, proj_t, lat, ang, _ = self._match_truck_in_slots(
                    slots, truck_x, truck_z, forward_x, forward_z, last_abs_idx
                )
                if slot_i >= 0 and lat <= 65.0 and ang <= 95.0:
                    tail_needed_end = min(n_total, abs_i + lookahead_nodes)
                    if tail_needed_end > win_end:
                        extra_slots, extra_checked, extra_resolved = self._resolve_route_slots(
                            route_nodes, win_end, tail_needed_end
                        )
                        if extra_slots and slots and extra_slots[0][1] == slots[-1][1]:
                            extra_slots = extra_slots[1:]
                        slots.extend(extra_slots)
                        checked += extra_checked
                        resolved += extra_resolved
                        hit_ratio = resolved / float(max(1, checked))
                    coords, loc_i, safe_d, b_rsn = self._extract_contiguous_corridor(slots, slot_i, proj_t)
                    self._route_tracks[track_key] = (route_hash or prev_hash, abs_i)
                    if track_key == "preview":
                        self._last_seg_idx = abs_i
                    return _ProjectedCorridor(coords, loc_i, abs_i, proj_t, lat, ang, hit_ratio, "", safe_d, b_rsn)

        # 2. Cold start or re-acquire: coarse global stride scan + multi-candidate refinement
        stride = 8
        coarse_samples: list[tuple[float, int]] = []
        coarse_checked = 0
        coarse_hits = 0
        probe_indices = list(range(0, n_total, stride))
        if probe_indices[-1] != n_total - 1:
            probe_indices.append(n_total - 1)
        for idx in probe_indices:
            coarse_checked += 1
            xy = self.get_node_xy(route_nodes[idx].node_uid)
            if xy is not None and not self.is_world_point_in_untrusted_sector(xy[0], xy[1]):
                coarse_hits += 1
                coarse_samples.append((math.hypot(truck_x - xy[0], truck_z - xy[1]), idx))

        coarse_hit_ratio = coarse_hits / float(max(1, coarse_checked))
        if len(coarse_samples) < 2:
            return _ProjectedCorridor(
                [], 0, 0, 0.0, float("inf"), 180.0, coarse_hit_ratio, "route_nodes_not_in_map_index",
                safe_end_dist_m=0.0, break_reason="missing_route_node",
            )

        coarse_samples.sort(key=lambda item: item[0])
        anchors: list[int] = []
        for _d, c_idx in coarse_samples:
            if all(abs(c_idx - a) >= stride * 3 for a in anchors):
                anchors.append(c_idx)
                if len(anchors) >= 6:
                    break

        best_global: tuple[float, int, float, float, float] | None = None
        for anc in anchors:
            sub_slots, _, sub_res = self._resolve_route_slots(route_nodes, max(0, anc - 20), min(n_total, anc + 21))
            if sub_res < 2:
                continue
            si, abs_i, proj_t, lat, ang, score = self._match_truck_in_slots(
                sub_slots, truck_x, truck_z, forward_x, forward_z, None
            )
            if si >= 0 and (best_global is None or score < best_global[0]):
                best_global = (score, abs_i, proj_t, lat, ang)

        if best_global is None:
            return _ProjectedCorridor(
                [], 0, 0, 0.0, float("inf"), 180.0, coarse_hit_ratio, "route_nodes_not_in_map_index",
                safe_end_dist_m=0.0, break_reason="missing_route_node",
            )

        _, best_abs_i, best_proj_t, best_lat, best_ang = best_global
        if best_lat > 65.0 or best_ang > 95.0:
            return _ProjectedCorridor(
                [], 0, best_abs_i, best_proj_t, best_lat, best_ang, coarse_hit_ratio, "off_route_or_opposite_heading"
            )

        fin_start = max(0, best_abs_i - 5)
        fin_end = min(n_total, best_abs_i + lookahead_nodes)
        slots, checked, resolved = self._resolve_route_slots(route_nodes, fin_start, fin_end)
        hit_ratio = resolved / float(max(1, checked))
        if resolved < 2:
            return _ProjectedCorridor(
                [], 0, best_abs_i, 0.0, float("inf"), 180.0, hit_ratio, "route_nodes_not_in_map_index",
                safe_end_dist_m=0.0, break_reason="missing_route_node",
            )

        slot_i, abs_i, proj_t, lat, ang, _ = self._match_truck_in_slots(
            slots, truck_x, truck_z, forward_x, forward_z, best_abs_i
        )
        if slot_i < 0:
            return _ProjectedCorridor(
                [], 0, best_abs_i, 0.0, float("inf"), 180.0, hit_ratio, "route_nodes_not_in_map_index",
                safe_end_dist_m=0.0, break_reason="missing_route_node",
            )
        if lat > 65.0 or ang > 95.0:
            return _ProjectedCorridor(
                [], 0, abs_i, proj_t, lat, ang, hit_ratio, "off_route_or_opposite_heading"
            )

        coords, loc_i, safe_d, b_rsn = self._extract_contiguous_corridor(slots, slot_i, proj_t)
        self._route_tracks[track_key] = (route_hash or prev_hash, abs_i)
        if track_key == "preview":
            self._last_seg_idx = abs_i
        return _ProjectedCorridor(coords, loc_i, abs_i, proj_t, lat, ang, hit_ratio, "", safe_d, b_rsn)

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

        corr = self._project_truck_route_window(
            route_nodes,
            truck_x,
            truck_z,
            forward_x,
            forward_z,
            route_hash=route_hash,
            track_key="preview",
            lookahead_nodes=240,
        )
        coords = corr.coords
        best_seg_i = corr.best_local_i
        best_abs_idx = corr.best_abs_idx
        best_proj_t = corr.proj_t
        best_lat = corr.best_lat
        best_ang = corr.best_ang
        hit_ratio = corr.hit_ratio
        err_reason = corr.error_reason
        if err_reason:
            return RouteProjectionDiagnostics(
                projections=[],
                matched_segment_index=best_abs_idx if err_reason == "off_route_or_opposite_heading" else None,
                lateral_error_m=round(best_lat, 2) if math.isfinite(best_lat) else None,
                heading_error_deg=round(best_ang, 1) if best_ang < 180.0 else None,
                route_node_hit_ratio=round(hit_ratio, 3),
                discard_reason=err_reason,
                corridor_safe_dist_m=0.0 if corr.in_untrusted_sector else corr.safe_end_dist_m,
                corridor_break_reason=corr.break_reason,
                truncated_by_integrity=bool(corr.in_untrusted_sector or corr.break_reason),
                in_untrusted_sector=corr.in_untrusted_sector,
            )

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
                if iv_candidates and ix.is_timing_trusted:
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
                bound_semaphore_timing=bound_timing if ix.is_timing_trusted else None,
                bound_semaphore_profile=bound_prof if ix.is_timing_trusted else "",
                route_node_hit_ratio=round(hit_ratio, 3),
                match_reason="ppd_bound" if bound_ids else "route_prefab",
                timing_trusted=ix.is_timing_trusted,
                trust_flags=ix.trust_flags,
            )
            return (proj, raw_stop_dist)

        ci = best_seg_i + 1
        safe_dist = corr.safe_end_dist_m
        break_reason = corr.break_reason
        stop_scanning_untrusted = False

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
            if not cur_ix.is_topology_trusted or cur_entry_idx < 0:
                # Currently inside an untrusted prefab: truncate route-indexed preview immediately (0 m)
                # so preview degrades cleanly to live SDK corridor matching!
                safe_dist = 0.0
                break_reason = "untrusted_prefab_topology"
                stop_scanning_untrusted = True
            else:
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

        while not stop_scanning_untrusted and ci < len(coords) and len(results) < max_count:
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

            # NEVER treat an untrusted prefab (has_traffic_light=-1) as "confirmed no traffic light"!
            # Hard-truncate route-indexed intersection scan here so preview falls back to SDK corridor.
            if not ix.is_topology_trusted or entry_node_idx < 0:
                cur_d = round(max(0.0, cum_dist), 2)
                if safe_dist is None or cur_d < safe_dist:
                    safe_dist = cur_d
                    break_reason = "untrusted_prefab_topology"
                break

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

        trunc = bool(break_reason) and (safe_dist is not None and safe_dist <= max_lookahead_m)
        if trunc:
            empty_reason = f"corridor_truncated:{break_reason}"
        else:
            empty_reason = (
                "no_signalized_intersections_ahead_on_route"
                if signalized_only
                else "no_intersections_ahead_on_route"
            )
        return RouteProjectionDiagnostics(
            projections=results,
            matched_segment_index=best_abs_idx,
            lateral_error_m=round(best_lat, 2),
            heading_error_deg=round(best_ang, 1),
            route_node_hit_ratio=round(hit_ratio, 3),
            discard_reason="" if results else empty_reason,
            on_route=True,
            skipped_non_signalized_count=skipped_non_signalized,
            corridor_safe_dist_m=round(safe_dist, 2) if safe_dist is not None else None,
            corridor_break_reason=break_reason,
            truncated_by_integrity=trunc,
            in_untrusted_sector=False,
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

    # ------------------------------------------------------------------
    # Schema v2.1 Highway Exit & Interchange Topology Queries (Read-only)
    # ------------------------------------------------------------------

    @property
    def has_highway_topology(self) -> bool:
        return self._has_v21_tables

    def get_directional_road_attrs(
        self, uid_from: int, uid_to: int
    ) -> tuple[int, int, int, float, int] | None:
        """Return `(travel_class, travel_lanes, is_low_density, length_m, flags)` from `uid_from` -> `uid_to`."""
        if self._conn is None or not self._has_v21_tables:
            return None
        key = (uid_from, uid_to)
        if key in self._road_dir_cache:
            return self._road_dir_cache[key]
        ia, ib = u64_to_i64(uid_from), u64_to_i64(uid_to)
        with self._db_lock:
            if self._has_v23_trust:
                row = self._conn.execute(
                    """
                    SELECT r.start_uid, r.length_m, a.right_class, a.left_class,
                           a.right_lanes, a.left_lanes, a.flags, a.trust_flags
                    FROM roads r
                    JOIN road_attrs a ON a.road_uid = r.uid
                    WHERE (r.start_uid = ? AND r.end_uid = ?) OR (r.start_uid = ? AND r.end_uid = ?)
                    LIMIT 1
                    """,
                    (ia, ib, ib, ia),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT r.start_uid, r.length_m, a.right_class, a.left_class,
                           a.right_lanes, a.left_lanes, a.flags, 0
                    FROM roads r
                    JOIN road_attrs a ON a.road_uid = r.uid
                    WHERE (r.start_uid = ? AND r.end_uid = ?) OR (r.start_uid = ? AND r.end_uid = ?)
                    LIMIT 1
                    """,
                    (ia, ib, ib, ia),
                ).fetchone()
        if row is None or int(row[7]) != 0:
            res = None
        else:
            forward = int(row[0]) == ia
            r_cls, l_cls = int(row[2]), int(row[3])
            r_lanes, l_lanes = int(row[4]), int(row[5])
            flags = int(row[6])
            t_cls = r_cls if forward else l_cls
            t_lanes = r_lanes if forward else l_lanes
            low_d = 1 if (flags & (RoadAttrFlags.RIGHT_LOW_DENSITY if forward else RoadAttrFlags.LEFT_LOW_DENSITY)) else 0
            res = (t_cls, t_lanes, low_d, float(row[1]), flags)
        if len(self._road_dir_cache) > 16000:
            self._road_dir_cache.clear()
        self._road_dir_cache[key] = res
        return res

    def get_outgoing_road_from_node(
        self, node_uid: int, *, exclude_other_uid: int | None = None
    ) -> tuple[int, int, int, float, int, int] | None:
        """Return outgoing road `(travel_class, travel_lanes, is_low_density, length_m, flags, other_uid)` at `node_uid`."""
        if self._conn is None or not self._has_v21_tables:
            return None
        iu = u64_to_i64(node_uid)
        with self._db_lock:
            if self._has_v23_trust:
                rows = self._conn.execute(
                    """
                    SELECT r.start_uid, r.end_uid, r.length_m, a.right_class, a.left_class,
                           a.right_lanes, a.left_lanes, a.flags
                    FROM roads r
                    JOIN road_attrs a ON a.road_uid = r.uid
                    WHERE (r.start_uid = ? OR r.end_uid = ?) AND a.trust_flags = 0
                    """,
                    (iu, iu),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT r.start_uid, r.end_uid, r.length_m, a.right_class, a.left_class,
                           a.right_lanes, a.left_lanes, a.flags
                    FROM roads r
                    JOIN road_attrs a ON a.road_uid = r.uid
                    WHERE r.start_uid = ? OR r.end_uid = ?
                    """,
                    (iu, iu),
                ).fetchall()
        if not rows:
            return None
        best: tuple[int, int, int, float, int, int] | None = None
        for row in rows:
            su, eu = int(row[0]), int(row[1])
            forward = su == iu
            other_u64 = i64_to_u64(eu if forward else su)
            if exclude_other_uid is not None and other_u64 == exclude_other_uid:
                continue
            t_cls = int(row[3]) if forward else int(row[4])
            t_lanes = int(row[5]) if forward else int(row[6])
            flags = int(row[7])
            low_d = 1 if (flags & (RoadAttrFlags.RIGHT_LOW_DENSITY if forward else RoadAttrFlags.LEFT_LOW_DENSITY)) else 0
            cand = (t_cls, t_lanes, low_d, float(row[2]), flags, other_u64)
            if best is None or (cand[1] > 0 and best[1] == 0) or (cand[0] > best[0]):
                best = cand
        return best

    def get_prefab_attrs(self, prefab_uid_u64: int) -> tuple[int, int, dict[str, Any], str] | None:
        """Return `(kind_flags, country_id, arms_dict, ppd_path)` for `prefab_uid_u64`."""
        if self._conn is None or not self._has_v21_tables:
            return None
        if prefab_uid_u64 in self._prefab_attrs_cache:
            return self._prefab_attrs_cache[prefab_uid_u64]
        with self._db_lock:
            row = self._conn.execute(
                "SELECT kind_flags, country_id, arms_json, ppd_path FROM prefab_attrs WHERE prefab_uid = ?",
                (u64_to_i64(prefab_uid_u64),),
            ).fetchone()
        if row is None:
            res = None
        else:
            arms = json.loads(row[2]) if row[2] else {}
            res = (int(row[0]), int(row[1]), arms, str(row[3]))
        if len(self._prefab_attrs_cache) > 8000:
            self._prefab_attrs_cache.clear()
        self._prefab_attrs_cache[prefab_uid_u64] = res
        return res

    def get_prefab_members(self, prefab_uid_u64: int) -> dict[int, int]:
        """Return `{node_idx: node_uid_u64}` for a prefab."""
        if self._conn is None:
            return {}
        if prefab_uid_u64 in self._prefab_members_cache:
            return self._prefab_members_cache[prefab_uid_u64]
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT node_idx, node_uid FROM prefab_nodes WHERE prefab_uid = ? AND node_idx >= 0",
                (u64_to_i64(prefab_uid_u64),),
            ).fetchall()
        res = {int(r[0]): i64_to_u64(int(r[1])) for r in rows}
        if len(self._prefab_members_cache) > 8000:
            self._prefab_members_cache.clear()
        self._prefab_members_cache[prefab_uid_u64] = res
        return res

    def _is_service_loop_branch(
        self,
        exit_node_uid: int,
        origin_prefab_uid: int,
        entry_fx: float,
        entry_fz: float,
        *,
        max_hops: int = 6,
        max_dist_m: float = 550.0,
    ) -> bool:
        """Bounded downstream trace detecting highway rest/service turnouts without crossing local junctions."""
        if self._conn is None or not self._has_v21_tables:
            return False
        visited: set[int] = {exit_node_uid}
        prev_uid: int | None = None
        cur_uid = exit_node_uid
        acc_dist = 0.0
        for _ in range(max_hops):
            rd = self.get_outgoing_road_from_node(cur_uid, exclude_other_uid=prev_uid)
            if rd is None:
                return False
            t_cls, _t_lanes, _low_d, ln, _flags, nxt_uid = rd
            if t_cls == RoadClass.SLOW_OR_INVIS:
                return True
            if t_cls == RoadClass.NON_DRIVABLE:
                return False
            acc_dist += ln
            if acc_dist > max_dist_m or nxt_uid in visited:
                return False
            visited.add(nxt_uid)

            # Check if next node enters a prefab
            pf_hit = self.get_intersection_for_node(nxt_uid)
            if pf_hit is not None:
                pf_ix, _pf_in_idx = pf_hit
                try:
                    pf_u64 = int(pf_ix.intersection_id.split("_", 1)[1])
                except Exception:
                    return False
                if pf_u64 == origin_prefab_uid:
                    return False
                pattrs = self.get_prefab_attrs(pf_u64)
                if pattrs is not None:
                    kf = pattrs[0]
                    if kf & PrefabKindFlags.SERVICE_OR_GAS:
                        return True
                    # If we hit a regular crossroad or roundabout, this is a genuine highway off-ramp!
                    if kf & (PrefabKindFlags.CROSS_OR_JUNCTION | PrefabKindFlags.ROUNDABOUT):
                        return False
                return False
            prev_uid = cur_uid
            cur_uid = nxt_uid
        return False

    def count_nearby_signalized_prefabs(
        self, world_x: float, world_z: float, *, radius_m: float = 300.0
    ) -> int:
        """Count signalized prefabs within `radius_m` using the indexed `(has_traffic_light, x, z)` table."""
        if self._conn is None:
            return 0
        key = (int(round(world_x / 20.0)), int(round(world_z / 20.0)), int(round(radius_m)))
        if key in self._nearby_tl_cache:
            return self._nearby_tl_cache[key]
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) FROM prefabs
                WHERE has_traffic_light = 1
                  AND x BETWEEN ? AND ?
                  AND z BETWEEN ? AND ?
                """,
                (world_x - radius_m, world_x + radius_m, world_z - radius_m, world_z + radius_m),
            ).fetchone()
        cnt = int(row[0]) if row else 0
        if len(self._nearby_tl_cache) > 8000:
            self._nearby_tl_cache.clear()
        self._nearby_tl_cache[key] = cnt
        return cnt

    def _trace_upstream_highway_context(
        self,
        entry_node_uid: int,
        *,
        max_hops: int = 2,
        max_dist_m: float = 250.0,
    ) -> tuple[int, float, int]:
        """Strictly bounded upstream walk returning `(max_upstream_class, continuous_hw_len_m, hops_checked)`.

        Stops immediately at signalized prefabs, crossroads, roundabouts, or two-way local roads
        so motorway/expressway attributes can NEVER bleed into urban street networks.
        """
        if self._conn is None or not self._has_v21_tables:
            return (0, 0.0, 0)
        if entry_node_uid in self._upstream_ctx_cache:
            return self._upstream_ctx_cache[entry_node_uid]

        max_cls = 0
        hw_len = 0.0
        acc_dist = 0.0
        hops = 0
        cur_u = entry_node_uid
        visited = {cur_u}

        for _ in range(max_hops):
            iu = u64_to_i64(cur_u)
            with self._db_lock:
                if self._has_v23_trust:
                    rows = self._conn.execute(
                        """
                        SELECT r.start_uid, r.end_uid, r.length_m,
                               a.right_class, a.left_class, a.right_lanes, a.left_lanes, a.flags
                        FROM roads r
                        JOIN road_attrs a ON a.road_uid = r.uid
                        WHERE (r.start_uid = ? OR r.end_uid = ?) AND a.trust_flags = 0
                        """,
                        (iu, iu),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT r.start_uid, r.end_uid, r.length_m,
                               a.right_class, a.left_class, a.right_lanes, a.left_lanes, a.flags
                        FROM roads r
                        JOIN road_attrs a ON a.road_uid = r.uid
                        WHERE r.start_uid = ? OR r.end_uid = ?
                        """,
                        (iu, iu),
                    ).fetchall()
            chosen_in: tuple[int, int, int, bool, float] | None = None
            for su, eu, ln, rc, lc, rl, ll, fl in rows:
                us, ue = i64_to_u64(int(su)), i64_to_u64(int(eu))
                ow = bool(int(fl) & RoadAttrFlags.ONE_WAY)
                if cur_u == ue and int(rl) > 0 and us not in visited:
                    cand = (us, int(rc), int(rl), ow, float(ln))
                elif cur_u == us and int(ll) > 0 and ue not in visited:
                    cand = (ue, int(lc), int(ll), ow, float(ln))
                else:
                    continue
                if chosen_in is None or cand[1] > chosen_in[1] or (cand[1] == chosen_in[1] and cand[2] > chosen_in[2]):
                    chosen_in = cand
            if chosen_in is None:
                break
            prev_u, r_cls, r_lanes, r_ow, r_len = chosen_in
            hops += 1
            acc_dist += r_len
            if r_cls > max_cls:
                max_cls = r_cls
            if r_cls >= RoadClass.EXPRESSWAY and r_ow and r_lanes >= 2:
                hw_len += r_len
            if acc_dist > max_dist_m or not r_ow:
                break
            visited.add(prev_u)
            # Stop if upstream hits a signalized prefab, crossroad, or roundabout
            pf_hit = self.get_intersection_for_node(prev_u)
            if pf_hit is not None:
                pf_ix, _ = pf_hit
                if pf_ix.has_traffic_light:
                    break
                try:
                    pf_u = int(pf_ix.intersection_id.split("_", 1)[1])
                    pat = self.get_prefab_attrs(pf_u)
                    if pat is not None and (pat[0] & (PrefabKindFlags.CROSS_OR_JUNCTION | PrefabKindFlags.ROUNDABOUT)):
                        break
                except Exception:
                    break
                break
            cur_u = prev_u

        res = (max_cls, round(hw_len, 1), hops)
        if len(self._upstream_ctx_cache) > 12000:
            self._upstream_ctx_cache.clear()
        self._upstream_ctx_cache[entry_node_uid] = res
        return res

    def _branch_hits_signalized_near(
        self,
        exit_node_uid: int,
        origin_prefab_uid: int,
        *,
        max_hops: int = 2,
        max_dist_m: float = 65.0,
    ) -> bool:
        """Return True if outgoing branch immediately enters a signalized intersection within `max_dist_m`."""
        if self._conn is None or not self._has_v21_tables:
            return False
        cur_u = exit_node_uid
        prev_u: int | None = None
        acc = 0.0
        for _ in range(max_hops):
            rd = self.get_outgoing_road_from_node(cur_u, exclude_other_uid=prev_u)
            if rd is None:
                return False
            t_cls, _tl, _ld, ln, _fl, nxt = rd
            if t_cls <= RoadClass.SLOW_OR_INVIS:
                return False
            acc += ln
            if acc > max_dist_m:
                return False
            pf = self.get_intersection_for_node(nxt)
            if pf is not None:
                try:
                    pf_u = int(pf[0].intersection_id.split("_", 1)[1])
                except Exception:
                    return False
                if pf_u == origin_prefab_uid:
                    return False
                return bool(pf[0].has_traffic_light)
            prev_u = cur_u
            cur_u = nxt
        return False

    def classify_highway_fork(
        self,
        prefab_ix: MapIntersection,
        entry_node_idx: int,
        exit_node_idx: int,
        entry_node_uid: int,
        exit_node_uid: int,
        in_road_class: int,
        in_lanes: int,
        in_one_way: bool,
        entry_fx: float,
        entry_fz: float,
        *,
        world_distance_m: float = 0.0,
        gps_distance_m: float | None = None,
        fork_route_node_idx: int | None = None,
    ) -> HighwayForkProjection | None:
        """Classify a branching prefab (`out_degree >= 2` from `entry_node_idx`) into exit/split/service/pass.

        Strictly derives left/right side from PPD-local fork geometry (NEVER from country driving rules).
        Applies:
        - Bounded local motorway context compensation for missing `.base` lanesVariant (e.g. `un03` Case #138),
          preserving raw_in_road_class, inferred in_road_class, and inference reason.
        - Multi-factor urban EXPRESSWAY vs highway-grade EXPRESSWAY discrimination (Case #94).
        - Multi-factor equal-lane degraded-branch split evaluation (Case #90).
        - Conservative silence when modular fork geometry conflicts on left/right side.
        - Reliable input-lane reachability count (`recommended_lane_count`, never inferred solely from out_lanes).
        """
        if prefab_ix.has_traffic_light or not prefab_ix.is_topology_trusted:
            return None
        if entry_node_idx < 0 or exit_node_idx < 0:
            return None
        try:
            pf_u64 = int(prefab_ix.intersection_id.split("_", 1)[1])
        except Exception:
            return None
        pattrs = self.get_prefab_attrs(pf_u64)
        if pattrs is None:
            return None
        kind_flags, country_id, arms_all, ppd_path = pattrs

        # Exclude roundabouts and toll-plaza internal fan-outs
        if kind_flags & (PrefabKindFlags.ROUNDABOUT | PrefabKindFlags.TOLL):
            return None

        entry_arm_data = arms_all.get(str(entry_node_idx))
        if not entry_arm_data:
            return None
        exits_meta: dict[str, Any] = entry_arm_data.get("exits", {})
        if len(exits_meta) < 2 or str(exit_node_idx) not in exits_meta:
            return None

        in_ppd_lanes = int(entry_arm_data.get("in_lanes", 0))
        eff_in_lanes = max(in_lanes, in_ppd_lanes)

        # Must have >= 2 approach lanes so lane positioning is physically meaningful
        # (filters single-lane ramp-to-ramp internal forks where truck already has only 1 lane)
        if eff_in_lanes < 2:
            return None

        is_monolithic_cross = bool(kind_flags & PrefabKindFlags.CROSS_OR_JUNCTION)
        is_modular_fork = bool(kind_flags & PrefabKindFlags.FORK_OR_EXIT) and not is_monolithic_cross

        # Gather per-arm topology + connected outgoing road metadata first so bounded context compensation
        # and urban-vs-highway discrimination can inspect actual downstream arms cleanly.
        members = self.get_prefab_members(pf_u64)

        def _arm_info(o_idx: int, fallback_in_cls: int) -> dict[str, Any]:
            em = exits_meta[str(o_idx)]
            out_ppd = int(em.get("out_lanes", 0))
            in_reach = int(em.get("in_reach", 0))
            lane_lat = em.get("lane_lat")
            chord_ang = float(em.get("chord_ang", 0.0))
            tan_ang = float(em.get("tan_ang", chord_ang))
            o_uid = members.get(o_idx)
            rd = self.get_outgoing_road_from_node(o_uid) if o_uid is not None else None
            if rd is not None:
                r_cls, r_lanes, low_d, _ln, r_flags, _other = rd
                eff_lanes = out_ppd if out_ppd > 0 else r_lanes
                if r_lanes > 0 and out_ppd > 0:
                    eff_lanes = min(out_ppd, r_lanes)
            else:
                # Direct prefab-to-prefab weld: rely on PPD output_lanes and inherit incoming class
                r_cls = fallback_in_cls
                r_lanes = out_ppd
                low_d = 0
                r_flags = 0
                eff_lanes = out_ppd
            return {
                "idx": o_idx,
                "uid": o_uid,
                "is_uturn": (o_idx == entry_node_idx) or (abs(tan_ang) >= 155.0),
                "out_ppd": out_ppd,
                "in_reach": in_reach,
                "lane_lat": float(lane_lat) if lane_lat is not None else None,
                "road_class": r_cls,
                "road_lanes": r_lanes,
                "eff_lanes": eff_lanes,
                "low_density": bool(low_d),
                "flags": r_flags,
                "chord_ang": chord_ang,
                "tan_ang": tan_ang,
                "dev": 0.5 * (abs(tan_ang) + abs(chord_ang)),
            }

        raw_in_class = int(in_road_class)
        eff_in_class = raw_in_class
        inference_reason = ""
        upstream_max_cls, upstream_hw_len, _upstream_hops = self._trace_upstream_highway_context(entry_node_uid)
        nearby_tl_300 = 0

        # Evaluate initial highway eligibility + strictly bounded local motorway context compensation (Case #138):
        # Only eligible when a one-way multi-lane modular fork is marked LOCAL due to a missing `.base` variant,
        # has ZERO nearby traffic lights within 250 m, and a straight competing sibling continues as multi-lane MOTORWAY.
        if eff_in_class == RoadClass.LOCAL and is_modular_fork and in_one_way and eff_in_lanes >= 2:
            raw_chosen = _arm_info(exit_node_idx, raw_in_class)
            raw_sibs = [_arm_info(int(k), raw_in_class) for k in exits_meta if int(k) != exit_node_idx]
            straight_mw_sib = any(
                (not s["is_uturn"])
                and s["road_class"] == RoadClass.MOTORWAY
                and s["eff_lanes"] >= 2
                and s["eff_lanes"] >= eff_in_lanes - 1
                and abs(s["tan_ang"]) <= 15.0
                for s in raw_sibs
            )
            if straight_mw_sib and not raw_chosen["is_uturn"] and abs(raw_chosen["tan_ang"]) <= 35.0:
                nearby_tl_250 = self.count_nearby_signalized_prefabs(
                    prefab_ix.world_x, prefab_ix.world_z, radius_m=250.0
                )
                if nearby_tl_250 == 0:
                    eff_in_class = int(RoadClass.MOTORWAY)
                    if upstream_max_cls == RoadClass.MOTORWAY:
                        inference_reason = "upstream_and_sibling_motorway_context"
                    else:
                        inference_reason = "straight_sibling_motorway_context"

        is_highway_in = False
        if eff_in_class == RoadClass.MOTORWAY:
            is_highway_in = True
        elif eff_in_class == RoadClass.EXPRESSWAY and is_modular_fork and in_one_way:
            is_highway_in = True

        if not is_highway_in:
            return None

        chosen = _arm_info(exit_node_idx, eff_in_class)
        all_siblings = [_arm_info(int(k), eff_in_class) for k in exits_meta if int(k) != exit_node_idx]

        # Separate drivable siblings vs slow/invisible service-turnout siblings (so passing a C1 service bay
        # on a motorway is cleanly classified as STRAIGHT_PASS passed_service_turnout rather than ignored!).
        drivable_siblings = [
            s
            for s in all_siblings
            if s["road_class"] >= RoadClass.LOCAL and s["eff_lanes"] >= 1 and not s["is_uturn"]
        ]
        slow_service_siblings = [
            s
            for s in all_siblings
            if s["road_class"] == RoadClass.SLOW_OR_INVIS and not s["is_uturn"]
        ]
        if not drivable_siblings:
            if slow_service_siblings and chosen["road_class"] >= RoadClass.EXPRESSWAY and not chosen["is_uturn"]:
                sv = slow_service_siblings[0]
                c_lat = chosen["lane_lat"]
                s_lat = sv["lane_lat"]
                lat_d = (s_lat - c_lat) if (c_lat is not None and s_lat is not None) else 0.0
                t_d = sv["tan_ang"] - chosen["tan_ang"]
                if abs(lat_d) >= 0.8:
                    svc_side = HighwayExitSide.RIGHT.value if lat_d > 0.0 else HighwayExitSide.LEFT.value
                    sb = "lane_lat"
                elif abs(t_d) >= 2.0:
                    svc_side = HighwayExitSide.RIGHT.value if t_d > 0.0 else HighwayExitSide.LEFT.value
                    sb = "tan_ang"
                else:
                    svc_side = HighwayExitSide.UNKNOWN.value
                    sb = "unknown"
                return HighwayForkProjection(
                    prefab_id=prefab_ix.intersection_id,
                    model_token=prefab_ix.name,
                    ppd_path=ppd_path,
                    world_x=prefab_ix.world_x,
                    world_z=prefab_ix.world_z,
                    world_distance_m=round(max(0.0, world_distance_m), 2),
                    gps_distance_m=round(max(0.0, gps_distance_m), 1) if gps_distance_m is not None else None,
                    kind=HighwayExitKind.STRAIGHT_PASS.value,
                    side=svc_side,
                    entry_node_idx=entry_node_idx,
                    exit_node_idx=exit_node_idx,
                    in_road_class=eff_in_class,
                    in_lanes=eff_in_lanes,
                    chosen_road_class=chosen["road_class"],
                    chosen_lanes=chosen["eff_lanes"],
                    chosen_local_ang=round(chosen["tan_ang"], 1),
                    sibling_road_class=sv["road_class"],
                    sibling_lanes=sv["eff_lanes"],
                    sibling_local_ang=round(sv["tan_ang"], 1),
                    country_id=country_id,
                    reason="passed_service_turnout",
                    raw_in_road_class=raw_in_class,
                    road_class_inference_reason=inference_reason,
                    upstream_road_class=upstream_max_cls,
                    upstream_hw_len_m=upstream_hw_len,
                    lane_lat_chosen=c_lat,
                    lane_lat_sibling=s_lat,
                    in_reach_chosen=chosen["in_reach"],
                    in_reach_sibling=sv["in_reach"],
                    side_basis=sb,
                    fork_route_node_idx=fork_route_node_idx,
                )
            return None

        # On monolithic interchanges (3/4-way grade-separated cloverleafs/diamonds), the mainline continuation is
        # the straight-through motorway arm (|tan_ang| <= 25 deg, highest class & lanes).
        # On modular forks, primary sibling is the widest & straightest competing arm.
        sibling = max(
            drivable_siblings,
            key=lambda s: (
                1 if abs(s["tan_ang"]) <= 25.0 else 0,
                s["road_class"],
                s["eff_lanes"],
                -s["dev"],
            ),
        )

        # Multi-factor urban EXPRESSWAY vs highway-grade EXPRESSWAY discrimination (Case #94):
        # Never blocks MOTORWAY approaches or motorway-connected expressway branches!
        any_branch_motorway = (chosen["road_class"] == RoadClass.MOTORWAY) or (
            sibling["road_class"] == RoadClass.MOTORWAY
        )
        chosen_hits_tl_near = False
        if eff_in_class == RoadClass.EXPRESSWAY and not any_branch_motorway:
            nearby_tl_300 = self.count_nearby_signalized_prefabs(
                prefab_ix.world_x, prefab_ix.world_z, radius_m=300.0
            )
            if chosen["uid"] is not None:
                chosen_hits_tl_near = self._branch_hits_signalized_near(chosen["uid"], pf_u64, max_dist_m=60.0)
            tan_span = abs(chosen["tan_ang"] - sibling["tan_ang"])
            is_sharp_urban_geom = (abs(chosen["tan_ang"]) > 35.0) or (tan_span > 45.0)
            if (
                (nearby_tl_300 >= 4 and (is_sharp_urban_geom or chosen_hits_tl_near))
                or (abs(chosen["tan_ang"]) > 40.0 and tan_span > 50.0 and eff_in_lanes <= 2 and nearby_tl_300 >= 2)
                or (nearby_tl_300 >= 6 and eff_in_lanes <= 2 and upstream_hw_len < 40.0)
            ):
                return None

        # Determine exit side STRICTLY from PPD-local topology (NEVER from country_id!):
        # Priority 1: True PPD input-lane lateral position (`lane_lat_chosen - lane_lat_sibling`).
        # Priority 2: PPD outward tangent / chord angle difference (for equal-lane Y-splits where
        #   all input lanes can reach both exits or lane_lat is unavailable).
        # Conservative safety: if modular fork lane_lat and tan_ang strongly contradict each other,
        # mark side as UNKNOWN (silent) so we NEVER emit a wrong-direction instruction!
        c_lat = chosen["lane_lat"]
        s_lat = sibling["lane_lat"]
        tan_diff = chosen["tan_ang"] - sibling["tan_ang"]
        chord_diff = chosen["chord_ang"] - sibling["chord_ang"]

        side = HighwayExitSide.UNKNOWN.value
        side_basis = "unknown"
        chosen_ang = chosen["tan_ang"] if abs(tan_diff) >= 3.0 else chosen["chord_ang"]
        sibling_ang = sibling["tan_ang"] if abs(tan_diff) >= 3.0 else sibling["chord_ang"]

        lane_lat_diff = (c_lat - s_lat) if (c_lat is not None and s_lat is not None) else 0.0
        side_conflict = False
        if (
            not is_monolithic_cross
            and abs(lane_lat_diff) >= 1.0
            and abs(tan_diff) >= 12.0
            and ((lane_lat_diff > 0.0) != (tan_diff > 0.0))
        ):
            side_conflict = True
            side = HighwayExitSide.UNKNOWN.value
            side_basis = "conflict_lat_vs_tan"
        elif abs(lane_lat_diff) >= 0.8:
            side = HighwayExitSide.RIGHT.value if lane_lat_diff > 0.0 else HighwayExitSide.LEFT.value
            side_basis = "lane_lat"
        elif is_monolithic_cross:
            # On monolithic overpasses, exit tangent can point opposite to ramp departure side;
            # only trust angle fallback when exit is NOT a steep overpass turn (|tan_ang| < 45 deg)
            if abs(chosen["tan_ang"]) < 45.0:
                side_delta = tan_diff if abs(tan_diff) >= 3.0 else chord_diff
                if side_delta >= 2.0:
                    side = HighwayExitSide.RIGHT.value
                    side_basis = "monolithic_low_ang"
                elif side_delta <= -2.0:
                    side = HighwayExitSide.LEFT.value
                    side_basis = "monolithic_low_ang"
            else:
                side = HighwayExitSide.UNKNOWN.value
                side_basis = "monolithic_overpass_no_lat"
        else:
            side_delta = tan_diff if abs(tan_diff) >= 3.0 else chord_diff
            if side_delta >= 2.0:
                side = HighwayExitSide.RIGHT.value
                side_basis = "tan_ang" if abs(tan_diff) >= 3.0 else "chord_ang"
            elif side_delta <= -2.0:
                side = HighwayExitSide.LEFT.value
                side_basis = "tan_ang" if abs(tan_diff) >= 3.0 else "chord_ang"

        c_lanes = chosen["eff_lanes"]
        s_lanes = sibling["eff_lanes"]
        c_cls = chosen["road_class"]
        s_cls = sibling["road_class"]

        # Check whether chosen arm is clearly the straight mainline continuation on a monolithic/multi-arm prefab
        chosen_is_straight_mainline = (
            not chosen["is_uturn"]
            and abs(chosen["tan_ang"]) <= 20.0
            and c_cls >= s_cls
            and c_lanes >= s_lanes
            and (
                (is_monolithic_cross and abs(sibling["tan_ang"]) >= 45.0)
                or (chosen["in_reach"] > sibling["in_reach"] and abs(sibling["tan_ang"]) >= 45.0)
            )
        )

        # Service area / gas station detection on chosen arm ONLY when not continuing straight on mainline!
        chosen_is_service = False
        if chosen["road_class"] in (RoadClass.SLOW_OR_INVIS, RoadClass.NON_DRIVABLE):
            chosen_is_service = True
        elif (kind_flags & PrefabKindFlags.SERVICE_OR_GAS) and not (
            c_lanes > s_lanes or (c_lanes == s_lanes and abs(chosen["tan_ang"]) <= 10.0 and abs(sibling["tan_ang"]) >= 15.0)
        ):
            chosen_is_service = True
        elif not chosen_is_straight_mainline and c_lanes <= 1 and chosen["uid"] is not None:
            if self._is_service_loop_branch(chosen["uid"], pf_u64, entry_fx, entry_fz):
                chosen_is_service = True

        kind = HighwayExitKind.STRAIGHT_PASS.value
        reason = "mainline_continuation"

        if chosen_is_service:
            kind = HighwayExitKind.SERVICE_AREA.value
            reason = "service_or_gas_turnout"
        elif chosen_is_straight_mainline:
            kind = HighwayExitKind.STRAIGHT_PASS.value
            if abs(lane_lat_diff) >= 0.8:
                side = HighwayExitSide.RIGHT.value if (-lane_lat_diff) > 0.0 else HighwayExitSide.LEFT.value
            else:
                sd = -(tan_diff if abs(tan_diff) >= 3.0 else chord_diff)
                side = HighwayExitSide.RIGHT.value if sd >= 2.0 else (HighwayExitSide.LEFT.value if sd <= -2.0 else HighwayExitSide.UNKNOWN.value)
            reason = "passed_service_turnout" if (kind_flags & PrefabKindFlags.SERVICE_OR_GAS) else "passed_highway_exit"
        elif chosen["is_uturn"]:
            kind = HighwayExitKind.HIGHWAY_EXIT.value
            reason = "monolithic_uturn_exit_ramp"
        elif is_monolithic_cross:
            if c_cls < RoadClass.MOTORWAY or c_lanes < s_lanes:
                kind = HighwayExitKind.HIGHWAY_EXIT.value
                reason = "monolithic_interchange_exit"
            else:
                kind = HighwayExitKind.HIGHWAY_SPLIT.value
                reason = "monolithic_interchange_split"
        elif c_lanes < s_lanes:
            if c_lanes <= 1 or chosen["low_density"] or c_cls < RoadClass.MOTORWAY:
                kind = HighwayExitKind.HIGHWAY_EXIT.value
                reason = "fewer_lanes_exit_ramp"
            else:
                kind = HighwayExitKind.HIGHWAY_SPLIT.value
                reason = "multi_lane_motorway_branch"
        elif c_lanes > s_lanes:
            kind = HighwayExitKind.STRAIGHT_PASS.value
            if abs(lane_lat_diff) >= 0.8:
                side = HighwayExitSide.RIGHT.value if (-lane_lat_diff) > 0.0 else HighwayExitSide.LEFT.value
            else:
                sd = -(tan_diff if abs(tan_diff) >= 3.0 else chord_diff)
                side = HighwayExitSide.RIGHT.value if sd >= 2.0 else (HighwayExitSide.LEFT.value if sd <= -2.0 else HighwayExitSide.UNKNOWN.value)
            sib_is_service = bool(kind_flags & PrefabKindFlags.SERVICE_OR_GAS) or (
                sibling["eff_lanes"] <= 1
                and sibling["uid"] is not None
                and self._is_service_loop_branch(sibling["uid"], pf_u64, entry_fx, entry_fz)
            )
            reason = "passed_service_turnout" if sib_is_service else "passed_highway_exit"
        else:
            # Equal lanes on chosen and sibling (4->2+2, 3->2+2, 2->1+1)
            if c_cls < s_cls:
                kind = HighwayExitKind.HIGHWAY_EXIT.value
                reason = "lower_road_class_exit"
            elif c_cls > s_cls:
                # If chosen arm itself visibly diverges onto a multi-lane motorway split where lane choice matters
                # (e.g. 4->2+2 taking the +15 deg right 2 lanes while left 2 lanes drop to local), announce split!
                if (
                    eff_in_class == RoadClass.MOTORWAY
                    and chosen["in_reach"] < eff_in_lanes
                    and abs(chosen["tan_ang"]) >= 10.0
                    and abs(chosen["tan_ang"]) > abs(sibling["tan_ang"]) + 5.0
                ):
                    kind = HighwayExitKind.HIGHWAY_SPLIT.value
                    reason = "diverging_higher_class_split"
                else:
                    kind = HighwayExitKind.STRAIGHT_PASS.value
                    reason = "higher_road_class_mainline"
            elif c_cls >= RoadClass.EXPRESSWAY and s_cls >= RoadClass.EXPRESSWAY:
                if abs(lane_lat_diff) >= 0.8 or abs(tan_diff) >= 4.0 or abs(chord_diff) >= 4.0:
                    kind = HighwayExitKind.HIGHWAY_SPLIT.value
                    reason = "equal_lane_interchange_split"
                else:
                    kind = HighwayExitKind.STRAIGHT_PASS.value
                    reason = "ambiguous_equal_split"
            elif (
                # Case #90: EXPRESSWAY/MOTORWAY multi-lane approach where BOTH equal branches degrade to LOCAL.
                # Require composite topology evidence (smooth fork geometry, lane_lat/in_reach lane separation,
                # clear divergence on chosen arm, and non-urban signalized context) — NEVER angle alone!
                c_cls == RoadClass.LOCAL
                and s_cls == RoadClass.LOCAL
                and eff_in_class >= RoadClass.EXPRESSWAY
                and in_one_way
                and eff_in_lanes >= 2
                and (abs(lane_lat_diff) >= 0.8 or abs(tan_diff) >= 6.0)
                and abs(chosen["tan_ang"]) <= 35.0
                and abs(tan_diff) <= 45.0
                and abs(chosen["tan_ang"]) >= 10.0
                and abs(chosen["tan_ang"]) > abs(sibling["tan_ang"]) + 5.0
                and (chosen["in_reach"] < eff_in_lanes or sibling["in_reach"] < eff_in_lanes)
                and nearby_tl_300 < 3
                and not chosen_hits_tl_near
            ):
                if c_lanes >= 2:
                    kind = HighwayExitKind.HIGHWAY_SPLIT.value
                    reason = "degraded_equal_multilane_split"
                else:
                    kind = HighwayExitKind.HIGHWAY_EXIT.value
                    reason = "degraded_equal_singlelane_exit"
            else:
                kind = HighwayExitKind.STRAIGHT_PASS.value
                reason = "non_highway_equal_fork"

        if side_conflict and kind in (HighwayExitKind.HIGHWAY_EXIT.value, HighwayExitKind.HIGHWAY_SPLIT.value):
            reason = "side_geometry_conflict_silent"

        # Compute reliable input-lane count correspondence ONLY when PPD input-lane reachability confirms it
        # (NEVER inferred from out_lanes alone per Section 4.2!)
        rec_lane_cnt = 0
        if (
            kind == HighwayExitKind.HIGHWAY_SPLIT.value
            and in_ppd_lanes >= 3
            and chosen["in_reach"] >= 2
            and chosen["in_reach"] < in_ppd_lanes
            and chosen["in_reach"] == chosen["out_ppd"]
            and not side_conflict
        ):
            rec_lane_cnt = int(chosen["in_reach"])

        return HighwayForkProjection(
            prefab_id=prefab_ix.intersection_id,
            model_token=prefab_ix.name,
            ppd_path=ppd_path,
            world_x=prefab_ix.world_x,
            world_z=prefab_ix.world_z,
            world_distance_m=round(max(0.0, world_distance_m), 2),
            gps_distance_m=round(max(0.0, gps_distance_m), 1) if gps_distance_m is not None else None,
            kind=kind,
            side=side,
            entry_node_idx=entry_node_idx,
            exit_node_idx=exit_node_idx,
            in_road_class=eff_in_class,
            in_lanes=eff_in_lanes,
            chosen_road_class=c_cls,
            chosen_lanes=c_lanes,
            chosen_local_ang=round(chosen_ang, 1),
            sibling_road_class=s_cls,
            sibling_lanes=s_lanes,
            sibling_local_ang=round(sibling_ang, 1),
            country_id=country_id,
            reason=reason,
            raw_in_road_class=raw_in_class,
            road_class_inference_reason=inference_reason,
            upstream_road_class=upstream_max_cls,
            upstream_hw_len_m=upstream_hw_len,
            lane_lat_chosen=c_lat,
            lane_lat_sibling=s_lat,
            in_reach_chosen=chosen["in_reach"],
            in_reach_sibling=sibling["in_reach"],
            recommended_lane_count=rec_lane_cnt,
            side_basis=side_basis,
            nearby_tl_300m=nearby_tl_300,
            chosen_hits_tl_near=chosen_hits_tl_near,
            fork_route_node_idx=fork_route_node_idx,
        )

    def project_ahead_highway_exits(
        self,
        route_nodes: list[RouteNode],
        truck_x: float,
        truck_z: float,
        forward_x: float,
        forward_z: float,
        *,
        route_hash: str = "",
        max_lookahead_m: float = 1600.0,
    ) -> HighwayExitProjectionDiagnostics:
        """Scan ahead along `route_nodes` (1:1 world meters) for highway exits, splits, and passed exits."""
        if not self.is_loaded:
            return HighwayExitProjectionDiagnostics(forks=[], discard_reason=self.load_error or "map_index_unloaded")
        if not self._has_v21_tables:
            return HighwayExitProjectionDiagnostics(forks=[], discard_reason="map_index_missing_v21_highway_tables")
        if len(route_nodes) < 2:
            return HighwayExitProjectionDiagnostics(forks=[], discard_reason="route_too_short")

        corr = self._project_truck_route_window(
            route_nodes,
            truck_x,
            truck_z,
            forward_x,
            forward_z,
            route_hash=route_hash,
            track_key="highway_exit",
            lookahead_nodes=240,
        )
        coords = corr.coords
        best_seg_i = corr.best_local_i
        best_abs_idx = corr.best_abs_idx
        best_proj_t = corr.proj_t
        best_lat = corr.best_lat
        best_ang = corr.best_ang
        hit_ratio = corr.hit_ratio
        err_reason = corr.error_reason
        if err_reason:
            return HighwayExitProjectionDiagnostics(
                forks=[],
                matched_segment_index=best_abs_idx if err_reason == "off_route_or_opposite_heading" else None,
                lateral_error_m=round(best_lat, 2) if math.isfinite(best_lat) else None,
                heading_error_deg=round(best_ang, 1) if best_ang < 180.0 else None,
                route_node_hit_ratio=round(hit_ratio, 3),
                discard_reason=err_reason,
                corridor_safe_dist_m=0.0 if corr.in_untrusted_sector else corr.safe_end_dist_m,
                corridor_break_reason=corr.break_reason,
                truncated_by_integrity=bool(corr.in_untrusted_sector or corr.break_reason),
                in_untrusted_sector=corr.in_untrusted_sector,
            )

        _, u1, sx1, sz1, d_end1 = coords[best_seg_i]
        _, u2, sx2, sz2, d_end2 = coords[best_seg_i + 1]
        seg0_arc, _ = self._segment_arc_length(u1, sx1, sz1, u2, sx2, sz2)
        cum_dist = (1.0 - best_proj_t) * seg0_arc
        truck_gps_to_end = d_end1 - best_proj_t * (d_end1 - d_end2)

        hw_safe_dist: float | None = corr.safe_end_dist_m
        hw_break_reason: str = corr.break_reason

        # If current segment itself has untrusted road_attrs, immediately truncate highway exit output at 0m!
        if self.has_untrusted_road_between(u1, u2):
            return HighwayExitProjectionDiagnostics(
                forks=[],
                matched_segment_index=best_abs_idx,
                lateral_error_m=round(best_lat, 2),
                heading_error_deg=round(best_ang, 1),
                route_node_hit_ratio=round(hit_ratio, 3),
                discard_reason="corridor_truncated:untrusted_road_attrs",
                on_route=True,
                corridor_safe_dist_m=0.0,
                corridor_break_reason="untrusted_road_attrs",
                truncated_by_integrity=True,
                in_untrusted_sector=False,
            )

        # Track most recent known road class/lanes along the route (carried across prefab-to-prefab welds)
        cur_road_cls = int(RoadClass.LOCAL)
        cur_road_lanes = 1
        cur_one_way = False
        init_rd = self.get_directional_road_attrs(u1, u2)
        if init_rd is not None:
            cur_road_cls, cur_road_lanes = init_rd[0], init_rd[1]
            cur_one_way = bool(init_rd[4] & RoadAttrFlags.ONE_WAY)
        last_road_cls, last_road_lanes, last_one_way = cur_road_cls, cur_road_lanes, cur_one_way

        seen_pf: set[str] = set()
        raw_forks: list[HighwayForkProjection] = []

        ci = best_seg_i + 1
        # If truck is currently inside a prefab, check its trust before skipping already-entered prefab
        cur_s = self.get_intersection_for_node(u1)
        cur_e = self.get_intersection_for_node(u2)
        if cur_s is not None and cur_e is not None and cur_s[0].intersection_id == cur_e[0].intersection_id:
            if not cur_s[0].is_topology_trusted:
                return HighwayExitProjectionDiagnostics(
                    forks=[],
                    matched_segment_index=best_abs_idx,
                    lateral_error_m=round(best_lat, 2),
                    heading_error_deg=round(best_ang, 1),
                    route_node_hit_ratio=round(hit_ratio, 3),
                    discard_reason="corridor_truncated:untrusted_prefab_topology",
                    on_route=True,
                    current_road_class=cur_road_cls,
                    current_road_lanes=cur_road_lanes,
                    current_one_way=cur_one_way,
                    corridor_safe_dist_m=0.0,
                    corridor_break_reason="untrusted_prefab_topology",
                    truncated_by_integrity=True,
                    in_untrusted_sector=False,
                )
            seen_pf.add(cur_s[0].intersection_id)

        def _fork_has_untrusted_exit_arm(pf_ix: MapIntersection, e_idx: int) -> bool:
            """Return True if any outgoing branch (chosen or sibling) of a branching prefab touches an untrusted road."""
            if not self._has_v23_trust:
                return False
            try:
                pf_u64 = int(pf_ix.intersection_id.split("_", 1)[1])
            except Exception:
                return False
            pat = self.get_prefab_attrs(pf_u64)
            if pat is None:
                return False
            arms_all = pat[2]
            entry_arm = arms_all.get(str(e_idx))
            if not entry_arm:
                return False
            exits_meta = entry_arm.get("exits", {})
            if len(exits_meta) < 2:
                return False
            members = self.get_prefab_members(pf_u64)
            for o_idx_s in exits_meta:
                o_uid = members.get(int(o_idx_s))
                if o_uid is not None and self.has_untrusted_outgoing_road_from_node(o_uid):
                    return True
            return False

        while ci < len(coords):
            if ci > best_seg_i + 1:
                _, pu, px, pz, _ = coords[ci - 1]
                _, cu, cx, cz, _ = coords[ci]
                if self.has_untrusted_road_between(pu, cu):
                    cur_d = round(max(0.0, cum_dist), 2)
                    if hw_safe_dist is None or cur_d < hw_safe_dist:
                        hw_safe_dist = cur_d
                        hw_break_reason = "untrusted_road_attrs"
                    break
                arc, _ = self._segment_arc_length(pu, px, pz, cu, cx, cz)
                cum_dist += arc
                rd_step = self.get_directional_road_attrs(pu, cu)
                if rd_step is not None:
                    last_road_cls, last_road_lanes = rd_step[0], rd_step[1]
                    last_one_way = bool(rd_step[4] & RoadAttrFlags.ONE_WAY)

            if cum_dist > max_lookahead_m:
                break

            _, uid, cx, cz, node_d_end = coords[ci]
            ix_hit = self.get_intersection_for_node(uid)
            if ix_hit is None:
                ci += 1
                continue

            ix, entry_node_idx = ix_hit
            if ix.intersection_id in seen_pf:
                ci += 1
                continue
            seen_pf.add(ix.intersection_id)

            # CRITICAL: If an untrusted prefab lies ahead, we CANNOT know whether it was a highway exit or split!
            # Hard-truncate highway fork scanning here to prevent downstream "2nd exit -> 1st exit" miscounting!
            if not ix.is_topology_trusted or entry_node_idx < 0:
                cur_d = round(max(0.0, cum_dist), 2)
                if hw_safe_dist is None or cur_d < hw_safe_dist:
                    hw_safe_dist = cur_d
                    hw_break_reason = "untrusted_prefab_topology"
                break

            # Advance across contiguous nodes of the same prefab to find exit_node_idx
            exit_node_idx: int | None = None
            exit_node_uid: int | None = None
            last_same_ci = ci
            scan_ci = ci + 1
            while scan_ci < len(coords):
                _, suid, _, _, _ = coords[scan_ci]
                sub_hit = self.get_intersection_for_node(suid)
                if sub_hit is not None and sub_hit[0].intersection_id == ix.intersection_id:
                    exit_node_idx = sub_hit[1]
                    exit_node_uid = suid
                    last_same_ci = scan_ci
                    scan_ci += 1
                else:
                    break

            if exit_node_idx is not None and exit_node_uid is not None:
                # Validate all sibling & chosen exit arm roads before trusting fork classification!
                if _fork_has_untrusted_exit_arm(ix, entry_node_idx):
                    cur_d = round(max(0.0, cum_dist), 2)
                    if hw_safe_dist is None or cur_d < hw_safe_dist:
                        hw_safe_dist = cur_d
                        hw_break_reason = "untrusted_fork_arm_road"
                    break

                # Entry vector for downstream service-loop orientation check
                if ci > 0:
                    _, _, prev_x, prev_z, _ = coords[ci - 1]
                    e_dx, e_dz = cx - prev_x, cz - prev_z
                else:
                    e_dx, e_dz = forward_x, forward_z
                e_len = math.hypot(e_dx, e_dz)
                efx, efz = (e_dx / e_len, e_dz / e_len) if e_len >= 1e-3 else (forward_x, forward_z)

                gps_dist = (truck_gps_to_end - node_d_end) if (truck_gps_to_end > 0.0 and node_d_end >= 0.0) else None
                fork_abs_idx = coords[ci][0]
                fork_proj = self.classify_highway_fork(
                    ix,
                    entry_node_idx,
                    exit_node_idx,
                    uid,
                    exit_node_uid,
                    last_road_cls,
                    last_road_lanes,
                    last_one_way,
                    efx,
                    efz,
                    world_distance_m=cum_dist,
                    gps_distance_m=gps_dist,
                    fork_route_node_idx=fork_abs_idx,
                )
                if fork_proj is not None:
                    raw_forks.append(fork_proj)

            # Accumulate distance through prefab internal nodes
            while ci < last_same_ci:
                _, pu, px, pz, _ = coords[ci]
                _, cu, cx2, cz2, _ = coords[ci + 1]
                arc, _ = self._segment_arc_length(pu, px, pz, cu, cx2, cz2)
                cum_dist += arc
                ci += 1
            ci += 1

        # Annotate each fork with:
        # 1. For STRAIGHT_PASS (`passed_highway_exit` / `higher_road_class_mainline`):
        #    Determine whether all upstream mainline lanes continue unbroken (short added auxiliary exit lane
        #    `< 250 m` or `in_reach_chosen >= in_lanes`), OR whether a true cruising lane drops off into the exit
        #    (`widened_len >= 250 m` or `pre_widening_lanes > chosen_lanes` with `in_reach_chosen < in_lanes`).
        #    Never blindly tell a driver to move left just because a short right exit lane appeared!
        # 2. For actionable forks (EXIT / SPLIT):
        #    `intermediate_same_side_exits`, `intermediate_same_side_services`, `ambiguous_intermediate_count`.
        def _assess_mainline_continuity(fk: HighwayForkProjection) -> tuple[bool, str, int, float]:
            if fk.kind != HighwayExitKind.STRAIGHT_PASS.value:
                return (True, "", fk.in_lanes, 0.0)
            if fk.reason not in ("passed_highway_exit", "higher_road_class_mainline"):
                return (True, "", fk.in_lanes, 0.0)
            # If all entry lanes can continue straight onto mainline, zero lane change is needed!
            if fk.in_reach_chosen >= fk.in_lanes or fk.chosen_lanes >= fk.in_lanes:
                return (True, "", fk.in_lanes, 0.0)
            # Walk up to 14 route nodes (~350 m) upstream of this fork (route-invariant!) to check
            # whether the extra lane was just a short added auxiliary deceleration lane (<250 m)
            # or a true sustained mainline lane drop (>=250 m or pre-widening lanes > chosen_lanes).
            f_idx = fk.fork_route_node_idx
            widened_len = 0.0
            pre_lanes = fk.in_lanes
            found_narrower = False
            if f_idx is not None and f_idx > 0:
                back_start = max(0, f_idx - 14)
                back_nodes = route_nodes[back_start : f_idx + 1]
                acc_back = 0.0
                for bi in range(len(back_nodes) - 1, 0, -1):
                    u_prev = back_nodes[bi - 1].node_uid
                    u_cur = back_nodes[bi].node_uid
                    xy_p = self.get_node_xy(u_prev)
                    xy_c = self.get_node_xy(u_cur)
                    if xy_p is None or xy_c is None or self.has_untrusted_road_between(u_prev, u_cur):
                        # Conservative neutral straight when upstream lane-continuity context is broken/untrusted
                        return (True, "", pre_lanes, round(widened_len, 1))
                    seg_len, _ = self._segment_arc_length(u_prev, xy_p[0], xy_p[1], u_cur, xy_c[0], xy_c[1])
                    rd_b = self.get_directional_road_attrs(u_prev, u_cur)
                    acc_back += seg_len
                    if rd_b is not None and rd_b[0] >= RoadClass.EXPRESSWAY and rd_b[1] > 0:
                        rl = rd_b[1]
                        if rl >= fk.in_lanes:
                            widened_len = acc_back
                        else:
                            pre_lanes = rl
                            found_narrower = True
                            break
                    if acc_back >= 350.0:
                        break
            # Mainline is continuous (no lane change needed) when a short auxiliary exit lane (<250m)
            # widened from `pre_lanes <= chosen_lanes` and all original mainline lanes continue straight!
            if found_narrower and pre_lanes <= fk.chosen_lanes and widened_len < 250.0:
                return (True, "", pre_lanes, round(widened_len, 1))
            # True lane drop or sustained >=250m exit-only cruising lane -> advise keeping on mainline side!
            if fk.side == HighwayExitSide.RIGHT.value:
                return (False, HighwayExitSide.LEFT.value, pre_lanes, round(widened_len, 1))
            if fk.side == HighwayExitSide.LEFT.value:
                return (False, HighwayExitSide.RIGHT.value, pre_lanes, round(widened_len, 1))
            # Insufficient side evidence -> stay neutral straight!
            return (True, "", pre_lanes, round(widened_len, 1))

        enriched: list[HighwayForkProjection] = []
        for idx_f, fk in enumerate(raw_forks):
            if fk.kind in (HighwayExitKind.HIGHWAY_EXIT.value, HighwayExitKind.HIGHWAY_SPLIT.value):
                same_side_passed = 0
                same_side_services = 0
                ambig_inter = 0
                for prev_fk in raw_forks[:idx_f]:
                    if prev_fk.world_distance_m < 25.0:
                        continue
                    if prev_fk.kind == HighwayExitKind.STRAIGHT_PASS.value:
                        if prev_fk.side == HighwayExitSide.UNKNOWN.value:
                            ambig_inter += 1
                        elif prev_fk.side == fk.side:
                            if prev_fk.reason == "passed_service_turnout":
                                same_side_services += 1
                            elif prev_fk.reason in ("passed_highway_exit", "higher_road_class_mainline"):
                                same_side_passed += 1
                enriched.append(
                    HighwayForkProjection(
                        **{
                            **fk.__dict__,
                            "intermediate_same_side_exits": same_side_passed,
                            "intermediate_same_side_services": same_side_services,
                            "ambiguous_intermediate_count": ambig_inter,
                        }
                    )
                )
            elif fk.kind == HighwayExitKind.STRAIGHT_PASS.value:
                cont, kside, up_l, w_len = _assess_mainline_continuity(fk)
                enriched.append(
                    HighwayForkProjection(
                        **{
                            **fk.__dict__,
                            "mainline_lanes_continuous": cont,
                            "keep_side": kside,
                            "upstream_mainline_lanes": up_l,
                            "widened_approach_len_m": w_len,
                        }
                    )
                )
            else:
                enriched.append(fk)

        hw_trunc = bool(hw_break_reason) and (hw_safe_dist is not None and hw_safe_dist <= max_lookahead_m)
        hw_discard = "" if enriched else (f"corridor_truncated:{hw_break_reason}" if hw_trunc else "no_highway_forks_ahead")
        return HighwayExitProjectionDiagnostics(
            forks=enriched,
            matched_segment_index=best_abs_idx,
            lateral_error_m=round(best_lat, 2),
            heading_error_deg=round(best_ang, 1),
            route_node_hit_ratio=round(hit_ratio, 3),
            discard_reason=hw_discard,
            on_route=True,
            current_road_class=cur_road_cls,
            current_road_lanes=cur_road_lanes,
            current_one_way=cur_one_way,
            corridor_safe_dist_m=round(hw_safe_dist, 2) if hw_safe_dist is not None else None,
            corridor_break_reason=hw_break_reason,
            truncated_by_integrity=hw_trunc,
            in_untrusted_sector=False,
        )
