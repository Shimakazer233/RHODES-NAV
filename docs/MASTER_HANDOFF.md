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

**2027-01-02 · v1.5.4-beta Windows x64 便携版已在 GitHub 和 Gitee 正式发布。** 收费站接缝与纵坡、语音中断、图标可信恢复和悬浮窗负纵坐标已修复。首次使用自动重建 v5 收费附表。行车日志按帧和事件独立轮转，可从诊断界面导出历史会话。发行提交 `7f0108a`，366 项回归通过。两端匿名回读与 Ed25519 验签通过。v1.5.3-beta 正式程序从 Gitee 在线更新至本版，配置与模拟语音文件全部保留，复查无重复更新。[版本记录](versions/v1.5.4-beta/HANDOFF.md) · [发布说明](releases/v1.5.4-beta.md) · [行车日志验收](testing/V1.5.4_DRIVING_LOG_REPORT.md) · [GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.4-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.4-beta)

**2027-01-02 · v1.5.3-beta 签名发行包已完成，打包版待实驾。** 四件套位于 `dist/candidate-20270102-v153-signed-6df1781a/`，ZIP SHA-256 为 `6df1781ad790bd985b0d438dd352d0436f537af80c3b7e6acd1bf4d4d6154272`。成品核实两项修复均已打入，完整回归 312 项通过。新版 EXE 自检、签名验证与旧版三种地图模式配置载入通过，隔离升级 `healthy`，冲突 0。[GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.3-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.3-beta) · [构建与验收](versions/v1.5.3-beta/HANDOFF.md) · [版本说明](releases/v1.5.3-beta.md)

**2027-01-02 · v1.5.3-beta 收费站兼容性修复，源码版法国同站实驾通过。** 欧洲 2.85 和大草原 1.7.1 的重复 HUD 消息曾使 v1.5.2-beta 建库失败。现在核对整组生效声明，仅合并全部明确为 `hud_message` 的重复动作。日志汇总合并来源，拒绝时记录具体原因。收费附表 v3 首次启用按需重建为 v4，主地图仍为 2.3 / v6。第二项修复分离图标显示状态和语音 `spoken` 锁，短暂横向失配可在连续性证据成立时恢复图标，向外发散、竞争道路、分岔、改道、高度、航向和隔离区仍撤销。四组实包共 16 次生命周期验证均进入 `ready`。故障轨迹回放覆盖两次短失配与恢复。用户确认同站同方向实驾通过，770.13 m 请求显示，连续可见 293 帧，0.91 m 因 `inside` 收起，语音完整播放一次。本趟定位稳定，未触发迟滞。`road_offset` 证据不足，暂不作为补偿量。绕行静默、节点接缝和跨隔离区恢复待实驾。[实驾与回放边界](versions/v1.5.3-beta/HANDOFF.md#旧版升级与验证边界) · [动作专项测试](../tests/test_toll_actions.py) · [显示迟滞测试](../tests/test_toll_display.py)

**2027-01-01 · v1.5.2-beta 已完成裁剪与回归。** 仅保留手动清缓存、用户确认跳过异常模组。基准 `aac5070`，智能兼容与纯 SDK 沿用 v1.5.1。未知区域扩展延期。主套件 263 项及收费独立 12、19 项全部通过。[最终范围](versions/v1.5.2-beta/DEVELOPMENT_PLAN.md) · [本版交接与验收](versions/v1.5.2-beta/HANDOFF.md) · [玩家说明](releases/v1.5.2-beta.md)

**模组选择。** 已确认的相同环境按 `approved_mod_environment` 复用。忽略后标记 `unverified_mods`，有效归档与收费附表保持一致。错误忽略可能导致识别偏差。早期 Lightfix 缺包与 AEM 打开失败发生在不同阶段，原始调查保存在本地 `docs/research/AEM_COMPATIBILITY_INVESTIGATION.md`。实包待验证。

**手动清理。** 在「语音与地图」设置页点击「清除缓存」，二次确认后执行。详见[清理边界与测试](#手动清除缓存)。

**2027-01-01 · v1.5.1-beta 双平台已公开发布。** 两端附注标签均指向发行恢复点 [`aac5070`](https://github.com/Shimakazer233/RHODES-NAV/commit/aac5070aacee24b24aef435282531a525583a329)。GitHub 与 Gitee 各四份附件匿名下载均成功，与签名原件逐字节一致。Gitee 通过浏览器补齐附件后，正式同步复核通过，`signature_verified=true`。[GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.1-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.1-beta) · [同步复核](https://github.com/Shimakazer233/RHODES-NAV/actions/runs/53131597260)

**升级验收。** v1.5.0-beta 正式客户端在本机检查更新遇到 Gitee 列表 API 限流，切换网络后仍为 HTTP 403。分段验证中，旧版按公开发行页和远程标签选中新版，真实下载、验签、隔离安装和新版启动健康检查通过。配置与自定义语音一致，零冲突。待接口恢复后复核旧版界面在线发现与进程交接。[双平台发布与升级验收](testing/V1.5.1_TOLL_ACCEPTANCE.md#双平台发布与升级验收)

**2027-01-01 · v1.5.1-beta 开发与缺陷修复结项。** 高速收费站图标和语音默认关闭。独立附表绑定活动地图，由原有模式仲裁和局部信任判定控制。普通道路接缝、弯道与单出口连接处的误撤销已修复。玩家确认连续收费站实驾通过。05 号塞尔维亚样本存在外部绕行，直到驶出分岔才确认必经，实际提前 6.33 秒开播，作为正常晚报保留。[最终验收](testing/V1.5.1_TOLL_ACCEPTANCE.md#最终实现与实驾结论) · [玩家说明](releases/v1.5.1-beta.md)

### v1.5.1 开发过程记录

**2027-01-01 · 黑山 06 复测通过两处弯道，入口接缝已补修。** 玩家确认提醒恢复，语音正常完成一次。第 628 帧撤销事件显示刚驶离的匝道被误判为竞争道路。已对上一帧刚驶离、接入单出口预制件的唯一道路做连续性核验。按完整导航和实车轨迹回放，从 642.74 米连续显示至 0.50 米，进入广场后收起。法国回放通过。独立回归 241/241，含收费专项 21 项。入口接缝补修随源码生效，旧候选包未更新。[复测详情](testing/V1.5.1_TOLL_ACCEPTANCE.md#黑山复测与入口接缝)

**2027-01-01 · v1.5.1-beta 黑山 06 弯道接缝已修正。** 实驾在 642.23 米显示，最后显示 453.06 米。逐帧日志在此前已达到容量上限。按实际活动库和选路构造车位，复现 451 米附近的弯道接缝误判。普通道路改用接缝两侧约 10 米曲线判断方向，沿用 35° 门限和原分岔、可信度及同站显播锁。撤销事件增加原因。两组合成车位连续显示至入口前 2.06 米，法国回放通过。独立 Windows 回归 240/240，含收费专项 20 项。使用当前源码版复测，旧包未更新。[黑山实驾与复现](testing/V1.5.1_TOLL_ACCEPTANCE.md#黑山波德戈里察弯道修正)

**2027-01-01 · v1.5.1-beta 法国实驾修正，使用当前工作树源码复测。** 首趟进站期间收费附表仍在准备。设置页和驾驶 HUD 现独立提示校验、构建及就绪。次趟在普通道路接缝误报竞争道路，撤销图标并中止语音。现核实共享节点的实际连接和方向，仅合并可信无岔的相邻路段投影。图标和语音上限 800 米，连续 1.2 秒后才首显，高速及其他道路语音计算窗口分别为 24、20 秒。法国局部回放从 752.57 米至 12.76 米连续显示 239 帧，模拟开播一次。Windows 回归 238 项通过。待玩家重启源码版实驾确认，旧候选包为修正前版本。[实驾记录与复测步骤](testing/V1.5.1_TOLL_ACCEPTANCE.md#法国实驾修正)

**2027-01-01 · v1.5.1-beta 收费站首版已正式接入，本地候选未发布。** 普通路径均交收费区时仅排除广场内部明确的 escort_only 专用通道。主开关及语音默认关闭。官方 572/656、活动 567/651 为静态有向连接。两库意大利、希腊各六向复验通过。智能兼容沿用原仲裁与局部可信检查，活动库两趟 8,332 帧三次正向通行各显播一次（回调模拟），外部绕行静默。标准模式保留全局保护，纯 SDK 停用。原 220、新增 15、阶段二 12、阶段三 19 项通过。官方样本合成驾驶已验证 Windows 真实 HUD 和开播，尚待带提示实驾。缺失平行路、近岔和间断留作反馈增量处理。[正式接入验收、候选包及截图](testing/V1.5.1_TOLL_ACCEPTANCE.md) · [正式任务书](plans/RHODES-NAV_v1.5.1_收费站首版正式开发任务书.md)

**第三阶段历史结项。** 保留弯道恢复 262 帧。历史 guarded 直接要求全库风险为 none，智能兼容的实际行为以第四阶段为准。[首版正式接入方案](plans/RHODES-NAV_v1.5.1_收费站首版正式接入方案.md) · [结项报告](research/V1.5.1_TOLL_PHASE3.md) · [隔离入口](research/toll_phase3/main.py)

**2027-01-01 · S→M 与 M 绕行两趟均完成。** 右支确认后仍有 11 帧旧候选，1.422 s 后导航重算，M 最近 768.90 m，未触发 500 m 条件。两趟目标弯道 262 帧在隔离回放中全部恢复。保留近站分岔、竞争道路缺失等阻断项，正式接入待定。[第二趟复核](research/V1.5.1_TOLL_PHASE2.md#第二趟绕行实驾复核)

**2027-01-01 · 收费站首趟弯道回放完成，待 M 绕行。** 原始 4,168 帧完整复现。普通道路改用端点切线重建弯道，恢复三段 157 帧，原有效帧全部保留。路口航向、邻接竞争和缺失平行路仍有风险。下一趟过 S 后走右侧低位匝道，观察偏离至导航重算的时差。实验仅限离线。[逐帧复核](research/V1.5.1_TOLL_PHASE2.md#首趟弯道逐帧回放) · [驾驶要求](research/toll_phase2/SAMPLING.md#第二趟绕行-m)

**2027-01-01 · 收费站首趟 S→M 静默采样完成。** 玩家确认两站均走 ETC，站内均未停车。500 m 检查点分别早于入口约 37.2、34.7 秒，300 m 检查点也通过。S 前投影横距最大 26.35 m，M 前两段各有 19 帧横距超限。优先复核弯道投影及分支绕行时的导航延迟。收费事件时刻待标注。[实驾复核](research/V1.5.1_TOLL_PHASE2.md#首趟静默实驾复核)

**2027-01-01 · v1.5.1 收费站第二阶段，暂缓带提示实驾。** 两套只读库独立重提成员、动作和有向几何，附表恢复各 52 条绑定和 84 条连接。普通卡车模型下三站六向及希腊留出组均在 500 m 确认 6/6。未收录的 8 m 平行路、旧导航延迟 0.5 s 仍会误报。原 220 项、新增 12 项和独立诊断自检通过。下一步仅建议按 S→M 与附近分支两趟静默采样，核实触发点、分岔选路与导航时差。正式接入待负责人决定。[第二阶段报告](research/V1.5.1_TOLL_PHASE2.md) · [实验脚本](research/toll_phase2/run.py) · [玩家采样单](research/toll_phase2/SAMPLING.md)

**2027-01-01 · v1.5.1 收费站预研，暂缓接入。** 现有索引存在称重站误判和共享节点绑定损失。官方三站六向构造路线中，严格扫描在入口前 500 m 确认 3 次，近距平行路和上下层仍有错误候选。下一步用可读收费触发区及多重节点关系补证，按意大利三站往返路线补 6 次实驾及 6 次负例。Windows 专项 22/22 通过。[调研结论与复跑](research/V1.5.1_TOLL_FEASIBILITY.md) · [隔离脚本](research/toll_probe.py)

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

### 手动清除缓存

- 仅由用户确认触发。扫描当前安装的 `data/` 顶层，匹配 `map_index.sqlite`、`map_index_v2.sqlite`、对应的 `.toll.sqlite`、旧式 `.tmp`、现行 `.<32 位小写十六进制 UUID>.tmp`、这些数据库及临时库的 `-journal`、`-wal`、`-shm`，以及 `dlc_scan_cache.json`。保留配时学习、配置、语音、日志、诊断、更新器文件和备份。自定义路径、子目录、游戏和模组目录均在扫描范围外。[文件白名单](../src/ets2_greenlight/map_cache.py)
- 地图检测、建图、收费附表校验或生成、驾驶使用本地索引时拒绝清理。引擎在采样锁内释放空闲连接。Windows 先独占全部候选，发现占用、链接或重解析点时整批停止。删除失败逐项记日志，数据库删除失败时保留配套辅助文件。弹窗按成功删除的文件大小合计，显示清理与失败数量。[引擎](../src/ets2_greenlight/engine.py) · [设置页](../src/ets2_greenlight/ui.py)
- 当前主库清除后，重启程序按原模式重建。纯 SDK 需切回地图模式，收费附表在功能启用且主库满足准入条件时按需生成。DLC 扫描缓存可在下一次环境检测时重新生成。
- Windows 隔离副本执行 `python -B -X utf8 -m unittest discover -s tests`，249 项通过，含新增 8 项。测试使用完整内置语音资源。Tk 销毁时仍有历史线程提示。另在 100%、125%、150% 缩放的最小设置窗口核验按钮、取消和确认，验证真实只读文件、SQLite 占用与目录联接保护。清理验证仅使用临时目录。[专项测试](../tests/test_map_cache.py)

## 验证、构建和下一步

v1.5.3-beta 正式回归共 312 项通过，含主套件 281 项、两套独立收费回归 12 和 19 项。打包版待实驾。[发行包与验收记录](versions/v1.5.3-beta/HANDOFF.md)

v1.5.1-beta 正式回归 241 项、第二阶段 12 项、第三阶段 19 项全部通过。已签名产物位于 `dist/candidate-20270101-v151-signed-c643c52c/`。发行附件应逐字节复用。[四件套摘要和回归](testing/V1.5.1_TOLL_ACCEPTANCE.md#签名发行包与回归) · [上一版更新器验收](testing/V1.5.0_UPDATER_TEST_REPORT.md)

下一版本使用独立构建目录并按[签名流程](releases/UPDATER_SIGNING.md)核对公钥、清单与签名。两个同机加密副本依赖同一 Windows 账户和应用缓存，跨设备备份仍需负责人设置口令并导出到离线介质。全新无 Python 系统、外部语音路径、真实突然断电、长期文件占用仍待验证。升级中断演练使用进程终止。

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
