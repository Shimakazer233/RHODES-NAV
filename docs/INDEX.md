# RHODES-NAV 资料索引

[协作规范](../AGENTS.md) · [主交接书](MASTER_HANDOFF.md) · [迁移记录](DOCUMENT_MIGRATION.md) · [使用说明](../README.md) · [软件许可](../LICENSE) · [第三方许可](THIRD_PARTY_LICENSES.md)

## v1.5.4-beta 收费站提醒修复与行车日志导出

2027-01-02 · 双平台已发布 `7f0108a`，旧版在线升级及同版本复查通过。 [发行记录与升级验收](versions/v1.5.4-beta/HANDOFF.md) · [版本说明](releases/v1.5.4-beta.md) · [日志系统、导航快照与压力验证](testing/V1.5.4_DRIVING_LOG_REPORT.md) · [更新日志](releases/CHANGELOG.md) · [GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.4-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.4-beta)

## v1.5.3-beta 收费站兼容性修复

2027-01-02 · Windows x64 便携包已完成本地生产签名、验签、资源检查与 v1.5.2-beta 隔离升级。打包版实驾待验。[GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.3-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.3-beta) · [构建与验收](versions/v1.5.3-beta/HANDOFF.md) · [版本说明](releases/v1.5.3-beta.md) · [更新日志](releases/CHANGELOG.md)

2027-01-02 · 源码版法国同站实驾通过。纯 HUD 重复定义按组核验，收费附表升级 v4。四组实包 16 次验证均就绪。图标显示与语音锁分离，历史轨迹回放覆盖两次短失配，同站实驾连续可见 293 帧，语音一次。回归共 312 项通过。[实驾与回放边界](versions/v1.5.3-beta/HANDOFF.md#旧版升级与验证边界) · [动作冲突测试](../tests/test_toll_actions.py) · [显示迟滞测试](../tests/test_toll_display.py)

## v1.5.2-beta 手动清理缓存与异常模组选择

2027-01-01 · [最终范围](versions/v1.5.2-beta/DEVELOPMENT_PLAN.md) · [交接与验收](versions/v1.5.2-beta/HANDOFF.md) · [玩家说明](releases/v1.5.2-beta.md) · [更新日志](releases/CHANGELOG.md) · [异常模组专项](../tests/test_mod_review.py)

前期 AEM 兼容性调查保存在本地 `research/AEM_COMPATIBILITY_INVESTIGATION.md`。实现边界见本版交接。

2027-01-01 · 「语音与地图」设置页增加手动清理、占用检查和释放空间统计。[清理范围与验收](MASTER_HANDOFF.md#手动清除缓存) · [文件白名单](../src/ets2_greenlight/map_cache.py) · [专项测试](../tests/test_map_cache.py)

## v1.5.1-beta 高速收费站提前提醒

2027-01-01 · 双平台公开发行，恢复点 `aac5070`。272 项回归、双平台匿名下载、验签及隔离升级通过。Gitee 列表 API 限流影响本机在线发现。[GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.1-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.1-beta) · [发行包摘要](testing/V1.5.1_TOLL_ACCEPTANCE.md#签名发行包与回归) · [同步与升级验收](testing/V1.5.1_TOLL_ACCEPTANCE.md#双平台发布与升级验收)

2027-01-01 · 收费站功能结项。连续收费站实驾通过，保留塞尔维亚近岔晚报限制。[玩家说明](releases/v1.5.1-beta.md) · [最终实现与实驾结论](testing/V1.5.1_TOLL_ACCEPTANCE.md#最终实现与实驾结论) · [主交接书](MASTER_HANDOFF.md)

2027-01-01 · 黑山 06 波德戈里察两处弯道实驾通过，另修正入口前约 125 米处的单出口接缝误判，实车轨迹回放持续显示至进站。[实驾事件与弯道修正](testing/V1.5.1_TOLL_ACCEPTANCE.md#黑山波德戈里察弯道修正) · [复测与入口接缝](testing/V1.5.1_TOLL_ACCEPTANCE.md#黑山复测与入口接缝)

2027-01-01 · 法国实驾后修正收费数据加载提示、道路接缝误判和提醒距离。当前源码采用 800 米上限，旧候选包及其历史统计为 500 米版本。[法国实驾修正与复测步骤](testing/V1.5.1_TOLL_ACCEPTANCE.md#法国实驾修正) · [主交接书](MASTER_HANDOFF.md)

2027-01-01 · 第四阶段已接入。智能兼容按局部信任和动态降级工作，原 guarded 对照仅代表整库严格保护。两套库与两趟实车记录的正式复验、截图、音频及候选包位置见验收报告。[正式开发任务书](plans/RHODES-NAV_v1.5.1_收费站首版正式开发任务书.md) · [正式验收与已知限制](testing/V1.5.1_TOLL_ACCEPTANCE.md) · [收费专项](../tests/test_toll.py) · [更新记录](releases/CHANGELOG.md)

## v1.5.1 高速收费站提前播报预研

**2027-01-01 · 第三阶段结项，普通站图标与可选语音进入首版开发准备。** 近距分岔待选路明确，失联与缺图按风险静默。[首版正式接入方案](plans/RHODES-NAV_v1.5.1_收费站首版正式接入方案.md) · [第三阶段任务书](plans/RHODES-NAV_v1.5.1_收费站第三阶段开发任务书.md) · [结论与复跑](research/V1.5.1_TOLL_PHASE3.md) · [实验入口](research/toll_phase3/main.py) · [结果摘要](research/toll_phase3/results/summary.json) · [分岔矩阵](research/toll_phase3/results/matrix.tsv) · [专项测试](research/toll_phase3/test_phase3.py)

**2027-01-01 · 第二趟右支绕行完成。** 确认右支后残留 11 帧 M 候选，未达到 500 m 提醒条件。第二趟另恢复 S 前 105 帧弯道定位。[实驾复核](research/V1.5.1_TOLL_PHASE2.md#第二趟绕行实驾复核) · [分岔复核脚本](research/toll_phase2/fork_review.py)

**2027-01-01 · 首趟弯道回放。** 恢复三段 157 帧横距拒绝，另有路口航向与邻接竞争待核实。[误差与连续性](research/V1.5.1_TOLL_PHASE2.md#首趟弯道逐帧回放) · [隔离回放脚本](research/toll_phase2/curve_replay.py) · [第二趟绕行 M](research/toll_phase2/SAMPLING.md#第二趟绕行-m)

**2027-01-01 · 首趟 S→M 静默实驾完成。** 两站均走 ETC，在 500 m、300 m 均连续确认，进站前弯道仍有投影中断。待补绕行样本与收费事件时刻。[实驾复核](research/V1.5.1_TOLL_PHASE2.md#首趟静默实驾复核)

**2027-01-01 · 第二阶段离线验证完成。** 两库各恢复 52 条绑定、84 条连接。普通货运模型三站六向 500 m 确认 6/6，缺失平行道路和重算延迟仍会误报。仅建议定点静默采样。[第二阶段任务书](plans/RHODES-NAV_v1.5.1_收费站第二阶段离线验证任务书.md) · [报告与复跑](research/V1.5.1_TOLL_PHASE2.md) · [逐例数据](research/toll_phase2/results/passes.tsv) · [采样单](research/toll_phase2/SAMPLING.md)

2027-01-01 · 建议补充可读收费触发区与共享节点绑定后再验证。三站六向为离线构造，实驾待采样。[调研委托](plans/RHODES-NAV_v1.5.1_高速收费站提前播报调研报告.md) · [报告、失败样本与采样路线](research/V1.5.1_TOLL_FEASIBILITY.md) · [隔离复验脚本](research/toll_probe.py)

## 历史公开版本 v1.5.0-beta

2027-01-01 · GitHub 和 Gitee 的四份附件均通过匿名下载和验签。首次手动安装，后续可通过内置更新器升级。[发布说明](releases/v1.5.0-beta.md) · [发行验收](testing/V1.5.0_UPDATER_TEST_REPORT.md#公开发行验收) · [更新日志](releases/CHANGELOG.md)

- [开发任务书](plans/RHODES-NAV_v1.5.0-beta_内置更新器开发任务书.md) · [Codex 交接及候选位置](handoffs/v1.5/V1.5.0_CODEX_HANDOFF.md)
- [正式签名候选、篡改测试、220 项回归、真实查询、隔离换版与中断恢复](testing/V1.5.0_UPDATER_TEST_REPORT.md)
- [生产签名、密钥备份与恢复](releases/UPDATER_SIGNING.md) · [双平台发布](releases/DUAL_PLATFORM_RELEASE.md)
- [Gitee 预研任务书](plans/RHODES-NAV_Gitee自动更新预研与实测任务书.md) · [预研报告](research/GITEE_AUTO_UPDATE_FEASIBILITY.md)

## 历史版本 v1.4.0-beta

2027-01-01 项目负责人已接受剩余实机验收风险，批准发布。智能兼容模式仍为 Beta。[便携版实驾记录](testing/V1.4.0_REGRESSION_REPORT.md#便携版实驾记录) · [后续观察清单](testing/V1.4.0_REGRESSION_REPORT.md#后续观察清单)

- [独立技术审查及原始结论](audits/V1.4.0_TECHNICAL_AUDIT.md)
- [18 项修复、流程图、性能对照与极其猫开发说明](fixes/V1.4.0_FIX_REPORT.md)
- [T01～T50、原失败 24 项、新增 21 项及待实驾路线](testing/V1.4.0_REGRESSION_REPORT.md)
- [Beyond 双向实驾记录](testing/V1.4.0_REGRESSION_REPORT.md#beyond-实驾记录) · [Beyond 实驾路线与检查点](testing/V1.4.0_REGRESSION_REPORT.md#beyond-实驾路线) · [西巴尔干 #4 进、#5 出路线图](testing/Beyond_v140_route_4_5.png)
- [Codex 最终交接、便携候选位置和校验值](handoffs/v1.4/V1.4.0_CODEX_HANDOFF.md)
- [Gitee 自动更新实测、三版本串联与回滚](research/GITEE_AUTO_UPDATE_FEASIBILITY.md) · [本地外置助手](research/gitee_update_lab/run.py) · [离线故障测试](research/gitee_update_lab/faults.py)

## 已迁移资料

标记本地的资料仅在开发者工作区保留。

- 旧主交接、预研摘要（1.3.3-beta，历史，由 docs/MASTER_HANDOFF.md 接替） [MASTER_HANDOFF_v1.3.3-beta.md](handoffs/v1.3/MASTER_HANDOFF_v1.3.3-beta.md)
- 限速版交接（1.3.0-beta，历史，本地） `handoffs/v1.3/HANDOVER.md`
- 宣传片交接（1.0.0-beta，历史，本地） `handoffs/v1.0/VIDEO_HANDOFF.md`
- 环境与数据源预研（未知，历史，本地） `research/P0_ENVIRONMENT_AND_SOURCES.md`
- 历史验收（1.1，历史，本地） `testing/v1.1/TEST_REPORT.md`
- 绿波算法设计（未知，有效，原未跟踪文档） [GREEN_WAVE_ALGORITHM.md](architecture/GREEN_WAVE_ALGORITHM.md)
- 初版任务书（1.0，历史，本地） `plans/v1.0/ETS2_绿灯提前播报_Antigravity开发任务书_v1.0.md`
- 绿波 V2 需求（未知，历史，本地） `plans/RHODES-NAV_绿波通行V2_开发任务书.md`
- 限速辅助需求（未知，历史，本地） `plans/RHODES-NAV_限速辅助开发任务书.md`
- 3A 部分索引（1.4 开发，历史，后续见修复报告） [phase_3a_partial_index_report.md](handoffs/v1.4/phase_3a_partial_index_report.md)
- 3B 动态降级（1.4 开发，历史，后续见修复报告） [phase_3b_dynamic_degradation_report.md](handoffs/v1.4/phase_3b_dynamic_degradation_report.md)
- 3C 模式与验收准备（1.4.0-beta，历史，后续见 Codex 交接） [phase_3c_validation_report.md](handoffs/v1.4/phase_3c_validation_report.md)
- 3C 扇区分布附件（1.4 开发，历史，随原报告保留） [beyond_sector_distribution_map.png](handoffs/v1.4/beyond_sector_distribution_map.png)
- 独立审查（1.4.0-beta，原始结论保留） [V1.4.0_TECHNICAL_AUDIT.md](audits/V1.4.0_TECHNICAL_AUDIT.md)
- 七阶段整改计划（1.4.0-beta，本轮依据） [RHODES-NAV_v1.4.0-beta_文档整理与全面整改任务书.md](plans/RHODES-NAV_v1.4.0-beta_文档整理与全面整改任务书.md)
- 双平台发布维护（通用，有效） [DUAL_PLATFORM_RELEASE.md](releases/DUAL_PLATFORM_RELEASE.md)
- 版本更新记录（跨版本，有效） [CHANGELOG.md](releases/CHANGELOG.md)

## 固定位置

- [语音模板说明](../voice_pack_template/台词参考_README.txt) 随模板打包。
- 宣传片子项目本地入口 `promo_video/README.md`。环境依赖见 [requirements.txt](../requirements.txt)。
