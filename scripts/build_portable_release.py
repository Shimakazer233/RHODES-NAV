"""Build one versioned portable ZIP and its file inventory. Sign the final bytes separately."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ets2_greenlight.voice_pack import (
    CLIP_SCRIPTS_ZH,
    GREENWAVE_ACTION_CLIP_KEYS,
    SPEED_LIMIT_CLIP_KEYS,
)


from ets2_greenlight.update_release import TAG, TRUSTED_KEYS, SIGNING_KEY_ID, encode
from ets2_greenlight.update_package import FILES, MAIN, HELPER, layout

RELEASE_VERSION = TAG
RELEASE_NAME = f"RHODES_NAV_{RELEASE_VERSION}_win64"
BUILD_WORK = ROOT / "build" / "pyinstaller"
DIST_ROOT = ROOT / "dist"
RELEASE_DIR = DIST_ROOT / RELEASE_NAME
ZIP_PATH = DIST_ROOT / f"{RELEASE_NAME}.zip"
SHA256_PATH = DIST_ROOT / f"{RELEASE_NAME}.zip.sha256"
SPEC_PATH = ROOT / "scripts" / "rhodes_nav.spec"


README_PORTABLE_ZH = f"""================================================================
  RHODES NAV {RELEASE_VERSION} · 欧卡2 信号灯、绿波与高速导航助手（绿色便携版）
================================================================

【行车日志与离线复盘】
- 在「实时运行诊断」点击「导出行车日志」，选择驾驶会话和 ZIP 保存位置，运行中也可导出。
- 逐帧数据默认循环保留最近 5 段，每段最多 20 MiB，关键事件独立保存。导出前可查看实际覆盖时间。
- 文件经本机脱敏，含游戏内驾驶轨迹及遥测数据，请按需私下分享。回放命令 RHODES_NAV.exe --mode replay --input "行车日志.zip"

【高速收费站提前提醒】
- 在设置页启用「高速收费站提醒」，需要语音时另开「收费站语音播报」。两项默认关闭。
- 首次启用会在后台准备 v5 收费附表，旧版自动重建，无须手动清理。就绪后设置导航并进入驾驶模式，最远在入口前 800 米显示距离。
- 提醒仅表示前方有收费广场。临近分岔时需先确认路线，可能较晚提示或跳过。
- 智能兼容会按当前区域及沿途道路可信度自动降级与恢复。纯 SDK 模式停用收费站提醒。
- 收费站语音试听命令 RHODES_NAV.exe --mode test-audio --event toll_ahead

【适用环境】
- Windows 10 / 11（64 位）
- 《欧洲卡车模拟 2》（Euro Truck Simulator 2）单机 1.62.x 版本
- 免安装 Python，解压到任意非系统受保护目录后双击 RHODES_NAV.exe 即可运行

【首次使用 3 步上手】
1. 解压本压缩包到任意文件夹（例如 D:\\RHODES_NAV\\）。
2. 双击运行 RHODES_NAV.exe，首次启动会自动弹出中文初始化向导：
   - 第 1 步：自动识别你的欧卡2 游戏目录（如未识别可点「手动选择目录」）。
   - 第 2 步：退出欧卡2 后点「一键安装插件」（只读插件，自动备份，不影响其他插件）。
   - 第 3 步：向导自动扫描本机游戏文件构建轻量地图索引（约 15～20 秒）。
3. 完成后启动欧卡2（首次会弹出 SDK 插件确认框，点确认），点击界面右上角
   「进入极简驾驶模式」即可开始跑车！

【更新与旧版导入】
{"" if TRUSTED_KEYS else "仅供测试，缺少正式公钥，自动安装已禁用。"}
- 首次解压到独立空目录。启动前可复制旧 config/default_config.json 及 data/voice_packs 中自建文件夹。
  保留新版 builtin_default，不覆盖新版运行库或 DLL。外部语音目录继续使用原路径。
- 选择「检查更新」，确认「立即更新」后下载并重启。可自行开启每天一次的启动检查。
- 意外中断时退出助手，在安装目录旁最新的 RHODES-更新恢复-编号 内双击 RHODES_Updater.exe。
  此处的 backup 是完整旧版。确认新版正常后再清理该恢复目录。

【三种运行模式与动态降级说明】
- 标准模式（默认）：使用完整可信地图索引，遇到受保护/加密关键拓扑时保守中止并提示选择。
- 智能兼容模式（实验性）：允许隔离受保护/缺失资源构建 Schema v2.3 部分索引，启用 cautious_partial
  策略，按路口预览、高速出口、前方降限各自所需距离独立判断可信度，进入不可信路段立即降级至纯 SDK，
  驶回可信路段经稳定确认（行驶 ≥2s 且 ≥50m，或停车 ≥3s）后自动恢复；首次启用需确认风险提示。
  （注：ProMods + Beyond + RIW + WBPD 等多地图组合尚未完成完整实车验证，请勿视为已验证结论。）
- 纯 SDK 兼容模式：完全隔离静态地图索引（最高优先级），保留红绿灯、绿波、当前限速与超速提示。
- 诊断抽屉增强：实时显示车辆实际世界坐标、所在扇区及可信状态、自由摄像机坐标与脱离提示
  （避免控制台 goto 后未按 F9/Ctrl+F9 传送车辆导致误判）、隔离扇区数、各功能可用性与恢复进度。

【选择纯 SDK】
- 在向导或「语音与地图」中选择纯 SDK。保留磁盘文件，停用静态配时、高速出口和前方降限。
- 红绿灯、实时绿波、会话内周期学习、当前限速与超速视觉提醒仍可用。切回标准或智能后重新校验。
- 未获得可验证的激活清单或缺包时等待环境恢复。受保护内容按可读性隔离或停止，智能模式需手动选择。

【v1.3.1-beta 诊断增强与加密模组隔离说明】
- 持久化运行日志：软件运行日志与完整异常堆栈自动落盘至 `logs\\app.log`（支持按大小自动轮转），
  并自动脱敏 Windows 用户名、个人用户目录、计算机名与 ETS2 档案名，纯本机保存、绝不联网上传。
- 地图索引构建失败专项报告：构建失败时自动生成 `logs\\map_build_failure_latest.json`，详细记录
  失败阶段、涉事 Mod 名称/脱敏档案路径/内部文件路径、系统语言、默认编码、目录权限及环境信息。
- 加密模组异常隔离：遇到加密 `.zip`/`.scs` 档案时不尝试破解或解密；非拓扑辅助文件存在可读低优先级
  同名文件时安全回退并记录提示；如加密文件覆盖关键地图拓扑且缺失数据会影响拓扑正确性，则明确提示
  兼容性风险并中止构建，禁止静默生成错误索引。
- 一键导出诊断报告：在初始化向导左下角、「语音与地图」窗口、「诊断」抽屉中均可导出诊断包
  生成脱敏 ZIP 压缩包；也可直接双击本目录 `导出故障诊断报告.bat` 一键导出。

【v1.2.0-beta 全新绿波通行 V2 说明】
- 全面重构绿波车速推荐算法：支持适当温和加速、保持车速与平缓减速，以连续可通行速度区间 +
  方向箭头（↑ / → / ↓）呈现，减少对精确控速的依赖。
- 优化低速爬行问题，保留温和降速上限（20% / 10 km/h）与最大温和提速上限（+10 km/h），并计入
  反应时间、加减速运动学与距离误差校验。
- 新增近距离启绿模式（独立开关，默认开启）：距停止线 ≤ 150 米且 12 秒内转绿时放宽限速比例
  下限至 18 km/h，并在转绿瞬间平滑延续，减少转绿时卡片闪烁。
- 优化双路口连续绿波与单路口自动降级、转弯路口显示逻辑、限速数据短暂缺失容错及语音防截断。
- 新增「稍加速 / 稍减速 / 保持车速」三条 HachiMic 动作引导语音（内置共 36 条），取消具体车速
  数字播报；绿波建议仅供驾驶参考，尚未考虑前方实际排队车辆及复杂交通状况。

【v1.1.0-beta 高速导航与可视化 HUD 说明】
- 高速出口提前语音提醒、高速主路直行确认、高速互通立交分流提醒与连续出口主次协同。
- 默认 HUD 提前显示距离为 1000 米（1:1 游戏世界沿路距离，区别于游戏 GPS 的 1:19 缩放里程），
  支持自定义 300～1800 米，并采用程序绘制矢量导航箭头，与红绿灯 HUD 视觉统一、零遮挡堆叠。
- 默认语音采用动态提前量：clamp(车速 × 28秒 + 40米, 350米, 900米)，支持自定义提前秒数（5～60秒）
  及固定世界距离（200～1000米）。
- 高速导航总开关、高速语音、高速 HUD、主路直行图标、主路直行语音均可独立开启或关闭；
  关闭语音后仍可单独保留高速可视化 HUD。

【旧版本升级与地图索引自动重建说明】
- 请先退出旧程序，备份 config 和 data，保留个人配置和自定义语音。2.1 / 2.2 旧库仅供离线检查。
- 运行时需要当前游戏环境、Schema 2.3、解析器 v6 及完整信任信息。校验失败时先用 SDK，按环境重建。
- 移除模组后进入游戏使日志更新，助手重新检测。旧版通用配时缓存需重新学习。
- 升级配置时保留你主动修改过的所有自定义参数；限速辅助总开关默认关闭，需手动勾选开启。

【驾驶模式快捷键】
- Ctrl + Alt + L ：解锁 / 锁定极简悬浮窗（解锁后可拖动移动、滚轮缩放、Shift+滚轮调透明度）
- Ctrl + Alt + S ：随时呼出 / 收起完整设置与开发窗口（也可点任务栏图标恢复）

【限速辅助说明（默认关闭，需手动勾选开启）】
- 设置入口：打开主界面「限速辅助」卡片，勾选总开关「限速辅助」后可独立选择：
  1. 道路限速提示（前方降限预告 + 右上角双圆限速牌 + 未预告时的入段降限提示），其下包含独立的「限速语音播报」子开关（默认开启；关闭后保留全部视觉提示，仅禁用限速相关语音）
  2. 超速视觉提醒（仅按当前已生效限速触发无声圆形限速牌，持续超速计时结束后自动隐藏并锁定静默）
- 参数可调：超速容忍值（默认 5 km/h，0–20）、入段显示时长（默认 5 s，2–10）、超速显示时长（默认 8 s，3–15）。
- 提前预警数据来源：基于本机游戏地图 Schema v2.3 索引中的带方向/高度限速标志与国家卡车/英制定义沿导航路线匹配；
  首次使用或从旧索引升级时请在「语音与地图」点击「后台重建地图索引」以启用前方降限预告。

【自定义语音包】
- 打开完整设置窗口 -> 点击「语音与地图」即可「导入语音包」或「替换这一条」
- 支持本机离线 WAV / MP3 / 文件夹 / ZIP，绝不上传个人录音，绝不删除原文件
- 内置 52 条默认中文语音（含收费站提醒、12 档限速预告整句、3 条限速拼接短语、3 条绿波 V2 动作短句与 15 条高速导航语音），空白语音包模板位于本目录的 voice_pack_template\\
- 独立试听限速辅助语音：双击本目录的 `试听限速辅助语音.bat`（或命令行运行 `RHODES_NAV.exe --mode test-audio --event speed_limit_all`）
- 独立试听绿波 V2 三条语音：双击本目录的 `试听绿波V2语音.bat`（或命令行运行 `RHODES_NAV.exe --mode test-audio --event greenwave_v2_all`）

【安全卸载与独立更新游戏插件】
- 卸载：先退出欧卡2，在「插件与向导」窗口点击「卸载 / 还原备份」即可干净还原。
- 未来欧卡2 大版本升级（如 1.63）：无需重装本软件，直接点击「导入新版插件」导入新版
  ETS2LA DLL/ZIP（或在 vendor\\ 下放入 ets2la_sdk_1.63\\），再点「一键安装插件」即可。
- 地图 DLC 自动适配：新购官方地图 DLC 或地图 Mod 只需在界面点「重建地图索引」即可自动识别。

【合规、开源许可、语音来源与隐私说明】
- 驾驶辅助离线运行。仅主动检查、下载或自行开启启动检查时连接 Gitee，个人资料留在本机。
- 本软件自有源代码遵循 GNU GPL v3.0（GPL-3.0-only），许可证全文见本目录 LICENSE。
- 内置默认中文语音（52 条）由开源项目 HachiMic（哈基麦）官方预设音色 AI 合成生成，依官方预设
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
    """Hard gate ensuring ZERO local caches, logs, personal configs/voices, or dev files leaked in."""
    forbidden_top = ("logs", "backups", "tests", "samples", ".git", "tools", "src", "scratch")
    for name in forbidden_top:
        if (release_dir / name).exists():
            raise RuntimeError(f"Release audit failed: forbidden directory present: {name}")

    # Verify data/voice_packs contains ONLY builtin_default (zero personal voice packs!)
    vpacks_dir = release_dir / "data" / "voice_packs"
    if not vpacks_dir.exists():
        raise RuntimeError("Release audit failed: data/voice_packs missing")
    pack_children = sorted(p.name for p in vpacks_dir.iterdir())
    if pack_children != ["builtin_default"]:
        raise RuntimeError(f"Release audit failed: unexpected entries in data/voice_packs: {pack_children}")

    for p in release_dir.rglob("*"):
        rel = p.relative_to(release_dir)
        # Skip PyInstaller's own _internal runtime dir
        if rel.parts and rel.parts[0] == "_internal":
            continue
        low = p.name.lower()
        if low.endswith((".sqlite", ".sqlite.tmp", ".sqlite-wal", ".sqlite-shm", ".jsonl", ".bak", ".tmp", ".log")):
            raise RuntimeError(f"Release audit failed: forbidden runtime/log file leaked: {rel}")
        if low in ("verified_timings.json", "dlc_scan_cache.json", "control", "settings.json"):
            raise RuntimeError(f"Release audit failed: personal local cache leaked: {rel}")
        if "__pycache__" in rel.parts or low.endswith(".pyc"):
            raise RuntimeError(f"Release audit failed: pycache leaked: {rel}")

    # Verify clean config has no personal game directory and starts with first_run_completed=False
    cfg_path = release_dir / "config" / "default_config.json"
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    if cfg_data.get("first_run_completed") is not False:
        raise RuntimeError("Release audit failed: default_config.json must have first_run_completed=false")
    if cfg_data.get("map_runtime_mode") != "standard":
        raise RuntimeError("Release audit failed: default_config.json must have map_runtime_mode='standard'")
    if cfg_data.get("map_compat_mode") is not False:
        raise RuntimeError("Release audit failed: default_config.json must have map_compat_mode=false")
    if cfg_data.get("smart_compat_notice_ack") is not False:
        raise RuntimeError("Release audit failed: default_config.json must have smart_compat_notice_ack=false")
    if cfg_data.get("ets2_game_dir") or cfg_data.get("ets2_docs_dir"):
        raise RuntimeError("Release audit failed: default_config.json contains hardcoded personal path")
    if cfg_data.get("highway_exit_config_version") != 2:
        raise RuntimeError("Release audit failed: default_config.json missing Phase 3 highway config v2")
    if cfg_data.get("speed_assist_enabled") is not False:
        raise RuntimeError("Release audit failed: default_config.json must have speed_assist_enabled=false")
    if cfg_data.get("road_limit_notice_enabled") is not True or cfg_data.get("road_limit_voice_enabled") is not True:
        raise RuntimeError("Release audit failed: default_config.json road limit notice/voice defaults invalid")
    if cfg_data.get("overspeed_visual_enabled") is not True:
        raise RuntimeError("Release audit failed: default_config.json overspeed_visual_enabled must default to true")

    # Verify required portable assets exist
    required = [
        "RHODES_NAV.exe",
        "LICENSE",
        "config/default_config.json",
        "assets/audio/green_soon_zh.wav",
        "data/voice_packs/builtin_default/manifest.json",
        "data/voice_packs/builtin_default/AUDIO_PROVENANCE.json",
        "试听绿波V2语音.bat",
        "试听限速辅助语音.bat",
        "导出故障诊断报告.bat",
        "voice_pack_template/manifest.json",
        "voice_pack_template/台词参考_README.txt",
        "vendor/ets2la_sdk_1.62/ets2la_plugin.dll",
        "vendor/ets2la_sdk_1.62/scs-telemetry.dll",
        "vendor/ets2la_sdk_1.62/plugin_manifest.json",
        "docs/THIRD_PARTY_LICENSES.md",
        "README_使用说明.txt",
    ]
    for r in required:
        if not (release_dir / r).exists():
            raise RuntimeError(f"Release audit failed: missing required asset {r}")

    # Verify ALL 52 builtin default voice clips exist in manifest AND processed/*.wav!
    builtin_dir = release_dir / "data" / "voice_packs" / "builtin_default"
    manifest_data = json.loads((builtin_dir / "manifest.json").read_text(encoding="utf-8"))
    provenance = json.loads((builtin_dir / "AUDIO_PROVENANCE.json").read_text(encoding="utf-8"))
    actions = {clip["key"] for clip in provenance.get("greenwave_v2_clips", [])}
    if provenance.get("total_clips") != len(CLIP_SCRIPTS_ZH) or actions != set(GREENWAVE_ACTION_CLIP_KEYS):
        raise RuntimeError("Release audit failed: incompatible audio provenance")
    clips_map = manifest_data.get("clips", {})
    missing_clips = [k for k in CLIP_SCRIPTS_ZH if k not in clips_map]
    if missing_clips:
        raise RuntimeError(f"Release audit failed: builtin_default missing clips: {missing_clips}")
    if len(clips_map) != len(CLIP_SCRIPTS_ZH):
        raise RuntimeError(f"Release audit failed: expected {len(CLIP_SCRIPTS_ZH)} clips, got {len(clips_map)}")
    for k in GREENWAVE_ACTION_CLIP_KEYS:
        if k not in clips_map:
            raise RuntimeError(f"Release audit failed: missing V2 green wave action clip: {k}")
    for k in SPEED_LIMIT_CLIP_KEYS:
        if k not in clips_map:
            raise RuntimeError(f"Release audit failed: missing speed limit clip: {k}")
    for k, meta in clips_map.items():
        rel_p = meta.get("rel_processed", "")
        if not rel_p or not (builtin_dir / rel_p).exists():
            raise RuntimeError(f"Release audit failed: missing processed audio for {k}: {rel_p}")

    toll = provenance.get("toll_clip", {})
    if (toll.get("text") != CLIP_SCRIPTS_ZH["toll_ahead"]
            or toll.get("file") != clips_map["toll_ahead"].get("rel_processed")
            or _compute_sha256(builtin_dir / toll["file"]).lower() != toll.get("sha256")):
        raise RuntimeError("Release audit failed: toll_ahead.wav provenance mismatch")

    # Verify fallback green_soon_zh.wav uses the HachiMic preset ready.wav (zero Windows TTS bundled)
    ready_wav = builtin_dir / "processed" / "ready.wav"
    fallback_wav = release_dir / "assets" / "audio" / "green_soon_zh.wav"
    if ready_wav.read_bytes() != fallback_wav.read_bytes():
        raise RuntimeError("Release audit failed: fallback green_soon_zh.wav does not match HachiMic ready.wav")


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def main() -> int:
    print(f"=== 构建 {RELEASE_NAME} ===")
    if any(path.exists() for path in (RELEASE_DIR, ZIP_PATH, SHA256_PATH)):
        raise FileExistsError("同名候选已存在，请在独立源码副本构建，保留历史包")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if TRUSTED_KEYS:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(TRUSTED_KEYS[SIGNING_KEY_ID]))
    else:
        print("仅供测试，未配置正式公钥")
    builtin = ROOT / "data" / "voice_packs" / "builtin_default"
    if not (builtin / "AUDIO_PROVENANCE.json").is_file():
        raise FileNotFoundError("缺少内置语音来源记录，请先运行 scripts/prepare_test_resources.py")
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
    (RELEASE_DIR / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "config" / "config.example.json", RELEASE_DIR / "config" / "default_config.json")

    # Builtin default voice pack (52 HachiMic official preset AI-synthesized clips; ONLY builtin_default)
    builtin_dst = RELEASE_DIR / "data" / "voice_packs" / "builtin_default"
    _copy_clean_tree(
        ROOT / "data" / "voice_packs" / "builtin_default",
        builtin_dst,
    )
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

    # Use HachiMic preset ready.wav as legacy fallback green_soon_zh.wav (zero Windows TTS bundled)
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

    # Licenses, standalone V2 voice audition script & user quick-start guide
    shutil.copy2(ROOT / "LICENSE", RELEASE_DIR / "LICENSE")
    (RELEASE_DIR / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "docs" / "THIRD_PARTY_LICENSES.md", RELEASE_DIR / "docs" / "THIRD_PARTY_LICENSES.md")
    (RELEASE_DIR / "README_使用说明.txt").write_text(README_PORTABLE_ZH, encoding="utf-8")
    (RELEASE_DIR / "试听绿波V2语音.bat").write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "cd /d \"%~dp0\"\r\n"
        "echo === 试听 RHODES NAV 绿波 V2 三条动作语音 (HachiMic kimi) ===\r\n"
        "\"%~dp0RHODES_NAV.exe\" --mode test-audio --event greenwave_v2_all\r\n"
        "pause\r\n",
        encoding="utf-8",
    )
    (RELEASE_DIR / "试听限速辅助语音.bat").write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "cd /d \"%~dp0\"\r\n"
        "echo === 试听 RHODES NAV 限速辅助 12 档整句及拼接样例 (HachiMic kimi) ===\r\n"
        "\"%~dp0RHODES_NAV.exe\" --mode test-audio --event speed_limit_all\r\n"
        "pause\r\n",
        encoding="utf-8",
    )
    (RELEASE_DIR / "导出故障诊断报告.bat").write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "cd /d \"%~dp0\"\r\n"
        "echo === RHODES NAV 本地故障诊断报告一键导出（已自动脱敏，仅保存在本机）===\r\n"
        "\"%~dp0RHODES_NAV.exe\" --mode export-diagnostics\r\n"
        "if errorlevel 1 (\r\n"
        "  echo 导出失败，请检查当前目录写入权限。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "set \"LATEST_ZIP=\"\r\n"
        "for /f \"delims=\" %%F in ('dir /b /o-d \"%~dp0logs\\diagnostics\\RHODES_NAV_diag_*.zip\" 2^>nul') do (\r\n"
        "  if not defined LATEST_ZIP set \"LATEST_ZIP=%~dp0logs\\diagnostics\\%%F\"\r\n"
        ")\r\n"
        "if defined LATEST_ZIP (\r\n"
        "  echo 诊断报告已导出至：%LATEST_ZIP%\r\n"
        "  explorer /select,\"%LATEST_ZIP%\"\r\n"
        ") else (\r\n"
        "  echo 诊断报告已导出至 logs\\diagnostics\\ 目录。\r\n"
        ")\r\n"
        "pause\r\n",
        encoding="utf-8",
    )

    # Both entry points use this exact frozen runtime. The helper is copied out before switching.
    shutil.copyfile(RELEASE_DIR / MAIN, RELEASE_DIR / HELPER)
    from importlib.metadata import distribution
    licenses = RELEASE_DIR / "docs/cryptography"
    licenses.mkdir()
    package = distribution("cryptography")
    for resource in package.files or ():
        if resource.name.startswith("LICENSE") and ".dist-info" in str(resource):
            shutil.copyfile(package.locate_file(resource), licenses / resource.name)
    if not (licenses / "LICENSE").exists():
        raise RuntimeError("缺少 cryptography 许可证")

    # 3. Audit cleanliness & 52-clip completeness before zipping
    _audit_release_dir(RELEASE_DIR)
    print(f"发布目录合规、洁净与 {len(CLIP_SCRIPTS_ZH)} 条语音完整性检查: 通过")

    files = {}
    for path in sorted(RELEASE_DIR.rglob("*")):
        if path.is_file():
            if path.suffix.lower() in (".key", ".pem", ".pfx", ".p12", ".dpapi", ".log", ".env"):
                raise RuntimeError(f"禁止打包敏感文件 {path.name}")
            files[path.relative_to(RELEASE_DIR).as_posix()] = _compute_sha256(path).lower()
    inventory = dict(project="RHODES-NAV", version=TAG, signing_key=SIGNING_KEY_ID,
                     trusted_keys=TRUSTED_KEYS, files=files)
    (RELEASE_DIR / FILES).write_bytes(encode(inventory))
    layout(RELEASE_DIR, TAG, full=True)
    shutil.copyfile(RELEASE_DIR / FILES, DIST_ROOT / f"{RELEASE_NAME}.files.json")

    # 4. Create distributable ZIP & SHA-256 checksum file
    file_count = 0
    with zipfile.ZipFile(ZIP_PATH, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(RELEASE_DIR.rglob("*")):
            if p.is_file():
                arc = Path(RELEASE_NAME) / p.relative_to(RELEASE_DIR)
                zf.write(p, arcname=arc.as_posix())
                file_count += 1

    sha256_hex = _compute_sha256(ZIP_PATH)
    SHA256_PATH.write_text(f"{sha256_hex}  {ZIP_PATH.name}\n", encoding="utf-8")

    zip_mb = ZIP_PATH.stat().st_size / (1024 * 1024)
    dir_mb = sum(p.stat().st_size for p in RELEASE_DIR.rglob("*") if p.is_file()) / (1024 * 1024)
    print(f"打包完成: {ZIP_PATH}")
    print(f"SHA-256 : {sha256_hex} -> {SHA256_PATH}")
    print(f"文件数: {file_count} | 解压后大小: {dir_mb:.2f} MB | ZIP 压缩包大小: {zip_mb:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
