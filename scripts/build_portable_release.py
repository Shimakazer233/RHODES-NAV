"""Build script for RHODES NAV v1.0.1-beta portable Windows x64 ZIP (PyInstaller onedir).

Strictly preserves all files in the source workspace (never deletes user configs,
local SQLite indexes, logs, backups, or tests), assembles only clean redistributable
assets into `dist/RHODES_NAV_v1.0.1-beta_win64/`, audits cleanliness, and zips to
`dist/RHODES_NAV_v1.0.1-beta_win64.zip`.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
RELEASE_NAME = "RHODES_NAV_v1.0.1-beta_win64"
BUILD_WORK = ROOT / "build" / "pyinstaller"
DIST_ROOT = ROOT / "dist"
RELEASE_DIR = DIST_ROOT / RELEASE_NAME
ZIP_PATH = DIST_ROOT / f"{RELEASE_NAME}.zip"
SPEC_PATH = ROOT / "scripts" / "rhodes_nav.spec"


README_PORTABLE_ZH = """================================================================
  RHODES NAV v1.0.1-beta · 欧卡2 信号灯与绿波驾驶助手（绿色便携版）
================================================================

【适用环境】
- Windows 10 / 11（64 位）
- 《欧洲卡车模拟 2》（Euro Truck Simulator 2）单机 1.62.x 版本
- 免安装 Python，解压到任意非系统受保护目录后双击 RHODES_NAV.exe 即可运行

【首次使用 3 步上手】
1. 解压本压缩包到任意文件夹（例如 D:\\RHODES_NAV\\）。
2. 双击运行 RHODES_NAV.exe，首次启动会自动弹出中文初始化向导：
   - 第 1 步：自动识别你的欧卡2 游戏目录（如未识别可点「手动选择目录」）。
   - 第 2 步：退出欧卡2 后点「一键安装插件」（只读插件，自动备份，不影响其他插件）。
   - 第 3 步：向导自动扫描本机游戏文件构建轻量地图索引（约 10～15 秒）。
3. 完成后启动欧卡2（首次会弹出 SDK 插件确认框，点确认），点击界面右上角
   「进入极简驾驶模式」即可开始跑车！

【旧版本升级与地图索引自动重建说明】
- v1.0.1-beta 将本地地图索引解析版本升级至 ets2_v907_ppd25_v3（修复多方向信号灯坐标与
  进出口绑定映射）。
- 如从 v1.0.0-beta 覆盖升级或沿用旧版 data\\map_index_v2.sqlite，程序启动时会自动检测
  旧索引已失效，在主界面状态栏及极简悬浮窗弹出提示，并在后台自动重建新版地图索引（约
  10～15 秒），全程无需手动操作，也不影响你的个人配置、语音包与已安装的游戏插件。
- 如需手动触发，也可随时在「语音与地图」中点击「重建地图索引」。

【驾驶模式快捷键】
- Ctrl + Alt + L ：解锁 / 锁定极简悬浮窗（解锁后可拖动移动、滚轮缩放、Shift+滚轮调透明度）
- Ctrl + Alt + S ：随时呼出 / 收起完整设置与开发窗口（也可点任务栏图标恢复）

【自定义语音包】
- 打开完整设置窗口 -> 点击「语音与地图」即可「导入语音包」或「替换这一条」
- 支持本机离线 WAV / MP3 / 文件夹 / ZIP，绝不上传个人录音，绝不删除原文件
- 空白语音包模板与台词清单位于本目录的 voice_pack_template\\

【安全卸载与独立更新游戏插件】
- 卸载：先退出欧卡2，在「插件与向导」窗口点击「卸载 / 还原备份」即可干净还原。
- 未来欧卡2 大版本升级（如 1.63）：无需重装本软件，直接点击「导入新版插件」导入新版
  ETS2LA DLL/ZIP（或在 vendor\\ 下放入 ets2la_sdk_1.63\\），再点「一键安装插件」即可。
- 地图 DLC 自动适配：新购官方地图 DLC 或地图 Mod 只需在界面点「重建地图索引」即可自动识别。

【合规、开源许可、语音来源与隐私说明】
- 仅只读消费本机游戏共享内存与本机正版游戏地图文件；不接管车辆、不改存档、不联网。
- 本软件自有源代码遵循 GNU GPL v3.0（GPL-3.0-only），许可证全文见本目录 LICENSE。
- 内置默认中文语音由开源项目 HachiMic（哈基麦）官方预设音色 AI 合成生成，依官方预设
  许可（https://github.com/Hajimi0721owo/HachiMic/blob/main/presets/LICENSE.md）免费随作品
  提供，不含 Windows 系统自带 TTS 音频；仅作本工具内提示使用，不得拆出单独售卖或用于收费代配。
- 第三方组件与开源许可详见 docs\\THIRD_PARTY_LICENSES.md。
"""


def _copy_clean_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
    )


def _audit_release_dir(release_dir: Path) -> None:
    """Hard gate ensuring ZERO local caches, logs, personal configs, or dev files leaked in."""
    forbidden_top = ("logs", "backups", "tests", "samples", ".git", "tools", "src")
    for name in forbidden_top:
        if (release_dir / name).exists():
            raise RuntimeError(f"Release audit failed: forbidden directory present: {name}")

    for p in release_dir.rglob("*"):
        rel = p.relative_to(release_dir)
        # Skip PyInstaller's own _internal runtime dir
        if rel.parts and rel.parts[0] == "_internal":
            continue
        low = p.name.lower()
        if low.endswith(".sqlite") or low.endswith(".sqlite.tmp") or low.endswith(".jsonl"):
            raise RuntimeError(f"Release audit failed: forbidden runtime file leaked: {rel}")
        if low in ("verified_timings.json", "dlc_scan_cache.json"):
            raise RuntimeError(f"Release audit failed: personal local cache leaked: {rel}")
        if "__pycache__" in rel.parts or low.endswith(".pyc"):
            raise RuntimeError(f"Release audit failed: pycache leaked: {rel}")

    # Verify clean config has no personal game directory and starts with first_run_completed=False
    cfg_path = release_dir / "config" / "default_config.json"
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    if cfg_data.get("first_run_completed") is not False:
        raise RuntimeError("Release audit failed: default_config.json must have first_run_completed=false")
    if cfg_data.get("ets2_game_dir") or cfg_data.get("ets2_docs_dir"):
        raise RuntimeError("Release audit failed: default_config.json contains hardcoded personal path")

    # Verify required portable assets exist
    required = [
        "RHODES_NAV.exe",
        "LICENSE",
        "config/default_config.json",
        "assets/audio/green_soon_zh.wav",
        "data/voice_packs/builtin_default/manifest.json",
        "voice_pack_template/manifest.json",
        "vendor/ets2la_sdk_1.62/ets2la_plugin.dll",
        "vendor/ets2la_sdk_1.62/scs-telemetry.dll",
        "docs/THIRD_PARTY_LICENSES.md",
        "README_使用说明.txt",
    ]
    for r in required:
        if not (release_dir / r).exists():
            raise RuntimeError(f"Release audit failed: missing required asset {r}")

    # Verify fallback green_soon_zh.wav uses the HachiMic preset ready.wav (zero Windows TTS bundled)
    ready_wav = release_dir / "data" / "voice_packs" / "builtin_default" / "processed" / "ready.wav"
    fallback_wav = release_dir / "assets" / "audio" / "green_soon_zh.wav"
    if ready_wav.read_bytes() != fallback_wav.read_bytes():
        raise RuntimeError("Release audit failed: fallback green_soon_zh.wav does not match HachiMic ready.wav")


def main() -> int:
    print(f"=== 构建 {RELEASE_NAME} ===")
    if RELEASE_DIR.exists():
        shutil.rmtree(RELEASE_DIR)
    if BUILD_WORK.exists():
        shutil.rmtree(BUILD_WORK)
    DIST_ROOT.mkdir(parents=True, exist_ok=True)

    # 1. Run PyInstaller onedir build
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(DIST_ROOT),
        "--workpath",
        str(BUILD_WORK),
        str(SPEC_PATH),
    ]
    print("执行 PyInstaller:", " ".join(cmd))
    res = subprocess.run(cmd, cwd=str(ROOT), check=False)
    if res.returncode != 0:
        print(f"PyInstaller 构建失败，退出码 {res.returncode}")
        return res.returncode

    # 2. Populate clean portable runtime files beside RHODES_NAV.exe
    # Clean default config from config.example.json
    (RELEASE_DIR / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "config" / "config.example.json", RELEASE_DIR / "config" / "default_config.json")

    # Builtin default voice pack (HachiMic official preset AI-synthesized voice; ONLY builtin_default)
    builtin_dst = RELEASE_DIR / "data" / "voice_packs" / "builtin_default"
    _copy_clean_tree(
        ROOT / "data" / "voice_packs" / "builtin_default",
        builtin_dst,
    )
    # Normalize packaged builtin_default manifest metadata accurately (HachiMic AI-synthesized voice)
    manifest_p = builtin_dst / "manifest.json"
    if manifest_p.exists():
        mdata = json.loads(manifest_p.read_text(encoding="utf-8"))
        mdata["name"] = "默认离线语音 (HachiMic 预设 · AI合成)"
        mdata["builtin"] = True
        mdata["voice_source"] = "HachiMic Official Preset (AI-synthesized)"
        mdata["voice_license_url"] = "https://github.com/Hajimi0721owo/HachiMic/blob/main/presets/LICENSE.md"
        for clip_meta in mdata.get("clips", {}).values():
            if isinstance(clip_meta, dict):
                clip_meta["custom"] = False
        manifest_p.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")

    # Use HachiMic preset ready.wav as legacy fallback green_soon_zh.wav (replaces Windows TTS completely)
    (RELEASE_DIR / "assets" / "audio").mkdir(parents=True, exist_ok=True)
    hachi_ready = builtin_dst / "processed" / "ready.wav"
    if not hachi_ready.exists():
        raise RuntimeError(f"Missing HachiMic ready.wav at {hachi_ready}")
    shutil.copy2(hachi_ready, RELEASE_DIR / "assets" / "audio" / "green_soon_zh.wav")

    # Blank custom voice pack template
    _copy_clean_tree(ROOT / "voice_pack_template", RELEASE_DIR / "voice_pack_template")

    # Staged MIT-licensed ETS2LA 1.62 read-only SDK DLLs + version manifest (independent of EXE!)
    (RELEASE_DIR / "vendor" / "ets2la_sdk_1.62").mkdir(parents=True, exist_ok=True)
    for fname in ("ets2la_plugin.dll", "scs-telemetry.dll", "plugin_manifest.json"):
        src_p = ROOT / "vendor" / "ets2la_sdk_1.62" / fname
        if src_p.exists():
            shutil.copy2(src_p, RELEASE_DIR / "vendor" / "ets2la_sdk_1.62" / fname)

    # Licenses & user quick-start guide
    shutil.copy2(ROOT / "LICENSE", RELEASE_DIR / "LICENSE")
    (RELEASE_DIR / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "docs" / "THIRD_PARTY_LICENSES.md", RELEASE_DIR / "docs" / "THIRD_PARTY_LICENSES.md")
    (RELEASE_DIR / "README_使用说明.txt").write_text(README_PORTABLE_ZH, encoding="utf-8")

    # 3. Audit cleanliness before zipping
    _audit_release_dir(RELEASE_DIR)
    print("发布目录合规与洁净检查: 通过")

    # 4. Create distributable ZIP
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    file_count = 0
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(RELEASE_DIR.rglob("*")):
            if p.is_file():
                arc = Path(RELEASE_NAME) / p.relative_to(RELEASE_DIR)
                zf.write(p, arcname=arc.as_posix())
                file_count += 1

    zip_mb = ZIP_PATH.stat().st_size / (1024 * 1024)
    dir_mb = sum(p.stat().st_size for p in RELEASE_DIR.rglob("*") if p.is_file()) / (1024 * 1024)
    print(f"打包完成: {ZIP_PATH}")
    print(f"文件数: {file_count} | 解压后大小: {dir_mb:.2f} MB | ZIP 压缩包大小: {zip_mb:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
