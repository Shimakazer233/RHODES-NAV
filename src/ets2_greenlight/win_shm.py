"""Safe Windows x64 read-only shared memory & process helpers via ctypes.

NEVER calls CreateFileMappingW: uses OpenFileMappingW(FILE_MAP_READ, False, name)
so missing producer mappings are cleanly detected instead of accidentally creating
an all-zero shared memory object.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
from typing import Protocol


FILE_MAP_READ = 0x0004
ERROR_FILE_NOT_FOUND = 2
ERROR_ALREADY_EXISTS = 183
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class SharedMemorySource(Protocol):
    """Protocol allowing real Windows shared memory or in-memory test fakes."""

    def read_snapshot(self) -> tuple[bytes | None, str]:
        """Return (raw_bytes, error_reason). raw_bytes is None if unavailable."""
        ...

    def close(self) -> None:
        ...


if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _HANDLE = ctypes.c_void_p
    _LPVOID = ctypes.c_void_p
    _LPCVOID = ctypes.c_void_p
    _SIZE_T = ctypes.c_size_t

    class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", _LPVOID),
            ("AllocationBase", _LPVOID),
            ("AllocationProtect", wintypes.DWORD),
            ("PartitionId", wintypes.WORD),
            ("RegionSize", _SIZE_T),
            ("State", wintypes.DWORD),
            ("Protect", wintypes.DWORD),
            ("Type", wintypes.DWORD),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.OpenFileMappingW.restype = _HANDLE

    _kernel32.MapViewOfFile.argtypes = [_HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, _SIZE_T]
    _kernel32.MapViewOfFile.restype = _LPVOID

    _kernel32.UnmapViewOfFile.argtypes = [_LPCVOID]
    _kernel32.UnmapViewOfFile.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [_HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.VirtualQuery.argtypes = [_LPCVOID, ctypes.POINTER(_MEMORY_BASIC_INFORMATION), _SIZE_T]
    _kernel32.VirtualQuery.restype = _SIZE_T

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = _HANDLE

    _kernel32.Process32FirstW.argtypes = [_HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL

    _kernel32.Process32NextW.argtypes = [_HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL

    _kernel32.CreateMutexW.argtypes = [_LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = _HANDLE
else:
    _kernel32 = None


class ReadOnlyWinSharedMemory:
    """Strictly read-only Windows named shared memory reader."""

    def __init__(self, name: str, expected_size: int) -> None:
        self.name = name
        self.expected_size = expected_size
        self._handle: int | None = None
        self._view: int | None = None
        self._region_size: int = 0

    def _open(self) -> tuple[bool, str]:
        if _kernel32 is None:
            return False, "not_windows"
        if self._view is not None:
            return True, ""

        handle = _kernel32.OpenFileMappingW(FILE_MAP_READ, False, self.name)
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_FILE_NOT_FOUND:
                return False, "mapping_not_found"
            return False, f"open_failed_winerr_{err}"

        # Map the full section (0 = entire mapping) so we can verify its actual size.
        view = _kernel32.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, 0)
        if not view:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(handle)
            return False, f"map_failed_winerr_{err}"

        mbi = _MEMORY_BASIC_INFORMATION()
        queried = _kernel32.VirtualQuery(view, ctypes.byref(mbi), ctypes.sizeof(mbi))
        region_size = int(mbi.RegionSize) if queried else 0

        if region_size < self.expected_size:
            _kernel32.UnmapViewOfFile(view)
            _kernel32.CloseHandle(handle)
            return False, f"size_too_small_{region_size}_expected_{self.expected_size}"

        self._handle = handle
        self._view = view
        self._region_size = region_size
        return True, ""

    def read_snapshot(self) -> tuple[bytes | None, str]:
        ok, err = self._open()
        if not ok:
            return None, err
        assert self._view is not None
        try:
            raw = ctypes.string_at(self._view, self.expected_size)
            return raw, ""
        except Exception as exc:
            self.close()
            return None, f"read_error_{type(exc).__name__}"

    def reconnect(self) -> None:
        self.close()

    def close(self) -> None:
        if _kernel32 is not None:
            if self._view is not None:
                _kernel32.UnmapViewOfFile(self._view)
                self._view = None
            if self._handle is not None:
                _kernel32.CloseHandle(self._handle)
                self._handle = None
        self._region_size = 0

    def __enter__(self) -> "ReadOnlyWinSharedMemory":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class InMemorySharedMemory:
    """In-memory mock shared memory for offline tests and replay."""

    def __init__(self, data: bytes | None = None, error: str = "mapping_not_found") -> None:
        self._data = data
        self._error = error

    def set_bytes(self, data: bytes | None, error: str = "mapping_not_found") -> None:
        self._data = data
        self._error = error

    def read_snapshot(self) -> tuple[bytes | None, str]:
        if self._data is None:
            return None, self._error
        return bytes(self._data), ""

    def close(self) -> None:
        pass


def is_process_running(exe_name: str = "eurotrucks2.exe") -> bool:
    """Return True if a process matching exe_name (case-insensitive) is active."""
    if _kernel32 is None:
        return False
    target = exe_name.lower()
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return False
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return False
        while True:
            if entry.szExeFile.lower() == target:
                return True
            if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
        return False
    finally:
        _kernel32.CloseHandle(snap)


class SingleInstanceGuard:
    """Prevents duplicate concurrent instances using a Windows named mutex."""

    def __init__(self, name: str = r"Local\ETS2GreenLightAssistantMutex") -> None:
        self.name = name
        self._handle: int | None = None
        self.already_running: bool = False

    def acquire(self) -> bool:
        if _kernel32 is None:
            return True
        handle = _kernel32.CreateMutexW(None, False, self.name)
        err = ctypes.get_last_error()
        if not handle:
            return False
        self._handle = handle
        if err == ERROR_ALREADY_EXISTS:
            self.already_running = True
            return False
        self.already_running = False
        return True

    def release(self) -> None:
        if _kernel32 is not None and self._handle is not None:
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> "SingleInstanceGuard":
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
