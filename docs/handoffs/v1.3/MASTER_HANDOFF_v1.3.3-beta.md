# RHODES NAV · 项目总交接与维护手册（MASTER_HANDOFF）

> 更新日期：2026-12-31<br>
> 当前版本：**`v1.3.3-beta`**（无导航语音与手动试听修复，普通 / 纯 SDK × 有 / 无导航四组实车通过，合并后 145 项回归通过）<br>
> v1.3.0-beta 实车验收基线：道路限速辅助、前方降限动态预告与双圆限速牌 HUD、无声超速视觉提醒、独立「限速语音播报」开关、Schema v2.2 32,571 限速标志、51 条 HachiMic 默认语音包与多模块音频标签队列隔离。<br>
> 项目自有源代码采用 [GNU GPL 第 3 版](../../../LICENSE)（`GPL-3.0-only`）。第三方组件和语音素材请参阅[各自的许可](../../THIRD_PARTY_LICENSES.md)。

---

## 1. 项目定位与当前进度总览

**RHODES NAV** 是一款面向 Windows 64 位单人《欧洲卡车模拟 2》（ETS2 `1.62.x`）的外部只读信号灯、绿波、高速导航与道路限速辅助工具。

| 模块 | 当前状态 | 说明 |
|---|---|---|
| 故障诊断与受保护地图 | v1.3.1-beta | 轮转日志、失败报告、加密条目隔离、导出脱敏 ZIP |
| 地图兼容模式 | v1.3.2-beta | 纯 SDK 保留实时能力，切回普通模式重新校验索引 |
| 语音生命周期 | v1.3.3-beta | 高速按标签取消，试听串行、驾驶清理隔离，停车可抢占 |
| 共享内存只读采集 | 已完成并通过实机检验 | `Local\SCSTelemetry`、`Local\ETS2LASemaphore`、`Local\ETS2LARoute`、`Local\ETS2LACamera` |
| 停车提前 5 秒中文播报 | 已完成并通过实机检验 | 防抖/去重/迟停/跳变/多相位冲突静音/独立 `winmm waveOut` 播放中优先级抢占 |
| 双行路口实时预览（A + B） | 已完成并通过实机检验 | 停车锁定 A、实时刷新 B、驶出 A 后递补、弯道与改道清理、支持 6,000 节点长途路线 |
| 高速出口/分流/主路直行引擎 | 已完成并通过两轮实车验收 | 解耦独立状态机，1:1 游戏世界距离动态提前量（`28s+40m, 350~900m`）、车道连续性区分、连续出口主次协同、服务区默认静默、独立事件日志 |
| 道路限速辅助与无声超速提醒 | 已完成并通过实车验收 | 总开关默认关闭；前方降限预告（`clamp(v×12, 100, 300)m`）+ 右上角双圆形限速牌与动态距离 + 入段切牌 + 升限静默短显 + 无声超速视觉（持续超速锁定静默）+ 独立「限速语音播报」子开关（关闭保留全部视觉、运行中立即取消待播队列且重开不追播） |
| 极简驾驶悬浮窗（红绿灯 + 高速 + 限速） | 已完成并通过实车验收 | 罗德岛蓝无边框/置顶/穿透/不抢焦点；左上红绿灯/绿波/高速矢量箭头 + 右上 4×4 超采样圆形限速牌（零 Pillow 依赖） |
| 本机全图索引 v2.2 + DLC 自动识别 | 已完成并实测 | Schema `2.2`（`ets2_v907_ppd25_v5`），向后兼容 v2.1；新增 `speed_signs`（32,571 个带方向/高度限速标志）与 `country_speed_limits`（含卡车复合限速与英国英制 mph→km/h 换算） |
| 绿波通行 V2（单/双路口 + 近距启绿） | 已完成并多轮实车验收 | 连续速度区间+方向箭头、1D 运动学校验、防龟速与防阶梯降速、近距离启绿模式（≤150m & ≤12s，18 km/h 底线，独立开关）及转绿平滑延续、限速短暂缺失容错、地图配时+跨会话学习 |
| 自定义语音包与多模块音频调度 | 已完成并实测 | 内置 51 条 HachiMic `kimi` AI 合成中文语音（新增 12 档 10–120 限速预告整句 + 3 条拼接短语）；优先级 `STOP(10) > NAV_EXIT(7) > SPEED_LIMIT(6) > GREENWAVE(5)` 与按模块标签队列隔离 |
| 插件一键管理与独立更新 | 已完成并实测 | 游戏运行保护、SHA-256 备份清单、多版本 `vendor/ets2la_sdk_*` 自动匹配与界面导入更新 |
| 绿色便携版打包（PyInstaller） | 已完成并发布 Release | `onedir` 模式免 Python 运行，内置 `miniaudio` 解码、51 条 HachiMic AI 合成语音与 `LICENSE`，自动洁净审计并附 SHA-256 校验文件 |

---

## 2. 代码架构地图

```text
src/ets2_greenlight/
├── __init__.py            # 版本号 (1.3.3-beta)
├── __main__.py            # python -m ets2_greenlight 入口
├── cli.py                 # 命令行调度（ui/probe/record/selfcheck/test-audio/replay/build-map/export-diagnostics）+ 单实例中文提示
├── diagnostics.py         # 轮转日志、脱敏、异常捕获、环境诊断、建图失败与本机 ZIP 导出
├── config.py              # 配置加载/校验/持久化（含限速辅助与独立语音开关）+ 旧配置兼容迁移
├── win_shm.py             # Windows 共享内存映射、进程检测、单实例互斥锁
├── models.py              # 遥测/信号灯/路线/匹配/计时/预览/绿波/高速导航/限速辅助/语音统一数据模型
├── geometry.py            # 航向、四元数朝向、相对纵横向坐标与转弯角计算
├── readers/               # 只读共享内存解析器（telemetry / semaphore / route / camera）
├── scs_archive.py         # 纯 Python 只读 SCS HashFS v1/v2 + CityHash64 + ZIP 叠层虚拟文件系统
├── scs_map_parser.py      # ETS2 v907 .base（含 Sign itype=36）、v25 .ppd、road_look、国家卡车/英制限速与配时解析
├── map_builder.py         # 自动识别游戏目录/DLC内容/Mod + Schema v2.2 SQLite 建图（含 32,571 限速标志）+ 原子热替换
├── map_index.py           # SQLite O(1) 长途路线滑动追踪（preview/highway_exit/speed_assist 隔离）、PPD 绑定与限速标志投影
├── matcher.py             # 停车近场车道与目标信号灯匹配 + 多相位冲突判定
├── timing.py              # 倒计时验证、跨会话配时持久化与地图配时核验兜底
├── state_machine.py       # 停车提前 5 秒播报状态机
├── preview.py             # 独立 A/B 双行路口实时预览引擎
├── green_wave.py          # 绿波通行 V2（单/双路口区间、1D 运动学、近距启绿与转绿平滑延续、限速暂保与安全撤销）
├── green_wave_logger.py   # 可选状态变更驱动绿波 V2 调试 JSONL 记录器（默认关闭，logs/green_wave/）
├── highway_exit.py        # 独立高速出口/互通分流/主路直行/连续出口状态机与 HUD 载荷计算
├── highway_exit_logger.py # 低开销事件驱动高速诊断 JSONL 记录器（logs/highway_exit/）
├── speed_assist.py        # 独立道路限速辅助状态机（前方降限预告/入段切牌/升限静默/无声超速视觉/独立语音静音与不追播）
├── speed_assist_logger.py # 可选状态变更驱动限速辅助调试 JSONL 记录器（默认关闭，logs/speed_assist/）
├── voice_pack.py          # 本机离线语音包管理、51 条标准语音、1..199 限速普通话单音色原子拼接与安全 ZIP 导入
├── audio.py               # Windows winmm waveOut 优先级异步播放器（STOP=10 > NAV_EXIT=7 > SPEED_LIMIT=6 > GREENWAVE=5 + 按标签取消）
├── plugin_ops.py          # 游戏插件状态检测、按版本匹配、导入更新、一键安装、备份与安全卸载
├── driving_hud.py         # 极简驾驶悬浮窗（左上红绿灯/绿波/高速矢量箭头 + 右上 4×4 超采样圆形限速牌 HUD）
├── setup_wizard.py        # 首次启动中文三步初始化向导与插件管理弹窗
├── ui.py                  # 完整设置与开发模式主界面（含限速辅助卡片与子开关置灰记忆）+ 语音与地图管理窗口
├── engine.py              # 10 Hz 核心调度、地图隔离与恢复、语音仲裁及可选本机状态 HTTP 接口
├── recorder.py            # v1.1 紧凑 JSONL 会话录制器（含完整路线快照）
└── replay.py              # 离线回放与提前量/预览/绿波评估器
```

辅助脚本与测试：
- `scripts/rhodes_nav_entry.py`、`scripts/rhodes_nav.spec`、`scripts/build_portable_release.py`：PyInstaller `onedir` 打包、51 条语音完整性与洁净审计及 `.sha256` 生成脚本。
- `tools/plugin_manager.py`、`tools/generate_voice.py`、`tools/generate_synthetic_sample.py`：CLI 辅助工具。
- `tests/`：18 个测试模块，v1.3.3-beta 标签含 145 项，主线增加 6 项发布回归后共 **151 项**。
- `scripts/release_dual_platform.py`、`.github/workflows/sync-gitee-release.yml`：双平台发布、同步与验收。

---

## 3. 开发验证与打包命令

```powershell
# 1. 运行全量自动化回归测试
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2. 运行全面自检
$env:PYTHONPATH = "src"
python -m ets2_greenlight --mode selfcheck

# 3. 命令行重建本机全图索引（Schema v2.2，含 32,571 限速标志）
$env:PYTHONPATH = "src"
python -m ets2_greenlight --mode build-map

# 4. 启动图形界面（完整设置模式 + 极简驾驶模式）
$env:PYTHONPATH = "src"
python -m ets2_greenlight --mode ui

# 5. 构建 Windows 64 位绿色便携版 ZIP + SHA-256（需本机安装 pyinstaller、miniaudio，并备好 vendor DLL 与 51 条内置语音）
python scripts\build_portable_release.py
```

---

## 4. 后续维护与版本演进指引

### A. 欧卡 2 新增地图 DLC 或地图 Mod
- 无需修改代码。`map_builder.py` 会按内容自动识别新增的 `.scs` 地图 DLC（并缓存未变化文件的扫描结果），普通模式下点击 **「重建地图索引」** 并检查建图结果。遇到关键拓扑受保护时按第 6 节处理。

### B. 欧卡 2 大版本升级（例如 1.62 → 1.63）
1. **插件更新（无需重编 EXE）**：从上游 `ETS2LA/ETS2LA` 获取适配新版本的 `ets2la_plugin.dll`（及必要时的 `scs-telemetry.dll`），在程序界面点击 **「插件与向导 -> 导入新版插件」**，或直接放入 `vendor/ets2la_sdk_1.63/` 即可自动匹配。
2. **共享内存结构检查**：仅当 ETS2LA 上游改动共享内存结构体字段偏移时，才需同步更新 `src/ets2_greenlight/readers/*.py`。
3. **地图格式版本号检查**：仅当 SCS 升级 `.base`（当前 v907）或 `.ppd`（当前 v25）二进制版本号时，才需更新 `src/ets2_greenlight/scs_map_parser.py` 并递增 `map_builder.py` 中的 `PARSER_VERSION`（当前 `ets2_v907_ppd25_v5`）。

### C. 公开发布前的检查事项
1. **默认语音署名与规范复核**：
   - 绿色便携版内置的全部 **51 条**默认语音及兜底提示音均统一使用 [HachiMic（哈基麦）](https://github.com/Hajimi0721owo/HachiMic) 官方预设音色（`kimi`，AI 合成，依据其 `presets/LICENSE.md` 允许用于游戏及相关作品并发行），已彻底移除 Windows 系统 TTS 音频。公开发布时请保持 AI 合成标识与 HachiMic 来源署名。
2. **核对发行许可**：发行包中应附上根目录的 `LICENSE` 和第三方许可声明。发布二进制文件时，提供该构建对应的完整源代码及构建脚本。
3. **公开发布红线复核**：确认仓库与安装包中均不包含 `*.sqlite`、个人配置路径、个人语音包、`logs/`、`backups/` 与任何凭据。

---

## 5. 维护基线与运行数据流

### 5.1 新开发者第一次接手

1. 用 `git status --short --branch`、`git worktree list`、`git log -5 --oneline --decorate` 确认当前目录、未提交改动和基线。按 `git rev-parse 'v1.3.3-beta^{commit}'` 查发行提交。声音修复提交为 `25bc2f4`，并入 `main` 的合并提交为 `4ee9947`，发行标签还包含文档。核查差异可用 `git diff v1.3.2-beta v1.3.3-beta -- src tests scripts config`。
2. 推荐复现环境为 Windows x64、Python 3.11.8、Tk、SQLite、miniaudio 1.73、PyInstaller 6.22.3、可用的 Windows 音频输出和 PATH 中的 ffmpeg（MP3 测试）。用 `python -m pip install -r requirements.txt` 安装文件中列出的依赖，另核对 PyInstaller。源码运行入口为根目录 `启动绿灯提醒.bat`，正常用户使用便携包的 `RHODES_NAV.exe`。
3. 新检出目录缺少默认音频和 SDK 二进制。校验同版 ZIP 后，按相同相对路径复制 `data/voice_packs/builtin_default/`、`assets/audio/green_soon_zh.wav` 和 `vendor/ets2la_sdk_1.62/` 下两份 DLL。核对 [插件哈希与许可](../../THIRD_PARTY_LICENSES.md)。源码目录中的 DLL 只供部署和打包，实车还需游戏插件目录已安装。开发时用隔离目录的配置、缓存与测试样本。
4. 先运行第 3 节的全量测试和自检。查 `__version__`、`frozen`、程序根目录、运行模式、51 条片段、插件版本与地图状态。首次解压没有地图库属预期。普通模式要测试地图功能时再按环境建图。切换兼容模式用设置界面并确认顶栏徽章。

### 5.2 数据通路与算法参数

- `AppConfig` 的字段定义与 `config/config.example.json` 是新用户默认值来源。个人设置位于 `config/default_config.json`。旧配置通过 `from_dict` 迁移，高速提前量用 `highway_exit_config_version=2` 识别历史默认值。新增开关时同时验证加载、持久化、运行中切换、父开关关闭及重新启用。
- `cli.main` 读配置、初始化脱敏日志，UI 入口持有单实例互斥锁。`CoreEngine._loop` 默认 10 Hz。读端以只读映射获取遥测（32 KiB）、最多 40 盏灯（48 B/项）、最多 6,000 个导航节点（16 B/项，96,000 B）及相机数据。路线节点给出 UID、剩余距离和时间，缺少可直接使用的空间坐标、分叉机动和前方限速。游戏内是否设置路线与应用选择的地图模式互相独立。
- 每帧 `step_once` 读取遥测、灯和路线，检测心跳（默认 1.5 s）、暂停、传送与读档。`matcher` 匹配近场灯组，`timing` 维护倒计时和周期，`state_machine` 判断停车起步。近场搜索 100 m、走廊 14 m、朝向容差 45°、聚类半径 32 m。停车速度 <1 km/h 持续 ≥1.5 s，默认目标 5 s 加 0.12 s 调度补偿，跨过 5.12 s 阈值时结合迟停、跳变和周期去重判断。多相位冲突或倒车时静默。
- `preview` 独立计算 A/B。A 停车锁定、B 实时递补，路线改变及时清理。普通模式由 UID 定位道路与 Prefab，累计真实弧长，配合 PPD 进出口绑定；预览、高速、限速分别维护投影进度。索引版本由游戏版本、档案指纹、Schema 和解析器共同校验。构建临时库成功后释放旧句柄并原子交换，热切换回调还要检查当前模式。
- `green_wave` V2 先考虑 A，再求与 B 的窗口交集。B 无解时保留 A。当前绿灯直接使用剩余时间，未来窗口依赖已学习的可信周期（默认 2 次）或实时校验过的地图配时。学习缓存为 `data/verified_timings.json`。启绿和末段分别预留 1、2 s，预测上限 90 s。按距离误差校验最早和最晚到达，反应 1.5 s，舒适加速 0.5、减速 1.2 m/s²。锁定参考车速，提速最多 10 km/h 且受限速约束，减速最多取 20% 与 10 km/h 的较小值。
- 常规下限受 20 km/h 和限速 70% 约束。近距启绿 ≤150 m 且 ≤12 s 可放宽至 18 km/h，转绿同机会延续。短暂掉限速最多暂保 6 s；转弯距离 <35 m 且速度 >42 km/h 时保守抑制。显示与语音分别稳定 0.5、2 s，同一机会只说一次。普通动作切换仅清待播，急刹、停车、改道、倒车和遥测异常可中断在播。
- `highway_exit` 使用 1:1 世界距离，默认 `clamp(v_mps × 28 + 40, 350, 900)` 米，HUD 1,000 m，最低 30 km/h，确认 0.4 s，过晚阈值 80 m。分叉方向由车道横向偏移、可达关系和连续性共同判定。连续出口保留主次顺序，服务区默认静默。
- `speed_assist` 默认关闭。前方降限提前量 `clamp(v_mps × 12, 100, 300)` 米，确认 0.5 s。入段按实际开播状态消重，未预告的降限播报当前值，升限只显示；入段默认 5 s。超速仅取当前可信限速，容忍 +5 km/h，持续 1 s 确认，显示 8 s 后锁定，回落 2 s 再武装。关闭语音保留视觉，重新开启不追播。
- 各控制器返回快照，由引擎执行撤销、优先级仲裁和入队，再发布 `EngineFrame` 给记录器和 UI。`voice_pack` 先解析完整句或同音色拼接 PCM，再由 `audio` 播放。悬浮窗读状态，播放失败不能使 HUD 错误消失。可选本机状态接口默认关闭，默认地址 `127.0.0.1:18962`。

## 6. v1.3 系列版本史与故障定位

### v1.3.0-beta · 限速辅助基线

`6aae094` 引入 Schema v2.2、32,571 个限速标志的开发机基线、国家卡车限速及英制换算、双圆牌、无声超速、独立限速语音和 51 条默认语音。113 项测试通过。数量随实际地图组合变化。[发行记录](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.3.0-beta)

### v1.3.1-beta · 诊断与受保护资源隔离

`f34cef1` 在无控制台的冻结版中补齐持久化日志，新增 9 项测试，累计 122 项。已验证冻结 EXE 遇到受保护定义及扇区时的失败处理和脱敏导出。[发行记录](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.3.1-beta) · [提交差异](https://github.com/Shimakazer233/RHODES-NAV/compare/v1.3.0-beta...v1.3.1-beta)

1. `diagnostics.setup_app_logging` 配置 UTF-8 `logs/app.log`，单文件 2 MiB，保留 5 份滚动备份。主线程及子线程异常挂钩，日志写入失败隔离。冻结入口另有 `logs/startup_error.log`。脱敏覆盖用户名、主目录、电脑名、SteamID64、档案名和路径。
2. `ScsArchive` 读取公开元数据，`LayeredScsFs` 按优先级确定资源。与地图无关的受保护内容隔离；辅助标志、交通规则、国家限速等可评估低优先级同名副本并记录告警。受保护的关键 `.base`、Prefab、road_look、semaphore_profile 或 PPD 触发 `MapTopologyCompatibilityError`，即使下层可读也中止，防止用另一套路网误导驾驶。禁止尝试解密或绕过保护。
3. 例：Beyond 的 `Beyond_by_TerraMaps_2.scs` 内 `def/world/prefab.base.sii` 在 `parse_defs` 阶段被拒读。先查 `logs/map_build_failure_latest.json`（另存最多 10 份时间戳报告），核对阶段、堆栈、涉事档案和内部路径、挂载顺序、编码、权限及可用空间。检查临时库清理结果，再引导切换纯 SDK。
4. 向导、语音与地图、诊断抽屉均可导出；便携版可双击 `导出故障诊断报告.bat`。CLI `--mode export-diagnostics` 默认写入 `logs/diagnostics/`。包内含摘要、可用日志、失败报告和脱敏游戏日志节选。驾驶会话另存本机。反馈先核对内容，凭据、个人配置、行车轨迹和地图数据都留在本地。

### v1.3.2-beta · 纯 SDK 地图兼容模式

`2501c74` 增加 `map_compat_mode`（旧配置默认 false）、向导和设置入口、模式徽章与诊断字段 `runtime_mode`。新增 4 项兼容测试，累计 126 项。[发行记录](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.3.2-beta) · [提交差异](https://github.com/Shimakazer233/RHODES-NAV/compare/v1.3.1-beta...v1.3.2-beta)

- `CoreEngine.__init__` 启用兼容时直接使用 `MapIndex(load_error="compat_mode_pure_sdk")`。`set_map_compat_mode(True)` 取消构建，锁内替换预览、高速和限速引用，清除瞬态建议与旧语音并关闭旧库。启动、主动重建及异步完成回调各自检查模式，原文件保留。切回时重新探测版本与指纹，校验通过才恢复索引。
- 保留走廊 A/B、当前绿灯或已学习的绿波、停车提醒、当前降限与超速视觉。停用地图配时、远距拓扑、出口及前方降限预告。用有效旧库、缺库、指纹过期和加密建图失败四类输入验证。切换模式的一次性清理与每帧取消职责分开。
- 同期加入双平台同步脚本和工作流（`9f65a47`、`a8abd45`），新增 5 项发布测试，主线累计 131 项。注意 v1.3.2 标签早于这两次提交。

### v1.3.3-beta · 自由驾驶和手动试听

[发行记录](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.3.3-beta) · [修复提交](https://github.com/Shimakazer233/RHODES-NAV/commit/25bc2f4)

| 症状 | 直接原因 | 修复点及保护范围 |
|---|---|---|
| HUD 仍有效，绿波或当前限速只听到开头 | 未设路线或关闭高速时 `HighwayExitController.step` 每帧发出取消；原引擎按 ≤7 清理，连带待播和在播的 5、6。旧逻辑在判断地图拓扑前就处理空路线 | `engine.py` 高速入队添加 `highway_exit`，刷新、高速总开关和高速语音开关按标签取消。优先级仍为停车 10、高速 7、限速 6、绿波 5 |
| 暂停或未连接时试听截断 | UI 经 `test_voice` 或直接调用 `play_blocking_test`，共用活跃句柄。驾驶状态无效时的 ≤10 清理误伤试听 | `audition` 标签及 `include_audition=False` 保护试听；停车提醒和关闭程序仍能中断 |
| 连续试听重叠、打开设备时抢占延迟 | 同步入口与异步线程共享活跃请求字段，设备打开期间取消事件登记过晚 | `_playback_lock` 串行化播放，取消仍用独立锁，开设备前登记，工作线程临播前复核 |
| 已中断却记录 ok | `waveOutReset` 可能先置 `WHDR_DONE`，使轮询提前退出 | 结束时复核该请求的 `cancel_evt`。看回调的 `reason`、`preempted` 与设备调用，不能只看 `played` 或素材标称时长 |

2026-12-31 晚间记录中，第 10665 帧“稍减速”开播后约 78 ms，下一帧同窗口仍有效，高速模块单独请求取消。原始遥测回放在修复后通过该帧，10669 帧按原规则触发急刹撤销；把后续车速固定的单变量对照约 2.19 s 完整结束。当前限速 30 从约 47 ms 被重置恢复为约 1.58 s。停车 10 高于高速清理上限，解释了不同类别的表现。没有逐帧证据时应分别核查各类语音。

## 7. 回归、回放与实车验收

- `tests/test_audio_lifecycle.py` 新增 14 项。用相同测试跑 v1.3.2 原源码，10 个方法出现失败，计入两组试听子用例共 11 条失败记录。热修复分支通过 140/140；合入发布工具所在主线后通过 **145/145，零跳过**。新增测试使用静音 PCM，通过真实 WinMM 观察写入、重置、关闭及回调；检查排队状态、两种模式有无导航、连续 30 帧刷新、拼接、试听、路口切换、急停类撤销与抢占。只用即时 dry-run 会漏掉在播取消。
- 独立目录解压候选 ZIP，两种模式 `--mode selfcheck` 通过，`frozen=True`、51 条齐全、DLL 与 miniaudio 可用。冻结 EXE 分别跑绿波减速和当前限速 35 试听。另走 Tk「试听选中」和「试听拼接35」，两种模式共 4 次，后台各刷新 19–21 帧，零重置。Windows API 完成、听感、实车触发分别记录。
- 开发者实车验收通过（ETS2 1.62.4.2s）：

| 实车场景 | 有导航 | 无导航自由驾驶 |
|---|---|---|
| 普通地图模式 | PASS | PASS |
| 纯 SDK 兼容模式 | PASS | PASS |

1. 回归时先用同版本、同配置，在两个模式各测有路线和无路线，记录顶栏状态、路线节点数、时间和语音类型。平稳接近绿灯，核对动作句尾、HUD 与去重。停车等待红灯检查提前量，经过降限路段检查入段提示及超速牌，暂停与离线时测试手动试听。
2. 普通模式验证有效索引下的高速出口与前方降限。切入兼容模式，检查受限功能静默和文件保留，再切回校验。另测急刹、改道、真正失效及高优先级抢占。避免把主动撤销与无关模块清理混为同一故障。
3. `logs/sessions/` 默认开启，启动时按 20 份、总计 200 MiB 清理旧记录；默认单会话约 100 MiB 后停止追加帧，事件仍可追加。用会话 ID、单调时间、窗口键、`audio_event` 和 `audio_playback` 关联。高速日志默认启用并随录制开关，绿波和限速细日志默认关闭，分别在 `logs/highway_exit/`、`logs/green_wave/`、`logs/speed_assist/`。
4. 合成样本自检使用已知配时种子，基准 290 帧、2 次触发、A/B 同显 290 帧。通用回放重算匹配、计时、停车、预览和绿波；复现音频需注入读端并以原时间间隔驱动 `CoreEngine.step_once`。当前 CLI 回放单独加载索引，验证纯 SDK 时使用指定空库路径的隔离配置或兼容模式引擎，防止混入本机库。

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -p test_audio_lifecycle.py -v
python -m ets2_greenlight --mode replay --input samples/synthetic_ab_demo.jsonl
python -m ets2_greenlight --mode test-audio --event greenwave_v2_all
python -m ets2_greenlight --mode test-audio --event speed_limit_current --kmh 35
python -m ets2_greenlight --mode export-diagnostics
```

## 8. 地图索引研究交接与后续计划

**v1.3.3-beta 的运行边界为完整索引与手动纯 SDK 两种模式。** 以下为独立实验记录与待验证设计。当前发布主线和热修复分支均沿用 Schema v2.2、`ets2_v907_ppd25_v5`。部分索引、Schema v2.3、按路段动态降级尚未发布。

### Phase 2 · 局部缺失会怎样传播

依据本机 `rhodes_nav_partial_index_research_report.md`、`exp_p2_results.json` 及路线实验。原版 ETS2 1.62.4.2s、15 个基础/DLC 档案、1,148 个扇区，A–H 共 11 组故障注入构建及 2 组运行时路线验证。移除伊比利亚 Prefab 定义时节点、道路、限速标志仍可保留，信号灯和可操作高速出口分别仅保留约 96.14%、94.40%。只看节点数会漏掉以下错误：

- 缺失 Prefab 定义或 PPD 可能让有灯路口被当作无灯，前序出口消失会让下游“第二出口”变成错误的首次驶离提示。
- 缺失 road_look 可能把直行主路误判为左侧出口。跳过缺失扇区会把本来断开的路线接起来，实验中下游测距误差达 −2,957 m。
- 可沿实例 UID、引用 Token 和资源路径定位显式缺失；高优先级文件同路径遮蔽必须单独记录。不可读定义是否跨文件重定义已有 Token，无法靠路径或几何吻合排除。保留安全静默和手动隔离入口。

### Phase 2.5 · Beyond V12 独立样本

依据本机 `rhodes_nav_phase_2_5_beyond_report.md`、`beyond_metadata_audit.json` 和 `beyond_partial_build_audit.json`。样本使用官方地图加 Beyond 等 22 个已挂载档案，未启用 ProMods、RIW、WBPD。五份 Beyond 档案的 108,125 个文件条目均带加密标志。只读公开元数据定位 477 个扇区，其中新增 472 个，覆盖原版希腊、阿尔巴尼亚附近 5 个。

- 隔离实验排除这 477 个扇区，原版范围保留 1,143 / 1,148（99.56%），按合并后的 1,620 个扇区计约 70.56%。这些比例描述实验可读扇区数。该样本可读区未发现 Prefab 定义、PPD、road_look 缺失，74,344 / 74,350 控制点校验误差 ≤0.5 m。柏林与 A10 样区保留 4,498 节点、431 Prefab、66 信号灯路口、186 分支、232 个限速标志。
- 同路径拓扑定义重叠为零仍不能排除跨文件覆盖或不同加载顺序的风险。样本另有工坊配时 Mod 引起的单元冲突。解包目录型工坊 Mod 和含空格本地名称的挂载识别存在遗漏风险，需独立复测。实验脚本、索引和游戏原始记录仅在本机研究区维护。

### Phase 3 · 当前进度与待验收项

截至本版封版，地图方向由独立开发区负责，已可核实 Phase 2、2.5 的报告和隔离实验。当前仓库未见 Phase 3 的可验收提交或实车结论。接手时先向地图方向核对最新分支、工作目录和测试记录。`tests/test_highway_phase3.py` 属于早期高速导航开发。

| 阶段 | 研究提出的下一步 | 验证重点 |
|---|---|---|
| 3A 构建 | 评估对象、资源及扇区可信标记，审计同路径遮蔽、引用及控制点，核查目录型 Mod 挂载 | 复跑 A–H 注入；未知必须可辨，不能静默填成无灯或普通道路 |
| 3B 运行时 | 保留路线缺口，在首个不可信断点前截断，各消费者按依赖决定可用范围 | 测误差、出口序号、兄弟臂、改道、传送、跨界；即时降级、恢复需稳定 2 s 且 50 m 为待测方案 |
| 3C 体验与实车 | 显示功能可用范围，保留一键纯 SDK | 复测 ProMods + Beyond + RIW + WBPD 的实际顺序，覆盖可信区、跨界往返、受影响区及旧库切换 |

### 其他待办

- 最新实车 JSONL 抽查有 5 行数值中出现脱敏占位符，导致解析失败。`recorder.py` 在序列化后调用 `sanitize_text`；`replay.py` 跳过 JSON 解码失败行。后续应验证按字段脱敏、数值类型和可回放性，保留隐私约束。复盘时统计坏行，实车四组结果以开发者验收为准。
- 绿波尚无前车排队感知，复杂多相位、非标准预制体与地图组合需更多实车样本。升限仍按设计静默显示。留意地图、SDK 版本变化和用户配置迁移。

## 9. Git worktree 与多 Agent 协作

1. 先执行 `git status --short --branch`、`git diff`、`git diff --cached`、`git worktree list`、`git branch -vv`。核对远端主线、发布标签、运行路径及未跟踪报告。改动按负责人分支隔离，记录共享文件特别是 `engine.py` 的具体函数。
2. 示例：`git worktree add -b fix/example ../rhodes-fix v1.3.3-beta`。每个 worktree 单独准备 DLL、默认包、测试配置、日志、缓存及 `build/`、`dist/`。原始录像只读。PyInstaller 脚本会清理目标构建目录，执行前核对当前路径。
3. 仅暂存本任务文件。若主开发区已有试运行补丁，先用 `git diff <修复提交> -- <文件>` 逐项比对；完全一致才可收起该范围的临时部署并合入完整提交。存在其他改动时先分离保存并逐块合并。保留其他人的代码、手册段落、实验区、草稿和未跟踪文件。
4. 检查 `git diff --check`、`git diff --stat <上个标签> HEAD` 和父提交。合并后在干净副本跑全套；复核发布清单与产物输入。禁止强推、强制回退或批量清理共享目录。

## 10. GitHub 与 Gitee 发布维护

- [GitHub 主库](https://github.com/Shimakazer233/RHODES-NAV) 为 `origin`，国内 [Gitee 镜像](https://gitee.com/Shimakazer233/RHODES-NAV) 为 `gitee`。两端分支 `main`，标签格式 `vX.Y.Z-beta`。沿用历史做法，版本名带 beta，正式推荐包在 GitHub 设置 Latest，`prerelease=false`。本版 ZIP 为 `RHODES_NAV_v1.3.3-beta_win64.zip`，22,675,587 字节，SHA-256 为 `0B5AFAE3C921AD6EE50D566022B8021455897D55CE1CCA1DBB3E7D4F161C598A`。
- 本次发布前实查工作流为 active，仓库 Actions Secret `GITEE_TOKEN` 已配置，`GITEE_OWNER`、`GITEE_REPO` 使用默认值。GitHub CLI 及 Gitee SSH 远端可用。此前手动运行 `52953624570` 失败，脚本在 `a8abd45` 处理了 Gitee 的 200 空响应；`52953793271` 在同步步骤达到 15 分钟超时。配置存在与同步完成应分别核验。[工作流记录](https://github.com/Shimakazer233/RHODES-NAV/actions/workflows/sync-gitee-release.yml)
- 2026-12-31 发布实录。两端附注标签 `v1.3.3-beta` 剥离后为 `fba91f3`。首次自动任务 `52969306663` 已生成发行页，附件仍为空，为避免与本机直传冲突主动取消。旧脚本缺少逐段日志，无法从历史运行确定超时具体发生在哪个请求。通过 Gitee 编辑页补传 v1.3.3-beta 和 v1.3.2-beta 各自原件。本机无登录下载四个附件均返回 HTTP 200，哈希与 GitHub 相同，两个 ZIP 均通过 CRC 且含 `RHODES_NAV.exe`。
- 主线 `f938af7` 将首次发布改成草稿传齐再公开，增加分步进度、传输时限、有限重试和匿名下载强校验。全量回归 151/151。手动调度 [v1.3.3-beta](https://github.com/Shimakazer233/RHODES-NAV/actions/runs/52970795521) 和 [v1.3.2-beta](https://github.com/Shimakazer233/RHODES-NAV/actions/runs/52970815275) 均通过。已存在的附件跳过上传后逐个通过认证与匿名下载校验。下一次全新发行需检查 `uploaded` 和实际传输进度，确认首次大文件上传。
- [同步工作流](../../../.github/workflows/sync-gitee-release.yml) 监听 GitHub Release 的 published、edited，也支持 workflow_dispatch。同标签串行。`scripts/release_dual_platform.py` 读取 GitHub 发行信息和附件，校验文件对，非强制推送主线和标签，按标签创建或更新 Gitee Release，按名称、大小处理附件，再核对提交、标题、正文、标志、认证下载与匿名下载。
- 发布前比对 `src/`、配置模板、打包入口、spec、构建脚本、DLL、内置音频、模板及许可证。`build_portable_release.py` 以 ready.wav 生成兜底音频并规范化语音清单。输入相同时复用已验证 ZIP 和校验文件。版本位置还包括 `__init__.py`、版本测试、README、CHANGELOG 和本手册。
- 验收后提交、创建附注标签，推送主线与该标签。GitHub 草稿先传齐两个附件，校验后发布为 Latest，让发布事件一次读到全部文件。用 `gh run list --workflow sync-gitee-release.yml` 和 `gh run view <运行ID>` 检查本标签的触发及结论。分别核对两端 main、附注标签剥离后的提交、发行说明正文及两个文件的字节数和 SHA-256。登录跳转、仅有自动源码压缩包或任何附件未能匿名下载均判为失败。
- 失败时先看具体步骤和镜像现状，再按 [双平台手册](../../releases/DUAL_PLATFORM_RELEASE.md) 对同一标签重试。可用 `gh workflow run sync-gitee-release.yml -f tag_name=v1.3.3-beta -f sync_branch=main`，或在本地已配置授权的环境执行 `python scripts/release_dual_platform.py sync-from-github --tag v1.3.3-beta --local-dist-dir dist --gitee-push-mode ssh`。本地 Gitee SSH 负责 Git 引用，发行附件 API 另需授权。凭据只通过受支持的认证机制配置，日志、文档和仓库不得写入凭据。
