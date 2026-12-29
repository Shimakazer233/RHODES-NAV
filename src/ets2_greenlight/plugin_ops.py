"""Safe ETS2 game plugin inspection, independent version update, backup, deploy, and rollback.

Key guarantees:
- Refuses to modify ETS2 plugins while `eurotrucks2.exe` is running.
- Never touches third-party plugins (e.g. `soham_carplay.dll`).
- Records SHA-256 pre-deploy inventory and receipt before modifying anything.
- Supports independent plugin updates outside the frozen EXE via versioned
  `vendor/ets2la_sdk_*` folders (auto-matched against detected ETS2 version)
  and safe ZIP/folder import without rebuilding RHODES_NAV.exe.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import zipfile

from .config import PROJECT_ROOT
from .win_shm import is_process_running


MANAGED_DLLS = ("ets2la_plugin.dll", "scs-telemetry.dll")
_VERSION_RE = re.compile(r"(\d+)\.(\d+)")


def default_vendor_root() -> Path:
    return PROJECT_ROOT / "vendor"


def extract_major_minor(version_text: str) -> tuple[int, int] | None:
    m = _VERSION_RE.search(version_text or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def list_staged_plugin_sets(vendor_root: Path | None = None) -> list[tuple[Path, str, tuple[int, int] | None]]:
    """Discover all valid `vendor/ets2la_sdk*` staged plugin directories sorted newest-first."""
    vroot = vendor_root or default_vendor_root()
    if not vroot.exists():
        return []
    found: list[tuple[Path, str, tuple[int, int] | None]] = []
    for cand in sorted(vroot.iterdir()):
        if not cand.is_dir() or not cand.name.lower().startswith("ets2la_sdk"):
            continue
        if not all((cand / dll).exists() for dll in MANAGED_DLLS):
            continue
        ver_label = ""
        manifest_path = cand / "plugin_manifest.json"
        if manifest_path.exists():
            try:
                meta = json.loads(manifest_path.read_text(encoding="utf-8"))
                ver_label = str(meta.get("ets2_version", "")).strip()
            except Exception:
                ver_label = ""
        if not ver_label:
            ver_label = cand.name.replace("ets2la_sdk_", "").replace("ets2la_sdk", "").strip("_") or "unknown"
        found.append((cand, ver_label, extract_major_minor(ver_label)))
    found.sort(key=lambda item: (item[2] or (0, 0), item[0].name), reverse=True)
    return found


def resolve_stage_dir(
    game_version: str = "",
    *,
    vendor_root: Path | None = None,
) -> tuple[Path, str, bool]:
    """Select the best external staged plugin directory for `game_version`.

    Returns `(stage_dir, staged_version_label, version_matches_game)`.
    """
    vroot = vendor_root or default_vendor_root()
    sets = list_staged_plugin_sets(vroot)
    if not sets:
        return (vroot / "ets2la_sdk_1.62", "1.62", not bool(game_version))

    game_mm = extract_major_minor(game_version)
    if game_mm is not None:
        for path, label, mm in sets:
            if mm == game_mm:
                return (path, label, True)
        # No exact major.minor match -> fall back to newest staged set, flag mismatch
        top_path, top_label, _ = sets[0]
        return (top_path, top_label, False)

    top_path, top_label, _ = sets[0]
    return (top_path, top_label, True)


def default_stage_dir(game_version: str = "") -> Path:
    return resolve_stage_dir(game_version)[0]


def default_backup_dir() -> Path:
    return PROJECT_ROOT / "backups"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def snapshot_plugins_dir(plugins_dir: Path) -> dict[str, dict[str, object]]:
    inv: dict[str, dict[str, object]] = {}
    if not plugins_dir.exists():
        return inv
    for p in sorted(plugins_dir.iterdir()):
        if p.is_file():
            inv[p.name] = {
                "size": p.stat().st_size,
                "sha256": sha256_file(p),
            }
        elif p.is_dir():
            inv[p.name + "/"] = {"type": "directory"}
    return inv


def resolve_plugins_dir(game_dir: Path | str | None) -> Path | None:
    if not game_dir:
        return None
    base = Path(game_dir)
    if base.name.lower() == "plugins" and base.parent.name.lower() == "win_x64":
        return base
    return base / "bin" / "win_x64" / "plugins"


@dataclass
class PluginStatusInfo:
    game_dir: Path | None
    plugins_dir: Path | None
    game_running: bool
    staged_ok: bool
    stage_dir: Path | None = None
    staged_version: str = ""
    version_matches_game: bool = True
    missing_staged: list[str] = field(default_factory=list)
    installed_matching: list[str] = field(default_factory=list)
    missing_in_game: list[str] = field(default_factory=list)
    hash_conflicts: list[str] = field(default_factory=list)
    third_party_dlls: list[str] = field(default_factory=list)
    receipt_exists: bool = False
    backup_count: int = 0

    @property
    def is_ready(self) -> bool:
        return (
            self.plugins_dir is not None
            and len(self.installed_matching) == len(MANAGED_DLLS)
            and not self.missing_in_game
            and not self.hash_conflicts
        )

    @property
    def summary_zh(self) -> str:
        ver_tag = f" [插件包 {self.staged_version}]" if self.staged_version else ""
        mismatch_note = "（注意：游戏版本与当前插件包不同，可导入新版插件更新）" if not self.version_matches_game else ""
        if self.plugins_dir is None:
            return "未指定游戏目录，请先自动识别或手动选择欧卡2安装目录"
        if not self.staged_ok:
            return f"程序暂存区缺少插件文件: {', '.join(self.missing_staged)}"
        if self.is_ready:
            extra = f"（已安全共存: {', '.join(self.third_party_dlls)}）" if self.third_party_dlls else ""
            return f"插件已就绪（{len(self.installed_matching)}/{len(MANAGED_DLLS)} 匹配）{ver_tag}{extra}{mismatch_note}"
        if self.hash_conflicts:
            return f"检测到同名但版本不同的插件: {', '.join(self.hash_conflicts)}{ver_tag}（安装时将自动备份旧版）"
        return f"尚未安装游戏数据插件（缺少: {', '.join(self.missing_in_game)}）{ver_tag}{mismatch_note}"


@dataclass
class PluginOpResult:
    ok: bool
    code: str
    message: str
    changed_files: list[str] = field(default_factory=list)
    preserved_files: list[str] = field(default_factory=list)
    backup_manifest: str = ""
    staged_dir: str = ""


def inspect_plugins(
    game_dir: Path | str | None,
    *,
    game_version: str = "",
    stage_dir: Path | None = None,
    vendor_root: Path | None = None,
    backup_dir: Path | None = None,
) -> PluginStatusInfo:
    if stage_dir is not None:
        sdir = stage_dir
        staged_ver = sdir.name.replace("ets2la_sdk_", "")
        ver_match = True
    else:
        sdir, staged_ver, ver_match = resolve_stage_dir(game_version, vendor_root=vendor_root)

    bdir = backup_dir or default_backup_dir()
    pdir = resolve_plugins_dir(game_dir)

    staged_hashes: dict[str, str] = {}
    missing_staged: list[str] = []
    for name in MANAGED_DLLS:
        sp = sdir / name
        if sp.exists():
            staged_hashes[name] = sha256_file(sp)
        else:
            missing_staged.append(name)

    installed_matching: list[str] = []
    missing_in_game: list[str] = []
    hash_conflicts: list[str] = []
    third_party: list[str] = []

    if pdir is not None and pdir.exists():
        for p in sorted(pdir.glob("*.dll")):
            if p.name not in MANAGED_DLLS:
                third_party.append(p.name)
        for name in MANAGED_DLLS:
            dp = pdir / name
            if not dp.exists():
                missing_in_game.append(name)
            elif name in staged_hashes and sha256_file(dp) == staged_hashes[name]:
                installed_matching.append(name)
            else:
                hash_conflicts.append(name)
    elif pdir is not None:
        missing_in_game = list(MANAGED_DLLS)

    receipt_file = bdir / "installed_by_greenlight.json"
    backups = list(bdir.glob("pre_deploy_inventory_*.json")) if bdir.exists() else []

    return PluginStatusInfo(
        game_dir=Path(game_dir) if game_dir else None,
        plugins_dir=pdir,
        game_running=is_process_running("eurotrucks2.exe"),
        staged_ok=len(missing_staged) == 0,
        stage_dir=sdir,
        staged_version=staged_ver,
        version_matches_game=ver_match,
        missing_staged=missing_staged,
        installed_matching=installed_matching,
        missing_in_game=missing_in_game,
        hash_conflicts=hash_conflicts,
        third_party_dlls=third_party,
        receipt_exists=receipt_file.exists(),
        backup_count=len(backups),
    )


def import_plugin_update(
    source_path: Path | str,
    *,
    target_version: str = "",
    vendor_root: Path | None = None,
) -> PluginOpResult:
    """Import updated ETS2LA DLL(s) from a folder or ZIP into a versioned `vendor/ets2la_sdk_<ver>/` dir.

    Never modifies the executable or deletes older staged versions. If only one of the two DLLs
    is provided (e.g. only `ets2la_plugin.dll` updated for ETS2 1.63), carries forward the
    existing companion DLL from the current latest staged set.
    """
    src = Path(source_path)
    if not src.exists():
        return PluginOpResult(ok=False, code="source_missing", message=f"未找到所选路径：{src}")

    vroot = vendor_root or default_vendor_root()
    vroot.mkdir(parents=True, exist_ok=True)
    prev_stage, _, _ = resolve_stage_dir(vendor_root=vroot)

    imported_bytes: dict[str, bytes] = {}
    if src.is_dir():
        for name in MANAGED_DLLS:
            matches = [p for p in src.rglob(name) if p.is_file()]
            if matches:
                imported_bytes[name] = matches[0].read_bytes()
    elif src.is_file() and src.suffix.lower() == ".dll":
        low = src.name.lower()
        for name in MANAGED_DLLS:
            if low == name:
                imported_bytes[name] = src.read_bytes()
    elif src.is_file() and src.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(src, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    # Basic safety checks against path traversal & symlinks
                    norm = info.filename.replace("\\", "/")
                    if norm.startswith("/") or ".." in Path(norm).parts:
                        return PluginOpResult(ok=False, code="unsafe_zip", message="压缩包包含非法路径，已拒绝导入。")
                    if stat.S_ISLNK(info.external_attr >> 16):
                        return PluginOpResult(ok=False, code="unsafe_zip", message="压缩包包含符号链接，已拒绝导入。")
                    if info.file_size > 20 * 1024 * 1024:
                        return PluginOpResult(ok=False, code="file_too_large", message="压缩包内单个 DLL 体积异常过大，已拒绝导入。")
                    bname = Path(norm).name.lower()
                    for name in MANAGED_DLLS:
                        if bname == name and name not in imported_bytes:
                            imported_bytes[name] = zf.read(info)
        except zipfile.BadZipFile:
            return PluginOpResult(ok=False, code="bad_zip", message="所选 ZIP 文件已损坏或格式无效。")
    else:
        return PluginOpResult(
            ok=False,
            code="unsupported_source",
            message="请选择包含 ets2la_plugin.dll / scs-telemetry.dll 的文件夹、ZIP 包或单个 DLL 文件。",
        )

    if not imported_bytes:
        return PluginOpResult(
            ok=False,
            code="no_managed_dll_found",
            message="所选内容中未找到 ets2la_plugin.dll 或 scs-telemetry.dll。",
        )

    # Carry forward unchanged companion DLL if only one was supplied
    for name in MANAGED_DLLS:
        if name not in imported_bytes:
            fallback_src = prev_stage / name
            if fallback_src.exists():
                imported_bytes[name] = fallback_src.read_bytes()
            else:
                return PluginOpResult(
                    ok=False,
                    code="missing_companion_dll",
                    message=f"缺少配套插件 {name}，且现有暂存区也找不到该文件。",
                )

    ver_clean = re.sub(r"[^0-9A-Za-z._-]", "", (target_version or "").strip())
    if not ver_clean:
        mm = extract_major_minor(src.stem)
        ver_clean = f"{mm[0]}.{mm[1]}" if mm else datetime.now().strftime("custom_%Y%m%d_%H%M%S")

    dst_dir = vroot / f"ets2la_sdk_{ver_clean}"
    dst_dir.mkdir(parents=True, exist_ok=True)
    files_meta: dict[str, dict[str, object]] = {}
    for name, raw in imported_bytes.items():
        dp = dst_dir / name
        dp.write_bytes(raw)
        files_meta[name] = {
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest().upper(),
        }

    manifest = {
        "ets2_version": ver_clean,
        "imported_at": datetime.now().isoformat(timespec="seconds"),
        "source_name": src.name,
        "files": files_meta,
    }
    (dst_dir / "plugin_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return PluginOpResult(
        ok=True,
        code="imported",
        message=f"已导入新版插件包至 {dst_dir.name}（版本标识：{ver_clean}）。如需应用到游戏，请点击「一键安装插件」。",
        changed_files=sorted(imported_bytes.keys()),
        staged_dir=str(dst_dir),
    )


def install_plugins(
    game_dir: Path | str | None,
    *,
    game_version: str = "",
    stage_dir: Path | None = None,
    vendor_root: Path | None = None,
    backup_dir: Path | None = None,
    backup_and_replace_conflicts: bool = False,
) -> PluginOpResult:
    """Safely deploy matched ETS2LA read-only SDK plugins with pre-deploy backup & receipt."""
    if is_process_running("eurotrucks2.exe"):
        return PluginOpResult(
            ok=False,
            code="game_running",
            message="检测到《欧洲卡车模拟 2》正在运行！请先保存进度并完全退出游戏后再安装插件。",
        )

    pdir = resolve_plugins_dir(game_dir)
    if pdir is None:
        return PluginOpResult(ok=False, code="no_game_dir", message="未设置欧卡2游戏安装目录。")

    sdir = stage_dir or resolve_stage_dir(game_version, vendor_root=vendor_root)[0]
    bdir = backup_dir or default_backup_dir()
    for name in MANAGED_DLLS:
        if not (sdir / name).exists():
            return PluginOpResult(ok=False, code="missing_staged", message=f"插件暂存目录缺少 {name}。")

    pdir.mkdir(parents=True, exist_ok=True)
    bdir.mkdir(parents=True, exist_ok=True)

    staged_hashes = {name: sha256_file(sdir / name) for name in MANAGED_DLLS}
    conflicts: list[str] = []
    already_same: list[str] = []
    for name in MANAGED_DLLS:
        dst = pdir / name
        if dst.exists():
            if sha256_file(dst) == staged_hashes[name]:
                already_same.append(name)
            else:
                conflicts.append(name)

    if conflicts and not backup_and_replace_conflicts:
        return PluginOpResult(
            ok=False,
            code="conflict",
            message=f"游戏插件目录已存在不同版本的 {', '.join(conflicts)}。请确认备份原文件后再替换。",
        )

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    pre_inv = snapshot_plugins_dir(pdir)
    manifest_path = bdir / f"pre_deploy_inventory_{stamp}.json"
    manifest_path.write_text(
        json.dumps(
            {
                "timestamp": stamp,
                "plugins_dir": str(pdir),
                "inventory": pre_inv,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    replaced_backups: dict[str, str] = {}
    if conflicts:
        rep_dir = bdir / f"replaced_{stamp}"
        rep_dir.mkdir(parents=True, exist_ok=True)
        for name in conflicts:
            src_old = pdir / name
            bak_file = rep_dir / name
            shutil.copy2(src_old, bak_file)
            replaced_backups[name] = str(bak_file)

    installed_records: dict[str, dict[str, object]] = {}
    changed: list[str] = []
    for name in MANAGED_DLLS:
        src = sdir / name
        dst = pdir / name
        if name not in already_same:
            shutil.copy2(src, dst)
            changed.append(name)
        installed_records[name] = {
            "target": str(dst),
            "size": dst.stat().st_size,
            "sha256": sha256_file(dst),
            "source": str(sdir.name),
            "pre_existing_same_hash": name in already_same,
            "replaced_backup": replaced_backups.get(name, ""),
        }

    receipt_file = bdir / "installed_by_greenlight.json"
    receipt_file.write_text(
        json.dumps(
            {
                "installed_at": stamp,
                "plugins_dir": str(pdir),
                "pre_deploy_manifest": str(manifest_path),
                "files": installed_records,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    if not changed and len(already_same) == len(MANAGED_DLLS):
        msg = f"两个游戏数据插件已是当前暂存包（{sdir.name}）匹配版本，已登记备份清单（其他插件不受影响）。"
    else:
        msg = f"插件安装完成（来源 {sdir.name}）！已写入 {', '.join(changed or list(MANAGED_DLLS))}，原有其他插件未受影响。"
    return PluginOpResult(
        ok=True,
        code="installed",
        message=msg,
        changed_files=changed,
        backup_manifest=str(manifest_path),
        staged_dir=str(sdir),
    )


def uninstall_plugins(
    game_dir: Path | str | None,
    *,
    backup_dir: Path | None = None,
) -> PluginOpResult:
    """Safely uninstall only DLLs installed by RHODES NAV and restore any replaced backups."""
    if is_process_running("eurotrucks2.exe"):
        return PluginOpResult(
            ok=False,
            code="game_running",
            message="检测到《欧洲卡车模拟 2》正在运行！请先完全退出游戏后再卸载插件。",
        )

    bdir = backup_dir or default_backup_dir()
    receipt_file = bdir / "installed_by_greenlight.json"
    if not receipt_file.exists():
        return PluginOpResult(
            ok=False,
            code="no_receipt",
            message="未找到本工具的安装回执，无法自动卸载（为保障安全绝不会误删其他插件）。",
        )

    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    pdir = resolve_plugins_dir(game_dir) or Path(receipt.get("plugins_dir", ""))
    files = receipt.get("files", {})

    removed: list[str] = []
    restored: list[str] = []
    preserved: list[str] = []

    for name, info in files.items():
        dst = pdir / name
        bak_path_str = str(info.get("replaced_backup", "") or "")
        if not dst.exists():
            continue
        current_hash = sha256_file(dst)
        expected_hash = info.get("sha256")
        if current_hash != expected_hash:
            preserved.append(name)
            continue
        if bak_path_str and Path(bak_path_str).exists():
            shutil.copy2(Path(bak_path_str), dst)
            restored.append(name)
        else:
            dst.unlink()
            removed.append(name)

    if not preserved:
        receipt_file.unlink(missing_ok=True)

    parts = []
    if removed:
        parts.append(f"已移除 {', '.join(removed)}")
    if restored:
        parts.append(f"已从备份恢复旧版 {', '.join(restored)}")
    if preserved:
        parts.append(f"保留后续修改文件 {', '.join(preserved)}")
    if not parts:
        parts.append("目标文件已不存在")
    parts.append("第三方插件未受影响。")
    return PluginOpResult(
        ok=True,
        code="uninstalled",
        message="卸载/恢复完成：" + "；".join(parts),
        changed_files=removed + restored,
        preserved_files=preserved,
    )
