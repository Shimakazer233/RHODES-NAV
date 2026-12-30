# RHODES NAV · 项目总交接与维护手册（MASTER_HANDOFF）

> 更新日期：2026-12-30  
> 当前版本：`v1.2.0-beta`（多轮实车验收通过：全新绿波通行 V2 算法、近距离启绿模式与转绿平滑延续、限速暂保与语音防截断修复、36 条 HachiMic 默认语音包）  
> 项目自有源代码采用 [GNU GPL 第 3 版](LICENSE)（`GPL-3.0-only`）。第三方组件和语音素材请参阅[各自的许可](docs/THIRD_PARTY_LICENSES.md)。

---

## 1. 项目定位与当前进度总览

**RHODES NAV** 是一款面向 Windows 64 位单人《欧洲卡车模拟 2》（ETS2 `1.62.x`）的外部只读信号灯、绿波与高速导航辅助工具。

| 模块 | 当前状态 | 说明 |
|---|---|---|
| 共享内存只读采集 | 已完成并通过实机检验 | `Local\SCSTelemetry`、`Local\ETS2LASemaphore`、`Local\ETS2LARoute`、`Local\ETS2LACamera` |
| 停车提前 5 秒中文播报 | 已完成并通过实机检验 | 防抖/去重/迟停/跳变/多相位冲突静音/独立 `winmm waveOut` 播放中优先级抢占 |
| 双行路口实时预览（A + B） | 已完成并通过实机检验 | 停车锁定 A、实时刷新 B、驶出 A 后递补、弯道与改道清理、支持 6,000 节点长途路线 |
| 高速出口/分流/主路直行引擎 | 已完成并通过两轮实车验收 | 解耦独立状态机，1:1 游戏世界距离动态提前量（`28s+40m, 350~900m`）、车道连续性区分、连续出口主次协同、服务区默认静默、独立事件日志 |
| 高速导航矢量 HUD + 极简悬浮窗 | 已完成并通过实车验收 | 罗德岛蓝无边框/置顶/穿透/不抢焦点；纯 `tk.Canvas` 矢量箭头（零 Emoji）、渐进防抖取整、近距高对比、与红绿灯 HUD 无遮挡堆叠 |
| 本机全图索引 v2.1 + DLC 自动识别 | 已完成并实测 | Schema `2.1`（`ets2_v907_ppd25_v4`），增量表 `road_attrs` + `prefab_attrs`，兼容 HashFS v1/v2 与 ZIP，自动识别新增地图 DLC 与 Mod，过期自动后台重建 |
| 绿波通行 V2（单/双路口 + 近距启绿） | 已完成并多轮实车验收 | 连续速度区间+方向箭头、1D 运动学校验、防龟速与防阶梯降速、近距离启绿模式（≤150m & ≤12s，18 km/h 底线，独立开关）及转绿平滑延续、限速短暂缺失容错、地图配时+跨会话学习 |
| 自定义语音包与动作语音引导 | 已完成并实测 | 内置 36 条 HachiMic `kimi` AI 合成中文语音（含 3 条绿波 V2 动作短句）；WAV/MP3/文件夹/ZIP 安全导入、单条替换、播放防截断与高优先级抢占 |
| 插件一键管理与独立更新 | 已完成并实测 | 游戏运行保护、SHA-256 备份清单、多版本 `vendor/ets2la_sdk_*` 自动匹配与界面导入更新 |
| 绿色便携版打包（PyInstaller） | 已完成并发布 Release | `onedir` 模式免 Python 运行，内置 `miniaudio` 解码、36 条 HachiMic AI 合成语音与 `LICENSE`，自动洁净审计并附 SHA-256 校验文件 |

---

## 2. 代码架构地图

```text
src/ets2_greenlight/
├── __init__.py            # 版本号 (1.2.0-beta)
├── __main__.py            # python -m ets2_greenlight 入口
├── cli.py                 # 命令行调度（ui/probe/record/selfcheck/test-audio/replay/build-map）+ 单实例中文提示
├── config.py              # 配置加载/校验/持久化 + v1->v2 高速参数智能迁移 + PyInstaller frozen 路径识别
├── win_shm.py             # Windows 共享内存映射、进程检测、单实例互斥锁
├── models.py              # 遥测/信号灯/路线/匹配/计时/预览/绿波/高速导航/语音统一数据模型
├── geometry.py            # 航向、四元数朝向、相对纵横向坐标与转弯角计算
├── readers/               # 只读共享内存解析器（telemetry / semaphore / route / camera）
├── scs_archive.py         # 纯 Python 只读 SCS HashFS v1/v2 + CityHash64 + ZIP 叠层虚拟文件系统
├── scs_map_parser.py      # ETS2 v907 .base 扇区、v25 .ppd 预制体、road_look、国家与 semaphore_profile*.sii 解析
├── map_builder.py         # 自动识别游戏目录/DLC内容/Mod + Schema v2.1 SQLite 建图 + 原子热替换
├── map_index.py           # SQLite O(1) 长途路线滑动追踪（preview/highway_exit 隔离）、PPD 绑定与高速分岔分类
├── matcher.py             # 停车近场车道与目标信号灯匹配 + 多相位冲突判定
├── timing.py              # 倒计时验证、跨会话配时持久化与地图配时核验兜底
├── state_machine.py       # 停车提前 5 秒播报状态机
├── preview.py             # 独立 A/B 双行路口实时预览引擎
├── green_wave.py          # 绿波通行 V2（单/双路口区间、1D 运动学、近距启绿与转绿平滑延续、限速暂保与安全撤销）
├── green_wave_logger.py   # 可选状态变更驱动绿波 V2 调试 JSONL 记录器（默认关闭，logs/green_wave/）
├── highway_exit.py        # 独立高速出口/互通分流/主路直行/连续出口状态机与 HUD 载荷计算
├── highway_exit_logger.py # 低开销事件驱动高速诊断 JSONL 记录器（logs/highway_exit/）
├── voice_pack.py          # 本机离线语音包管理、36 条标准语音、WAV/MP3 归一化、安全 ZIP 导入与动作短句解析
├── audio.py               # Windows winmm waveOut 优先级异步播放器（逐请求取消事件，区分队列清理与紧急抢占）
├── plugin_ops.py          # 游戏插件状态检测、按版本匹配、导入更新、一键安装、备份与安全卸载
├── driving_hud.py         # 极简驾驶悬浮窗（红绿灯 + 高速矢量箭头 HUD，Win32 穿透/不抢焦点/淡入淡出）
├── setup_wizard.py        # 首次启动中文三步初始化向导与插件管理弹窗
├── ui.py                  # 完整设置与开发模式主界面 + 语音与地图管理窗口
├── engine.py              # 10 Hz 核心调度引擎与可选本机状态 HTTP 接口
├── recorder.py            # v1.1 紧凑 JSONL 会话录制器（含完整路线快照）
└── replay.py              # 离线回放与提前量/预览/绿波评估器
```

辅助脚本与测试：
- `scripts/rhodes_nav_entry.py`、`scripts/rhodes_nav.spec`、`scripts/build_portable_release.py`：PyInstaller `onedir` 打包、36 条语音完整性与洁净审计及 `.sha256` 生成脚本。
- `tools/plugin_manager.py`、`tools/generate_voice.py`、`tools/generate_synthetic_sample.py`：CLI 辅助工具。
- `tests/`：12 个测试模块，共 **97 项**自动化单元测试。

---

## 3. 开发验证与打包命令

```powershell
# 1. 运行全量 97 项自动化单元测试
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2. 运行全面自检
$env:PYTHONPATH = "src"
python -m ets2_greenlight --mode selfcheck

# 3. 命令行重建本机全图索引（Schema v2.1）
$env:PYTHONPATH = "src"
python -m ets2_greenlight --mode build-map

# 4. 启动图形界面（完整设置模式 + 极简驾驶模式）
$env:PYTHONPATH = "src"
python -m ets2_greenlight --mode ui

# 5. 构建 Windows 64 位绿色便携版 ZIP + SHA-256（需本机安装 pyinstaller、miniaudio，并备好 vendor DLL 与 36 条内置语音）
python scripts\build_portable_release.py
```

---

## 4. 后续维护与版本演进指引

### A. 欧卡 2 新增地图 DLC 或地图 Mod
- 无需修改代码。`map_builder.py` 会按内容自动识别新增的 `.scs` 地图 DLC（并缓存未变化文件的扫描结果），玩家在界面点击 **「重建地图索引」** 即可。

### B. 欧卡 2 大版本升级（例如 1.62 → 1.63）
1. **插件更新（无需重编 EXE）**：从上游 `ETS2LA/ETS2LA` 获取适配新版本的 `ets2la_plugin.dll`（及必要时的 `scs-telemetry.dll`），在程序界面点击 **「插件与向导 -> 导入新版插件」**，或直接放入 `vendor/ets2la_sdk_1.63/` 即可自动匹配。
2. **共享内存结构检查**：仅当 ETS2LA 上游改动共享内存结构体字段偏移时，才需同步更新 `src/ets2_greenlight/readers/*.py`。
3. **地图格式版本号检查**：仅当 SCS 升级 `.base`（当前 v907）或 `.ppd`（当前 v25）二进制版本号时，才需更新 `src/ets2_greenlight/scs_map_parser.py` 并递增 `map_builder.py` 中的 `PARSER_VERSION`（当前 `ets2_v907_ppd25_v4`）。

### C. 公开发布前的检查事项
1. **默认语音署名与规范复核**：
   - 绿色便携版内置的全部 **36 条**默认语音及兜底提示音均统一使用 [HachiMic（哈基麦）](https://github.com/Hajimi0721owo/HachiMic) 官方预设音色（`kimi`，AI 合成，依据其 `presets/LICENSE.md` 允许用于游戏及相关作品并发行），已彻底移除 Windows 系统 TTS 音频。公开发布时请保持 AI 合成标识与 HachiMic 来源署名。
2. **核对发行许可**：发行包中应附上根目录的 `LICENSE` 和第三方许可声明。发布二进制文件时，提供该构建对应的完整源代码及构建脚本。
3. **公开发布红线复核**：确认仓库与安装包中均不包含 `*.sqlite`、个人配置路径、个人语音包、`logs/`、`backups/` 与任何凭据。
