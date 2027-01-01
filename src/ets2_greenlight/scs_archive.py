"""Pure-Python read-only reader for SCS Software HashFS (v1 & v2) and ZIP archives.

Format specifications cross-referenced against MIT-licensed sk-zk/TruckLib.HashFs
and Google's CityHash64 (MIT). Reads local user-owned ETS2 `.scs` and `.zip`
archives strictly read-only without unpacking game assets to disk.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import struct
from typing import BinaryIO
import zipfile
import zlib


logger = logging.getLogger(__name__)


class AemArchiveError(ValueError):
    """The container has no supported public directory."""


class EncryptedArchiveError(RuntimeError):
    """Raised when an archive entry is encrypted/locked (never decrypted or cracked)."""

    def __init__(
        self,
        *,
        archive_name: str,
        archive_path: str,
        inner_path: str,
        reason: str = "encrypted_entry",
    ) -> None:
        self.archive_name = archive_name
        self.archive_path = archive_path
        self.inner_path = inner_path
        self.reason = reason
        super().__init__(f"Encrypted archive entry in {archive_name} ({inner_path}): {reason}")


class MapTopologyCompatibilityError(RuntimeError):
    """Raised when encrypted/locked archive data affects map topology correctness.

    Refuses to silently fall back or emit a mismatched SQLite topology index.
    """

    def __init__(
        self,
        *,
        mod_name: str,
        archive_name: str,
        archive_path: str,
        inner_path: str,
        lower_priority_available: bool,
        lower_priority_archive: str = "",
        reason: str = "encrypted_topology_override",
    ) -> None:
        self.mod_name = mod_name
        self.archive_name = archive_name
        self.archive_path = archive_path
        self.inner_path = inner_path
        self.lower_priority_available = lower_priority_available
        self.lower_priority_archive = lower_priority_archive
        self.reason = reason
        fallback_note = (
            f"（虽存在低优先级同名文件 {lower_priority_archive}，但回退会导致与游戏实际加载的模组拓扑不一致，已禁止静默生成错误索引）"
            if lower_priority_available
            else "（无可用低优先级同名文件，缺失该数据将破坏地图拓扑完整性，已禁止静默生成错误索引）"
        )
        super().__init__(
            f"检测到加密模组 [{mod_name}] 的关键地图文件 [{inner_path}] 不可读取，存在兼容性风险{fallback_note}"
        )


@dataclass(frozen=True)
class ArchiveAccessIssue:
    """Structured diagnostic record for archive open/read/encryption/fallback events."""

    mod_name: str
    archive_name: str
    archive_path: str
    archive_kind: str
    operation: str
    inner_path: str
    error_type: str
    error_message: str
    is_encrypted: bool = False
    topology_critical: bool = False
    lower_priority_readable_exists: bool = False
    lower_priority_archive: str = ""
    fallback_safe: bool = False
    fallback_used: bool = False
    topology_impact: str = "none"


@dataclass(frozen=True)
class ReadResult:
    """Result of reading a path from `LayeredScsFs` with explicit encryption/shadowing provenance."""

    data: bytes | None
    status: str  # ok | missing | encrypted_isolated | encrypted_shadowed | fallback_used
    source_mod: str = ""
    source_archive: str = ""
    lower_priority_exists: bool = False
    lower_priority_archive: str = ""
    # Populated ONLY for read-only audit/taint enumeration when a higher-priority encrypted entry
    # shadows a lower-priority readable file; callers MUST NEVER load this as active topology data.
    shadowed_lower_bytes: bytes | None = None


def derive_mod_name(archive_path: Path) -> str:
    """Derive a stable, human-readable mod/archive identifier from its filesystem path."""
    try:
        parts_low = [p.lower() for p in archive_path.parts]
        if "workshop" in parts_low and "227300" in parts_low:
            idx = parts_low.index("227300")
            if idx + 1 < len(archive_path.parts):
                wid = archive_path.parts[idx + 1]
                return f"workshop:{wid}/{archive_path.name}"
        if "mod" in parts_low:
            return f"local:{archive_path.name}"
    except Exception:
        pass
    return archive_path.name


MASK64 = 0xFFFFFFFFFFFFFFFF
_K0 = 0xC3A5C85C97CB3127
_K1 = 0xB492B66FBE98F273
_K2 = 0x9AE16A3B2F90404F
_K3 = 0xC949D7C7509E6557
_KMUL = 0x9DDFEA08EB382D69


def _rot64(val: int, shift: int) -> int:
    if shift == 0:
        return val & MASK64
    return ((val >> shift) | ((val << (64 - shift)) & MASK64)) & MASK64


def _shift_mix(val: int) -> int:
    return (val ^ (val >> 47)) & MASK64


def _hash_len_16(u: int, v: int) -> int:
    a = ((u ^ v) * _KMUL) & MASK64
    a ^= a >> 47
    b = ((v ^ a) * _KMUL) & MASK64
    b ^= b >> 47
    b = (b * _KMUL) & MASK64
    return b


def _fetch32(data: bytes, pos: int) -> int:
    return struct.unpack_from("<I", data, pos)[0]


def _fetch64(data: bytes, pos: int) -> int:
    return struct.unpack_from("<Q", data, pos)[0]


def _weak_hash_len_32(w: int, x: int, y: int, z: int, a: int, b: int) -> tuple[int, int]:
    a = (a + w) & MASK64
    b = _rot64((b + a + z) & MASK64, 21)
    c = a
    a = (a + x) & MASK64
    a = (a + y) & MASK64
    b = (b + _rot64(a, 44)) & MASK64
    return ((a + z) & MASK64, (b + c) & MASK64)


def cityhash64(data: bytes) -> int:
    """Google CityHash64 matching SCS HashFS path hashing."""
    n = len(data)
    if n <= 16:
        if n > 8:
            a = _fetch64(data, 0)
            b = _fetch64(data, n - 8)
            return (_hash_len_16(a, _rot64((b + n) & MASK64, n)) ^ b) & MASK64
        if n >= 4:
            a = _fetch32(data, 0)
            return _hash_len_16((n + (a << 3)) & MASK64, _fetch32(data, n - 4))
        if n > 0:
            a = data[0]
            b = data[n >> 1]
            c = data[n - 1]
            y = (a + (b << 8)) & MASK64
            z = (n + (c << 2)) & MASK64
            return (_shift_mix(((y * _K2) & MASK64) ^ ((z * _K3) & MASK64)) * _K2) & MASK64
        return _K2

    if n <= 32:
        a = (_fetch64(data, 0) * _K1) & MASK64
        b = _fetch64(data, 8)
        c = (_fetch64(data, n - 8) * _K2) & MASK64
        d = (_fetch64(data, n - 16) * _K0) & MASK64
        return _hash_len_16(
            (_rot64((a - b) & MASK64, 43) + _rot64(c, 30) + d) & MASK64,
            (a + _rot64(b ^ _K3, 20) - c + n) & MASK64,
        )

    if n <= 64:
        z = _fetch64(data, 24)
        a = (_fetch64(data, 0) + ((n + _fetch64(data, n - 16)) * _K0)) & MASK64
        b = _rot64((a + z) & MASK64, 52)
        c = _rot64(a, 37)
        a = (a + _fetch64(data, 8)) & MASK64
        c = (c + _rot64(a, 7)) & MASK64
        a = (a + _fetch64(data, 16)) & MASK64
        vf = (a + z) & MASK64
        vs = (b + _rot64(a, 31) + c) & MASK64
        a = (_fetch64(data, 16) + _fetch64(data, n - 32)) & MASK64
        z = _fetch64(data, n - 8)
        b = _rot64((a + z) & MASK64, 52)
        c = _rot64(a, 37)
        a = (a + _fetch64(data, n - 24)) & MASK64
        c = (c + _rot64(a, 7)) & MASK64
        a = (a + _fetch64(data, n - 16)) & MASK64
        wf = (a + z) & MASK64
        ws = (b + _rot64(a, 31) + c) & MASK64
        r = _shift_mix((((vf + ws) * _K2) + ((wf + vs) * _K0)) & MASK64)
        return (_shift_mix(((r * _K0) + vs) & MASK64) * _K2) & MASK64

    x = _fetch64(data, n - 40)
    y = (_fetch64(data, n - 16) + _fetch64(data, n - 56)) & MASK64
    z = _hash_len_16((_fetch64(data, n - 48) + n) & MASK64, _fetch64(data, n - 24))
    v0, v1 = _weak_hash_len_32(
        _fetch64(data, n - 64),
        _fetch64(data, n - 56),
        _fetch64(data, n - 48),
        _fetch64(data, n - 40),
        n,
        z,
    )
    w0, w1 = _weak_hash_len_32(
        _fetch64(data, n - 32),
        _fetch64(data, n - 24),
        _fetch64(data, n - 16),
        _fetch64(data, n - 8),
        (y + _K1) & MASK64,
        x,
    )
    x = ((x * _K1) + _fetch64(data, 0)) & MASK64

    pos = 0
    rem = (n - 1) & ~63
    while rem != 0:
        x = (_rot64((x + y + v0 + _fetch64(data, pos + 8)) & MASK64, 37) * _K1) & MASK64
        y = (_rot64((y + v1 + _fetch64(data, pos + 48)) & MASK64, 42) * _K1) & MASK64
        x ^= w1
        y = (y + v0 + _fetch64(data, pos + 40)) & MASK64
        z = (_rot64((z + w0) & MASK64, 33) * _K1) & MASK64
        v0, v1 = _weak_hash_len_32(
            _fetch64(data, pos),
            _fetch64(data, pos + 8),
            _fetch64(data, pos + 16),
            _fetch64(data, pos + 24),
            (v1 * _K1) & MASK64,
            (x + w0) & MASK64,
        )
        w0, w1 = _weak_hash_len_32(
            _fetch64(data, pos + 32),
            _fetch64(data, pos + 40),
            _fetch64(data, pos + 48),
            _fetch64(data, pos + 56),
            (z + w1) & MASK64,
            (y + _fetch64(data, pos + 16)) & MASK64,
        )
        z, x = x, z
        pos += 64
        rem -= 64

    return _hash_len_16(
        (_hash_len_16(v0, w0) + ((_shift_mix(y) * _K1) & MASK64) + z) & MASK64,
        (_hash_len_16(v1, w1) + x) & MASK64,
    )


def normalize_scs_path(path: str) -> str:
    p = path.replace("\\", "/").strip("/")
    return p


@dataclass(frozen=True)
class _HashFsEntry:
    offset: int
    compressed_size: int
    size: int
    is_compressed: bool
    is_directory: bool


class ScsArchive:
    """Unified read-only interface for HashFS v1, HashFS v2, standard ZIP `.scs`/`.zip`, and unpacked mod directories."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.kind: str = "unknown"
        self._salt: int = 0
        self._fh: BinaryIO | None = None
        self._zip: zipfile.ZipFile | None = None
        self._dir_root: Path | None = None
        self._entries: dict[int, _HashFsEntry] = {}
        self._zip_names: dict[str, str] = {}
        self._zip_encrypted_names: set[str] = set()
        try:
            self._open()
        except Exception:
            self.close()
            raise

    @property
    def has_encrypted_entries(self) -> bool:
        return bool(self._zip_encrypted_names)

    @property
    def encrypted_entry_count(self) -> int:
        return len(self._zip_encrypted_names)

    def is_encrypted(self, rel_path: str) -> bool:
        if self.kind == "zip":
            return normalize_scs_path(rel_path).lower() in self._zip_encrypted_names
        return False

    def _resolve_dir_target(self, rel_path: str) -> Path | None:
        """Resolve `rel_path` strictly inside `self._dir_root`, rejecting path traversal."""
        if self._dir_root is None:
            return None
        norm = normalize_scs_path(rel_path)
        if not norm:
            return self._dir_root
        parts = [p for p in norm.split("/") if p]
        if any(p in (".", "..") for p in parts):
            return None
        try:
            cand = (self._dir_root.joinpath(*parts)).resolve()
            if not cand.is_relative_to(self._dir_root):
                return None
            return cand
        except OSError:
            return None

    def _open(self) -> None:
        if self.path.is_dir():
            self.kind = "dir"
            self._dir_root = self.path.resolve()
            return
        with self.path.open("rb") as probe:
            magic = probe.read(4)
        if magic[:2] == b"PK":
            self.kind = "zip"
            self._zip = zipfile.ZipFile(self.path, "r")
            for info in self._zip.infolist():
                if not info.is_dir():
                    norm = normalize_scs_path(info.filename).lower()
                    self._zip_names[norm] = info.filename
                    if bool(info.flag_bits & 0x1) or info.compress_type == 99:
                        self._zip_encrypted_names.add(norm)
            return
        if magic == b"AEM!":
            raise AemArchiveError(f"Unsupported AEM container: {self.path.name}")
        if magic != b"SCS#":
            raise ValueError(f"Unsupported archive magic in {self.path.name}: {magic!r}")

        self._fh = self.path.open("rb")
        hdr_prefix = self._fh.read(12)
        _, version, salt, hash_method = struct.unpack("<4sHH4s", hdr_prefix)
        self._salt = salt
        if hash_method != b"CITY":
            raise ValueError(f"Unsupported HashFS hash method {hash_method!r} in {self.path.name}")

        if version == 1:
            self.kind = "hashfs_v1"
            num_entries, start_offset = struct.unpack("<IQ", self._fh.read(12))
            self._parse_v1(num_entries, start_offset)
        elif version == 2:
            self.kind = "hashfs_v2"
            (
                _num_entries,
                entry_table_len,
                _num_meta,
                meta_table_len,
                entry_table_start,
                meta_table_start,
            ) = struct.unpack("<IIIIQQ", self._fh.read(32))
            self._parse_v2(entry_table_start, entry_table_len, meta_table_start, meta_table_len)
        else:
            raise ValueError(f"Unsupported HashFS version {version} in {self.path.name}")

    def _parse_v1(self, num_entries: int, start_offset: int) -> None:
        assert self._fh is not None
        self._fh.seek(start_offset)
        raw = self._fh.read(num_entries * 32)
        for off in range(0, len(raw), 32):
            h, offset, flags, _crc, size, zsize = struct.unpack_from("<QQIIII", raw, off)
            is_dir = bool(flags & 0x01)
            is_comp = bool(flags & 0x02) or (zsize != size and zsize > 0)
            self._entries[h] = _HashFsEntry(
                offset=offset,
                compressed_size=zsize,
                size=size,
                is_compressed=is_comp,
                is_directory=is_dir,
            )

    def _parse_v2(
        self,
        entry_table_start: int,
        entry_table_len: int,
        meta_table_start: int,
        meta_table_len: int,
    ) -> None:
        assert self._fh is not None
        self._fh.seek(entry_table_start)
        entry_buf = zlib.decompress(self._fh.read(entry_table_len))
        self._fh.seek(meta_table_start)
        meta_buf = zlib.decompress(self._fh.read(meta_table_len))

        entry_struct = struct.Struct("<QIHH")
        for h, meta_idx, meta_count, _flags in entry_struct.iter_unpack(entry_buf):
            pos = meta_idx * 4
            if meta_count == 0 or pos + meta_count * 4 > len(meta_buf):
                continue
            primary_type = meta_buf[pos + 3]
            pos += meta_count * 4
            if primary_type not in (128, 129):  # 128=Plain, 129=Directory
                continue
            if pos + 16 > len(meta_buf):
                continue
            c0, c1, c2, c3, s0, s1, s2, s3, _unk, off_block = struct.unpack_from("<BBBBBBBBII", meta_buf, pos)
            comp_size = c0 | (c1 << 8) | (c2 << 16) | ((c3 & 0x0F) << 24)
            is_comp = bool(c3 & 0x10)
            size = s0 | (s1 << 8) | (s2 << 16) | ((s3 & 0x0F) << 24)
            self._entries[h] = _HashFsEntry(
                offset=off_block * 16,
                compressed_size=comp_size,
                size=size,
                is_compressed=is_comp,
                is_directory=(primary_type == 129),
            )

    def _hash_path(self, rel_path: str) -> int:
        norm = normalize_scs_path(rel_path)
        if self._salt != 0:
            norm = f"{self._salt}{norm}"
        return cityhash64(norm.encode("utf-8"))

    def exists(self, rel_path: str) -> bool:
        if self.kind == "dir":
            target = self._resolve_dir_target(rel_path)
            return target is not None and target.exists()
        if self.kind == "zip":
            return normalize_scs_path(rel_path).lower() in self._zip_names
        return self._hash_path(rel_path) in self._entries

    def read_bytes(self, rel_path: str) -> bytes | None:
        if self.kind == "dir":
            target = self._resolve_dir_target(rel_path)
            if target is None or not target.is_file():
                return None
            return target.read_bytes()
        if self.kind == "zip":
            assert self._zip is not None
            key = normalize_scs_path(rel_path).lower()
            actual = self._zip_names.get(key)
            if actual is None:
                return None
            if key in self._zip_encrypted_names:
                info = self._zip.getinfo(actual)
                raise EncryptedArchiveError(
                    archive_name=self.path.name,
                    archive_path=str(self.path),
                    inner_path=normalize_scs_path(rel_path),
                    reason=f"zip_encrypted(flag_bits=0x{info.flag_bits:x},compress_type={info.compress_type})",
                )
            try:
                return self._zip.read(actual)
            except RuntimeError as exc:
                msg_low = str(exc).lower()
                if "encrypted" in msg_low or "password" in msg_low:
                    raise EncryptedArchiveError(
                        archive_name=self.path.name,
                        archive_path=str(self.path),
                        inner_path=normalize_scs_path(rel_path),
                        reason=str(exc),
                    ) from exc
                raise

        entry = self._entries.get(self._hash_path(rel_path))
        if entry is None or entry.is_directory:
            return None
        return self._read_entry_raw(entry)

    def _read_entry_raw(self, entry: _HashFsEntry) -> bytes:
        assert self._fh is not None
        if entry.size == 0 and entry.compressed_size == 0:
            return b""
        self._fh.seek(entry.offset)
        if entry.is_compressed:
            raw = self._fh.read(entry.compressed_size)
            return zlib.decompress(raw)
        return self._fh.read(entry.size)

    def list_dir(self, rel_dir: str = "") -> tuple[list[str], list[str]]:
        """Return `(subdirs, files)` for `rel_dir`."""
        norm = normalize_scs_path(rel_dir)
        if self.kind == "dir":
            target = self._resolve_dir_target(norm)
            if target is None or not target.is_dir():
                return ([], [])
            subdirs_d: list[str] = []
            files_d: list[str] = []
            try:
                with os.scandir(target) as it:
                    for entry in it:
                        try:
                            resolved = Path(entry.path).resolve()
                            if self._dir_root is None or not resolved.is_relative_to(self._dir_root):
                                continue
                            if entry.is_dir():
                                subdirs_d.append(entry.name)
                            elif entry.is_file():
                                files_d.append(entry.name)
                        except OSError:
                            continue
            except OSError:
                return ([], [])
            return (sorted(subdirs_d), sorted(files_d))
        if self.kind == "zip":
            prefix = f"{norm.lower()}/" if norm else ""
            subdirs: set[str] = set()
            files: set[str] = set()
            for p_low, orig in self._zip_names.items():
                if not p_low.startswith(prefix):
                    continue
                rest = normalize_scs_path(orig)[len(prefix) :]
                if "/" in rest:
                    subdirs.add(rest.split("/", 1)[0])
                elif rest:
                    files.add(rest)
            return (sorted(subdirs), sorted(files))

        entry = self._entries.get(self._hash_path(norm))
        if entry is None or not entry.is_directory:
            return ([], [])

        data = self._read_entry_raw(entry)
        if self.kind == "hashfs_v1":
            subdirs_l: list[str] = []
            files_l: list[str] = []
            for line in data.decode("utf-8", errors="replace").splitlines():
                if not line:
                    continue
                if line.startswith("*"):
                    subdirs_l.append(line[1:])
                else:
                    files_l.append(line)
            return (subdirs_l, files_l)

        # HashFS v2 directory listing: uint32 count, count length bytes, then UTF-8 names ('/' prefix = dir)
        if len(data) < 4:
            return ([], [])
        count = struct.unpack_from("<I", data, 0)[0]
        lengths = data[4 : 4 + count]
        pos = 4 + count
        subdirs_v2: list[str] = []
        files_v2: list[str] = []
        for ln in lengths:
            name = data[pos : pos + ln].decode("utf-8", errors="replace")
            pos += ln
            if name.startswith("/"):
                subdirs_v2.append(name[1:])
            else:
                files_v2.append(name)
        return (subdirs_v2, files_v2)

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        if self._zip is not None:
            self._zip.close()
            self._zip = None

    def __enter__(self) -> "ScsArchive":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class LayeredScsFs:
    """Read-only layered virtual filesystem honoring ETS2 base < DLC < mod override order."""

    def __init__(self, archive_paths: list[Path], *, partial_policy: str = "strict") -> None:
        if partial_policy not in ("strict", "partial_isolate"):
            raise ValueError(f"Unsupported partial_policy: {partial_policy!r}")
        self.partial_policy: str = partial_policy
        self.archives: list[ScsArchive] = []
        self.mounted_archives_meta: list[dict[str, object]] = []
        self.failed_archives: list[tuple[str, str]] = []
        self.issues: list[ArchiveAccessIssue] = []
        self.encrypted_archives_detected: list[dict[str, object]] = []
        self.last_operation: str = ""
        self.last_accessed_archive: str = ""
        self.last_accessed_archive_path: str = ""
        self.last_accessed_mod_name: str = ""
        self.last_accessed_archive_kind: str = ""
        self.last_accessed_path: str = ""

        for p in archive_paths:
            if not p.exists():
                continue
            mod_name = derive_mod_name(p)
            self.last_operation = "open"
            self.last_accessed_archive = p.name
            self.last_accessed_archive_path = str(p)
            self.last_accessed_mod_name = mod_name
            self.last_accessed_archive_kind = "unknown"
            self.last_accessed_path = ""
            try:
                arc = ScsArchive(p)
                self.archives.append(arc)
                self.mounted_archives_meta.append(
                    {
                        "mod_name": mod_name,
                        "archive_name": p.name,
                        "archive_path": str(p),
                        "archive_kind": arc.kind,
                        "encrypted_entry_count": arc.encrypted_entry_count,
                    }
                )
                if arc.has_encrypted_entries:
                    self.encrypted_archives_detected.append(
                        {
                            "mod_name": mod_name,
                            "archive_name": p.name,
                            "archive_path": str(p),
                            "archive_kind": arc.kind,
                            "encrypted_entry_count": arc.encrypted_entry_count,
                        }
                    )
                    logger.info(
                        "Detected encrypted entries (%d) in mounted archive %s (%s); will isolate if accessed.",
                        arc.encrypted_entry_count,
                        mod_name,
                        p.name,
                    )
            except Exception as exc:
                self.failed_archives.append((p.name, str(exc)))
                self.issues.append(
                    ArchiveAccessIssue(
                        mod_name=mod_name,
                        archive_name=p.name,
                        archive_path=str(p),
                        archive_kind="unknown",
                        operation="open",
                        inner_path="",
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                        is_encrypted=("encrypt" in str(exc).lower() or "password" in str(exc).lower()),
                        topology_critical=False,
                        topology_impact="open_failed",
                    )
                )

    def _probe_lower_priority_readable(self, up_to_idx: int, rel_path: str) -> tuple[ScsArchive | None, bytes | None]:
        """Inspect lower-priority archives for a readable copy of `rel_path` without mutating state."""
        for j in range(up_to_idx - 1, -1, -1):
            lower_arc = self.archives[j]
            try:
                lower_data = lower_arc.read_bytes(rel_path)
            except EncryptedArchiveError:
                continue
            except Exception:
                continue
            if lower_data is not None:
                return (lower_arc, lower_data)
        return (None, None)

    def read_with_status(
        self,
        rel_path: str,
        *,
        topology_critical: bool = False,
        allow_auxiliary_fallback: bool | None = None,
    ) -> ReadResult:
        """Read `rel_path` honoring ETS2 override priority and configured encryption isolation policy.

        - In `strict` mode: encrypted `topology_critical=True` files raise `MapTopologyCompatibilityError`;
          encrypted `topology_critical=False` files fall back to lower-priority readable copies when present.
        - In `partial_isolate` mode: encrypted files NEVER silently fall back to lower-priority copies
          (unless `allow_auxiliary_fallback=True` for non-topology files). Instead, `data=None` is returned
          along with `status="encrypted_shadowed"` or `"encrypted_isolated"`, and `shadowed_lower_bytes`
          is populated solely for read-only taint enumeration.
        """
        aux_fallback = (self.partial_policy == "strict") if allow_auxiliary_fallback is None else bool(allow_auxiliary_fallback)

        # Highest-priority (last mounted) wins
        for idx in range(len(self.archives) - 1, -1, -1):
            arc = self.archives[idx]
            mod_name = derive_mod_name(arc.path)
            self.last_operation = "read_bytes"
            self.last_accessed_archive = arc.path.name
            self.last_accessed_archive_path = str(arc.path)
            self.last_accessed_mod_name = mod_name
            self.last_accessed_archive_kind = arc.kind
            self.last_accessed_path = rel_path
            try:
                data = arc.read_bytes(rel_path)
            except EncryptedArchiveError as exc:
                lower_arc, lower_data = self._probe_lower_priority_readable(idx, rel_path)
                has_lower = lower_arc is not None and lower_data is not None
                lower_name = lower_arc.path.name if lower_arc is not None else ""

                if topology_critical:
                    if self.partial_policy == "partial_isolate":
                        impact = "partial_isolated_shadowed" if has_lower else "partial_isolated_missing"
                        self.issues.append(
                            ArchiveAccessIssue(
                                mod_name=mod_name,
                                archive_name=arc.path.name,
                                archive_path=str(arc.path),
                                archive_kind=arc.kind,
                                operation="read_bytes",
                                inner_path=rel_path,
                                error_type=type(exc).__name__,
                                error_message=str(exc),
                                is_encrypted=True,
                                topology_critical=True,
                                lower_priority_readable_exists=has_lower,
                                lower_priority_archive=lower_name,
                                fallback_safe=False,
                                fallback_used=False,
                                topology_impact=impact,
                            )
                        )
                        logger.warning(
                            "Partial-index mode isolated encrypted topology file [%s] in [%s] (lower_priority=%s); refusing lower-priority fallback.",
                            rel_path,
                            mod_name,
                            lower_name or "none",
                        )
                        return ReadResult(
                            data=None,
                            status="encrypted_shadowed" if has_lower else "encrypted_isolated",
                            source_mod=mod_name,
                            source_archive=arc.path.name,
                            lower_priority_exists=has_lower,
                            lower_priority_archive=lower_name,
                            shadowed_lower_bytes=lower_data if has_lower else None,
                        )

                    # Strict mode: Topology-critical files (sectors, prefabs, road_looks, semaphore profiles, PPDs):
                    # NEVER silently fall back to lower-priority vanilla/DLC files because the running
                    # game loads the encrypted mod's version, which would create a wrong topology index.
                    self.issues.append(
                        ArchiveAccessIssue(
                            mod_name=mod_name,
                            archive_name=arc.path.name,
                            archive_path=str(arc.path),
                            archive_kind=arc.kind,
                            operation="read_bytes",
                            inner_path=rel_path,
                            error_type=type(exc).__name__,
                            error_message=str(exc),
                            is_encrypted=True,
                            topology_critical=True,
                            lower_priority_readable_exists=has_lower,
                            lower_priority_archive=lower_name,
                            fallback_safe=False,
                            fallback_used=False,
                            topology_impact="topology_risk",
                        )
                    )
                    logger.error(
                        "Encrypted archive [%s] blocked topology-critical file [%s] (lower_priority=%s); refusing unsafe fallback.",
                        mod_name,
                        rel_path,
                        lower_name or "none",
                    )
                    raise MapTopologyCompatibilityError(
                        mod_name=mod_name,
                        archive_name=arc.path.name,
                        archive_path=str(arc.path),
                        inner_path=rel_path,
                        lower_priority_available=has_lower,
                        lower_priority_archive=lower_name,
                        reason=exc.reason,
                    ) from exc

                # Auxiliary non-topology files (e.g. speed signs, traffic_rules, country speed_limits)
                if has_lower and aux_fallback:
                    self.issues.append(
                        ArchiveAccessIssue(
                            mod_name=mod_name,
                            archive_name=arc.path.name,
                            archive_path=str(arc.path),
                            archive_kind=arc.kind,
                            operation="read_bytes",
                            inner_path=rel_path,
                            error_type=type(exc).__name__,
                            error_message=str(exc),
                            is_encrypted=True,
                            topology_critical=False,
                            lower_priority_readable_exists=True,
                            lower_priority_archive=lower_name,
                            fallback_safe=True,
                            fallback_used=True,
                            topology_impact="fallback_safe",
                        )
                    )
                    logger.warning(
                        "Encrypted auxiliary file [%s] in [%s] isolated; safely fell back to lower-priority [%s].",
                        rel_path,
                        mod_name,
                        lower_name,
                    )
                    return ReadResult(
                        data=lower_data,
                        status="fallback_used",
                        source_mod=mod_name,
                        source_archive=arc.path.name,
                        lower_priority_exists=True,
                        lower_priority_archive=lower_name,
                        shadowed_lower_bytes=None,
                    )

                impact_aux = "partial_isolated_shadowed" if has_lower else "auxiliary_missing"
                self.issues.append(
                    ArchiveAccessIssue(
                        mod_name=mod_name,
                        archive_name=arc.path.name,
                        archive_path=str(arc.path),
                        archive_kind=arc.kind,
                        operation="read_bytes",
                        inner_path=rel_path,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                        is_encrypted=True,
                        topology_critical=False,
                        lower_priority_readable_exists=has_lower,
                        lower_priority_archive=lower_name,
                        fallback_safe=not has_lower,
                        fallback_used=False,
                        topology_impact=impact_aux,
                    )
                )
                logger.warning(
                    "Encrypted auxiliary file [%s] in [%s] isolated (lower_priority=%s; fallback_used=False).",
                    rel_path,
                    mod_name,
                    lower_name or "none",
                )
                return ReadResult(
                    data=None,
                    status="encrypted_shadowed" if has_lower else "encrypted_isolated",
                    source_mod=mod_name,
                    source_archive=arc.path.name,
                    lower_priority_exists=has_lower,
                    lower_priority_archive=lower_name,
                    shadowed_lower_bytes=lower_data if has_lower else None,
                )

            if data is not None:
                return ReadResult(
                    data=data,
                    status="ok",
                    source_mod=mod_name,
                    source_archive=arc.path.name,
                )
        return ReadResult(data=None, status="missing")

    def read_bytes(self, rel_path: str, *, topology_critical: bool = False) -> bytes | None:
        return self.read_with_status(rel_path, topology_critical=topology_critical).data

    def list_dir_merged(self, rel_dir: str, *, topology_critical: bool = False) -> tuple[list[str], list[str]]:
        subdirs: set[str] = set()
        files: set[str] = set()
        for arc in self.archives:
            mod_name = derive_mod_name(arc.path)
            self.last_operation = "list_dir"
            self.last_accessed_archive = arc.path.name
            self.last_accessed_archive_path = str(arc.path)
            self.last_accessed_mod_name = mod_name
            self.last_accessed_archive_kind = arc.kind
            self.last_accessed_path = rel_dir
            try:
                sd, fl = arc.list_dir(rel_dir)
            except EncryptedArchiveError as exc:
                self.issues.append(
                    ArchiveAccessIssue(
                        mod_name=mod_name,
                        archive_name=arc.path.name,
                        archive_path=str(arc.path),
                        archive_kind=arc.kind,
                        operation="list_dir",
                        inner_path=rel_dir,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                        is_encrypted=True,
                        topology_critical=topology_critical,
                        fallback_safe=not topology_critical,
                        fallback_used=False,
                        topology_impact="topology_risk" if topology_critical else "auxiliary_missing",
                    )
                )
                if topology_critical:
                    raise MapTopologyCompatibilityError(
                        mod_name=mod_name,
                        archive_name=arc.path.name,
                        archive_path=str(arc.path),
                        inner_path=rel_dir,
                        lower_priority_available=False,
                        reason=exc.reason,
                    ) from exc
                logger.warning("Encrypted directory listing [%s] in [%s] isolated.", rel_dir, mod_name)
                continue
            subdirs.update(sd)
            files.update(fl)
        return (sorted(subdirs), sorted(files))

    def close(self) -> None:
        for arc in self.archives:
            arc.close()
        self.archives.clear()

    def __enter__(self) -> "LayeredScsFs":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
