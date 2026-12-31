"""Local SQLite ETS2 map index builder with auto-detection, background build, progress, cancel, and atomic swap.

Reads strictly read-only from user's local ETS2 install (`base_map.scs`, `base.scs`,
`def.scs`, mounted map `dlc_*.scs`, and active mods in profile load order).
Never unpacks or redistributes original game map files.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import traceback
from typing import Any, Callable

from .config import PROJECT_ROOT
from .diagnostics import write_map_build_failure_report
from .geometry import semaphore_direction_xz
from .scs_archive import LayeredScsFs, MapTopologyCompatibilityError, ScsArchive
from .scs_map_parser import (
    TRAFFIC_LIGHT_SEMAPHORE_TYPES,
    ParsedCountrySpeedInfo,
    ParsedPpd,
    ParsedRoadLook,
    ParsedSign,
    ParsedSignModel,
    ParsedTrafficRule,
    RoadAttrFlags,
    RoadClass,
    classify_prefab_kind_flags,
    is_sane_traffic_light_intervals,
    parse_country_id_from_sui,
    parse_country_sui_info,
    parse_country_truck_speed_limits_sii,
    parse_ppd,
    parse_prefab_def_sii,
    parse_road_looks_sii,
    parse_sector_base,
    parse_semaphore_profiles_sii,
    parse_sign_models_sii,
    parse_traffic_rules_sii,
    resolve_effective_road_class,
    resolve_semaphore_profile_timing,
    resolve_truck_speed_rule,
    transform_ppd_point_to_world,
)


logger = logging.getLogger(__name__)

INDEX_SCHEMA_VERSION = "2.2"
PARSER_VERSION = "ets2_v907_ppd25_v5"
_DLC_PROBE_CACHE_VERSION = 1

# Fallback prefixes used ONLY when an archive cannot be opened/probed cleanly
_FALLBACK_MAP_DLC_PREFIXES = (
    "dlc_east",
    "dlc_north",
    "dlc_fr",
    "dlc_it",
    "dlc_balt",
    "dlc_balkan_e",
    "dlc_iberia",
    "dlc_balkan_w",
    "dlc_greece",
    "dlc_nordic",
    "dlc_polar",
    "dlc_iceland",
)


def u64_to_i64(val: int) -> int:
    """Lossless bit-preserving cast from uint64 to SQLite signed int64."""
    return val - (1 << 64) if val >= (1 << 63) else val


def i64_to_u64(val: int) -> int:
    """Inverse of u64_to_i64."""
    return val + (1 << 64) if val < 0 else val


@dataclass
class DetectedEts2Env:
    game_dir: Path | None = None
    docs_dir: Path | None = None
    game_version: str = ""
    active_profile: str = ""
    archives: list[Path] = field(default_factory=list)
    active_mods: list[str] = field(default_factory=list)
    map_fingerprint: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class MapBuildStatus:
    state: str = "idle"  # idle | building | ready | cancelled | failed
    stage: str = ""
    done_units: int = 0
    total_units: int = 0
    error: str = ""
    db_path: str = ""
    build_sec: float = 0.0
    db_size_bytes: int = 0
    node_count: int = 0
    road_count: int = 0
    prefab_count: int = 0
    traffic_light_prefab_count: int = 0
    missing_sectors: list[str] = field(default_factory=list)
    game_version: str = ""
    map_fingerprint: str = ""
    failure_report_path: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def progress_pct(self) -> float:
        if self.total_units <= 0:
            return 0.0
        return round(min(100.0, 100.0 * self.done_units / self.total_units), 1)


def _find_ets2_game_dir(configured: str = "") -> Path | None:
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured))
    candidates.extend(
        [
            Path(r"D:\SteamLibrary\steamapps\common\Euro Truck Simulator 2"),
            Path(r"C:\Program Files (x86)\Steam\steamapps\common\Euro Truck Simulator 2"),
            Path(r"E:\SteamLibrary\steamapps\common\Euro Truck Simulator 2"),
            Path(r"F:\SteamLibrary\steamapps\common\Euro Truck Simulator 2"),
        ]
    )
    # Also parse Steam libraryfolders.vdf if present
    vdf = Path(r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf")
    if vdf.exists():
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                lib = Path(m.group(1).replace("\\\\", "\\"))
                candidates.append(lib / "steamapps" / "common" / "Euro Truck Simulator 2")
        except OSError:
            pass

    for c in candidates:
        if (c / "base_map.scs").exists() and (c / "def.scs").exists():
            return c
    return None


def _find_ets2_docs_dir(configured: str = "") -> Path | None:
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured))
    candidates.extend(
        [
            Path(r"D:\Documents\Euro Truck Simulator 2"),
            Path.home() / "Documents" / "Euro Truck Simulator 2",
        ]
    )
    existing = [p for p in candidates if (p / "game.log.txt").exists()]
    if existing:
        existing.sort(key=lambda p: (p / "game.log.txt").stat().st_mtime, reverse=True)
        return existing[0]
    for p in candidates:
        if p.exists():
            return p
    return None


def _parse_game_log_metadata(log_path: Path) -> tuple[str, str, list[str], list[str]]:
    """Extract (game_version, active_profile, local_mod_names, workshop_mod_ids) from game.log.txt."""
    game_version = ""
    active_profile = ""
    local_mods: list[str] = []
    workshop_ids: list[str] = []
    if not log_path.exists():
        return (game_version, active_profile, local_mods, workshop_ids)

    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return (game_version, active_profile, local_mods, workshop_ids)

    m_ver = re.search(r"Euro Truck Simulator 2 init ver\.([0-9A-Za-z._-]+)", text)
    if not m_ver:
        m_ver = re.search(r"Detected matching game version:\s*Euro Truck Simulator 2\s+([0-9A-Za-z._-]+)", text)
    if m_ver:
        game_version = m_ver.group(1).strip()

    for m_prof in re.finditer(r"Set profile finished:\s*'([^']+)'", text):
        active_profile = m_prof.group(1).strip()

    for m_wm in re.finditer(r"\[mods\] Active workshop mod ID (\d+)", text):
        wid = m_wm.group(1)
        if wid not in workshop_ids:
            workshop_ids.append(wid)

    for m_lm in re.finditer(r"\[mods\] Active local mod ([^\s(]+)", text):
        lname = m_lm.group(1).strip()
        if lname not in local_mods:
            local_mods.append(lname)

    return (game_version, active_profile, local_mods, workshop_ids)


def probe_dlc_has_map_content(archive_path: Path, *, map_module: str = "europe") -> bool:
    """Return True if an SCS/ZIP DLC archive contains map sectors or prefab/semaphore world definitions."""
    with ScsArchive(archive_path) as arc:
        _, files = arc.list_dir(f"map/{map_module}")
        if any(f.endswith(".base") for f in files):
            return True
        _, wfiles = arc.list_dir("def/world")
        if any(f.startswith(("prefab", "semaphore_profile")) and f.endswith(".sii") for f in wfiles):
            return True
    return False


def _discover_map_dlc_archives(
    game_dir: Path,
    *,
    map_module: str = "europe",
    cache_path: Path | None = None,
    notes: list[str] | None = None,
) -> list[Path]:
    """Auto-discover map DLCs by inspecting archive contents, with (size, mtime) cache & fallback."""
    cpath = cache_path or (PROJECT_ROOT / "data" / "dlc_scan_cache.json")
    cache: dict[str, dict[str, object]] = {}
    if cpath.exists():
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("probe_ver") == _DLC_PROBE_CACHE_VERSION:
                entries = raw.get("entries", {})
                if isinstance(entries, dict):
                    cache = entries
        except Exception:
            cache = {}

    matched: list[Path] = []
    cache_dirty = False
    new_entries: dict[str, dict[str, object]] = {}

    for p in sorted(game_dir.glob("dlc_*.scs")):
        try:
            st = p.stat()
            size = int(st.st_size)
            mtime_ns = int(st.st_mtime_ns)
        except OSError as exc:
            if notes is not None:
                notes.append(f"dlc_stat_error:{p.name}:{type(exc).__name__}")
            continue

        key = f"{p.name}|{map_module}"
        cached = cache.get(key)
        if (
            isinstance(cached, dict)
            and cached.get("size") == size
            and cached.get("mtime_ns") == mtime_ns
            and isinstance(cached.get("is_map"), bool)
        ):
            is_map = bool(cached["is_map"])
            new_entries[key] = cached
        else:
            cache_dirty = True
            try:
                is_map = probe_dlc_has_map_content(p, map_module=map_module)
            except Exception as exc:
                low = p.name.lower()
                is_map = any(low.startswith(pref) for pref in _FALLBACK_MAP_DLC_PREFIXES)
                logger.warning("DLC content probe failed for %s (%s); fallback=%s", p.name, exc, is_map)
                if notes is not None:
                    notes.append(f"dlc_probe_fallback:{p.name}:{type(exc).__name__}->fallback={is_map}")
            new_entries[key] = {
                "size": size,
                "mtime_ns": mtime_ns,
                "is_map": is_map,
            }

        if is_map:
            matched.append(p)

    if cache_dirty or len(new_entries) != len(cache):
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_text(
                json.dumps(
                    {
                        "probe_ver": _DLC_PROBE_CACHE_VERSION,
                        "entries": new_entries,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    return matched


def detect_ets2_environment(
    *,
    game_dir_override: str = "",
    docs_dir_override: str = "",
    dlc_cache_path: Path | None = None,
) -> DetectedEts2Env:
    """Auto-detect ETS2 install, active docs/profile, map DLCs (by content), and active mods."""
    env = DetectedEts2Env()
    env.game_dir = _find_ets2_game_dir(game_dir_override)
    env.docs_dir = _find_ets2_docs_dir(docs_dir_override)

    if env.docs_dir is not None:
        log_path = env.docs_dir / "game.log.txt"
        ver, prof, local_mods, workshop_ids = _parse_game_log_metadata(log_path)
        env.game_version = ver
        env.active_profile = prof
    else:
        local_mods, workshop_ids = [], []

    archives: list[Path] = []
    if env.game_dir is not None:
        # Base archives first (lower priority)
        for base_name in ("base.scs", "base_share.scs", "base_map.scs", "def.scs"):
            p = env.game_dir / base_name
            if p.exists():
                archives.append(p)
        # Map DLC archives next: auto-detected by inspecting archive contents (cached by size+mtime)
        archives.extend(
            _discover_map_dlc_archives(
                env.game_dir,
                cache_path=dlc_cache_path,
                notes=env.notes,
            )
        )

    # Resolve active mods (highest priority, applied in load order)
    if env.docs_dir is not None:
        mod_dir = env.docs_dir / "mod"
        for lname in local_mods:
            for ext in (".scs", ".zip"):
                mp = mod_dir / f"{lname}{ext}"
                if mp.exists():
                    archives.append(mp)
                    env.active_mods.append(f"local:{mp.name}")
                    break

    if env.game_dir is not None and workshop_ids:
        # Steam workshop dir: <steamapps>/workshop/content/227300/<id>/
        steamapps = env.game_dir.parent.parent
        ws_root = steamapps / "workshop" / "content" / "227300"
        for wid in workshop_ids:
            wdir = ws_root / wid
            if not wdir.exists():
                continue
            for cand in sorted(wdir.glob("*.zip")) + sorted(wdir.glob("*.scs")):
                archives.append(cand)
                env.active_mods.append(f"workshop:{wid}/{cand.name}")

    env.archives = archives

    # Compute deterministic fingerprint of game version + ordered archives (name, size, mtime)
    fp_items: list[Any] = [env.game_version, env.active_profile, INDEX_SCHEMA_VERSION, PARSER_VERSION]
    for p in archives:
        try:
            st = p.stat()
            fp_items.append([p.name, st.st_size, int(st.st_mtime)])
        except OSError:
            fp_items.append([p.name, -1, -1])
    env.map_fingerprint = hashlib.sha256(json.dumps(fp_items).encode("utf-8")).hexdigest()[:20]
    return env


def _init_sqlite_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        PRAGMA temp_store = MEMORY;

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE nodes (
            uid INTEGER PRIMARY KEY,
            x REAL NOT NULL,
            y REAL NOT NULL,
            z REAL NOT NULL,
            qw REAL NOT NULL,
            qy REAL NOT NULL,
            bwd_item INTEGER NOT NULL,
            fwd_item INTEGER NOT NULL
        );

        CREATE TABLE roads (
            uid INTEGER PRIMARY KEY,
            start_uid INTEGER NOT NULL,
            end_uid INTEGER NOT NULL,
            length_m REAL NOT NULL,
            road_look TEXT NOT NULL
        );

        CREATE TABLE prefabs (
            uid INTEGER PRIMARY KEY,
            x REAL NOT NULL,
            z REAL NOT NULL,
            radius_m REAL NOT NULL,
            has_traffic_light INTEGER NOT NULL,
            show_semaphores INTEGER NOT NULL,
            model_token TEXT NOT NULL,
            semaphores_json TEXT NOT NULL,
            entry_exit_json TEXT NOT NULL
        );

        CREATE TABLE prefab_nodes (
            node_uid INTEGER PRIMARY KEY,
            prefab_uid INTEGER NOT NULL,
            node_idx INTEGER NOT NULL
        );

        CREATE TABLE road_attrs (
            road_uid INTEGER PRIMARY KEY,
            right_class INTEGER NOT NULL,
            left_class INTEGER NOT NULL,
            right_lanes INTEGER NOT NULL,
            left_lanes INTEGER NOT NULL,
            flags INTEGER NOT NULL
        );

        CREATE TABLE prefab_attrs (
            prefab_uid INTEGER PRIMARY KEY,
            kind_flags INTEGER NOT NULL,
            country_id INTEGER NOT NULL,
            arms_json TEXT NOT NULL,
            ppd_path TEXT NOT NULL
        );

        CREATE TABLE country_speed_limits (
            country_id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL,
            imperial_units INTEGER NOT NULL,
            truck_local_limit INTEGER NOT NULL,
            truck_local_urban INTEGER NOT NULL,
            truck_expressway_limit INTEGER NOT NULL,
            truck_motorway_limit INTEGER NOT NULL
        );

        CREATE TABLE speed_signs (
            uid INTEGER PRIMARY KEY,
            x REAL NOT NULL,
            y REAL NOT NULL,
            z REAL NOT NULL,
            fx REAL NOT NULL,
            fz REAL NOT NULL,
            limit_kmh INTEGER NOT NULL,
            raw_limit INTEGER NOT NULL,
            is_imperial INTEGER NOT NULL,
            country_id INTEGER NOT NULL,
            rule_kind TEXT NOT NULL,
            model_token TEXT NOT NULL
        );
        """
    )


def _create_sqlite_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX idx_roads_start ON roads(start_uid);
        CREATE INDEX idx_roads_end ON roads(end_uid);
        CREATE INDEX idx_prefab_nodes_pf ON prefab_nodes(prefab_uid);
        CREATE INDEX idx_prefabs_tl_xz ON prefabs(has_traffic_light, x, z);
        CREATE INDEX idx_speed_signs_xz ON speed_signs(x, z);
        """
    )


class MapIndexBuilder:
    """Builds and atomically swaps the local SQLite ETS2 map index in sync or background mode."""

    def __init__(self, db_path: Path | str, *, diag_log_dir: Path | str | None = None) -> None:
        self.db_path = Path(db_path)
        self._diag_log_dir = Path(diag_log_dir) if diag_log_dir is not None else None
        self._lock = threading.Lock()
        self._status = MapBuildStatus(db_path=str(self.db_path))
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def status(self) -> MapBuildStatus:
        with self._lock:
            return MapBuildStatus(**self._status.__dict__)

    def cancel(self) -> None:
        self._cancel_event.set()

    def build_async(
        self,
        *,
        env: DetectedEts2Env | None = None,
        sector_filter: set[str] | None = None,
        on_progress: Callable[[MapBuildStatus], None] | None = None,
        before_swap: Callable[[], None] | None = None,
        on_done: Callable[[MapBuildStatus], None] | None = None,
    ) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._cancel_event.clear()
            self._status = MapBuildStatus(state="building", stage="准备扫描地图档案", db_path=str(self.db_path))

        def _worker() -> None:
            res = self.build_sync(
                env=env,
                sector_filter=sector_filter,
                on_progress=on_progress,
                before_swap=before_swap,
            )
            if on_done is not None:
                try:
                    on_done(res)
                except Exception as exc:
                    logger.warning("MapIndexBuilder on_done callback error: %s", exc)

        self._thread = threading.Thread(target=_worker, name="ETS2MapIndexBuilder", daemon=True)
        self._thread.start()
        return True

    def build_sync(
        self,
        *,
        env: DetectedEts2Env | None = None,
        sector_filter: set[str] | None = None,
        map_module: str = "europe",
        on_progress: Callable[[MapBuildStatus], None] | None = None,
        before_swap: Callable[[], None] | None = None,
    ) -> MapBuildStatus:
        t0 = time.monotonic()
        self._cancel_event.clear()
        stage_code = "env_detect"
        last_stage_zh = "准备扫描地图档案"
        last_done = 0
        last_total = 100
        current_sector = ""
        active_fs: LayeredScsFs | None = None

        def _emit(stage: str, done: int, total: int, state: str = "building") -> None:
            nonlocal last_stage_zh, last_done, last_total
            last_stage_zh = stage
            last_done = done
            last_total = total
            with self._lock:
                self._status.state = state
                self._status.stage = stage
                self._status.done_units = done
                self._status.total_units = total
                snap = MapBuildStatus(**self._status.__dict__)
            if on_progress is not None:
                try:
                    on_progress(snap)
                except Exception:
                    pass

        detected = env or detect_ets2_environment()
        if detected.game_dir is None or not detected.archives:
            logger.error(
                "MapIndexBuilder failed at stage=env_detect: game_dir_or_archives_not_found (game_dir=%s, archives=%d)",
                detected.game_dir is not None,
                len(detected.archives),
            )
            rep_path = write_map_build_failure_report(
                stage="未找到本地 ETS2 地图文件",
                stage_code="env_detect",
                error_type="GameDirOrArchivesNotFound",
                error_message="game_dir_or_archives_not_found",
                traceback_text="",
                detected=detected,
                db_path=self.db_path,
                map_module=map_module,
                elapsed_sec=time.monotonic() - t0,
                done_units=0,
                total_units=100,
                log_dir=self._diag_log_dir,
            )
            with self._lock:
                self._status = MapBuildStatus(
                    state="failed",
                    stage="未找到本地 ETS2 地图文件",
                    error="game_dir_or_archives_not_found",
                    db_path=str(self.db_path),
                    failure_report_path=str(rep_path) if rep_path is not None else "",
                )
                return MapBuildStatus(**self._status.__dict__)

        tmp_path = self.db_path.with_suffix(self.db_path.suffix + ".tmp")
        missing_sectors: list[str] = []
        node_count = 0
        road_count = 0
        prefab_count = 0
        tl_prefab_count = 0

        try:
            stage_code = "prepare_db_dir"
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

            stage_code = "mount_archives"
            _emit("加载 SCS 虚拟文件系统", 0, 100)
            with LayeredScsFs(detected.archives) as fs:
                active_fs = fs
                if self._cancel_event.is_set():
                    raise InterruptedError("cancelled_by_user")

                # 1. Load prefab_model -> .ppd path mapping, road_look defs, semaphore profiles, traffic_rules, signs, and country defs
                stage_code = "parse_defs"
                _emit("解析 Prefab、道路等级、限速标志、国家与信号灯配时定义", 5, 100)
                _, def_files = fs.list_dir_merged("def/world", topology_critical=True)
                prefab_def_map: dict[str, str] = {}
                road_look_map: dict[str, ParsedRoadLook] = {}
                semaphore_profiles: dict[str, dict[str, object]] = {}
                traffic_rules_map: dict[str, ParsedTrafficRule] = {}
                sign_models_map: dict[str, ParsedSignModel] = {}
                for df in sorted(def_files):
                    if df.startswith("prefab") and df.endswith(".sii"):
                        raw = fs.read_bytes(f"def/world/{df}", topology_critical=True)
                        if raw:
                            prefab_def_map.update(parse_prefab_def_sii(raw.decode("utf-8", errors="replace")))
                    elif "road_look" in df and df.endswith(".sii"):
                        raw = fs.read_bytes(f"def/world/{df}", topology_critical=True)
                        if raw:
                            road_look_map.update(parse_road_looks_sii(raw.decode("utf-8", errors="replace")))
                    elif df.startswith("semaphore_profile") and df.endswith(".sii"):
                        raw = fs.read_bytes(f"def/world/{df}", topology_critical=True)
                        if raw:
                            semaphore_profiles.update(
                                parse_semaphore_profiles_sii(raw.decode("utf-8", errors="replace"))
                            )
                    elif df.startswith("traffic_rules") and (df.endswith(".sii") or df.endswith(".sui")):
                        raw = fs.read_bytes(f"def/world/{df}", topology_critical=False)
                        if raw:
                            traffic_rules_map.update(parse_traffic_rules_sii(raw.decode("utf-8", errors="replace")))
                    elif df.startswith("sign") and (df.endswith(".sii") or df.endswith(".sui")):
                        raw = fs.read_bytes(f"def/world/{df}", topology_critical=False)
                        if raw:
                            sign_models_map.update(parse_sign_models_sii(raw.decode("utf-8", errors="replace")))

                stage_code = "parse_countries"
                country_id_map: dict[int, str] = {}
                country_speed_map: dict[int, ParsedCountrySpeedInfo] = {}
                _, c_files = fs.list_dir_merged("def/country", topology_critical=False)
                for cf in c_files:
                    if cf.endswith(".sui"):
                        raw_c = fs.read_bytes(f"def/country/{cf}", topology_critical=False)
                        if raw_c:
                            slug = cf[:-4].lower()
                            cid, is_imp = parse_country_sui_info(raw_c.decode("utf-8", errors="replace"))
                            if cid is not None:
                                country_id_map[cid] = slug
                                sl_raw = fs.read_bytes(
                                    f"def/country/{slug}/speed_limits.sii", topology_critical=False
                                )
                                lims = (
                                    parse_country_truck_speed_limits_sii(sl_raw.decode("utf-8", errors="replace"))
                                    if sl_raw
                                    else {"local_limit": 0, "local_urban": 0, "expressway_limit": 0, "motorway_limit": 0}
                                )
                                country_speed_map[cid] = ParsedCountrySpeedInfo(
                                    country_id=cid,
                                    slug=slug,
                                    imperial_units=is_imp,
                                    truck_local_limit=lims["local_limit"],
                                    truck_local_urban=lims["local_urban"],
                                    truck_expressway_limit=lims["expressway_limit"],
                                    truck_motorway_limit=lims["motorway_limit"],
                                )

                # 2. Enumerate .base sectors
                stage_code = "enumerate_sectors"
                _, map_files = fs.list_dir_merged(f"map/{map_module}", topology_critical=True)
                base_files = sorted(f for f in map_files if f.endswith(".base"))
                if sector_filter is not None:
                    base_files = [f for f in base_files if f in sector_filter]
                if not base_files:
                    raise RuntimeError(f"no_base_sectors_found_in_map/{map_module}")

                total_steps = len(base_files) + 20
                _emit(f"发现 {len(base_files)} 个地图扇区，开始构建索引", 10, total_steps)

                # Cache parsed PPDs by model_token so each prefab template is parsed once
                ppd_cache: dict[str, ParsedPpd | None] = {}
                ppd_entry_exit_cache: dict[str, dict[str, dict[str, object]]] = {}
                ppd_arms_cache: dict[str, dict[str, object]] = {}

                def _get_ppd(token: str) -> ParsedPpd | None:
                    if token in ppd_cache:
                        return ppd_cache[token]
                    ppd_rel = prefab_def_map.get(token)
                    if not ppd_rel:
                        ppd_cache[token] = None
                        return None
                    raw_ppd = fs.read_bytes(ppd_rel, topology_critical=True)
                    if not raw_ppd:
                        ppd_cache[token] = None
                        return None
                    try:
                        parsed = parse_ppd(raw_ppd)
                        ppd_cache[token] = parsed
                        ee_info = parsed.entry_exit_info()
                        ppd_entry_exit_cache[token] = ee_info
                        ppd_arms_cache[token] = parsed.arm_topology(ee_info)
                        return parsed
                    except Exception:
                        ppd_cache[token] = None
                        return None

                stage_code = "init_sqlite"
                conn = sqlite3.connect(str(tmp_path))
                cur: sqlite3.Cursor | None = None
                try:
                    _init_sqlite_schema(conn)
                    cur = conn.cursor()

                    # Keep minimal node coordinate + country lookup in RAM during build to transform prefab PPDs
                    # (~400k nodes * ~48B tuple is ~48MB RAM, freed right after build!)
                    node_coords: dict[int, tuple[float, float, float, float, int]] = {}
                    raw_prefabs = []
                    raw_signs: list[ParsedSign] = []
                    sign_node_orient: dict[int, tuple[float, float, float, int]] = {}  # node_uid -> (y, fx, fz, cid)

                    if country_speed_map:
                        cur.executemany(
                            "INSERT OR REPLACE INTO country_speed_limits VALUES (?,?,?,?,?,?,?)",
                            [
                                (
                                    ci.country_id,
                                    ci.slug,
                                    1 if ci.imperial_units else 0,
                                    ci.truck_local_limit,
                                    ci.truck_local_urban,
                                    ci.truck_expressway_limit,
                                    ci.truck_motorway_limit,
                                )
                                for ci in country_speed_map.values()
                            ],
                        )

                    stage_code = "parse_sectors"
                    for idx, fname in enumerate(base_files, start=1):
                        if self._cancel_event.is_set():
                            raise InterruptedError("cancelled_by_user")

                        current_sector = fname
                        raw_sec = fs.read_bytes(f"map/{map_module}/{fname}", topology_critical=True)
                        if not raw_sec:
                            missing_sectors.append(f"{fname}:unreadable")
                            continue
                        try:
                            sec = parse_sector_base(raw_sec)
                        except Exception as exc:
                            missing_sectors.append(f"{fname}:{exc}")
                            continue

                        node_rows = []
                        for n in sec.nodes:
                            c_id = (n.flags >> 8) & 0xFF
                            if c_id == 0:
                                c_id = (n.flags >> 16) & 0xFF
                            node_coords[n.uid] = (n.x, n.z, n.qw, n.qy, c_id)
                            node_rows.append(
                                (
                                    u64_to_i64(n.uid),
                                    round(n.x, 3),
                                    round(n.y, 3),
                                    round(n.z, 3),
                                    round(n.qw, 5),
                                    round(n.qy, 5),
                                    u64_to_i64(n.backward_item_uid),
                                    u64_to_i64(n.forward_item_uid),
                                )
                            )
                        cur.executemany(
                            "INSERT OR REPLACE INTO nodes VALUES (?,?,?,?,?,?,?,?)",
                            node_rows,
                        )

                        road_rows = []
                        road_attr_rows = []
                        for rd in sec.roads:
                            rd_i64 = u64_to_i64(rd.uid)
                            road_rows.append(
                                (
                                    rd_i64,
                                    u64_to_i64(rd.start_node_uid),
                                    u64_to_i64(rd.end_node_uid),
                                    round(rd.length_m, 3),
                                    rd.road_look,
                                )
                            )
                            rl = road_look_map.get(rd.road_look)
                            if rl is not None:
                                r_cls = resolve_effective_road_class(rl.right_class, rd.right_lanes_variant)
                                l_cls = resolve_effective_road_class(rl.left_class, rd.left_lanes_variant)
                                r_lanes = rl.lanes_right_count
                                l_lanes = rl.lanes_left_count
                                r_flags = int(RoadAttrFlags.NONE)
                                if rl.right_low_density or (r_lanes == 1 and "exit" in rl.name.lower()):
                                    r_flags |= int(RoadAttrFlags.RIGHT_LOW_DENSITY)
                                if rl.left_low_density or (l_lanes == 1 and "exit" in rl.name.lower()):
                                    r_flags |= int(RoadAttrFlags.LEFT_LOW_DENSITY)
                                if (r_lanes > 0) ^ (l_lanes > 0):
                                    r_flags |= int(RoadAttrFlags.ONE_WAY)
                                if "exit" in rd.right_template_variant or "exit" in rd.left_template_variant:
                                    r_flags |= int(RoadAttrFlags.EXIT_TEMPLATE_HINT)
                            else:
                                r_cls = resolve_effective_road_class(int(RoadClass.LOCAL), rd.right_lanes_variant)
                                l_cls = resolve_effective_road_class(int(RoadClass.LOCAL), rd.left_lanes_variant)
                                r_lanes = 1
                                l_lanes = 1
                                r_flags = int(RoadAttrFlags.NONE)
                            road_attr_rows.append((rd_i64, r_cls, l_cls, r_lanes, l_lanes, r_flags))

                        cur.executemany(
                            "INSERT OR REPLACE INTO roads VALUES (?,?,?,?,?)",
                            road_rows,
                        )
                        cur.executemany(
                            "INSERT OR REPLACE INTO road_attrs VALUES (?,?,?,?,?,?)",
                            road_attr_rows,
                        )

                        raw_prefabs.extend(sec.prefabs)
                        if sec.signs:
                            needed_sign_nodes: set[int] = set()
                            for sg in sec.signs:
                                if sg.model_token in sign_models_map:
                                    raw_signs.append(sg)
                                    needed_sign_nodes.add(sg.node_uid)
                            if needed_sign_nodes:
                                for n in sec.nodes:
                                    if n.uid in needed_sign_nodes:
                                        c_id = (n.flags >> 8) & 0xFF
                                        if c_id == 0:
                                            c_id = (n.flags >> 16) & 0xFF
                                        sfx, sfz = semaphore_direction_xz(n.qw, n.qx, n.qy, n.qz, "-z")
                                        sign_node_orient[n.uid] = (n.y, sfx, sfz, c_id)
                        if idx % 20 == 0 or idx == len(base_files):
                            _emit(f"已解析扇区 {idx}/{len(base_files)}", 10 + idx, total_steps)

                    # 3. Resolve prefabs & PPD semaphore coordinates using assembled node_coords
                    current_sector = ""
                    stage_code = "resolve_prefabs"
                    _emit("关联路口 Prefab 与信号灯拓扑", len(base_files) + 12, total_steps)
                    prefab_rows = []
                    prefab_attr_rows = []
                    prefab_node_rows = []
                    seen_prefab_uids: set[int] = set()

                    for pf in raw_prefabs:
                        if self._cancel_event.is_set():
                            raise InterruptedError("cancelled_by_user")
                        if pf.uid in seen_prefab_uids or not pf.node_uids:
                            continue
                        seen_prefab_uids.add(pf.uid)

                        # Compute centroid & bounding radius from prefab member nodes
                        pts = [node_coords[u] for u in pf.node_uids if u in node_coords]
                        if pts:
                            cx = sum(p[0] for p in pts) / len(pts)
                            cz = sum(p[1] for p in pts) / len(pts)
                            rad = max(25.0, max(math.hypot(p[0] - cx, p[1] - cz) for p in pts) + 12.0)
                        else:
                            cx, cz, rad = pf.x, pf.z, 35.0

                        ppd = _get_ppd(pf.model_token)
                        has_tl = False
                        sems_world: list[dict[str, object]] = []
                        entry_exit: dict[str, object] = {}

                        if ppd is not None:
                            has_tl = ppd.has_traffic_lights and (pf.show_semaphores or pf.custom_semaphores)
                            entry_exit = ppd_entry_exit_cache.get(pf.model_token, {})
                            # In ETS2 `.base` prefabs, `pf.node_uids[0]` ALWAYS anchors `ppd.nodes[pf.origin_index]`,
                            # and `pf.node_uids[bi]` maps cyclically to `ppd.nodes[(bi + pf.origin_index) % N]`.
                            if (
                                has_tl
                                and pf.origin_index < len(ppd.nodes)
                                and pf.node_uids[0] in node_coords
                            ):
                                ox, oz, oqw, oqy, origin_cid = node_coords[pf.node_uids[0]]
                                country_slug = country_id_map.get(origin_cid, "")
                                if not country_slug:
                                    for p_pt in pts:
                                        if p_pt[4] in country_id_map:
                                            country_slug = country_id_map[p_pt[4]]
                                            break
                                onode = ppd.nodes[pf.origin_index]
                                seen_sem_pos: set[tuple[int, int, int]] = set()
                                for s in ppd.semaphores:
                                    if s.sem_type not in TRAFFIC_LIGHT_SEMAPHORE_TYPES:
                                        continue
                                    wx, wz, _ = transform_ppd_point_to_world(
                                        s.pos[0], s.pos[2], ox, oz, oqw, oqy, onode
                                    )
                                    # Deduplicate co-located major/minor semaphore templates at identical coordinates
                                    dedup_k = (s.lamp_id, int(round(wx * 2)), int(round(wz * 2)))
                                    if dedup_k in seen_sem_pos:
                                        continue
                                    seen_sem_pos.add(dedup_k)

                                    # Resolve map signal timing: prefab override -> PPD profile -> PPD raw intervals
                                    resolved_iv: tuple[float, float, float, float] | None = None
                                    resolved_prof = ""
                                    for prof_cand in (pf.semaphore_profile, s.profile):
                                        if not prof_cand:
                                            continue
                                        hit = resolve_semaphore_profile_timing(
                                            semaphore_profiles, prof_cand, country_slug, s.lamp_id
                                        )
                                        if hit is not None:
                                            resolved_prof, resolved_iv = hit
                                            break
                                    if resolved_iv is None and is_sane_traffic_light_intervals(s.intervals):
                                        resolved_iv = tuple(round(v, 2) for v in s.intervals)
                                        resolved_prof = s.profile or pf.semaphore_profile or "ppd_raw"

                                    sem_entry: dict[str, object] = {
                                        "id": s.lamp_id,
                                        "x": round(wx, 2),
                                        "z": round(wz, 2),
                                        "type": s.sem_type,
                                    }
                                    if resolved_iv is not None:
                                        sem_entry["iv"] = list(resolved_iv)
                                        if resolved_prof:
                                            sem_entry["prof"] = resolved_prof
                                    sems_world.append(sem_entry)

                        if has_tl:
                            tl_prefab_count += 1

                        pf_i64 = u64_to_i64(pf.uid)
                        prefab_rows.append(
                            (
                                pf_i64,
                                round(cx, 2),
                                round(cz, 2),
                                round(rad, 1),
                                1 if has_tl else 0,
                                1 if pf.show_semaphores else 0,
                                pf.model_token,
                                json.dumps(sems_world, separators=(",", ":")),
                                json.dumps(entry_exit, separators=(",", ":")),
                            )
                        )
                        pf_ppd_path = prefab_def_map.get(pf.model_token, "")
                        pf_kind_flags = classify_prefab_kind_flags(pf_ppd_path)
                        pf_cid = 0
                        if pf.node_uids[0] in node_coords:
                            pf_cid = node_coords[pf.node_uids[0]][4]
                        if pf_cid == 0:
                            for p_pt in pts:
                                if p_pt[4] > 0:
                                    pf_cid = p_pt[4]
                                    break
                        pf_arms = ppd_arms_cache.get(pf.model_token, {})
                        prefab_attr_rows.append(
                            (
                                pf_i64,
                                pf_kind_flags,
                                pf_cid,
                                json.dumps(pf_arms, separators=(",", ":")),
                                pf_ppd_path,
                            )
                        )
                        ppd_node_count = (
                            len(ppd.nodes)
                            if (
                                ppd is not None
                                and len(ppd.nodes) == len(pf.node_uids)
                                and pf.origin_index < len(ppd.nodes)
                            )
                            else 0
                        )
                        for n_idx, n_uid in enumerate(pf.node_uids):
                            mapped_idx = (n_idx + pf.origin_index) % ppd_node_count if ppd_node_count > 0 else n_idx
                            prefab_node_rows.append((u64_to_i64(n_uid), pf_i64, mapped_idx))

                    cur.executemany(
                        "INSERT OR REPLACE INTO prefabs VALUES (?,?,?,?,?,?,?,?,?)",
                        prefab_rows,
                    )
                    cur.executemany(
                        "INSERT OR REPLACE INTO prefab_attrs VALUES (?,?,?,?,?)",
                        prefab_attr_rows,
                    )
                    cur.executemany(
                        "INSERT OR REPLACE INTO prefab_nodes VALUES (?,?,?)",
                        prefab_node_rows,
                    )

                    # 3b. Resolve directional speed limit signs (including city_start urban limits & imperial conversion)
                    stage_code = "resolve_signs"
                    speed_sign_rows = []
                    seen_sign_uids: set[int] = set()
                    for sg in raw_signs:
                        if sg.uid in seen_sign_uids:
                            continue
                        seen_sign_uids.add(sg.uid)
                        sdef = sign_models_map.get(sg.model_token)
                        if sdef is None:
                            continue
                        orient = sign_node_orient.get(sg.node_uid)
                        if orient is None:
                            # Fallback to node_coords if sign node lives in another sector
                            nc = node_coords.get(sg.node_uid)
                            if nc is None:
                                continue
                            sfx, sfz = semaphore_direction_xz(nc[2], 0.0, nc[3], 0.0, "-z")
                            sy, cid = sg.y, nc[4]
                        else:
                            sy, sfx, sfz, cid = orient
                        if math.hypot(sfx, sfz) < 1e-4:
                            continue
                        cinfo = country_speed_map.get(cid)
                        resolved = resolve_truck_speed_rule(
                            sdef.traffic_rule,
                            traffic_rules_map,
                            country_info=cinfo,
                        )
                        if resolved is None:
                            continue
                        lim_kmh, raw_lim, is_imp, rkind = resolved
                        speed_sign_rows.append(
                            (
                                u64_to_i64(sg.uid),
                                round(sg.x, 2),
                                round(sy, 2),
                                round(sg.z, 2),
                                round(sfx, 5),
                                round(sfz, 5),
                                int(lim_kmh),
                                int(raw_lim),
                                1 if is_imp else 0,
                                int(cid),
                                rkind,
                                sg.model_token,
                            )
                        )
                    if speed_sign_rows:
                        cur.executemany(
                            "INSERT OR REPLACE INTO speed_signs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            speed_sign_rows,
                        )

                    stage_code = "sqlite_index_and_verify"
                    _emit("建立 SQLite 索引并校验完整性", len(base_files) + 17, total_steps)
                    _create_sqlite_indexes(conn)

                    node_count = cur.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
                    road_count = cur.execute("SELECT COUNT(*) FROM roads").fetchone()[0]
                    prefab_count = cur.execute("SELECT COUNT(*) FROM prefabs").fetchone()[0]
                    speed_sign_count = cur.execute("SELECT COUNT(*) FROM speed_signs").fetchone()[0]

                    build_warnings: list[str] = []
                    for iss in fs.issues:
                        if iss.is_encrypted and iss.fallback_used:
                            build_warnings.append(
                                f"加密辅助文件 [{iss.mod_name}]/{iss.inner_path} 已隔离并安全回退至 {iss.lower_priority_archive}"
                            )
                        elif iss.is_encrypted and iss.topology_impact == "auxiliary_missing":
                            build_warnings.append(
                                f"加密辅助文件 [{iss.mod_name}]/{iss.inner_path} 已隔离（无低优先级同名文件，不影响核心路网拓扑）"
                            )

                    build_sec = round(time.monotonic() - t0, 3)
                    meta_items = {
                        "schema_version": INDEX_SCHEMA_VERSION,
                        "parser_version": PARSER_VERSION,
                        "game_version": detected.game_version,
                        "active_profile": detected.active_profile,
                        "map_module": map_module,
                        "map_fingerprint": detected.map_fingerprint,
                        "archives_json": json.dumps([p.name for p in detected.archives], ensure_ascii=False),
                        "active_mods_json": json.dumps(detected.active_mods, ensure_ascii=False),
                        "missing_sectors_json": json.dumps(missing_sectors, ensure_ascii=False),
                        "build_warnings_json": json.dumps(build_warnings, ensure_ascii=False),
                        "sector_count": str(len(base_files)),
                        "node_count": str(node_count),
                        "road_count": str(road_count),
                        "prefab_count": str(prefab_count),
                        "traffic_light_prefab_count": str(tl_prefab_count),
                        "speed_sign_count": str(speed_sign_count),
                        "build_sec": str(build_sec),
                        "built_at_local": datetime.now().isoformat(timespec="seconds"),
                    }
                    cur.executemany(
                        "INSERT OR REPLACE INTO meta VALUES (?,?)",
                        list(meta_items.items()),
                    )
                    conn.commit()

                    # Verify SQLite integrity before atomic replacement
                    chk = cur.execute("PRAGMA quick_check").fetchone()
                    if not chk or chk[0] != "ok":
                        raise RuntimeError(f"sqlite_integrity_failed:{chk}")
                finally:
                    if cur is not None:
                        try:
                            cur.close()
                        except Exception:
                            pass
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    conn.close()

            # Release any in-process read-only SQLite handle on Windows before atomic replacement
            stage_code = "atomic_swap"
            if before_swap is not None:
                try:
                    before_swap()
                except Exception as exc:
                    logger.warning("before_swap hook error: %s", exc)

            # Atomic replace into final target path
            os.replace(tmp_path, self.db_path)
            db_size = self.db_path.stat().st_size if self.db_path.exists() else 0
            build_sec = round(time.monotonic() - t0, 3)

            with self._lock:
                self._status = MapBuildStatus(
                    state="ready",
                    stage="构建完成",
                    done_units=total_steps,
                    total_units=total_steps,
                    db_path=str(self.db_path),
                    build_sec=build_sec,
                    db_size_bytes=db_size,
                    node_count=node_count,
                    road_count=road_count,
                    prefab_count=prefab_count,
                    traffic_light_prefab_count=tl_prefab_count,
                    missing_sectors=missing_sectors,
                    game_version=detected.game_version,
                    map_fingerprint=detected.map_fingerprint,
                    warnings=build_warnings,
                )
                snap = MapBuildStatus(**self._status.__dict__)
            if on_progress is not None:
                try:
                    on_progress(snap)
                except Exception:
                    pass
            return snap

        except InterruptedError:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            with self._lock:
                self._status.state = "cancelled"
                self._status.stage = "已取消构建"
                self._status.error = "cancelled_by_user"
                return MapBuildStatus(**self._status.__dict__)
        except Exception as exc:
            tb_text = traceback.format_exc()
            logger.exception("MapIndexBuilder failed at stage=%s (%s): %s", stage_code, last_stage_zh, exc)
            rep_path = write_map_build_failure_report(
                stage=last_stage_zh,
                stage_code=stage_code,
                error_type=type(exc).__name__,
                error_message=str(exc),
                traceback_text=tb_text,
                detected=detected,
                db_path=self.db_path,
                map_module=map_module,
                elapsed_sec=time.monotonic() - t0,
                done_units=last_done,
                total_units=last_total,
                current_sector=current_sector,
                missing_sectors=missing_sectors,
                active_fs=active_fs,
                log_dir=self._diag_log_dir,
            )
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            with self._lock:
                self._status.state = "failed"
                if isinstance(exc, MapTopologyCompatibilityError):
                    self._status.stage = "存在兼容性风险（已中止，未生成索引）"
                    self._status.error = str(exc)
                else:
                    self._status.stage = "构建失败"
                    self._status.error = f"{type(exc).__name__}:{exc}"
                self._status.failure_report_path = str(rep_path) if rep_path is not None else ""
                return MapBuildStatus(**self._status.__dict__)
