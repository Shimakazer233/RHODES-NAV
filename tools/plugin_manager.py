"""Safe plugin inspection, backup, authorized deployment, and verified rollback tool.

Guarantees (Section 2 & 7.2.4):
- Refuses to modify ETS2 plugins while `eurotrucks2.exe` is running.
- Records pre-existing plugin inventory + SHA-256 hashes before deploying.
- Never overwrites or removes third-party plugins (e.g. `soham_carplay.dll`).
- On rollback, removes ONLY files added by this tool and checks SHA-256 first so
  any files modified by the user later are preserved safely.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ets2_greenlight.win_shm import is_process_running  # noqa: E402


DEFAULT_GAME_PLUGINS = Path(r"D:\SteamLibrary\steamapps\common\Euro Truck Simulator 2\bin\win_x64\plugins")
STAGE_DIR = PROJECT_ROOT / "vendor" / "ets2la_sdk_1.62"
BACKUP_DIR = PROJECT_ROOT / "backups"
RECEIPT_FILE = BACKUP_DIR / "installed_by_greenlight.json"

MANAGED_DLLS = ("ets2la_plugin.dll", "scs-telemetry.dll")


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


def cmd_status(plugins_dir: Path) -> int:
    print(f"目标游戏插件目录: {plugins_dir}")
    print(f"ETS2 进程运行中: {'是' if is_process_running('eurotrucks2.exe') else '否'}")
    print("\n--- 暂存区待部署 DLL (ETS2LA 1.62) ---")
    for name in MANAGED_DLLS:
        src = STAGE_DIR / name
        if src.exists():
            print(f"  {name:<20} {src.stat().st_size:>8} B  SHA256={sha256_file(src)}")
        else:
            print(f"  {name:<20} [缺失]")

    print("\n--- 游戏插件目录现状 ---")
    inv = snapshot_plugins_dir(plugins_dir)
    if not inv:
        print("  (目录不存在或为空)")
    else:
        for name, meta in inv.items():
            if meta.get("type") == "directory":
                print(f"  [DIR]  {name}")
            else:
                print(f"  [FILE] {name:<20} {meta['size']:>8} B  SHA256={meta['sha256']}")

    conflicts = [name for name in MANAGED_DLLS if (plugins_dir / name).exists()]
    print(f"\n同名文件冲突: {conflicts if conflicts else '无'}")
    print(f"已安装回执存在: {'是' if RECEIPT_FILE.exists() else '否'}")
    return 0


def cmd_deploy(plugins_dir: Path, force_same_managed: bool = False) -> int:
    if is_process_running("eurotrucks2.exe"):
        print("错误：检测到 eurotrucks2.exe 正在运行！请先保存进度并正常退出游戏后再部署插件。")
        return 2

    for name in MANAGED_DLLS:
        if not (STAGE_DIR / name).exists():
            print(f"错误：暂存区缺少 {STAGE_DIR / name}")
            return 2

    plugins_dir.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    # Check for pre-existing files with same names
    for name in MANAGED_DLLS:
        dst = plugins_dir / name
        if dst.exists() and not force_same_managed:
            print(f"错误：目标目录已存在同名文件 {dst.name}，为防止误覆盖已中止。")
            return 3

    # Save pre-deploy inventory backup
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    pre_inv = snapshot_plugins_dir(plugins_dir)
    manifest_path = BACKUP_DIR / f"pre_deploy_inventory_{stamp}.json"
    manifest_path.write_text(
        json.dumps(
            {
                "timestamp": stamp,
                "plugins_dir": str(plugins_dir),
                "inventory": pre_inv,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    installed_records: dict[str, dict[str, object]] = {}
    for name in MANAGED_DLLS:
        src = STAGE_DIR / name
        dst = plugins_dir / name
        shutil.copy2(src, dst)
        installed_records[name] = {
            "target": str(dst),
            "size": dst.stat().st_size,
            "sha256": sha256_file(dst),
            "source": "ETS2LA/ETS2LA Assets/SDKs/1.62/Windows (commit 572e945b)",
        }

    RECEIPT_FILE.write_text(
        json.dumps(
            {
                "installed_at": stamp,
                "plugins_dir": str(plugins_dir),
                "pre_deploy_manifest": str(manifest_path),
                "files": installed_records,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"部署完成！已写入 {list(installed_records.keys())}，备份清单: {manifest_path.name}")
    return 0


def cmd_rollback(plugins_dir: Path) -> int:
    if is_process_running("eurotrucks2.exe"):
        print("错误：检测到 eurotrucks2.exe 正在运行！请先退出游戏后再执行还原。")
        return 2

    if not RECEIPT_FILE.exists():
        print("未找到本项目安装回执，无需或无法自动回滚（不会误删任何第三方插件）。")
        return 1

    receipt = json.loads(RECEIPT_FILE.read_text(encoding="utf-8"))
    files = receipt.get("files", {})
    removed: list[str] = []
    preserved: list[str] = []

    for name, info in files.items():
        dst = plugins_dir / name
        if not dst.exists():
            print(f"  [已不存在] {name}")
            continue
        current_hash = sha256_file(dst)
        expected_hash = info.get("sha256")
        if current_hash != expected_hash:
            print(f"  [保留] {name} 的哈希已被用户后续修改，按规范保留不删除。")
            preserved.append(name)
            continue
        dst.unlink()
        print(f"  [已移除] {name}")
        removed.append(name)

    if not preserved:
        RECEIPT_FILE.unlink(missing_ok=True)
    print(f"回滚完成：移除 {removed}，保留用户修改 {preserved}。第三方插件（如 soham_carplay.dll）未受影响。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ETS2 信号灯插件安全检查/部署/回滚工具")
    parser.add_argument("--plugins-dir", default=str(DEFAULT_GAME_PLUGINS), help="ETS2 bin/win_x64/plugins 目录")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true", help="只读查看插件状态与哈希")
    group.add_argument("--deploy", action="store_true", help="在游戏关闭且获得授权后部署 1.62 DLL")
    group.add_argument("--rollback", action="store_true", help="安全卸载本项目新增的 DLL")
    args = parser.parse_args()

    pdir = Path(args.plugins_dir)
    if args.status:
        return cmd_status(pdir)
    if args.deploy:
        return cmd_deploy(pdir)
    return cmd_rollback(pdir)


if __name__ == "__main__":
    raise SystemExit(main())
