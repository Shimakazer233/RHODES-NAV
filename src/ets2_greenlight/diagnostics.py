"""Fault-isolated local diagnostics, rotating file logging, redaction, and one-click report export.

Design principles (v1.3.1-beta):
- Strictly local-only: never uploads or transmits anything over the network.
- Automatic privacy redaction: strips Windows usernames, user home prefixes, hostnames,
  ETS2 profile names, and SteamID64 values from all logs and exported reports.
- Fault isolation: every diagnostic helper catches its own exceptions so logging/report
  errors can NEVER interrupt normal application operation or map building.
- Read-only towards game files: never writes to ETS2 install or Documents directories.
"""

from __future__ import annotations

import ctypes
from datetime import datetime
import json
import locale
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import threading
import traceback
from typing import TYPE_CHECKING, Any
import zipfile

from . import __version__
from .config import PROJECT_ROOT
from .win_shm import is_process_running

if TYPE_CHECKING:
    from .config import AppConfig
    from .engine import CoreEngine
    from .map_builder import DetectedEts2Env, MapBuildStatus


logger = logging.getLogger(__name__)

DIAG_REPORT_SCHEMA_VERSION = "1.0"
APP_LOG_FILENAME = "app.log"
APP_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB per log file
APP_LOG_BACKUP_COUNT = 5
MAX_MAP_FAILURE_REPORTS = 10

_STEAM_ID64_RE = re.compile(r"\b7656119\d{10}\b")
_ETS2_PROFILE_LOG_RE = re.compile(r"(Set profile finished:\s*')([^']+)(')")
_ETS2_PROFILE_PATH_RE = re.compile(r"([\\/]profiles[\\/])([0-9A-Fa-f]{6,}|[^\\/\s\"'<>|]+)", re.IGNORECASE)

# Avoid corrupting common technical/path tokens if a Windows USERNAME happens to match one
_SAFE_TECH_TOKENS = frozenset(
    {
        "app",
        "bin",
        "cfg",
        "com",
        "data",
        "def",
        "dll",
        "dlc",
        "doc",
        "err",
        "ets",
        "exe",
        "hud",
        "int",
        "key",
        "lib",
        "log",
        "map",
        "mod",
        "net",
        "org",
        "ppd",
        "raw",
        "run",
        "scs",
        "sdk",
        "sii",
        "src",
        "str",
        "sui",
        "sys",
        "tmp",
        "txt",
        "url",
        "usd",
        "utf",
        "var",
        "win",
        "zip",
    }
)

_LOGGING_LOCK = threading.Lock()
_ACTIVE_LOG_FILE: Path | None = None
_EXCEPTHOOKS_INSTALLED = False


def get_logs_dir(base_dir: Path | str | None = None) -> Path:
    """Return `<root>/logs` path without modifying filesystem."""
    root = Path(base_dir) if base_dir is not None else PROJECT_ROOT
    return root / "logs"


def get_active_log_file() -> Path | None:
    """Return the currently configured rotating application log path, if any."""
    return _ACTIVE_LOG_FILE


def _collect_sensitive_literals() -> tuple[list[str], list[str], list[str]]:
    """Return `(home_prefixes, usernames, hostnames)` to redact from diagnostic outputs."""
    homes: list[str] = []
    for cand in (
        os.environ.get("USERPROFILE", ""),
        os.environ.get("OneDrive", ""),
        os.environ.get("OneDriveConsumer", ""),
        os.environ.get("OneDriveCommercial", ""),
    ):
        if cand and len(cand) >= 4 and cand not in homes:
            homes.append(cand)
    try:
        hp = str(Path.home())
        if hp and len(hp) >= 4 and hp not in homes:
            homes.append(hp)
    except Exception:
        pass
    # Replace longest prefixes first (e.g. OneDrive inside USERPROFILE before USERPROFILE)
    homes.sort(key=len, reverse=True)

    users: list[str] = []
    for env_key in ("USERNAME", "USER"):
        u = os.environ.get(env_key, "").strip()
        if u and len(u) >= 3 and u.lower() not in _SAFE_TECH_TOKENS and u not in users:
            users.append(u)

    hosts: list[str] = []
    for cand in (os.environ.get("COMPUTERNAME", "").strip(), platform.node().strip()):
        if cand and len(cand) >= 3 and cand.lower() not in _SAFE_TECH_TOKENS and cand not in hosts:
            hosts.append(cand)

    return (homes, users, hosts)


def sanitize_text(text: str, *, extra_redactions: tuple[str, ...] = ()) -> str:
    """Redact personal paths, Windows usernames, hostnames, SteamID64, and ETS2 profile names."""
    if not text:
        return text
    try:
        out = str(text)
        out = re.sub(r"(?i)https://(?:foruda\.)?gitee\.com/[^\s\"'<>]*\?[^\s\"'<>]*", "<GITEE_URL>", out)
        homes, users, hosts = _collect_sensitive_literals()

        # Remove the full home segment even for names containing spaces.
        out = re.sub(r"""(?i)[a-z]:[\\/]+Users[\\/]+[^\\/\r\n"'<>|]+""", "<USER_HOME>", out)
        for home in homes:
            for prefix in (home, home.replace("\\", "/")):
                out = re.sub(re.escape(prefix), "<USER_HOME>", out, flags=re.IGNORECASE)
        out = re.sub(r"""(?:[a-zA-Z]:[\\/]+|\\\\)[^"'<>\r\n|]*""", "<PATH>", out)
        out = _ETS2_PROFILE_LOG_RE.sub(r"\1<PROFILE>\3", out)
        out = _ETS2_PROFILE_PATH_RE.sub(r"\1<PROFILE>", out)
        out = _STEAM_ID64_RE.sub("<STEAM_ID>", out)

        for extra in extra_redactions:
            if extra:
                pattern = re.escape(extra)
                if len(extra) == 1 and extra.isascii():
                    pattern = rf"(?<!\w){pattern}(?!\w)"
                out = re.sub(pattern, "<REDACTED>", out, flags=re.IGNORECASE)

        for user in users:
            out = re.sub(re.escape(user), "<USER>", out, flags=re.IGNORECASE)

        for host in hosts:
            out = re.sub(re.escape(host), "<HOST>", out, flags=re.IGNORECASE)

        return out
    except Exception:
        return "<SANITIZE_ERROR>"


def sanitize_path(path: Path | str | None) -> str:
    """Return a privacy-redacted string representation of a filesystem path."""
    if path is None:
        return ""
    filename = re.split(r"[\\/]", str(path))[-1]
    return sanitize_text(filename) if "." in filename else "<PATH>"


def sanitize_data(obj: Any, *, extra_redactions: tuple[str, ...] = ()) -> Any:
    """Recursively redact sensitive strings inside nested JSON-serializable structures."""
    if isinstance(obj, str):
        return sanitize_text(obj, extra_redactions=extra_redactions)
    if isinstance(obj, Path):
        return sanitize_text(str(obj), extra_redactions=extra_redactions)
    if isinstance(obj, dict):
        return {
            sanitize_text(str(k)): sanitize_data(
                v, extra_redactions=extra_redactions
            )
            for k, v in obj.items()
            if str(k).lower() not in {"active_profile", "profile_name", "username", "hostname", "steam_id"}
        }
    if isinstance(obj, (list, tuple)):
        return [sanitize_data(v, extra_redactions=extra_redactions) for v in obj]
    return obj


class SanitizingFormatter(logging.Formatter):
    """Formatter that preserves full exception tracebacks while redacting personal info."""

    def format(self, record: logging.LogRecord) -> str:
        raw = super().format(record)
        return sanitize_text(raw)


class SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that swallows I/O/lock errors so logging never crashes the app."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except Exception:
            pass

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except Exception:
            pass


def _install_global_excepthooks() -> None:
    """Install fault-safe main-thread and background-thread uncaught exception hooks."""
    global _EXCEPTHOOKS_INSTALLED
    if _EXCEPTHOOKS_INSTALLED:
        return
    _EXCEPTHOOKS_INSTALLED = True

    orig_sys_hook = sys.excepthook

    def _sys_excepthook(exc_type: type[BaseException], exc_val: BaseException, exc_tb: Any) -> None:
        try:
            if not issubclass(exc_type, KeyboardInterrupt):
                logging.getLogger("ets2_greenlight.uncaught").critical(
                    "Uncaught main-thread exception",
                    exc_info=(exc_type, exc_val, exc_tb),
                )
        except Exception:
            pass
        try:
            if orig_sys_hook is not None:
                orig_sys_hook(exc_type, exc_val, exc_tb)
        except Exception:
            pass

    sys.excepthook = _sys_excepthook

    if hasattr(threading, "excepthook"):
        orig_thread_hook = threading.excepthook

        def _thread_excepthook(args: Any) -> None:
            try:
                tname = getattr(getattr(args, "thread", None), "name", "unknown")
                logging.getLogger("ets2_greenlight.uncaught").error(
                    "Uncaught exception in thread %s",
                    tname,
                    exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
                )
            except Exception:
                pass
            try:
                if orig_thread_hook is not None:
                    orig_thread_hook(args)
            except Exception:
                pass

        threading.excepthook = _thread_excepthook


def setup_app_logging(
    *,
    verbose: bool = False,
    log_dir: Path | str | None = None,
    max_bytes: int = APP_LOG_MAX_BYTES,
    backup_count: int = APP_LOG_BACKUP_COUNT,
    install_hooks: bool = True,
) -> Path | None:
    """Configure persistent rotating UTF-8 file logging + optional stderr stream logging.

    Safe to call repeatedly and safe in PyInstaller `console=False` builds where
    `sys.stderr` is None. Never raises even if the log directory is read-only.
    """
    global _ACTIVE_LOG_FILE
    level = logging.DEBUG if verbose else logging.INFO
    fmt = SanitizingFormatter(
        fmt="%(asctime)s.%(msecs)03d [%(levelname)s] [%(threadName)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    with _LOGGING_LOCK:
        root_logger = logging.getLogger()
        root_logger.setLevel(level)

        # Remove previously managed handlers to keep setup idempotent
        for h in list(root_logger.handlers):
            if getattr(h, "_rhodes_managed", False):
                try:
                    root_logger.removeHandler(h)
                    h.close()
                except Exception:
                    pass

        attached_file: Path | None = None
        target_dir = Path(log_dir) if log_dir is not None else get_logs_dir()
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            log_path = target_dir / APP_LOG_FILENAME
            fh = SafeRotatingFileHandler(
                str(log_path),
                maxBytes=max(1024, int(max_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding="utf-8",
                errors="replace",
            )
            fh.setLevel(level)
            fh.setFormatter(fmt)
            setattr(fh, "_rhodes_managed", True)
            root_logger.addHandler(fh)
            attached_file = log_path
            _ACTIVE_LOG_FILE = log_path
        except Exception:
            attached_file = None

        stream = sys.stderr if sys.stderr is not None else None
        if stream is not None:
            try:
                sh = logging.StreamHandler(stream)
                sh.setLevel(level)
                sh.setFormatter(fmt)
                setattr(sh, "_rhodes_managed", True)
                root_logger.addHandler(sh)
            except Exception:
                pass

        if not root_logger.handlers:
            nh = logging.NullHandler()
            setattr(nh, "_rhodes_managed", True)
            root_logger.addHandler(nh)

        if install_hooks:
            try:
                _install_global_excepthooks()
            except Exception:
                pass

    return attached_file


def _probe_directory_permissions(path: Path | None, *, test_write: bool) -> dict[str, Any]:
    """Inspect existence, encoding traits, read/write permissions, and free disk space."""
    if path is None:
        return {"configured": False, "exists": False}

    raw_s = str(path)
    info: dict[str, Any] = {
        "configured": True,
        "path_redacted": sanitize_path(path),
        "drive": path.drive if hasattr(path, "drive") else "",
        "path_length": len(raw_s),
        "contains_non_ascii": any(ord(c) > 127 for c in raw_s),
        "exists": False,
        "is_dir": False,
        "os_access_read": False,
        "os_access_write": False,
        "can_list": False,
        "can_write_probe": None if not test_write else False,
        "probe_error": "",
        "disk_free_mb": None,
    }
    try:
        info["exists"] = path.exists()
        info["is_dir"] = path.is_dir()
    except Exception as exc:
        info["probe_error"] = sanitize_text(f"stat:{type(exc).__name__}:{exc}")
        return info

    if not info["exists"]:
        # Still inspect nearest existing parent for disk space / writability clues
        try:
            parent = path.parent
            while parent != parent.parent and not parent.exists():
                parent = parent.parent
            if parent.exists():
                info["parent_exists"] = True
                info["parent_os_access_write"] = os.access(parent, os.W_OK)
                du = shutil.disk_usage(parent)
                info["disk_free_mb"] = round(du.free / (1024 * 1024), 1)
        except Exception:
            pass
        return info

    try:
        info["os_access_read"] = bool(os.access(path, os.R_OK))
        info["os_access_write"] = bool(os.access(path, os.W_OK))
    except Exception:
        pass

    try:
        du = shutil.disk_usage(path)
        info["disk_free_mb"] = round(du.free / (1024 * 1024), 1)
    except Exception:
        pass

    if info["is_dir"]:
        try:
            with os.scandir(path) as it:
                next(it, None)
            info["can_list"] = True
        except Exception as exc:
            info["can_list"] = False
            info["probe_error"] = sanitize_text(f"list:{type(exc).__name__}:{exc}")

        if test_write:
            probe_file = path / f".rhodes_perm_probe_{os.getpid()}_{threading.get_ident()}.tmp"
            try:
                probe_file.write_bytes(b"ok")
                probe_file.unlink()
                info["can_write_probe"] = True
            except Exception as exc:
                info["can_write_probe"] = False
                info["probe_error"] = sanitize_text(f"write:{type(exc).__name__}:{exc}")
                try:
                    if probe_file.exists():
                        probe_file.unlink()
                except Exception:
                    pass
    return info


def _probe_file_status(path: Path | None) -> dict[str, Any]:
    """Read-only inspection of a single target file (e.g. SQLite DB or .tmp)."""
    if path is None:
        return {"exists": False}
    raw_s = str(path)
    out: dict[str, Any] = {
        "path_redacted": sanitize_path(path),
        "path_length": len(raw_s),
        "contains_non_ascii": any(ord(c) > 127 for c in raw_s),
        "exists": False,
        "size_bytes": None,
        "os_access_read": False,
        "os_access_write": False,
    }
    try:
        if path.exists():
            out["exists"] = True
            out["size_bytes"] = int(path.stat().st_size)
            out["os_access_read"] = bool(os.access(path, os.R_OK))
            out["os_access_write"] = bool(os.access(path, os.W_OK))
    except Exception as exc:
        out["error"] = sanitize_text(f"{type(exc).__name__}:{exc}")
    return out


def _collect_windows_locale_and_codepages() -> dict[str, Any]:
    """Query Windows UI languages and ANSI/OEM codepages via kernel32 (non-Windows safe)."""
    info: dict[str, Any] = {}
    if sys.platform != "win32":
        return info
    try:
        k32 = ctypes.windll.kernel32
        user_lcid = int(k32.GetUserDefaultUILanguage())
        sys_lcid = int(k32.GetSystemDefaultUILanguage())
        acp = int(k32.GetACP())
        oemcp = int(k32.GetOEMCP())
        info = {
            "user_ui_lcid_hex": f"0x{user_lcid:04x}",
            "user_ui_locale": locale.windows_locale.get(user_lcid, ""),
            "system_ui_lcid_hex": f"0x{sys_lcid:04x}",
            "system_ui_locale": locale.windows_locale.get(sys_lcid, ""),
            "ansi_code_page": acp,
            "oem_code_page": oemcp,
        }
    except Exception as exc:
        info["win32_locale_error"] = sanitize_text(f"{type(exc).__name__}:{exc}")

    try:
        info["is_admin"] = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        info["is_admin"] = None
    return info


def collect_environment_diagnostics(
    *,
    app_root: Path | None = None,
    db_path: Path | None = None,
    log_dir: Path | None = None,
    game_dir: Path | None = None,
    docs_dir: Path | None = None,
) -> dict[str, Any]:
    """Collect OS, system language, encodings, directory permissions, and runtime environment."""
    root = app_root or PROJECT_ROOT
    logs_d = log_dir or (root / "logs")
    data_d = db_path.parent if db_path is not None else (root / "data")
    cfg_d = root / "config"

    loc_tuple: list[str | None] = [None, None]
    try:
        lt = locale.getlocale()
        loc_tuple = [lt[0], lt[1]]
    except Exception:
        pass

    pref_enc = ""
    try:
        pref_enc = locale.getpreferredencoding(False)
    except Exception:
        pass

    loc_enc = ""
    try:
        loc_enc = locale.getencoding() if hasattr(locale, "getencoding") else pref_enc
    except Exception:
        pass

    ets2_running: bool | None = None
    try:
        ets2_running = is_process_running("eurotrucks2.exe")
    except Exception:
        pass

    game_dir_meta = _probe_directory_permissions(game_dir, test_write=False)
    if game_dir is not None and game_dir_meta.get("exists"):
        try:
            game_dir_meta["has_base_scs"] = (game_dir / "base.scs").exists()
            game_dir_meta["has_base_map_scs"] = (game_dir / "base_map.scs").exists()
            game_dir_meta["has_def_scs"] = (game_dir / "def.scs").exists()
            game_dir_meta["dlc_scs_count"] = len(list(game_dir.glob("dlc_*.scs")))
        except Exception:
            pass

    docs_dir_meta = _probe_directory_permissions(docs_dir, test_write=False)
    if docs_dir is not None and docs_dir_meta.get("exists"):
        try:
            docs_dir_meta["has_game_log"] = (docs_dir / "game.log.txt").exists()
            docs_dir_meta["has_mod_dir"] = (docs_dir / "mod").is_dir()
        except Exception:
            pass

    tmp_db_path = db_path.with_suffix(db_path.suffix + ".tmp") if db_path is not None else None

    result: dict[str, Any] = {
        "app": {
            "version": __version__,
            "frozen": bool(getattr(sys, "frozen", False)),
            "python_version": sys.version.split()[0],
            "is_64bit": sys.maxsize > 2**32,
            "executable_name": Path(sys.executable).name,
            "cwd_redacted": sanitize_path(os.getcwd()),
            "ets2_process_running": ets2_running,
        },
        "os": {
            "platform": platform.platform(),
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            **_collect_windows_locale_and_codepages(),
        },
        "locale_and_encoding": {
            "system_locale": loc_tuple,
            "preferred_encoding": pref_enc,
            "locale_encoding": loc_enc,
            "filesystem_encoding": sys.getfilesystemencoding(),
            "filesystem_encode_errors": sys.getfilesystemencodeerrors(),
            "default_encoding": sys.getdefaultencoding(),
            "utf8_mode": bool(getattr(sys.flags, "utf8_mode", 0)),
            "stdout_is_none": sys.stdout is None,
            "stderr_is_none": sys.stderr is None,
            "stdout_encoding": getattr(sys.stdout, "encoding", None) if sys.stdout is not None else None,
            "stderr_encoding": getattr(sys.stderr, "encoding", None) if sys.stderr is not None else None,
        },
        "permissions": {
            "app_root": _probe_directory_permissions(root, test_write=True),
            "data_dir": _probe_directory_permissions(data_d, test_write=True),
            "logs_dir": _probe_directory_permissions(logs_d, test_write=True),
            "config_dir": _probe_directory_permissions(cfg_d, test_write=True),
            "game_dir": game_dir_meta,
            "docs_dir": docs_dir_meta,
            "target_db": _probe_file_status(db_path),
            "temp_db": _probe_file_status(tmp_db_path),
        },
    }
    return sanitize_data(result)


def _classify_archive_source(archive_path: Path, env: DetectedEts2Env | None) -> str:
    """Classify an archive path into base / dlc / local_mod / workshop_mod / unknown."""
    try:
        name_low = archive_path.name.lower()
        if env is not None and env.game_dir is not None:
            try:
                if archive_path.parent.resolve() == env.game_dir.resolve():
                    if name_low.startswith("dlc_"):
                        return "dlc"
                    return "base"
            except Exception:
                pass
        parts_low = [p.lower() for p in archive_path.parts]
        if "workshop" in parts_low and "227300" in parts_low:
            return "workshop_mod"
        if "mod" in parts_low:
            return "local_mod"
        if name_low.startswith("dlc_"):
            return "dlc"
        if name_low in ("base.scs", "base_share.scs", "base_map.scs", "def.scs"):
            return "base"
    except Exception:
        pass
    return "unknown"


def _prune_old_failure_reports(log_dir: Path, *, max_keep: int = MAX_MAP_FAILURE_REPORTS) -> None:
    """Keep only the newest N timestamped map build failure reports."""
    try:
        reports = sorted(
            log_dir.glob("map_build_failure_2*.json"),
            key=lambda p: p.stat().st_mtime,
        )
        while len(reports) > max_keep:
            oldest = reports.pop(0)
            try:
                oldest.unlink()
            except OSError:
                break
    except Exception:
        pass


def write_map_build_failure_report(
    *,
    stage: str,
    stage_code: str,
    error_type: str,
    error_message: str,
    traceback_text: str,
    detected: DetectedEts2Env | None,
    db_path: Path,
    map_module: str = "europe",
    elapsed_sec: float = 0.0,
    done_units: int = 0,
    total_units: int = 0,
    current_sector: str = "",
    missing_sectors: list[str] | None = None,
    active_fs: Any | None = None,
    log_dir: Path | str | None = None,
    app_root: Path | None = None,
) -> Path | None:
    """Write a sanitized specialized diagnostic report on map index build failure.

    Guaranteed fault-isolated: returns None on any I/O error without raising.
    """
    try:
        target_log_dir = Path(log_dir) if log_dir is not None else get_logs_dir(app_root)
        target_log_dir.mkdir(parents=True, exist_ok=True)

        extra_redactions: tuple[str, ...] = ()
        if detected is not None and detected.active_profile:
            extra_redactions = (detected.active_profile,)

        # Build archive inventory (names, kinds, sizes, sources only — no personal paths)
        archive_meta_by_name: dict[str, dict[str, Any]] = {}
        configured_archives: list[dict[str, Any]] = []
        if detected is not None:
            for ap in detected.archives:
                size_b: int | None = None
                try:
                    size_b = int(ap.stat().st_size) if ap.exists() else None
                except Exception:
                    size_b = None
                item = {
                    "name": ap.name,
                    "path_redacted": sanitize_path(ap),
                    "source": _classify_archive_source(ap, detected),
                    "size_bytes": size_b,
                    "exists": bool(ap.exists()),
                }
                configured_archives.append(item)
                archive_meta_by_name[ap.name] = item

        mounted_archives: list[dict[str, Any]] = []
        failed_open_archives: list[dict[str, Any]] = []
        encrypted_archives_detected: list[dict[str, Any]] = []
        archive_issues: list[dict[str, Any]] = []
        last_op = ""
        last_arc_name = ""
        last_arc_path = ""
        last_mod_name = ""
        last_arc_kind = ""
        last_inner_path = ""
        if active_fs is not None:
            raw_mounted = getattr(active_fs, "mounted_archives_meta", None)
            if raw_mounted:
                for m_item in raw_mounted:
                    if isinstance(m_item, dict):
                        aname = str(m_item.get("archive_name", ""))
                        meta = archive_meta_by_name.get(aname, {})
                        mounted_archives.append(
                            {
                                "mod_name": m_item.get("mod_name", aname),
                                "name": aname,
                                "path_redacted": sanitize_path(m_item.get("archive_path", "")),
                                "kind": m_item.get("archive_kind", "unknown"),
                                "source": meta.get("source", "unknown"),
                                "size_bytes": meta.get("size_bytes"),
                                "encrypted_entry_count": int(m_item.get("encrypted_entry_count", 0) or 0),
                            }
                        )
            else:
                for arc in getattr(active_fs, "archives", []) or []:
                    ap = getattr(arc, "path", None)
                    aname = getattr(ap, "name", "")
                    meta = archive_meta_by_name.get(aname, {})
                    mounted_archives.append(
                        {
                            "name": aname,
                            "path_redacted": sanitize_path(ap),
                            "kind": getattr(arc, "kind", "unknown"),
                            "source": meta.get("source", "unknown"),
                            "size_bytes": meta.get("size_bytes"),
                            "encrypted_entry_count": int(getattr(arc, "encrypted_entry_count", 0) or 0),
                        }
                    )
            for fname, ferr in getattr(active_fs, "failed_archives", []) or []:
                failed_open_archives.append({"name": str(fname), "error": str(ferr)})
            for enc_item in getattr(active_fs, "encrypted_archives_detected", []) or []:
                if isinstance(enc_item, dict):
                    encrypted_archives_detected.append(
                        {
                            "mod_name": enc_item.get("mod_name", ""),
                            "archive_name": enc_item.get("archive_name", ""),
                            "archive_path_redacted": sanitize_path(enc_item.get("archive_path", "")),
                            "archive_kind": enc_item.get("archive_kind", "unknown"),
                            "encrypted_entry_count": int(enc_item.get("encrypted_entry_count", 0) or 0),
                        }
                    )
            for iss in getattr(active_fs, "issues", []) or []:
                archive_issues.append(
                    {
                        "mod_name": getattr(iss, "mod_name", ""),
                        "archive_name": getattr(iss, "archive_name", ""),
                        "archive_path_redacted": sanitize_path(getattr(iss, "archive_path", "")),
                        "archive_kind": getattr(iss, "archive_kind", "unknown"),
                        "operation": getattr(iss, "operation", ""),
                        "inner_path": getattr(iss, "inner_path", ""),
                        "error_type": getattr(iss, "error_type", ""),
                        "error_message": getattr(iss, "error_message", ""),
                        "is_encrypted": bool(getattr(iss, "is_encrypted", False)),
                        "topology_critical": bool(getattr(iss, "topology_critical", False)),
                        "lower_priority_readable_exists": bool(getattr(iss, "lower_priority_readable_exists", False)),
                        "lower_priority_archive": getattr(iss, "lower_priority_archive", ""),
                        "fallback_safe": bool(getattr(iss, "fallback_safe", False)),
                        "fallback_used": bool(getattr(iss, "fallback_used", False)),
                        "topology_impact": getattr(iss, "topology_impact", "none"),
                    }
                )
            last_op = str(getattr(active_fs, "last_operation", "") or "")
            last_arc_name = str(getattr(active_fs, "last_accessed_archive", "") or "")
            last_arc_path = str(getattr(active_fs, "last_accessed_archive_path", "") or "")
            last_mod_name = str(getattr(active_fs, "last_accessed_mod_name", "") or "")
            last_arc_kind = str(getattr(active_fs, "last_accessed_archive_kind", "") or "")
            last_inner_path = str(getattr(active_fs, "last_accessed_path", "") or "")

        suspected_meta = archive_meta_by_name.get(last_arc_name, {}) if last_arc_name else {}
        topology_risk_issue = next(
            (i for i in reversed(archive_issues) if i.get("topology_impact") == "topology_risk"),
            None,
        )
        suspected_archive: dict[str, Any] = {
            "mod_name": (
                topology_risk_issue.get("mod_name")
                if topology_risk_issue
                else (last_mod_name or last_arc_name or None)
            ),
            "archive_name": (
                topology_risk_issue.get("archive_name")
                if topology_risk_issue
                else (last_arc_name or None)
            ),
            "archive_path_redacted": (
                topology_risk_issue.get("archive_path_redacted")
                if topology_risk_issue
                else (sanitize_path(last_arc_path) if last_arc_path else None)
            ),
            "archive_kind": (
                topology_risk_issue.get("archive_kind")
                if topology_risk_issue
                else (last_arc_kind or None)
            ),
            "archive_source": suspected_meta.get("source") if last_arc_name else None,
            "archive_size_bytes": suspected_meta.get("size_bytes") if last_arc_name else None,
            "operation": (
                topology_risk_issue.get("operation")
                if topology_risk_issue
                else (last_op or stage_code)
            ),
            "inner_path": (
                topology_risk_issue.get("inner_path")
                if topology_risk_issue
                else (last_inner_path or None)
            ),
            "current_sector": current_sector or None,
            "is_encrypted": bool(topology_risk_issue.get("is_encrypted")) if topology_risk_issue else False,
            "lower_priority_readable_exists": (
                bool(topology_risk_issue.get("lower_priority_readable_exists"))
                if topology_risk_issue
                else False
            ),
            "lower_priority_archive": (
                topology_risk_issue.get("lower_priority_archive") or None
                if topology_risk_issue
                else None
            ),
            "fallback_safe": bool(topology_risk_issue.get("fallback_safe")) if topology_risk_issue else None,
        }

        ms_list = list(missing_sectors or [])
        pct = round(min(100.0, 100.0 * done_units / total_units), 1) if total_units > 0 else 0.0

        env_diag = collect_environment_diagnostics(
            app_root=app_root,
            db_path=db_path,
            log_dir=target_log_dir,
            game_dir=detected.game_dir if detected is not None else None,
            docs_dir=detected.docs_dir if detected is not None else None,
        )

        payload: dict[str, Any] = {
            "report_schema_version": DIAG_REPORT_SCHEMA_VERSION,
            "report_kind": "map_build_failure",
            "generated_at_local": datetime.now().isoformat(timespec="seconds"),
            "app_version": __version__,
            "failure": {
                "state": "failed",
                "stage": stage,
                "stage_code": stage_code,
                "error_type": error_type,
                "error_message": error_message,
                "traceback": traceback_text,
                "elapsed_sec": round(float(elapsed_sec), 3),
                "done_units": int(done_units),
                "total_units": int(total_units),
                "progress_pct": pct,
            },
            "suspected_archive": suspected_archive,
            "archives_context": {
                "map_module": map_module,
                "game_version": detected.game_version if detected is not None else "",
                "has_active_profile": bool(detected.active_profile) if detected is not None else False,
                "active_profile_non_ascii": (
                    any(ord(c) > 127 for c in detected.active_profile)
                    if (detected is not None and detected.active_profile)
                    else False
                ),
                "map_fingerprint": detected.map_fingerprint if detected is not None else "",
                "configured_archives_count": len(configured_archives),
                "configured_archives": configured_archives,
                "mounted_archives_count": len(mounted_archives),
                "mounted_archives": mounted_archives,
                "failed_open_archives_count": len(failed_open_archives),
                "failed_open_archives": failed_open_archives,
                "encrypted_archives_detected_count": len(encrypted_archives_detected),
                "encrypted_archives_detected": encrypted_archives_detected,
                "archive_issues_count": len(archive_issues),
                "archive_issues": archive_issues[:100],
                "active_mods": list(detected.active_mods) if detected is not None else [],
                "env_notes": list(detected.notes) if detected is not None else [],
                "ignored_mods": detected.ignored_mods if detected else [],
                "mod_issues": detected.mod_issues if detected else [],
                "missing_sectors_count": len(ms_list),
                "missing_sectors_sample": ms_list[:30],
            },
            "environment": env_diag,
        }

        sanitized = sanitize_data(payload, extra_redactions=extra_redactions)
        serialized = json.dumps(sanitized, ensure_ascii=False, indent=2)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        ts_path = target_log_dir / f"map_build_failure_{stamp}.json"
        latest_path = target_log_dir / "map_build_failure_latest.json"
        ts_path.write_text(serialized, encoding="utf-8")
        latest_path.write_text(serialized, encoding="utf-8")
        _prune_old_failure_reports(target_log_dir)
        return latest_path
    except Exception:
        return None


def _extract_sanitized_game_log_excerpt(docs_dir: Path | None, *, extra_redactions: tuple[str, ...] = ()) -> str | None:
    """Extract only version/mount/mod/error lines from ETS2 game.log.txt, fully redacted."""
    if docs_dir is None:
        return None
    glog = docs_dir / "game.log.txt"
    try:
        if not glog.exists() or not glog.is_file():
            return None
        raw = glog.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None

    lines = raw.splitlines()
    picked: list[str] = []
    picked.append("--- [Filtered mount / mod / map / error lines] ---")
    keywords = (
        "Set profile finished:",
        "User path",
        "[mods]",
        "[fs]",
        "[zipfs]",
        "[hashfs]",
        "<ERROR>",
        "<WARNING>",
        "Euro Truck Simulator 2 init ver.",
        "Mounting extra package",
        "map/",
    )
    for ln in lines:
        if any(k in ln for k in keywords):
            picked.append(ln)
        if len(picked) >= 260:
            picked.append("... (truncated)")
            break
    text = sanitize_text("\n".join(picked), extra_redactions=extra_redactions)
    if len(text.encode("utf-8")) > 48 * 1024:
        text = text[:32000] + "\n... (truncated)\n"
    return text


def _read_text_tail_sanitized(
    path: Path,
    *,
    max_bytes: int = 512 * 1024,
    extra_redactions: tuple[str, ...] = (),
) -> str | None:
    """Read up to the last `max_bytes` of a UTF-8 log file and sanitize it."""
    try:
        if not path.exists() or not path.is_file():
            return None
        sz = path.stat().st_size
        with path.open("rb") as fh:
            if sz > max_bytes:
                fh.seek(sz - max_bytes)
                raw = b"... (earlier log lines omitted)\n" + fh.read()
            else:
                raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
        if path.suffix == ".json":
            data = json.loads(text)
            return json.dumps(sanitize_data(data, extra_redactions=extra_redactions), ensure_ascii=False, indent=2)
        return sanitize_text(text, extra_redactions=extra_redactions)
    except Exception:
        return None


def default_diagnostic_export_filename() -> str:
    """Return a clean default filename for an exported diagnostic ZIP bundle."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"RHODES_NAV_diag_v{__version__}_{stamp}.zip"


def _public_index_fields(values: dict[str, Any]) -> dict[str, Any]:
    counts = {
        "node_count", "road_count", "prefab_count", "traffic_light_prefab_count",
        "speed_sign_count", "sector_count", "sectors_built_count", "untrusted_sector_count",
        "sectors_built", "sectors_untrusted", "sectors_total_discovered", "prefabs_timing_untrusted",
        "prefabs_topo_untrusted", "roads_untrusted", "encrypted_archives_count",
    }
    return {k: int(v) for k, v in values.items() if k in counts and re.fullmatch(r"[0-9]{1,12}", str(v))}


def export_diagnostics_bundle(
    output_path: Path | str | None = None,
    *,
    cfg: AppConfig | None = None,
    engine: CoreEngine | None = None,
    app_root: Path | None = None,
    log_dir: Path | str | None = None,
) -> tuple[bool, Path | None, str]:
    """Export a strictly local, privacy-redacted diagnostic ZIP bundle.

    Returns `(ok, zip_path, message_zh)`. Never raises.
    """
    try:
        root = Path(app_root) if app_root is not None else PROJECT_ROOT
        logs_d = Path(log_dir) if log_dir is not None else get_logs_dir(root)

        if output_path is None:
            out_dir = logs_d / "diagnostics"
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / default_diagnostic_export_filename()
        else:
            dst = Path(output_path)
            dst.parent.mkdir(parents=True, exist_ok=True)

        # Resolve config & environment safely without mutating runtime state
        eff_cfg = cfg or (engine.cfg if engine is not None else None)
        if eff_cfg is None:
            from .config import DEFAULT_CONFIG_PATH, AppConfig as _AppConfig

            eff_cfg = _AppConfig.load(root / "config" / DEFAULT_CONFIG_PATH.name)

        from .map_builder import detect_ets2_environment
        from .map_index import MapIndex
        from .plugin_ops import inspect_plugins

        detected = None
        if engine is not None and engine.detected_env is not None:
            detected = engine.detected_env
        else:
            try:
                detected = detect_ets2_environment(
                    game_dir_override=eff_cfg.ets2_game_dir,
                    docs_dir_override=eff_cfg.ets2_docs_dir,
                    approved_mod_environment=eff_cfg.approved_mod_environment,
                )
            except Exception as exc:
                logger.warning("Diagnostics env detection error: %s", exc)

        extra_redactions: tuple[str, ...] = ()
        if detected is not None and detected.active_profile:
            extra_redactions = (detected.active_profile,)

        db_path = eff_cfg.resolve_path(eff_cfg.map_index_path)

        env_diag = collect_environment_diagnostics(
            app_root=root,
            db_path=db_path,
            log_dir=logs_d,
            game_dir=detected.game_dir if detected is not None else None,
            docs_dir=detected.docs_dir if detected is not None else None,
        )

        # Plugin status (read-only)
        plugin_summary: dict[str, Any] = {}
        try:
            pinfo = inspect_plugins(
                detected.game_dir if detected is not None else None,
                game_version=detected.game_version if detected is not None else "",
            )
            plugin_summary = {
                "is_ready": pinfo.is_ready,
                "game_running": pinfo.game_running,
                "staged_version": pinfo.staged_version,
                "version_matched": pinfo.version_matched,
                "installed": list(pinfo.installed),
                "missing": list(pinfo.missing),
                "hash_conflicts": list(pinfo.hash_conflicts),
                "third_party_dlls": list(pinfo.third_party_dlls),
                "summary_zh": pinfo.summary_zh,
            }
        except Exception as exc:
            plugin_summary = {"error": f"{type(exc).__name__}:{exc}"}

        # Map index status (read-only)
        map_idx_summary: dict[str, Any] = {}
        map_builder_summary: dict[str, Any] = {}
        degradation_summary: dict[str, Any] = {}
        if engine is not None:
            idx = engine.map_index
            map_idx_summary = {
                "is_loaded": idx.is_loaded,
                "load_error": idx.load_error,
                "index_version_tag": idx.index_version_tag,
                "index_mode": idx.index_mode,
                "unknown_override_risk": idx.unknown_override_risk,
                "speed_sign_integrity": idx.speed_sign_integrity,
                "isolated_sector_count": len(idx.untrusted_sectors),
                "integrity_summary": _public_index_fields(idx.integrity_summary) if idx.is_loaded else {},
                "has_speed_signs": idx.has_speed_signs,
                "meta": _public_index_fields(idx.meta) if idx.is_loaded else {},
            }
            st = engine.map_builder.status
            map_builder_summary = {
                "state": st.state,
                "task_id": st.task_id,
                "stage": st.stage,
                "progress_pct": st.progress_pct,
                "error": st.error,
                "index_mode": st.index_mode,
                "unknown_override_risk": st.unknown_override_risk,
                "speed_sign_integrity": st.speed_sign_integrity,
                "build_sec": st.build_sec,
                "db_size_bytes": st.db_size_bytes,
                "node_count": st.node_count,
                "road_count": st.road_count,
                "prefab_count": st.prefab_count,
                "traffic_light_prefab_count": st.traffic_light_prefab_count,
                "untrusted_prefab_count": st.untrusted_prefab_count,
                "untrusted_road_count": st.untrusted_road_count,
                "missing_sectors_count": len(st.missing_sectors),
                "missing_sectors_sample": list(st.missing_sectors[:20]),
                "failure_report_path": sanitize_path(st.failure_report_path),
            }
            fr_latest = engine.latest_frame
            if fr_latest is not None and fr_latest.degradation is not None:
                degradation_summary = fr_latest.degradation.to_dict()
            elif hasattr(engine, "degradation_arbiter") and engine.degradation_arbiter is not None:
                degradation_summary = engine.degradation_arbiter.latest_snapshot.to_dict()
        else:
            if eff_cfg.map_compat_mode:
                map_idx_summary = {
                    "is_loaded": False,
                    "load_error": "compat_mode_pure_sdk",
                    "index_version_tag": "compat_mode_pure_sdk",
                    "index_mode": "compat_mode_pure_sdk",
                    "unknown_override_risk": "none",
                    "isolated_sector_count": 0,
                    "has_speed_signs": False,
                    "preserved_db_exists": bool(db_path.exists()),
                    "meta": {},
                }
            else:
                try:
                    idx = MapIndex.load_runtime(db_path, detected)
                    map_idx_summary = {
                        "is_loaded": idx.is_loaded,
                        "load_error": idx.load_error,
                        "index_version_tag": idx.index_version_tag,
                        "index_mode": idx.index_mode,
                        "unknown_override_risk": idx.unknown_override_risk,
                        "speed_sign_integrity": idx.speed_sign_integrity,
                        "isolated_sector_count": len(idx.untrusted_sectors),
                        "integrity_summary": _public_index_fields(idx.integrity_summary) if idx.is_loaded else {},
                        "has_speed_signs": idx.has_speed_signs,
                        "meta": _public_index_fields(idx.meta) if idx.is_loaded else {},
                    }
                    idx.close()
                except Exception as exc:
                    map_idx_summary = {"error": f"{type(exc).__name__}:{exc}"}

        # Archives inventory (names & sizes only)
        ets2_env_summary: dict[str, Any] = {}
        if detected is not None:
            arc_list = []
            for ap in detected.archives:
                sz = None
                try:
                    sz = int(ap.stat().st_size) if ap.exists() else None
                except Exception:
                    pass
                arc_list.append(
                    {
                        "name": ap.name,
                        "path_redacted": sanitize_path(ap),
                        "source": _classify_archive_source(ap, detected),
                        "size_bytes": sz,
                    }
                )
            ets2_env_summary = {
                "game_version": detected.game_version,
                "has_active_profile": bool(detected.active_profile),
                "active_profile_non_ascii": (
                    any(ord(c) > 127 for c in detected.active_profile) if detected.active_profile else False
                ),
                "map_fingerprint": detected.map_fingerprint,
                "archives_count": len(arc_list),
                "archives": arc_list,
                "active_mods": list(detected.active_mods),
                "notes": list(detected.notes),
                "errors": list(detected.errors),
                "mod_issues": detected.mod_issues,
                "ignored_mods": detected.ignored_mods,
                "needs_mod_review": detected.needs_review,
            }

        cfg_dict = eff_cfg.to_dict() if hasattr(eff_cfg, "to_dict") else {}
        cfg_dict = {k: v for k, v in cfg_dict.items() if isinstance(v, (bool, int, float))}
        eff_mode = eff_cfg.effective_map_runtime_mode if hasattr(eff_cfg, "effective_map_runtime_mode") else (
            "pure_sdk" if eff_cfg.map_compat_mode else "standard"
        )
        legacy_rt_mode = {
            "pure_sdk": "compat_pure_sdk",
            "smart_compat": "smart_compat_experimental",
            "standard": "normal_map_index",
        }.get(eff_mode, "normal_map_index")
        summary_payload = sanitize_data(
            {
                "report_schema_version": DIAG_REPORT_SCHEMA_VERSION,
                "report_kind": "diagnostics_bundle",
                "generated_at_local": datetime.now().isoformat(timespec="seconds"),
                "app_version": __version__,
                "runtime_mode": legacy_rt_mode,
                "map_runtime_mode": eff_mode,
                "cross_file_policy": getattr(eff_cfg, "cross_file_policy", "conservative"),
                "session_id": getattr(engine, "session_id", ""),
                "environment": env_diag,
                "ets2_env": ets2_env_summary,
                "plugins": plugin_summary,
                "map_index": map_idx_summary,
                "map_builder": map_builder_summary,
                "runtime_degradation": degradation_summary,
                "config_sanitized": cfg_dict,
            },
            extra_redactions=extra_redactions,
        )

        readme_txt = (
            f"RHODES NAV v{__version__} 本地故障诊断包\n"
            f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            "【隐私说明】\n"
            "- 本诊断包完全在您的本机生成，软件绝不会自动联网上传任何数据。\n"
            "- 已自动脱敏 Windows 用户名、个人用户目录、计算机名、SteamID 及 ETS2 存档档案名。\n"
            "- 不包含任何游戏地图原文件、不采集屏幕画面、不包含您的自定义录音文件。\n\n"
            "【包含内容】\n"
            "- diagnostics_summary.json : 系统语言/编码、目录权限、游戏环境、插件与地图索引状态\n"
            "- logs/app.log*            : 软件持久化运行日志与异常堆栈\n"
            "- logs/map_build_failure_* : 地图索引构建失败专项报告（如曾发生失败）\n"
            "- logs/startup_error.log   : 启动崩溃日志（如曾发生）\n"
            "- ets2_game_log_excerpt.txt: ETS2 game.log.txt 的版本/挂载/Mod 脱敏节选（如有）\n"
        )

        # Flush managed file handlers before snapshotting logs
        try:
            for h in logging.getLogger().handlers:
                if getattr(h, "_rhodes_managed", False):
                    h.flush()
        except Exception:
            pass

        tmp_zip = dst.with_suffix(dst.suffix + ".tmp")
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("README_诊断包说明.txt", readme_txt)
            zf.writestr(
                "diagnostics_summary.json",
                json.dumps(summary_payload, ensure_ascii=False, indent=2),
            )

            # Include rotating app logs (re-sanitized)
            if logs_d.exists():
                log_candidates = [logs_d / APP_LOG_FILENAME] + [
                    logs_d / f"{APP_LOG_FILENAME}.{i}" for i in range(1, APP_LOG_BACKUP_COUNT + 1)
                ]
                for lp in log_candidates:
                    content = _read_text_tail_sanitized(lp, extra_redactions=extra_redactions)
                    if content is not None:
                        zf.writestr(f"logs/{lp.name}", content)

                # Include startup_error.log if present
                startup_err = logs_d / "startup_error.log"
                se_content = _read_text_tail_sanitized(startup_err, extra_redactions=extra_redactions)
                if se_content is not None:
                    zf.writestr("logs/startup_error.log", se_content)

                # Include latest + up to 5 recent map build failure reports
                latest_mf = logs_d / "map_build_failure_latest.json"
                if latest_mf.exists():
                    c = _read_text_tail_sanitized(latest_mf, max_bytes=1024 * 1024, extra_redactions=extra_redactions)
                    if c is not None:
                        zf.writestr("logs/map_build_failure_latest.json", c)
                recent_mfs = sorted(
                    logs_d.glob("map_build_failure_2*.json"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )[:5]
                for mf in recent_mfs:
                    c = _read_text_tail_sanitized(mf, max_bytes=1024 * 1024, extra_redactions=extra_redactions)
                    if c is not None:
                        zf.writestr(f"logs/{mf.name}", c)

            # Include sanitized excerpt of ETS2 game.log.txt (read-only)
            excerpt = _extract_sanitized_game_log_excerpt(
                detected.docs_dir if detected is not None else None,
                extra_redactions=extra_redactions,
            )
            if excerpt:
                zf.writestr("ets2_game_log_excerpt.txt", excerpt)

        os.replace(tmp_zip, dst)
        return (True, dst, f"诊断报告已导出至：{dst}")
    except Exception as exc:
        try:
            if output_path is not None:
                t = Path(output_path).with_suffix(Path(output_path).suffix + ".tmp")
                if t.exists():
                    t.unlink()
        except Exception:
            pass
        return (False, None, f"导出诊断报告失败：{type(exc).__name__}: {sanitize_text(str(exc))}")


def prompt_export_diagnostics_ui(
    parent: Any,
    *,
    engine: CoreEngine | None = None,
    cfg: AppConfig | None = None,
    on_status_msg: Any | None = None,
) -> Path | None:
    """Interactive one-click Save dialog for exporting a sanitized local diagnostic ZIP.

    Completely fault-isolated: catches any Tk/OS/export exception so it never crashes the UI.
    """
    try:
        import subprocess
        from tkinter import filedialog, messagebox

        desktop = Path.home() / "Desktop"
        init_dir = desktop if desktop.exists() else get_logs_dir()
        try:
            init_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

        dst = filedialog.asksaveasfilename(
            parent=parent,
            title="导出本地故障诊断报告（已自动脱敏）",
            defaultextension=".zip",
            initialdir=str(init_dir),
            initialfile=default_diagnostic_export_filename(),
            filetypes=[("诊断报告压缩包 (*.zip)", "*.zip")],
        )
        if not dst:
            return None

        ok, zip_path, msg = export_diagnostics_bundle(dst, cfg=cfg, engine=engine)
        if ok and zip_path is not None:
            if on_status_msg is not None:
                try:
                    on_status_msg(f"诊断报告已导出：{zip_path.name}")
                except Exception:
                    pass
            open_dir = messagebox.askyesno(
                "诊断报告导出成功",
                f"已成功导出本地诊断报告：\n{zip_path}\n\n"
                "【隐私说明】\n"
                "• 报告已自动脱敏 Windows 用户名、个人目录与档案名。\n"
                "• 所有数据仅保存在您本机，请按需手动发送给开发者排查。\n\n"
                "是否立即打开所在文件夹？",
                parent=parent,
            )
            if open_dir and sys.platform == "win32":
                try:
                    subprocess.Popen(["explorer", "/select,", str(zip_path)])
                except Exception:
                    try:
                        os.startfile(str(zip_path.parent))  # type: ignore[attr-defined]
                    except Exception:
                        pass
            return zip_path

        messagebox.showerror("导出诊断报告失败", msg, parent=parent)
        return None
    except Exception as exc:
        try:
            from tkinter import messagebox

            messagebox.showerror(
                "导出诊断报告失败",
                f"诊断导出过程发生异常：{type(exc).__name__}: {sanitize_text(str(exc))}",
                parent=parent,
            )
        except Exception:
            pass
        return None
