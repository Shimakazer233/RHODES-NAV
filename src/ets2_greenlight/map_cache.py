"""Manual cleanup of regenerable files in this installation's data directory."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import stat

from . import config


logger = logging.getLogger(__name__)

# Older builders used a fixed .tmp. Current builders append uuid4().hex.
_DATABASE = re.compile(
    r"map_index(?:_v2)?(?:\.toll)?\.sqlite"
    r"(?:\.(?:[0-9a-f]{32}\.)?tmp)?(?:-journal|-wal|-shm)?"
)


class CacheBusy(RuntimeError):
    """The entire operation was refused before deleting anything."""


@dataclass
class CleanupResult:
    removed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    freed_bytes: int = 0


def is_local_index(path: Path) -> bool:
    return path.parent == config.PROJECT_ROOT / "data" and path.name in ("map_index.sqlite", "map_index_v2.sqlite")


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _cache_files() -> list[Path]:
    directory = config.PROJECT_ROOT / "data"
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return []
    if _linked(info) or not stat.S_ISDIR(info.st_mode):
        raise CacheBusy("缓存目录不是本地普通目录，已停止清理。")
    return sorted(
        path for path in directory.iterdir()
        if path.name == "dlc_scan_cache.json" or _DATABASE.fullmatch(path.name)
    )


def _reserve(path: Path, stack: ExitStack) -> int:
    """Keep every target exclusively open until the entire batch has been checked."""
    if os.name == "nt":
        import _winapi

        delete_access = 0x10000
        open_reparse_point = 0x00200000
        handle = _winapi.CreateFile(
            str(path), delete_access, 0, 0, _winapi.OPEN_EXISTING, open_reparse_point, 0,
        )
        stack.callback(_winapi.CloseHandle, handle)
        return handle

    import fcntl

    file = stack.enter_context(path.open("rb"))
    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return file.fileno()


def _delete(path: Path, handle: int) -> None:
    if os.name != "nt":
        path.unlink()
        return
    import ctypes as ct

    # FileDispositionInfo deletes the exact reserved file on close.
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    delete = ct.c_ubyte(1)
    if not kernel.SetFileInformationByHandle(ct.c_void_p(handle), 4, ct.byref(delete), ct.sizeof(delete)):
        raise ct.WinError(ct.get_last_error())


def clear_map_cache() -> CleanupResult:
    result = CleanupResult()
    with ExitStack() as stack:
        targets = []
        for path in _cache_files():
            try:
                info = path.lstat()
                if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise CacheBusy(f"{path.name} 是链接或非普通文件，已停止清理。")
                handle = _reserve(path, stack)
                targets.append((path, handle, info.st_size))
            except OSError as exc:
                logger.warning("缓存检查失败 %s: %s", path.name, exc)
                raise CacheBusy(f"{path.name} 被占用或无法访问，请关闭占用程序后重试。") from exc

        for path, handle, size in targets:
            # Keep recovery files together with a database that could not be removed.
            if path.name.partition("-")[0] in result.failed:
                result.failed.append(path.name)
                logger.warning("数据库删除失败，保留对应辅助文件 %s", path.name)
                continue
            try:
                _delete(path, handle)
            except OSError as exc:
                logger.warning("缓存删除失败 %s: %s", path.name, exc)
                result.failed.append(path.name)
            else:
                result.removed.append(path.name)
                result.freed_bytes += size
    return result
