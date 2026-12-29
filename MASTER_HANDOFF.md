# RHODES NAV · 项目总交接与维护手册（MASTER_HANDOFF）

> 更新日期：2026-12-29  
> 当前版本：`v1.0.1-beta`（实车验收通过，修复远距离预告、多方向 PPD 信号灯绑定、路口距离回跳并新增地图索引失效自动重建）  
> 项目自有源代码采用 [GNU GPL 第 3 版](LICENSE)（`GPL-3.0-only`）。第三方组件和语音素材请参阅[各自的许可](docs/THIRD_PARTY_LICENSES.md)。

---

## 1. 项目定位与当前进度总览

**RHODES NAV** 是一款面向 Windows 64 位单人《欧洲卡车模拟 2》（ETS2 `1.62.x`）的外部只读信号灯与绿波辅助工具。

| 模块 | 当前状态 | 说明 |
|---|---|---|
| 共享内存只读采集 | 已完成并通过实机检验 | `Local\SCSTelemetry`、`Local\ETS2LASemaphore`、`Local\ETS2LARoute`、`Local\ETS2LACamera` |
| 停车提前 5 秒中文播报 | 已完成并通过实机检验 | 防抖/去重/迟停/跳变/多相位冲突静音/独立 `winmm waveOut` 不打断电台 |
| 双行路口实时预览（A + B） | 已完成并通过实机/离线检验 | 停车锁定 A、实时刷新 B、驶出 A 后递补、弯道与改道清理 |
| 本机全图索引 + DLC 自动识别 | 已完成并实测 | 支持 HashFS v1/v2 与 ZIP，按内容自动识别官方地图 DLC（含冰岛/北欧地平线及未来新 DLC）与启用 Mod，带缓存与损坏回退 |
| 绿波车速建议（单/双路口） | 已完成并实测 | 读取地图国家信号灯配时（首次经过即生效 + 实时倒计时核验）+ 跨会话实测学习持久化 |
| 自定义语音包与普通话拼接 | 已完成并实测 | 本机离线 WAV/MP3/文件夹/ZIP 安全导入、1~99 拼接、单条替换即时生效、停车高优先级抢占 |
| 极简驾驶悬浮窗 + 初始化向导 | 已完成并实测 | 无边框/半透明/置顶/鼠标穿透/不抢焦点/无灯平滑隐藏/自由拖动缩放/位置记忆/中文三步向导 |
| 插件一键管理与独立更新 | 已完成并实测 | 游戏运行保护、SHA-256 备份清单、多版本 `vendor/ets2la_sdk_*` 自动匹配与界面导入更新 |
| 绿色便携版打包（PyInstaller） | 已完成并发布 Release | `onedir` 模式免 Python 运行，内置 `miniaudio` 解码、HachiMic 官方预设 AI 合成语音（已移除 Windows TTS 音频）与 `LICENSE`，并附 SHA-256 校验文件 |

---

## 2. 代码架构地图

```text
src/ets2_greenlight/
├── __init__.py          # 版本号 (1.0.1-beta)
├── __main__.py          # python -m ets2_greenlight 入口
├── cli.py               # 命令行调度（ui/probe/record/selfcheck/test-audio/replay/build-map）+ 单实例中文提示
├── config.py            # 配置加载/校验/持久化 + PyInstaller frozen 根目录自动识别
├── win_shm.py           # Windows 共享内存映射、进程检测、单实例互斥锁
├── models.py            # 遥测/信号灯/路线/匹配/计时/预览/绿波/语音统一数据模型
├── geometry.py          # 航向、四元数朝向、相对纵横向坐标与转弯角计算
├── readers/             # 只读共享内存解析器（telemetry / semaphore / route / camera）
├── scs_archive.py       # 纯 Python 只读 SCS HashFS v1/v2 + CityHash64 + ZIP 叠层虚拟文件系统
├── scs_map_parser.py    # ETS2 v907 .base 扇区、v25 .ppd 预制体、国家与 semaphore_profile*.sii 解析
├── map_builder.py       # 自动识别游戏目录/DLC内容/Mod + 后台 SQLite 建图 + 原子热替换
├── map_index.py         # SQLite O(1) 路线投影、弧长累计、停止线估算、PPD 绑定与配时查询
├── matcher.py           # 停车近场车道与目标信号灯匹配 + 多相位冲突判定
├── timing.py            # 倒计时验证、跨会话配时持久化与地图配时核验兜底
├── state_machine.py     # 停车提前 5 秒播报状态机
├── preview.py           # 独立 A/B 双行路口实时预览引擎
├── green_wave.py        # 单/双路口绿波区间算法、运动学校验与即时撤销控制
├── voice_pack.py        # 本机离线语音包管理、WAV/MP3 归一化、安全 ZIP 导入与 1~99 普通话拼接
├── audio.py             # Windows winmm waveOut 优先级异步播放器
├── plugin_ops.py        # 游戏插件状态检测、按版本匹配、导入更新、一键安装、备份与安全卸载
├── driving_hud.py       # 极简驾驶悬浮窗（Win32 穿透/不抢焦点/平滑淡入淡出/拖动缩放）
├── setup_wizard.py      # 首次启动中文三步初始化向导与插件管理弹窗
├── ui.py                # 完整设置与开发模式主界面 + 语音与地图管理窗口
├── engine.py            # 10 Hz 核心调度引擎与可选本机状态 HTTP 接口
├── recorder.py          # v1.1 紧凑 JSONL 会话录制器（含完整路线快照）
└── replay.py            # 离线回放与提前量/预览/绿波评估器
```

辅助脚本与测试：
- `scripts/rhodes_nav_entry.py`、`scripts/rhodes_nav.spec`、`scripts/build_portable_release.py`：PyInstaller `onedir` 打包与洁净审计脚本。
- `tools/plugin_manager.py`、`tools/generate_voice.py`、`tools/generate_synthetic_sample.py`：CLI 辅助工具。
- `tests/`：9 个测试模块，共 **55 项**自动化单元测试。

---

## 3. 开发验证与打包命令

```powershell
# 1. 运行全量 55 项自动化单元测试（无需手动配置环境变量）
python -m unittest discover -s tests -v

# 2. 运行全面自检
$env:PYTHONPATH = "src"
python -m ets2_greenlight --mode selfcheck

# 3. 命令行重建本机全图索引
python -m ets2_greenlight --mode build-map

# 4. 启动图形界面（完整设置模式 + 极简驾驶模式）
python -m ets2_greenlight --mode ui

# 5. 构建 Windows 64 位绿色便携版 ZIP（需本机安装 pyinstaller、miniaudio，并备好 vendor DLL 与内置语音包）
python scripts\build_portable_release.py
```

---

## 4. 后续维护与版本演进指引

### A. 欧卡 2 新增地图 DLC 或地图 Mod
- 无需修改代码。`map_builder.py` 会按内容自动识别新增的 `.scs` 地图 DLC（并缓存未变化文件的扫描结果，热启动约十余毫秒），玩家在界面点击 **「重建地图索引」** 即可。

### B. 欧卡 2 大版本升级（例如 1.62 → 1.63）
1. **插件更新（无需重编 EXE）**：从上游 `ETS2LA/ETS2LA` 获取适配新版本的 `ets2la_plugin.dll`（及必要时的 `scs-telemetry.dll`），在程序界面点击 **「插件与向导 -> 导入新版插件」**，或直接放入 `vendor/ets2la_sdk_1.63/` 即可自动匹配。
2. **共享内存结构检查**：仅当 ETS2LA 上游改动共享内存结构体字段偏移时，才需同步更新 `src/ets2_greenlight/readers/*.py`。
3. **地图格式版本号检查**：仅当 SCS 升级 `.base`（当前 v907）或 `.ppd`（当前 v25）二进制版本号时，才需更新 `src/ets2_greenlight/scs_map_parser.py` 并递增 `map_builder.py` 中的 `PARSER_VERSION`。

### C. 公开发布前的检查事项
1. **默认语音署名与规范复核**：
   - 绿色便携版内置的 19 条默认语音及兜底提示音均统一使用 [HachiMic（哈基麦）](https://github.com/Hajimi0721owo/HachiMic) 官方预设音色（AI 合成，依据其 `presets/LICENSE.md` 允许用于游戏及相关作品并发行），已彻底替换移除 Windows 系统 TTS 音频。公开发布时请保持 AI 合成标识与 HachiMic 来源署名。
2. **核对发行许可**：发行包中应附上根目录的 `LICENSE` 和第三方许可声明。发布二进制文件时，提供该构建对应的完整源代码及构建脚本。
3. **公开发布红线复核**：确认仓库与安装包中均不包含 `*.sqlite`、个人配置路径、个人录音、`logs/`、`backups/` 与任何凭据。
