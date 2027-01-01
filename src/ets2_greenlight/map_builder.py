"""Local SQLite ETS2 map index builder with auto-detection, background build, progress, cancel, and atomic swap.

Reads strictly read-only from user's local ETS2 install (`base_map.scs`, `base.scs`,
`def.scs`, mounted map `dlc_*.scs`, and active mods in profile load order).
Never unpacks or redistributes original game map files.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
import fnmatch
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import struct
import uuid
import time
import traceback
from typing import Any, Callable, ContextManager

from .config import PROJECT_ROOT
from .diagnostics import sanitize_path, write_map_build_failure_report
from .geometry import semaphore_direction_xz
from .scs_archive import AemArchiveError, LayeredScsFs, MapTopologyCompatibilityError, ScsArchive
from .scs_map_parser import (
    PREFAB_TOPO_UNTRUSTED_MASK,
    TRAFFIC_LIGHT_SEMAPHORE_TYPES,
    ParsedCountrySpeedInfo,
    ParsedPpd,
    ParsedRoadLook,
    ParsedSign,
    ParsedSignModel,
    ParsedTrafficRule,
    PrefabTrustFlags,
    RoadAttrFlags,
    RoadClass,
    RoadTrustFlags,
    classify_prefab_kind_flags,
    extract_sii_includes,
    is_sane_traffic_light_intervals,
    parse_country_id_from_sui,
    parse_country_sui_info,
    parse_country_truck_speed_limits_sii,
    parse_ppd,
    parse_prefab_def_sii,
    parse_road_looks_sii,
    parse_sector_base,
    parse_sector_coords,
    parse_semaphore_profiles_sii,
    parse_sign_models_sii,
    parse_traffic_rules_sii,
    resolve_effective_road_class,
    resolve_semaphore_profile_timing,
    resolve_truck_speed_rule,
    transform_ppd_point_to_world,
    verify_prefab_control_nodes_geometry,
)


logger = logging.getLogger(__name__)

INDEX_SCHEMA_VERSION = "2.3"
PARSER_VERSION = "ets2_v907_ppd25_v6"
_DLC_PROBE_CACHE_VERSION = 2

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
    errors: list[str] = field(default_factory=list)
    mod_issues: list[str] = field(default_factory=list)
    review_key: str = ""
    approved: bool = False

    @property
    def needs_review(self) -> bool:
        return bool(self.review_key and not self.approved)

    @property
    def ignored_mods(self) -> list[str]:
        return self.mod_issues if self.approved else []


@dataclass
class MapBuildStatus:
    task_id: int = 0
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
    index_mode: str = "unavailable"  # Only a completed build has a usable mode.
    untrusted_sector_count: int = 0
    untrusted_prefab_count: int = 0
    untrusted_road_count: int = 0
    unknown_override_risk: str = "none"  # none | same_file_shadowed | cross_file_possible
    speed_sign_integrity: str = "complete"  # complete | partial | untrusted

    @property
    def progress_pct(self) -> float:
        if self.total_units <= 0:
            return 0.0
        return round(min(100.0, 100.0 * self.done_units / self.total_units), 1)


def _find_ets2_game_dir(configured: str = "") -> Path | None:
    candidates: list[Path] = []
    if configured:
        return Path(configured)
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
        return Path(configured)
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


_WORKSHOP_MOD_LINE_RE = re.compile(r"\[mods\] Active workshop mod ID (\d+)")
_LOCAL_MOD_LINE_RE = re.compile(
    r"\[mods\] Active local mod\s+(.+?)(?:\s+\((?:name|version|author):.*|\s*$)"
)
_PKG_VER_BLOCK_RE = re.compile(
    r"package_version_info\s*:\s*[^\s{]+\s*\{([^}]*)\}",
    re.IGNORECASE | re.DOTALL,
)
_PKG_NAME_RE = re.compile(r'package_name\s*:\s*"([^"]+)"', re.IGNORECASE)
_COMPAT_VER_RE = re.compile(r'compatible_versions\[\]\s*:\s*"([^"]+)"', re.IGNORECASE)


def _parse_game_log_active_mods(
    log_path: Path, errors: list[str] | None = None, workshop_names: dict[str, str] | None = None,
) -> tuple[str, str, list[tuple[str, str]]]:
    """Extract `(game_version, active_profile, ordered_active_mods)` preserving exact load order.

    Each entry in `ordered_active_mods` is `("local", mod_name)` or `("workshop", workshop_id)`
    ordered from lowest priority (mounted first) to highest priority (mounted last).
    """
    game_version = ""
    active_profile = ""
    ordered_mods: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    if errors is None:
        errors = []
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        errors.append(f"log_unreadable:{type(exc).__name__}")
        return (game_version, active_profile, ordered_mods)

    # An appended log can contain several game sessions and profile activations.
    start = text.rfind("Euro Truck Simulator 2 init ver.")
    if start >= 0:
        text = text[start:]
    m_ver = re.search(r"Euro Truck Simulator 2 init ver\.([0-9A-Za-z._-]+)", text)
    if not m_ver:
        m_ver = re.search(r"Detected matching game version:\s*Euro Truck Simulator 2\s+([0-9A-Za-z._-]+)", text)
    if m_ver:
        game_version = m_ver.group(1).strip()

    expected = None
    for line in text.splitlines():
        profile = re.search(r"Set profile finished:\s*'([^']*)'", line)
        header = re.search(r"\[mods\] Active (\d+) mods?\b", line)
        if profile or header:
            if profile:
                active_profile = profile.group(1).strip()
            expected = int(header.group(1)) if header else None
            seen.clear()
            ordered_mods.clear()
            if workshop_names is not None:
                workshop_names.clear()
            continue
        if "[mods] Active " not in line:
            continue
        m_wm = _WORKSHOP_MOD_LINE_RE.search(line)
        if m_wm:
            key = ("workshop", m_wm.group(1).strip())
            if workshop_names is not None:
                title = re.search(r"\(name:\s*(.+?)(?:,\s*(?:version|author):|\)\s*$)", line)
                if title:
                    workshop_names[key[1]] = title.group(1).strip()
            if key not in seen:
                seen.add(key)
                ordered_mods.append(key)
            continue
        m_lm = _LOCAL_MOD_LINE_RE.search(line)
        if m_lm:
            lname = m_lm.group(1).strip()
            if lname:
                key = ("local", lname)
                if key not in seen:
                    seen.add(key)
                    ordered_mods.append(key)

    if expected is None and not ordered_mods and "[mods] Active " in text:
        errors.append("incomplete_mod_list")
    if expected is not None and expected != len(ordered_mods):
        errors.append("incomplete_mod_list")
    if not game_version or not active_profile:
        errors.append("incomplete_game_session")
    return (game_version, active_profile, ordered_mods)


def sdk_session_key(configured_docs: str) -> tuple | None:
    """Lightweight profile/batch marker for memory-only SDK learning. No archive scan."""
    try:
        docs = _find_ets2_docs_dir(configured_docs)
        if docs is None:
            return None
        errors: list[str] = []
        version, profile, mods = _parse_game_log_active_mods(docs / "game.log.txt", errors)
        return (version, profile, tuple(mods)) if not errors else None
    except OSError:
        return None


def _parse_game_log_metadata(log_path: Path) -> tuple[str, str, list[str], list[str]]:
    """Extract (game_version, active_profile, local_mod_names, workshop_mod_ids) from game.log.txt."""
    game_version, active_profile, ordered_mods = _parse_game_log_active_mods(log_path)
    local_mods = [val for kind, val in ordered_mods if kind == "local"]
    workshop_ids = [val for kind, val in ordered_mods if kind == "workshop"]
    return (game_version, active_profile, local_mods, workshop_ids)


def _version_matches_pattern(game_version: str, pattern: str) -> bool:
    gv = (game_version or "").strip().lower()
    pat = (pattern or "").strip().lower()
    if not gv or not pat:
        return False
    if fnmatch.fnmatchcase(gv, pat):
        return True
    # Handle patterns like "1.62.*" against "1.62" or "1.62.4.2s"
    if pat.endswith(".*"):
        prefix = pat[:-2]
        if gv == prefix or gv.startswith(prefix + "."):
            return True
    return False


def _resolve_workshop_mod_packages(wdir: Path, game_version: str = "") -> list[Path]:
    """Resolve active package archive(s) or unpacked package dir(s) for a Steam Workshop mod.

    Honors `versions.sii` (`package_version_info`) when present, supporting `.zip`, `.scs`,
    and unpacked package directories (such as `universal/`, `si/`, `latest/`).
    """
    if not wdir.is_dir():
        return []

    versions_sii = wdir / "versions.sii"
    if versions_sii.is_file():
        text = versions_sii.read_text(encoding="utf-8", errors="replace")
        version_matched: list[str] = []
        universal_pkgs: list[str] = []
        for m in _PKG_VER_BLOCK_RE.finditer(text):
            body = m.group(1)
            nm = _PKG_NAME_RE.search(body)
            if not nm:
                continue
            pkg_name = nm.group(1).strip()
            if not pkg_name or Path(pkg_name).name != pkg_name or pkg_name in (".", ".."):
                return []
            compat = [c.strip() for c in _COMPAT_VER_RE.findall(body) if c.strip()]
            if not compat:
                if pkg_name not in universal_pkgs:
                    universal_pkgs.append(pkg_name)
            elif any(_version_matches_pattern(game_version, pat) for pat in compat):
                if pkg_name not in version_matched:
                    version_matched.append(pkg_name)

        chosen_names = version_matched or universal_pkgs
        resolved: list[Path] = []
        for pkg_name in chosen_names:
            for cand in (
                wdir / f"{pkg_name}.zip",
                wdir / f"{pkg_name}.scs",
                wdir / pkg_name,
            ):
                if cand.exists():
                    if cand not in resolved:
                        resolved.append(cand)
                    break
            else:
                return []  # A declared package went missing. Do not pick an unrelated version.
        return resolved

    # Legacy workshop layout without versions.sii.
    archives = sorted(wdir.glob("*.zip")) + sorted(wdir.glob("*.scs"))
    if archives:
        return archives

    univ = wdir / "universal"
    if univ.is_dir():
        return [univ]

    if any((wdir / sub).is_dir() for sub in ("def", "map", "prefab")):
        return [wdir]

    sub_mods: list[Path] = []
    for child in sorted(wdir.iterdir()):
        if child.is_dir() and any((child / sub).is_dir() for sub in ("def", "map", "prefab")):
            sub_mods.append(child)
    return sub_mods


def _archive_signature(path: Path, size: int) -> str:
    """Hash public ZIP directory metadata (including CRCs), never open protected entries."""
    digest = hashlib.blake2b(digest_size=16)
    with path.open("rb") as stream:
        magic = stream.read(4)
        if magic[:2] == b"PK":
            stream.seek(max(0, size - 65557))
            tail = stream.read()
            end = tail.rfind(b"PK\x05\x06")
            if end >= 0 and len(tail) >= end + 22:
                directory_size, offset = struct.unpack_from("<II", tail, end + 12)
                if offset + directory_size <= size and offset != 0xFFFFFFFF:
                    stream.seek(offset)
                    while directory_size:
                        block = stream.read(min(directory_size, 1024 * 1024))
                        if not block:
                            raise OSError("short ZIP directory")
                        digest.update(block)
                        directory_size -= len(block)
                    return digest.hexdigest()
            # Unknown ZIP layout: include the directory tail without extraction.
            digest.update(tail)
        elif size <= 1024 * 1024:
            digest.update(magic)
            digest.update(stream.read())
        else:
            # Large HashFS: bounded samples avoid reading many GiB at launch.
            for offset in (0, size // 2, size - 65536):
                stream.seek(offset)
                digest.update(stream.read(65536))
    return digest.hexdigest()


def _fingerprint_archive_entry(p: Path) -> list[Any]:
    identity = os.path.normcase(str(p.resolve()))
    if not p.is_dir():
        st = p.stat()
        return [identity, st.st_size, st.st_mtime_ns, _archive_signature(p, st.st_size)]
    digest = hashlib.sha256()

    def fail(error: OSError) -> None:
        raise error

    for folder, children, names in os.walk(p, onerror=fail):
        children.sort()
        for name in sorted(names):
            path = Path(folder) / name
            st = path.stat()
            rel = path.relative_to(p).as_posix().lower()
            digest.update(f"{rel}|{st.st_size}|{st.st_mtime_ns}|".encode())
            if path.suffix.lower() in {".sii", ".sui", ".ppd", ".base", ".mbd", ".aux", ".data", ".zip", ".scs"}:
                digest.update(_archive_signature(path, st.st_size).encode())
    return [identity, "dir", digest.hexdigest()]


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

        key = f"{hashlib.sha256(str(p.resolve()).encode()).hexdigest()}|{map_module}"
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
            else:
                new_entries[key] = {"size": size, "mtime_ns": mtime_ns, "is_map": is_map}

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


def _discover_mods(
    env: DetectedEts2Env, ordered_mods: list[tuple[str, str]], workshop_names: dict[str, str],
) -> list[list[Any]]:
    """Preflight every active third-party package. Only successfully opened layers enter the map."""
    identities = []
    if not env.game_dir or not env.docs_dir:
        return identities
    local = env.docs_dir / "mod"
    workshop = env.game_dir.parent.parent / "workshop" / "content" / "227300"
    for kind, value in ordered_mods:
        if Path(value).name != value or value in (".", ".."):
            env.errors.append("invalid_mod_path")
            continue
        label = value
        if kind == "workshop" and value in workshop_names:
            label = f"{value} ({workshop_names[value]})"
        root = workshop / value if kind == "workshop" else local / value
        identities.append([kind, str(root)])
        try:
            if kind == "local":
                choices = [local / f"{value}.scs", local / f"{value}.zip", root]
                package = next((p for p in choices if p.exists()), None)
                if package is None:
                    env.mod_issues.append(f"missing_local_mod:{label}")
                    continue
                packages = [package]
            else:
                if not root.exists():
                    env.mod_issues.append(f"missing_workshop_mod:{label}")
                    continue
                versions = root / "versions.sii"
                if versions.is_file():
                    identities.append(_fingerprint_archive_entry(versions))
                packages = _resolve_workshop_mod_packages(root, env.game_version)
                if not packages:
                    identities.append(_fingerprint_archive_entry(root))
                    env.mod_issues.append(f"empty_workshop_mod:{label}")
                    continue
        except OSError as exc:
            env.mod_issues.append(f"mod_unreadable:{label} ({type(exc).__name__})")
            continue

        for path in packages:
            name = f"workshop:{value}/{path.name}" if kind == "workshop" else f"local:{path.name}"
            display = f"{label} / {path.name}" if kind == "workshop" else path.name
            try:
                identities.append(_fingerprint_archive_entry(path))
                with ScsArchive(path):
                    pass
            except AemArchiveError:
                env.mod_issues.append(f"aem_archive:{display}")
            except Exception as exc:
                env.mod_issues.append(f"mod_open_failed:{display} ({type(exc).__name__})")
            else:
                env.archives.append(path)
                env.active_mods.append(name)
    return identities


def detect_ets2_environment(
    *,
    game_dir_override: str = "",
    docs_dir_override: str = "",
    dlc_cache_path: Path | None = None,
    approved_mod_environment: str = "",
) -> DetectedEts2Env:
    """Auto-detect ETS2 install, active docs/profile, map DLCs (by content), and active mods."""
    env = DetectedEts2Env()
    env.game_dir = _find_ets2_game_dir(game_dir_override)
    env.docs_dir = _find_ets2_docs_dir(docs_dir_override)

    workshop_names: dict[str, str] = {}
    if env.docs_dir is not None:
        log_path = env.docs_dir / "game.log.txt"
        ver, prof, ordered_mods = _parse_game_log_active_mods(log_path, env.errors, workshop_names)
        env.game_version = ver
        env.active_profile = prof
    else:
        ordered_mods = []
        env.errors.append("docs_missing")

    archives: list[Path] = []
    if env.game_dir is not None:
        # Base archives first (lower priority)
        for base_name in ("base.scs", "base_share.scs", "base_map.scs", "def.scs"):
            p = env.game_dir / base_name
            if p.is_file():
                archives.append(p)
            elif base_name in ("base_map.scs", "def.scs"):
                env.errors.append(f"missing_base_archive:{base_name}")
        # Map DLC archives next: auto-detected by inspecting archive contents (cached by size+mtime)
        archives.extend(
            _discover_map_dlc_archives(
                env.game_dir,
                cache_path=dlc_cache_path,
                notes=env.notes,
            )
        )

    # Only third-party layers participate in consent. Base/DLC failures remain fatal.
    env.archives = archives
    env.errors.extend(note for note in env.notes if note.startswith(("dlc_stat_error", "dlc_probe_fallback")))
    fp_items: list[Any] = [
        env.game_version, env.active_profile, INDEX_SCHEMA_VERSION, PARSER_VERSION, ordered_mods,
    ]
    for path in archives:
        try:
            fp_items.append(_fingerprint_archive_entry(path))
        except OSError as exc:
            env.errors.append(f"archive_unreadable:{path.name}:{type(exc).__name__}")

    has_game_archives = bool(archives)
    identities = _discover_mods(env, ordered_mods, workshop_names)
    env.notes.extend(env.mod_issues)
    fp_items.extend(["mod-review-v1", identities, env.active_mods, env.notes, env.errors])
    identity = hashlib.sha256(json.dumps(fp_items).encode()).hexdigest()
    if env.mod_issues:
        if not env.errors and env.game_dir and has_game_archives:
            env.review_key = identity
            env.approved = approved_mod_environment == identity
        if not env.approved:
            env.errors.extend(env.mod_issues)
        else:
            identity = hashlib.sha256(("approved:" + identity).encode()).hexdigest()
    env.map_fingerprint = identity[:20]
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
            entry_exit_json TEXT NOT NULL,
            trust_flags INTEGER NOT NULL DEFAULT 0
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
            flags INTEGER NOT NULL,
            trust_flags INTEGER NOT NULL DEFAULT 0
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

        CREATE TABLE tainted_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mod_name TEXT NOT NULL,
            inner_path TEXT NOT NULL,
            resource_kind TEXT NOT NULL,
            fault_kind TEXT NOT NULL,
            lower_priority_exists INTEGER NOT NULL,
            lower_priority_archive TEXT NOT NULL DEFAULT '',
            affected_count INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE untrusted_sectors (
            sec_x INTEGER NOT NULL,
            sec_z INTEGER NOT NULL,
            fname TEXT NOT NULL,
            mod_name TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL,
            PRIMARY KEY (sec_x, sec_z)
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
        CREATE INDEX idx_tainted_kind ON tainted_resources(resource_kind);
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
        self._busy = False
        self._task_id = 0
        self._prompted = 0

    @property
    def status(self) -> MapBuildStatus:
        with self._lock:
            status = MapBuildStatus(**self._status.__dict__)
            status.task_id = self._task_id
            if self._busy and status.state != "building":
                status.state, status.stage = "building", "正在核验索引"
            return status

    def claim_failure(self, task_id: int) -> bool:
        with self._lock:
            if self._busy or self._status.state != "failed" or self._task_id != task_id or self._prompted == task_id:
                return False
            self._prompted = task_id
            return True

    def cancel(self) -> None:
        with self._lock:
            self._cancel_event.set()

    def wait(self, timeout: float) -> None:
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _reserve(self) -> None:
        self._task_id += 1
        self._busy = True
        self._cancel_event = threading.Event()
        self._status = MapBuildStatus(
            task_id=self._task_id, state="building", stage="准备扫描地图档案", db_path=str(self.db_path)
        )

    def _finish(self, result: MapBuildStatus) -> None:
        with self._lock:
            result.task_id = self._task_id
            self._status = result
            self._busy = False

    def build_async(
        self,
        *,
        env: DetectedEts2Env | None = None,
        sector_filter: set[str] | None = None,
        allow_partial: bool = False,
        on_progress: Callable[[MapBuildStatus], None] | None = None,
        before_swap: Callable[[], None] | None = None,
        on_done: Callable[[MapBuildStatus], None] | None = None,
        swap_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> bool:
        def _worker() -> None:
            try:
                result = self._build(
                    env=env, sector_filter=sector_filter, allow_partial=allow_partial,
                    on_progress=on_progress, before_swap=before_swap, swap_guard=swap_guard,
                )
                result.task_id = self._task_id
                if on_done is not None:
                    on_done(result)
            except Exception as exc:
                logger.exception("Map build worker failed")
                result = MapBuildStatus(state="failed", stage="构建或装载失败", error=type(exc).__name__)
            self._finish(result)

        with self._lock:
            if self._busy:
                return False
            self._reserve()
            self._thread = threading.Thread(target=_worker, name="ETS2MapIndexBuilder", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:
                self._busy = False
                self._thread = None
                self._status.state = "failed"
                self._status.error = "worker_start_failed"
                raise
        return True

    def build_sync(
        self,
        *,
        env: DetectedEts2Env | None = None,
        sector_filter: set[str] | None = None,
        map_module: str = "europe",
        allow_partial: bool = False,
        on_progress: Callable[[MapBuildStatus], None] | None = None,
        before_swap: Callable[[], None] | None = None,
    ) -> MapBuildStatus:
        with self._lock:
            if self._busy:
                return MapBuildStatus(state="failed", error="build_in_progress")
            self._reserve()
        try:
            result = self._build(
                env=env, sector_filter=sector_filter, map_module=map_module, allow_partial=allow_partial,
                on_progress=on_progress, before_swap=before_swap,
            )
        except Exception:
            self._finish(MapBuildStatus(state="failed", error="build_interrupted"))
            raise
        self._finish(result)
        return result

    def _build(
        self, *, env: DetectedEts2Env | None, sector_filter: set[str] | None,
        allow_partial: bool, on_progress: Callable[[MapBuildStatus], None] | None,
        before_swap: Callable[[], None] | None, map_module: str = "europe",
        swap_guard: Callable[[], ContextManager[None]] | None = None,
    ) -> MapBuildStatus:
        t0 = time.monotonic()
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
                    logger.exception("Map progress callback failed")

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

        tmp_path = self.db_path.with_name(f"{self.db_path.name}.{uuid.uuid4().hex}.tmp")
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

            if detected.needs_review:
                raise ValueError("mod_review_required:" + ",".join(detected.mod_issues[:5]))
            if detected.errors:
                raise ValueError("map_environment_unverified:" + ",".join(detected.errors[:5]))
            stage_code = "mount_archives"
            _emit("加载 SCS 虚拟文件系统", 0, 100)
            partial_policy = "partial_isolate" if allow_partial else "strict"
            with LayeredScsFs(detected.archives, partial_policy=partial_policy) as fs:
                active_fs = fs
                if fs.failed_archives or len(fs.archives) != len(detected.archives):
                    missing = [p.name for p in detected.archives if not p.exists()]
                    missing.extend(name for name, _ in fs.failed_archives)
                    raise ValueError("archive_mount_incomplete:" + ",".join(missing[:5]))
                if self._cancel_event.is_set():
                    raise InterruptedError("cancelled_by_user")

                # Structured Schema v2.3 taint & integrity trackers
                tainted_records: dict[tuple[str, str, str, str], dict[str, Any]] = {}
                untrusted_sectors_map: dict[tuple[int, int], tuple[str, str, str]] = {}
                shadowed_prefab_tokens: dict[str, tuple[str, str, str, str]] = {}
                shadowed_road_looks: dict[str, tuple[str, str, str, str]] = {}
                shadowed_sem_profiles: dict[str, tuple[str, str, str, str]] = {}
                sii_includes_expanded = 0
                sii_includes_missing = 0
                sii_includes_encrypted = 0
                enc_topo_sii_shadowed = 0
                enc_topo_sii_unshadowed = 0
                enc_speed_aux_shadowed = 0
                enc_speed_aux_unshadowed = 0
                sectors_encrypted_shadowed = 0
                sectors_encrypted_new = 0
                first_encrypted_sector_issue: dict[str, Any] | None = None

                def _record_taint(
                    *,
                    mod_name: str,
                    inner_path: str,
                    resource_kind: str,
                    fault_kind: str,
                    lower_exists: bool = False,
                    lower_archive: str = "",
                    affected_delta: int = 0,
                ) -> tuple[str, str, str, str]:
                    key = (mod_name, inner_path, resource_kind, fault_kind)
                    rec = tainted_records.get(key)
                    if rec is None:
                        rec = {
                            "mod_name": mod_name,
                            "inner_path": inner_path,
                            "resource_kind": resource_kind,
                            "fault_kind": fault_kind,
                            "lower_priority_exists": 1 if lower_exists else 0,
                            "lower_priority_archive": lower_archive,
                            "affected_count": int(affected_delta),
                        }
                        tainted_records[key] = rec
                    else:
                        rec["affected_count"] = int(rec["affected_count"]) + int(affected_delta)
                        if lower_exists and not rec["lower_priority_exists"]:
                            rec["lower_priority_exists"] = 1
                            rec["lower_priority_archive"] = lower_archive
                    return key

                def _load_sii_with_includes(
                    rel_path: str,
                    *,
                    resource_kind: str,
                    topology_critical: bool,
                    parse_fn: Callable[[str], dict[str, Any]],
                    target_dict: dict[str, Any],
                    shadowed_tokens: dict[str, tuple[str, str, str, str]] | None = None,
                    is_speed_aux: bool = False,
                    visited: set[str] | None = None,
                    depth: int = 0,
                ) -> None:
                    nonlocal sii_includes_expanded, sii_includes_missing, sii_includes_encrypted
                    nonlocal enc_topo_sii_shadowed, enc_topo_sii_unshadowed
                    nonlocal enc_speed_aux_shadowed, enc_speed_aux_unshadowed

                    if visited is None:
                        visited = set()
                    norm_rel = rel_path.replace("\\", "/").strip("/")
                    low_rel = norm_rel.lower()
                    if low_rel in visited or depth > 8:
                        return
                    visited.add(low_rel)

                    rr = fs.read_with_status(norm_rel, topology_critical=topology_critical)
                    if rr.status == "fallback_used" and is_speed_aux:
                        enc_speed_aux_shadowed += 1
                        _record_taint(
                            mod_name=rr.source_mod, inner_path=norm_rel, resource_kind=resource_kind,
                            fault_kind="encrypted_shadowed", lower_exists=True,
                            lower_archive=rr.lower_priority_archive,
                        )
                    if rr.status in ("ok", "fallback_used") and rr.data:
                        text = rr.data.decode("utf-8", errors="replace")
                        parsed = parse_fn(text)
                        if parsed:
                            target_dict.update(parsed)
                        if depth > 0:
                            sii_includes_expanded += 1
                        parent_dir = norm_rel.rsplit("/", 1)[0] if "/" in norm_rel else ""
                        for inc_path in extract_sii_includes(text, base_dir=parent_dir):
                            _load_sii_with_includes(
                                inc_path,
                                resource_kind=resource_kind,
                                topology_critical=topology_critical,
                                parse_fn=parse_fn,
                                target_dict=target_dict,
                                shadowed_tokens=shadowed_tokens,
                                is_speed_aux=is_speed_aux,
                                visited=visited,
                                depth=depth + 1,
                            )
                        return

                    if rr.status == "missing":
                        if depth > 0:
                            sii_includes_missing += 1
                        return

                    if rr.status in ("encrypted_isolated", "encrypted_shadowed"):
                        fault_kind = "encrypted_include" if depth > 0 else rr.status
                        if depth > 0:
                            sii_includes_encrypted += 1
                        tkey = _record_taint(
                            mod_name=rr.source_mod,
                            inner_path=norm_rel,
                            resource_kind=resource_kind if depth == 0 else "sii_include",
                            fault_kind=fault_kind,
                            lower_exists=rr.lower_priority_exists,
                            lower_archive=rr.lower_priority_archive,
                        )
                        if topology_critical:
                            if rr.lower_priority_exists:
                                enc_topo_sii_shadowed += 1
                            else:
                                enc_topo_sii_unshadowed += 1
                        if is_speed_aux:
                            if rr.lower_priority_exists:
                                enc_speed_aux_shadowed += 1
                            else:
                                enc_speed_aux_unshadowed += 1

                        # Enumerate shadowed lower-priority tokens solely for taint marking (NEVER active data!)
                        if rr.shadowed_lower_bytes and shadowed_tokens is not None:
                            try:
                                sh_text = rr.shadowed_lower_bytes.decode("utf-8", errors="replace")
                                sh_parsed = parse_fn(sh_text)
                                for tok in sh_parsed.keys():
                                    shadowed_tokens[str(tok)] = tkey
                                    target_dict.pop(tok, None)
                            except Exception:
                                pass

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
                        _load_sii_with_includes(
                            f"def/world/{df}",
                            resource_kind="prefab_def",
                            topology_critical=True,
                            parse_fn=parse_prefab_def_sii,
                            target_dict=prefab_def_map,
                            shadowed_tokens=shadowed_prefab_tokens,
                        )
                    elif "road_look" in df and df.endswith(".sii"):
                        _load_sii_with_includes(
                            f"def/world/{df}",
                            resource_kind="road_look",
                            topology_critical=True,
                            parse_fn=parse_road_looks_sii,
                            target_dict=road_look_map,
                            shadowed_tokens=shadowed_road_looks,
                        )
                    elif df.startswith("semaphore_profile") and df.endswith(".sii"):
                        _load_sii_with_includes(
                            f"def/world/{df}",
                            resource_kind="semaphore_profile",
                            topology_critical=True,
                            parse_fn=parse_semaphore_profiles_sii,
                            target_dict=semaphore_profiles,
                            shadowed_tokens=shadowed_sem_profiles,
                        )
                    elif df.startswith("traffic_rules") and (df.endswith(".sii") or df.endswith(".sui")):
                        _load_sii_with_includes(
                            f"def/world/{df}",
                            resource_kind="traffic_rule",
                            topology_critical=False,
                            parse_fn=parse_traffic_rules_sii,
                            target_dict=traffic_rules_map,
                            is_speed_aux=True,
                        )
                    elif df.startswith("sign") and (df.endswith(".sii") or df.endswith(".sui")):
                        _load_sii_with_includes(
                            f"def/world/{df}",
                            resource_kind="sign_def",
                            topology_critical=False,
                            parse_fn=parse_sign_models_sii,
                            target_dict=sign_models_map,
                            is_speed_aux=True,
                        )

                # Ensure shadowed tokens can never survive from another file in the active maps
                for tok in shadowed_prefab_tokens:
                    prefab_def_map.pop(tok, None)
                for tok in shadowed_road_looks:
                    road_look_map.pop(tok, None)
                for tok in shadowed_sem_profiles:
                    semaphore_profiles.pop(tok, None)
                sem_profile_bases: set[str] = {k.split(".", 1)[0] for k in semaphore_profiles}

                stage_code = "parse_countries"
                country_id_map: dict[int, str] = {}
                country_speed_map: dict[int, ParsedCountrySpeedInfo] = {}
                _, c_files = fs.list_dir_merged("def/country", topology_critical=False)
                for cf in c_files:
                    if cf.endswith(".sui"):
                        rr_c = fs.read_with_status(f"def/country/{cf}", topology_critical=False)
                        if rr_c.status in ("encrypted_isolated", "encrypted_shadowed", "fallback_used"):
                            _record_taint(
                                mod_name=rr_c.source_mod,
                                inner_path=f"def/country/{cf}",
                                resource_kind="country_def",
                                fault_kind=rr_c.status,
                                lower_exists=rr_c.lower_priority_exists,
                                lower_archive=rr_c.lower_priority_archive,
                            )
                            if rr_c.lower_priority_exists:
                                enc_speed_aux_shadowed += 1
                            else:
                                enc_speed_aux_unshadowed += 1
                            continue
                        raw_c = rr_c.data
                        if raw_c:
                            slug = cf[:-4].lower()
                            cid, is_imp = parse_country_sui_info(raw_c.decode("utf-8", errors="replace"))
                            if cid is not None:
                                country_id_map[cid] = slug
                                rr_sl = fs.read_with_status(
                                    f"def/country/{slug}/speed_limits.sii", topology_critical=False
                                )
                                if rr_sl.status in ("encrypted_isolated", "encrypted_shadowed", "fallback_used"):
                                    _record_taint(
                                        mod_name=rr_sl.source_mod,
                                        inner_path=f"def/country/{slug}/speed_limits.sii",
                                        resource_kind="country_def",
                                        fault_kind=rr_sl.status,
                                        lower_exists=rr_sl.lower_priority_exists,
                                        lower_archive=rr_sl.lower_priority_archive,
                                    )
                                    if rr_sl.lower_priority_exists:
                                        enc_speed_aux_shadowed += 1
                                    else:
                                        enc_speed_aux_unshadowed += 1
                                sl_raw = rr_sl.data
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

                # Cache parsed PPDs by model_token so each prefab template is parsed once:
                # token -> (ParsedPpd | None, trust_flags_from_ppd, taint_key_or_None)
                ppd_cache: dict[str, tuple[ParsedPpd | None, int, tuple[str, str, str, str] | None]] = {}
                ppd_entry_exit_cache: dict[str, dict[str, dict[str, object]]] = {}
                ppd_arms_cache: dict[str, dict[str, object]] = {}

                def _get_ppd(token: str) -> tuple[ParsedPpd | None, int, tuple[str, str, str, str] | None]:
                    if token in ppd_cache:
                        return ppd_cache[token]
                    if token in shadowed_prefab_tokens:
                        res_sh = (
                            None,
                            int(PrefabTrustFlags.SHADOWED_BY_ENCRYPTED_DEF),
                            shadowed_prefab_tokens[token],
                        )
                        ppd_cache[token] = res_sh
                        return res_sh
                    ppd_rel = prefab_def_map.get(token)
                    if not ppd_rel:
                        tkey_m = _record_taint(
                            mod_name="",
                            inner_path=f"prefab.{token}",
                            resource_kind="prefab_def",
                            fault_kind="missing_ref",
                        )
                        res_m = (None, int(PrefabTrustFlags.MISSING_PREFAB_DEF), tkey_m)
                        ppd_cache[token] = res_m
                        return res_m
                    rr_ppd = fs.read_with_status(ppd_rel, topology_critical=True)
                    if rr_ppd.status in ("encrypted_isolated", "encrypted_shadowed"):
                        tkey_p = _record_taint(
                            mod_name=rr_ppd.source_mod,
                            inner_path=ppd_rel,
                            resource_kind="ppd",
                            fault_kind=rr_ppd.status,
                            lower_exists=rr_ppd.lower_priority_exists,
                            lower_archive=rr_ppd.lower_priority_archive,
                        )
                        fl = int(PrefabTrustFlags.MISSING_PPD)
                        if rr_ppd.status == "encrypted_shadowed":
                            fl |= int(PrefabTrustFlags.SHADOWED_BY_ENCRYPTED_DEF)
                        res_ep = (None, fl, tkey_p)
                        ppd_cache[token] = res_ep
                        return res_ep
                    if not rr_ppd.data:
                        tkey_mp = _record_taint(
                            mod_name="",
                            inner_path=ppd_rel,
                            resource_kind="ppd",
                            fault_kind="missing_ref",
                        )
                        res_mp = (None, int(PrefabTrustFlags.MISSING_PPD), tkey_mp)
                        ppd_cache[token] = res_mp
                        return res_mp
                    try:
                        parsed = parse_ppd(rr_ppd.data)
                        ee_info = parsed.entry_exit_info()
                        ppd_entry_exit_cache[token] = ee_info
                        ppd_arms_cache[token] = parsed.arm_topology(ee_info)
                        res_ok = (parsed, int(PrefabTrustFlags.TRUSTED), None)
                        ppd_cache[token] = res_ok
                        return res_ok
                    except Exception:
                        tkey_pe = _record_taint(
                            mod_name=rr_ppd.source_mod,
                            inner_path=ppd_rel,
                            resource_kind="ppd",
                            fault_kind="parse_error",
                        )
                        res_pe = (None, int(PrefabTrustFlags.MISSING_PPD), tkey_pe)
                        ppd_cache[token] = res_pe
                        return res_pe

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
                    sectors_built = 0
                    roads_missing_look_count = 0
                    roads_shadowed_look_count = 0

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
                        sec_rel = f"map/{map_module}/{fname}"
                        rr_sec = fs.read_with_status(sec_rel, topology_critical=True)
                        if rr_sec.status in ("encrypted_isolated", "encrypted_shadowed"):
                            if rr_sec.status == "encrypted_shadowed":
                                sectors_encrypted_shadowed += 1
                            else:
                                sectors_encrypted_new += 1
                            if first_encrypted_sector_issue is None:
                                first_encrypted_sector_issue = {
                                    "mod_name": rr_sec.source_mod,
                                    "archive_name": rr_sec.source_archive,
                                    "inner_path": sec_rel,
                                    "lower_priority_exists": rr_sec.lower_priority_exists,
                                    "lower_priority_archive": rr_sec.lower_priority_archive,
                                }
                            coords = parse_sector_coords(fname)
                            if coords is not None:
                                untrusted_sectors_map[coords] = (fname, rr_sec.source_mod, rr_sec.status)
                            _record_taint(
                                mod_name=rr_sec.source_mod,
                                inner_path=sec_rel,
                                resource_kind="sector",
                                fault_kind=rr_sec.status,
                                lower_exists=rr_sec.lower_priority_exists,
                                lower_archive=rr_sec.lower_priority_archive,
                                affected_delta=1,
                            )
                            missing_sectors.append(f"{fname}:{rr_sec.status}")
                            continue
                        raw_sec = rr_sec.data
                        if not raw_sec:
                            coords = parse_sector_coords(fname)
                            if coords is not None:
                                untrusted_sectors_map[coords] = (fname, "", "unreadable")
                            _record_taint(
                                mod_name="",
                                inner_path=sec_rel,
                                resource_kind="sector",
                                fault_kind="missing_ref",
                                affected_delta=1,
                            )
                            missing_sectors.append(f"{fname}:unreadable")
                            continue
                        try:
                            sec = parse_sector_base(raw_sec)
                        except Exception as exc:
                            coords = parse_sector_coords(fname)
                            if coords is not None:
                                untrusted_sectors_map[coords] = (fname, rr_sec.source_mod, f"parse_error:{type(exc).__name__}")
                            _record_taint(
                                mod_name=rr_sec.source_mod,
                                inner_path=sec_rel,
                                resource_kind="sector",
                                fault_kind="parse_error",
                                affected_delta=1,
                            )
                            missing_sectors.append(f"{fname}:{exc}")
                            continue

                        sectors_built += 1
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
                            if rd.road_look in shadowed_road_looks:
                                # NEVER silently fall back or fake LOCAL/1-lane on shadowed road_look!
                                r_cls = 0
                                l_cls = 0
                                r_lanes = 0
                                l_lanes = 0
                                r_flags = int(RoadAttrFlags.NONE)
                                r_trust = int(RoadTrustFlags.SHADOWED_ROAD_LOOK)
                                roads_shadowed_look_count += 1
                                sh_tkey = shadowed_road_looks[rd.road_look]
                                tainted_records[sh_tkey]["affected_count"] = (
                                    int(tainted_records[sh_tkey]["affected_count"]) + 1
                                )
                            else:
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
                                    r_trust = int(RoadTrustFlags.TRUSTED)
                                else:
                                    # Explicit Schema v2.3 MISSING_ROAD_LOOK mark (NEVER fake LOCAL / 1 lane!)
                                    r_cls = 0
                                    l_cls = 0
                                    r_lanes = 0
                                    l_lanes = 0
                                    r_flags = int(RoadAttrFlags.NONE)
                                    r_trust = int(RoadTrustFlags.MISSING_ROAD_LOOK)
                                    roads_missing_look_count += 1
                                    _record_taint(
                                        mod_name="",
                                        inner_path=f"road.{rd.road_look}",
                                        resource_kind="road_look",
                                        fault_kind="missing_ref",
                                        affected_delta=1,
                                    )
                            road_attr_rows.append((rd_i64, r_cls, l_cls, r_lanes, l_lanes, r_flags, r_trust))

                        cur.executemany(
                            "INSERT OR REPLACE INTO roads VALUES (?,?,?,?,?)",
                            road_rows,
                        )
                        cur.executemany(
                            "INSERT OR REPLACE INTO road_attrs VALUES (?,?,?,?,?,?,?)",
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

                    # Viability guard: refuse to produce an empty/zero-sector index even in partial mode
                    if sectors_built == 0:
                        if first_encrypted_sector_issue is not None:
                            raise MapTopologyCompatibilityError(
                                mod_name=str(first_encrypted_sector_issue["mod_name"]),
                                archive_name=str(first_encrypted_sector_issue["archive_name"]),
                                archive_path="",
                                inner_path=str(first_encrypted_sector_issue["inner_path"]),
                                lower_priority_available=bool(first_encrypted_sector_issue["lower_priority_exists"]),
                                lower_priority_archive=str(first_encrypted_sector_issue["lower_priority_archive"]),
                                reason="all_sectors_encrypted_or_unreadable",
                            )
                        raise RuntimeError(f"no_readable_sectors_in_map/{map_module}")

                    # 3. Resolve prefabs & PPD semaphore coordinates using assembled node_coords
                    current_sector = ""
                    stage_code = "resolve_prefabs"
                    _emit("关联路口 Prefab 与信号灯拓扑", len(base_files) + 12, total_steps)
                    prefab_rows = []
                    prefab_attr_rows = []
                    prefab_node_rows = []
                    seen_prefab_uids: set[int] = set()
                    geom_checked = 0
                    geom_mismatch_count = 0
                    geom_gt_05m_count = 0
                    geom_max_err_m = 0.0
                    prefabs_topo_untrusted = 0
                    prefabs_timing_untrusted = 0
                    prefabs_by_trust_flag: dict[str, int] = {}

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

                        ppd, ppd_flags, ppd_tkey = _get_ppd(pf.model_token)
                        trust_flags = int(ppd_flags)
                        if ppd_tkey is not None and ppd_tkey in tainted_records:
                            tainted_records[ppd_tkey]["affected_count"] = (
                                int(tainted_records[ppd_tkey]["affected_count"]) + 1
                            )

                        if len(pts) < len(pf.node_uids):
                            trust_flags |= int(PrefabTrustFlags.MISSING_MEMBER_NODE)

                        # Control-point geometric back-projection verification on readable PPDs
                        if ppd is not None and (trust_flags & PREFAB_TOPO_UNTRUSTED_MASK) == 0:
                            geom_ok, geom_err, geom_code = verify_prefab_control_nodes_geometry(
                                pf, ppd, node_coords, max_err_m=5.0
                            )
                            geom_checked += 1
                            if math.isfinite(geom_err):
                                if geom_err > geom_max_err_m:
                                    geom_max_err_m = geom_err
                                if geom_err > 0.5:
                                    geom_gt_05m_count += 1
                            if not geom_ok:
                                if geom_code == "missing_member_node":
                                    trust_flags |= int(PrefabTrustFlags.MISSING_MEMBER_NODE)
                                else:
                                    trust_flags |= int(PrefabTrustFlags.PPD_NODE_COUNT_OR_GEOM_MISMATCH)
                                    geom_mismatch_count += 1
                                    _record_taint(
                                        mod_name="",
                                        inner_path=prefab_def_map.get(pf.model_token, f"prefab.{pf.model_token}"),
                                        resource_kind="ppd",
                                        fault_kind="geom_mismatch",
                                        affected_delta=1,
                                    )

                        topo_trusted = (trust_flags & PREFAB_TOPO_UNTRUSTED_MASK) == 0
                        has_tl = False
                        sems_world: list[dict[str, object]] = []
                        entry_exit: dict[str, object] = {}
                        pf_arms: dict[str, object] = {}

                        if topo_trusted and ppd is not None:
                            has_tl = ppd.has_traffic_lights and (pf.show_semaphores or pf.custom_semaphores)
                            entry_exit = ppd_entry_exit_cache.get(pf.model_token, {})
                            pf_arms = ppd_arms_cache.get(pf.model_token, {})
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
                                timing_untrusted = False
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

                                    # Resolve map signal timing without silent ppd_raw fallback when a named profile is missing/shadowed
                                    resolved_iv: tuple[float, float, float, float] | None = None
                                    resolved_prof = ""
                                    prof_cands = [
                                        p.strip().lower()
                                        for p in (pf.semaphore_profile, s.profile)
                                        if p and p.strip()
                                    ]
                                    shadowed_hit = False
                                    for pc in prof_cands:
                                        c_key = f"{pc}.{country_slug}" if country_slug else ""
                                        if c_key and c_key in shadowed_sem_profiles:
                                            sh_tk = shadowed_sem_profiles[c_key]
                                            tainted_records[sh_tk]["affected_count"] = (
                                                int(tainted_records[sh_tk]["affected_count"]) + 1
                                            )
                                            shadowed_hit = True
                                            break
                                        if pc in shadowed_sem_profiles:
                                            sh_tk = shadowed_sem_profiles[pc]
                                            tainted_records[sh_tk]["affected_count"] = (
                                                int(tainted_records[sh_tk]["affected_count"]) + 1
                                            )
                                            shadowed_hit = True
                                            break
                                    if shadowed_hit:
                                        timing_untrusted = True
                                    elif prof_cands:
                                        any_prof_defined = False
                                        for pc in prof_cands:
                                            c_key = f"{pc}.{country_slug}" if country_slug else ""
                                            if (
                                                (c_key and c_key in semaphore_profiles)
                                                or (pc in semaphore_profiles)
                                                or (pc in sem_profile_bases)
                                            ):
                                                any_prof_defined = True
                                            hit = resolve_semaphore_profile_timing(
                                                semaphore_profiles, pc, country_slug, s.lamp_id
                                            )
                                            if hit is not None:
                                                resolved_prof, resolved_iv = hit
                                                break
                                        if resolved_iv is None:
                                            if any_prof_defined:
                                                # Profile exists in loaded defs (e.g., toll/gas/crossing or country-only variant)
                                                if is_sane_traffic_light_intervals(s.intervals):
                                                    resolved_iv = tuple(round(v, 2) for v in s.intervals)
                                                    resolved_prof = s.profile or pf.semaphore_profile or "ppd_raw"
                                            else:
                                                # Referenced profile is genuinely absent from loaded semaphore_profile*.sii:
                                                # NEVER silently fall back to ppd_raw!
                                                timing_untrusted = True
                                                missing_p = s.profile.strip().lower() if s.profile and s.profile.strip() else prof_cands[0]
                                                _record_taint(
                                                    mod_name="",
                                                    inner_path=f"tr_sem_prof.{missing_p}",
                                                    resource_kind="semaphore_profile",
                                                    fault_kind="missing_ref",
                                                    affected_delta=1,
                                                )
                                    else:
                                        if is_sane_traffic_light_intervals(s.intervals):
                                            resolved_iv = tuple(round(v, 2) for v in s.intervals)
                                            resolved_prof = "ppd_raw"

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

                                if timing_untrusted:
                                    trust_flags |= int(PrefabTrustFlags.TIMING_UNTRUSTED)
                                    # Strip static timing intervals across this intersection so runtime falls back to live SDK learning
                                    for se in sems_world:
                                        se.pop("iv", None)
                                        se.pop("prof", None)

                        if not topo_trusted:
                            prefabs_topo_untrusted += 1
                            has_tl_col = -1  # Explicit UNKNOWN (NEVER silent 0!)
                        else:
                            if trust_flags & int(PrefabTrustFlags.TIMING_UNTRUSTED):
                                prefabs_timing_untrusted += 1
                            has_tl_col = 1 if has_tl else 0
                            if has_tl:
                                tl_prefab_count += 1

                        if trust_flags != 0:
                            tf_key = str(trust_flags)
                            prefabs_by_trust_flag[tf_key] = prefabs_by_trust_flag.get(tf_key, 0) + 1

                        pf_i64 = u64_to_i64(pf.uid)
                        prefab_rows.append(
                            (
                                pf_i64,
                                round(cx, 2),
                                round(cz, 2),
                                round(rad, 1),
                                has_tl_col,
                                1 if pf.show_semaphores else 0,
                                pf.model_token,
                                json.dumps(sems_world, separators=(",", ":")),
                                json.dumps(entry_exit, separators=(",", ":")),
                                trust_flags,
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
                        prefab_attr_rows.append(
                            (
                                pf_i64,
                                pf_kind_flags,
                                pf_cid,
                                json.dumps(pf_arms, separators=(",", ":")),
                                pf_ppd_path,
                            )
                        )
                        if topo_trusted and ppd is not None:
                            ppd_node_count = len(ppd.nodes)
                            for n_idx, n_uid in enumerate(pf.node_uids):
                                mapped_idx = (n_idx + pf.origin_index) % ppd_node_count
                                prefab_node_rows.append((u64_to_i64(n_uid), pf_i64, mapped_idx))
                        else:
                            # Explicit -1 node_idx for untrusted prefabs (NEVER unrotated n_idx!)
                            for n_uid in pf.node_uids:
                                prefab_node_rows.append((u64_to_i64(n_uid), pf_i64, -1))

                    cur.executemany(
                        "INSERT OR REPLACE INTO prefabs VALUES (?,?,?,?,?,?,?,?,?,?)",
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
                    if tainted_records:
                        cur.executemany(
                            "INSERT INTO tainted_resources "
                            "(mod_name, inner_path, resource_kind, fault_kind, lower_priority_exists, lower_priority_archive, affected_count) "
                            "VALUES (?,?,?,?,?,?,?)",
                            [
                                (
                                    r["mod_name"],
                                    r["inner_path"],
                                    r["resource_kind"],
                                    r["fault_kind"],
                                    r["lower_priority_exists"],
                                    r["lower_priority_archive"],
                                    r["affected_count"],
                                )
                                for r in tainted_records.values()
                            ],
                        )
                    if untrusted_sectors_map:
                        cur.executemany(
                            "INSERT OR REPLACE INTO untrusted_sectors VALUES (?,?,?,?,?)",
                            [
                                (sx, sz, s_fn, s_mod, s_rsn)
                                for (sx, sz), (s_fn, s_mod, s_rsn) in sorted(untrusted_sectors_map.items())
                            ],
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
                    untrusted_road_count = roads_missing_look_count + roads_shadowed_look_count
                    untrusted_sector_count = len(untrusted_sectors_map)

                    # Compute Schema v2.3 integrity classification
                    if enc_topo_sii_unshadowed > 0:
                        unknown_override_risk = "cross_file_possible"
                    elif enc_topo_sii_shadowed > 0:
                        unknown_override_risk = "same_file_shadowed"
                    else:
                        unknown_override_risk = "none"

                    if enc_speed_aux_shadowed > 0:
                        speed_sign_integrity = "untrusted"
                    elif enc_speed_aux_unshadowed > 0:
                        speed_sign_integrity = "partial"
                    else:
                        speed_sign_integrity = "complete"

                    has_partial_taint = bool(
                        untrusted_sector_count > 0
                        or prefabs_topo_untrusted > 0
                        or prefabs_timing_untrusted > 0
                        or untrusted_road_count > 0
                        or tainted_records
                        or unknown_override_risk != "none"
                    )
                    index_mode = "partial_isolated" if has_partial_taint else "complete"

                    build_warnings: list[str] = []
                    if detected.ignored_mods:
                        index_mode = "unverified_mods"
                        build_warnings.append(f"已按用户选择忽略 {len(detected.ignored_mods)} 个异常模组，地图未完全验证")
                    for iss in fs.issues:
                        if iss.is_encrypted and iss.fallback_used:
                            build_warnings.append(
                                f"加密辅助文件 [{iss.mod_name}]/{iss.inner_path} 已隔离并安全回退至 {iss.lower_priority_archive}"
                            )
                        elif iss.is_encrypted and iss.topology_impact == "auxiliary_missing":
                            build_warnings.append(
                                f"加密辅助文件 [{iss.mod_name}]/{iss.inner_path} 已隔离（无低优先级同名文件，不影响核心路网拓扑）"
                            )
                    if has_partial_taint:
                        build_warnings.append(
                            f"已生成部分隔离索引（可信扇区 {sectors_built}/{len(base_files)}，隔离扇区 {untrusted_sector_count}，"
                            f"不可信路口 {prefabs_topo_untrusted}，配时不可信 {prefabs_timing_untrusted}，不可信道路 {untrusted_road_count}，"
                            f"覆盖风险={unknown_override_risk}）"
                        )

                    integrity_summary = {
                        "index_mode": index_mode,
                        "partial_policy": partial_policy,
                        "ignored_mods": detected.ignored_mods,
                        "unknown_override_risk": unknown_override_risk,
                        "speed_sign_integrity": speed_sign_integrity,
                        "encrypted_archives_count": len(fs.encrypted_archives_detected),
                        "encrypted_archives": [
                            {
                                "mod_name": str(e.get("mod_name", "")),
                                "archive_name": str(e.get("archive_name", "")),
                                "archive_path_redacted": sanitize_path(str(e.get("archive_path", ""))),
                                "encrypted_entry_count": int(e.get("encrypted_entry_count", 0) or 0),
                            }
                            for e in fs.encrypted_archives_detected
                        ],
                        "sectors_total_discovered": len(base_files),
                        "sectors_built": sectors_built,
                        "sectors_untrusted": untrusted_sector_count,
                        "sectors_encrypted_shadowed": sectors_encrypted_shadowed,
                        "sectors_encrypted_new": sectors_encrypted_new,
                        "prefabs_total": prefab_count,
                        "prefabs_trusted": max(0, prefab_count - prefabs_topo_untrusted - prefabs_timing_untrusted),
                        "prefabs_topo_untrusted": prefabs_topo_untrusted,
                        "prefabs_timing_untrusted": prefabs_timing_untrusted,
                        "prefabs_by_trust_flag": prefabs_by_trust_flag,
                        "roads_total": road_count,
                        "roads_trusted": max(0, road_count - untrusted_road_count),
                        "roads_untrusted": untrusted_road_count,
                        "roads_missing_look": roads_missing_look_count,
                        "roads_shadowed_look": roads_shadowed_look_count,
                        "geom_checked": geom_checked,
                        "geom_mismatch_count": geom_mismatch_count,
                        "geom_gt_05m_count": geom_gt_05m_count,
                        "geom_max_err_m": round(geom_max_err_m, 4),
                        "tainted_resources_count": len(tainted_records),
                        "sii_includes_expanded": sii_includes_expanded,
                        "sii_includes_missing": sii_includes_missing,
                        "sii_includes_encrypted": sii_includes_encrypted,
                    }

                    build_sec = round(time.monotonic() - t0, 3)
                    meta_items = {
                        "schema_version": INDEX_SCHEMA_VERSION,
                        "parser_version": PARSER_VERSION,
                        "game_version": detected.game_version,
                        "map_module": map_module,
                        "map_fingerprint": detected.map_fingerprint,
                        "index_mode": index_mode,
                        "speed_sign_integrity": speed_sign_integrity,
                        "unknown_override_risk": unknown_override_risk,
                        "integrity_summary_json": json.dumps(integrity_summary, ensure_ascii=False, separators=(",", ":")),
                        "archives_json": json.dumps([p.name for p in detected.archives], ensure_ascii=False),
                        "active_mods_json": json.dumps(detected.active_mods, ensure_ascii=False),
                        "missing_sectors_json": json.dumps(missing_sectors, ensure_ascii=False),
                        "build_warnings_json": json.dumps(build_warnings, ensure_ascii=False),
                        "sector_count": str(len(base_files)),
                        "sectors_built_count": str(sectors_built),
                        "untrusted_sector_count": str(untrusted_sector_count),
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
            if self._cancel_event.is_set():
                raise InterruptedError("cancelled_by_user")
            if before_swap is not None:
                before_swap()
            with swap_guard() if swap_guard else nullcontext():
                with self._lock:
                    if self._cancel_event.is_set():
                        raise InterruptedError("cancelled_by_user")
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
                    index_mode=index_mode,
                    untrusted_sector_count=untrusted_sector_count,
                    untrusted_prefab_count=prefabs_topo_untrusted,
                    untrusted_road_count=untrusted_road_count,
                    unknown_override_risk=unknown_override_risk,
                    speed_sign_integrity=speed_sign_integrity,
                )
                snap = MapBuildStatus(**self._status.__dict__)
            if on_progress is not None:
                try:
                    on_progress(snap)
                except Exception:
                    logger.exception("Map progress callback failed")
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
