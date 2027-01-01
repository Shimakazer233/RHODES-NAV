# RHODES-NAV 资料索引

[协作规范](../AGENTS.md) · [主交接书](MASTER_HANDOFF.md) · [迁移记录](DOCUMENT_MIGRATION.md) · [使用说明](../README.md) · [软件许可](../LICENSE) · [第三方许可](THIRD_PARTY_LICENSES.md)

## 当前公开版本 v1.5.0-beta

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
