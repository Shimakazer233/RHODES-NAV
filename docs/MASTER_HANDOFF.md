# RHODES-NAV 当前主交接书

> **致 Antigravity（Gemini / 极其猫）、Codex 及后续开发 Agent**
>
> Codex 已将项目文档统一整理至 `docs/`。如果历史会话、记忆或工作记录仍引用旧路径，请先在本文的新旧路径表和 `docs/DOCUMENT_MIGRATION.md` 中查找原文件名。旧路径失效并不代表资料丢失，请先定位已有报告，避免重复创建。
>
> 接手时依次阅读 `AGENTS.md`、`docs/MASTER_HANDOFF.md`、`docs/INDEX.md`、`docs/DOCUMENT_MIGRATION.md`，再阅读当前版本最新审查、修复和交接报告。以迁移后的实际文件为准。

## 长期规范

- 所有开发 Agent 将新增报告、任务书和技术资料存入 `docs/` 对应子目录，禁止在根目录散放阶段报告。
- 每次有实际变更的开发任务完成后，同步更新主交接书与文档索引。移动文件后更新映射和有效引用。
- 保留重要技术决策与缺陷修复记录，明确已验证、待验证和已知限制。接手时先读最新交接资料，避免重复研究或重新引入历史缺陷。
- 开工前检查分支、工作树、暂存区和未跟踪修改。保持现有开关和本地只读 SDK 边界，保护玩家资料、旧包和其他工作树。构建使用独立目录。提交、推送和发布按用户授权执行。
- 禁止按地图品牌决定可信度。不可读取的受保护内容只能按资源影响隔离或中止。实时采样必须独立于建图成败。

## 当前状态与交接入口

**2027-01-01 · v1.5.0-beta 已发布。** 附注标签指向 [main 合并提交 `b2c633a`](https://github.com/Shimakazer233/RHODES-NAV/commit/b2c633a1282afb98c2d3004c83aebf116af80177)。本次需手动下载安装，后续可使用内置更新器。已按授权复用签名候选。自动同步完成分支、标签、发行说明与校验文件后，因上传缓慢改用浏览器补齐三份附件。两平台各四份附件匿名下载均为 HTTP 200，与原件逐字节一致，正式客户端验签通过。[自动同步复核](https://github.com/Shimakazer233/RHODES-NAV/actions/runs/53097364002)成功，四项摘要一致，`signature_verified=true`。本机 Gitee 匿名 API 轮询触发限流，同版在线查询返回 HTTP 403。

[GitHub 发行页](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.0-beta) · [Gitee 发行页](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.0-beta) · [手动升级说明](releases/v1.5.0-beta.md) · [公开发行验收](testing/V1.5.0_UPDATER_TEST_REPORT.md#公开发行验收)

[本轮交接与源码入口](handoffs/v1.5/V1.5.0_CODEX_HANDOFF.md) · [验收和复跑](testing/V1.5.0_UPDATER_TEST_REPORT.md) · [签名接入](releases/UPDATER_SIGNING.md) · [双平台流程](releases/DUAL_PLATFORM_RELEASE.md)

### v1.4.0-beta 与前期预研

**2027-01-01 · main `32ef618` · Gitee 自动更新本地预研。** 独立助手匿名发现并下载 v1.4.0-beta，隔离升级 v1.3.3-beta 后启动和同版复查通过。另一份 v1.3.2-beta 升至 v1.3.3-beta 后下载核验 v1.4.0-beta，停在安装前。启动失败及自检异常均演练自动回滚。该阶段使用单独取得的助手，正式集成和签名验收见上方 v1.5 记录。[实测证据与复跑入口](research/GITEE_AUTO_UPDATE_FEASIBILITY.md)

**2027-01-01 · v1.4.0-beta · 项目负责人接受剩余实机验收风险，批准发布。** 分支 `feat/phase-3c-v1.4.0-beta`，接手基点 `4fee6df`，对照标签 `v1.3.2-beta`。18 项已完成本地修复和对应验证，原失败 24 项复测通过。源码版已取得 Beyond 正向无导航、反向有导航跨区记录。便携版有双向跨区记录，返程留有旧路线节点。智能兼容模式仍为 Beta。[后续观察清单](testing/V1.4.0_REGRESSION_REPORT.md#后续观察清单)

[文档索引](INDEX.md) · [迁移记录](DOCUMENT_MIGRATION.md) · [原始技术审查](audits/V1.4.0_TECHNICAL_AUDIT.md) · [逐项修复报告](fixes/V1.4.0_FIX_REPORT.md) · [回归与实驾清单](testing/V1.4.0_REGRESSION_REPORT.md) · [本轮 Codex 交接](handoffs/v1.4/V1.4.0_CODEX_HANDOFF.md) · [历史主交接](handoffs/v1.3/MASTER_HANDOFF_v1.3.3-beta.md)

## 定位与数据链路

RHODES NAV 是本机 Windows x64 上的 ETS2 轻量驾驶辅助，当前离线验证版本为 1.62.4.2s。只读 SDK 共享内存和用户已有地图档案。驾驶决策与车辆控制由玩家负责。业务入口在 `src/ets2_greenlight/`。

| 路径 | 职责与约束 |
|---|---|
| `scripts/rhodes_nav_entry.py` → `cli.py` → `ui.py / setup_wizard.py` | 便携入口、命令行、模式与设置。插件安装属于单独的用户操作 |
| `readers/` → `engine.CoreEngine.step_once` | 遥测心跳、灯组、路线、相机。实时循环独立于后台建图。车位来自卡车，相机仅供诊断 |
| `matcher.py / timing.py / state_machine.py` | 车道匹配、周期学习、停车预告及去重。相位不确定时静默 |
| `scs_archive.py / scs_map_parser.py / map_builder.py` | 按当前日志批次和挂载优先级读取公开可读数据，按资源影响隔离或中止，生成临时 SQLite |
| `map_index.py / degradation.py` | 运行时准入、投影、首个不可信断点和逐通道仲裁。禁止按地图品牌分支 |
| `preview.py / green_wave.py / highway_exit.py / speed_assist.py` | A/B 预览、绿波、导航出口、限速与超速。当前限速来自遥测 |
| `audio.py / voice_pack.py / driving_hud.py` | 语音队列、按标签撤销、HUD。失效静态建议须与状态切换一起清理 |
| `diagnostics.py / recorder.py / replay.py` | 日志、脱敏诊断 ZIP、可选 JSONL 和离线复盘，回放预览共用仲裁 |

## 模式、功能与恢复

用户配置 `standard` 默认保守，受保护关键拓扑中止，遇跨文件风险全局阻断。`smart_compat` 实验性、用户主动确认，按资源隔离并保留可信区域。`pure_sdk` 优先级最高，隔离磁盘库并停止自动建图。旧配置 `map_compat_mode=true` 对应纯 SDK。自动降级在帧内生效，离区后恢复可用通道。

| 功能 | 完整 full_map | 部分谨慎 partial_map_cautious / 局部 partial_degraded | 自动 degraded_pure_sdk / 无库 no_map_index / 手动 forced_pure_sdk |
|---|---|---|---|
| 实时灯、停车语音、学习与实时绿波 | 可用 | 可用 | 可用，未知环境或手动纯 SDK 只在会话内学习 |
| A/B 和地图配时 | 路线或走廊，配时需交叉验证 | 按断点与灯组可信度，必要时只用实时 | 走廊实时，静态配时关闭 |
| 高速出口和分流语音 | 有导航时可用 | 有可信拓扑时截断或停用 | 停用 |
| 当前限速、入段提醒、无声超速 | 开关开启且遥测有效 | 同左 | 同左 |
| 前方降限与双牌 | 需路线和标志 | 受限，受保护覆盖不可信时停用 | 停用 |
| HUD、记录、诊断 | 可用 | 隐藏失效提示 | 实时项和诊断可用 |

实际可用性还取决于开关、SDK、语音资源及当前工况。限速辅助总开关默认关闭。离线时等待在线帧。进入隔离扇区立即停止静态计算，驶回可信区域需有效行驶至少 2 秒且 50 米，或累计停车至少 3 秒。暂停不计，改道与取消导航不能解除车位等待。

重连或读档信号触发摘库与后台重检，常驻观察线程约每 10 秒检查一次变化。纯 SDK 只跟踪日志批次。新环境可以重新尝试，失败环境保留诊断。任务独占临时库，交换前复核环境与代际，提交前复验。SQLite 查询故障摘库，同一遥测最多重算一次。参阅[修复流程图](fixes/V1.4.0_FIX_REPORT.md)。

## 配置、索引与缓存

- 配置 `config/default_config.json`，发布模板 `config/config.example.json`。保留个人配置和开关。`ets2_game_dir`、`ets2_docs_dir` 支持显式目录。
- `data/map_index_v2.sqlite` 使用 Schema 2.3 与 `ets2_v907_ppd25_v6`。实时加载统一经 `MapIndex.load_runtime`，核对游戏版本、活动环境指纹、信任摘要、表列、隔离计数、JSON 和页检查。2.1、2.2 只供离线读取。构建失败继续使用 SDK。
- `data/dlc_scan_cache.json` 缓存 DLC 分类。来源、挂载次序、文件属性与内容摘要共同参与环境识别。大档案为有界采样，保留属性并仅改未采样位置仍有风险。
- `data/verified_timings.<指纹>.json` 保存学习记录，旧通用缓存需重新学习。语音包在 `data/voice_packs/`。`logs/` 存应用、建图和可选会话记录，原始数据不入公开仓库。

## 验证、构建和下一步

v1.5.0-beta 的 220 项回归与便携版验收见[更新器报告](testing/V1.5.0_UPDATER_TEST_REPORT.md)。已签名产物位于 `dist/candidate-20270101-v150-signed-6fed6323/`。发行附件应逐字节复用。下一版本使用独立构建目录并按[签名流程](releases/UPDATER_SIGNING.md)核对公钥、清单与签名。两个同机加密副本依赖同一 Windows 账户和应用缓存，跨设备备份仍需负责人设置口令并导出到离线介质。

全新无 Python 系统、外部语音路径、真实突然断电、长期文件占用仍待验证。升级中断演练使用进程终止。真实跨版本在线安装需在下一个签名版本发布后复核。

### v1.4.0-beta 验收基线与延续观察项

在独立源码副本校验本地同版便携 ZIP 后运行 `python scripts/prepare_test_resources.py <本地ZIP> --sha256 <预期值>`。设置 `PYTHONPATH=src`，执行 `python -X utf8 -m unittest discover -s tests -v`。v1.4.0-beta 纯源码 192/193，缺音频来源文件。受控语音下原 172 项与新 21 项全部通过，另跑独立专项 50/50。真实地图离线准备、专项和升级演练参数见[回归报告](testing/V1.4.0_REGRESSION_REPORT.md)。

在独立构建副本补入匹配的 vendor 插件 DLL，执行 `python -X utf8 scripts/build_portable_release.py`。构建必须保留历史产物，复核 SHA-256、ZIP CRC、资源清单、临时解压自检和 GUI。该版本本地交付为 `dist/candidate-20270101-e1c00408/RHODES_NAV_v1.4.0-beta_win64.zip`，校验值见[交接报告](handoffs/v1.4/V1.4.0_CODEX_HANDOFF.md)。

[Beyond 实驾记录](testing/V1.4.0_REGRESSION_REPORT.md#beyond-实驾记录)显示西巴尔干 #4、#5 双向可通行。两趟共 1,173 帧隔离，均保持纯 SDK，出区后恢复谨慎。有导航时提前约 78 米全通道降级，恢复后前方 40 km/h 预告与遥测吻合。便携版返程只播报入段限速 40，待按[路线图](testing/Beyond_v140_route_4_5.png)分别补有效导航与清空节点后的自由驾驶。

官方 1,148 扇区零隔离，Beyond 离线组合 1,620 中隔离 477。当前模组组合另有 361 个配时不可信预制件，需实车核对。优先补驾驶证据，再评估标准模式热态构造增加的 82.4 ms、已有大库校验、长途内存、极慢 I/O 和多档诊断脱敏。下一次实际变更同步更新本页和索引。

## 新旧路径表

| 原始仓库相对路径 | 迁移后仓库相对路径 | 用途 | 所属版本 | 当前状态及替代关系 |
|---|---|---|---|---|
| `MASTER_HANDOFF.md` | `docs/handoffs/v1.3/MASTER_HANDOFF_v1.3.3-beta.md` | 旧主交接、预研摘要 | 1.3.3-beta | 历史，由 docs/MASTER_HANDOFF.md 接替 |
| `docs/HANDOVER.md` | `docs/handoffs/v1.3/HANDOVER.md` | 限速版交接 | 1.3.0-beta | 历史，本地 |
| `VIDEO_HANDOFF.md` | `docs/handoffs/v1.0/VIDEO_HANDOFF.md` | 宣传片交接 | 1.0.0-beta | 历史，本地 |
| `docs/P0_ENVIRONMENT_AND_SOURCES.md` | `docs/research/P0_ENVIRONMENT_AND_SOURCES.md` | 环境与数据源预研 | 未知 | 历史，本地 |
| `docs/TEST_REPORT.md` | `docs/testing/v1.1/TEST_REPORT.md` | 历史验收 | 1.1 | 历史，本地 |
| `docs/GREEN_WAVE_ALGORITHM.md` | `docs/architecture/GREEN_WAVE_ALGORITHM.md` | 绿波算法设计 | 未知 | 有效，原未跟踪文档 |
| `录屏/ETS2_绿灯提前播报_Antigravity开发任务书_v1.0.md` | `docs/plans/v1.0/ETS2_绿灯提前播报_Antigravity开发任务书_v1.0.md` | 初版任务书 | 1.0 | 历史，本地 |
| `项目开发书/RHODES-NAV_绿波通行V2_开发任务书.md` | `docs/plans/RHODES-NAV_绿波通行V2_开发任务书.md` | 绿波 V2 需求 | 未知 | 历史，本地 |
| `项目开发书/RHODES-NAV_限速辅助开发任务书.md` | `docs/plans/RHODES-NAV_限速辅助开发任务书.md` | 限速辅助需求 | 未知 | 历史，本地 |
| `docs/reports/phase_3a_partial_index_report.md` | `docs/handoffs/v1.4/phase_3a_partial_index_report.md` | 3A 部分索引 | 1.4 开发 | 历史，后续见修复报告 |
| `docs/reports/phase_3b_dynamic_degradation_report.md` | `docs/handoffs/v1.4/phase_3b_dynamic_degradation_report.md` | 3B 动态降级 | 1.4 开发 | 历史，后续见修复报告 |
| `docs/reports/phase_3c_validation_report.md` | `docs/handoffs/v1.4/phase_3c_validation_report.md` | 3C 模式与验收准备 | 1.4.0-beta | 历史，后续见 Codex 交接 |
| `docs/reports/beyond_sector_distribution_map.png` | `docs/handoffs/v1.4/beyond_sector_distribution_map.png` | 3C 扇区分布附件 | 1.4 开发 | 历史，随原报告保留 |
| `V1.4.0_TECHNICAL_AUDIT.md` | `docs/audits/V1.4.0_TECHNICAL_AUDIT.md` | 独立审查 | 1.4.0-beta | 原始结论保留 |
| `RHODES-NAV_v1.4.0-beta_文档整理与全面整改任务书.md` | `docs/plans/RHODES-NAV_v1.4.0-beta_文档整理与全面整改任务书.md` | 七阶段整改计划 | 1.4.0-beta | 本轮依据 |
| `docs/DUAL_PLATFORM_RELEASE.md` | `docs/releases/DUAL_PLATFORM_RELEASE.md` | 双平台发布维护 | 通用 | 有效 |
| `CHANGELOG.md` | `docs/releases/CHANGELOG.md` | 版本更新记录 | 跨版本 | 有效 |
