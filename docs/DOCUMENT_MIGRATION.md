# 文档迁移记录

2027-01-01 · 分支 `feat/phase-3c-v1.4.0-beta`，基点 `4fee6df`。开始时已跟踪文件无差异，审查、整改任务、绿波算法和项目开发书两份需求未跟踪。未发现原 AGENTS 或工作区 Gemini 规则，.agents 仅有本地技能。另一个 v1.3.3 热修工作树独立保留。

共迁移 16 份 Markdown 和 1 张附件，其中 7 项使用 git mv。每项移动前检查目标，移动后逐字节核对 SHA-256，再修正相对链接。旧主交接按原版本归档。原始审查、任务书及预研内容保留。原忽略资料与本地需求继续按本地资料管理。README、LICENSE、模板、配置和构建入口保留原位，第三方许可文件保留便携包所需路径。

旧主交接第 8 节提到的 `rhodes_nav_partial_index_research_report.md`、`rhodes_nav_phase_2_5_beyond_report.md` 未在本工作区找到原件，沿用[历史摘要](handoffs/v1.3/MASTER_HANDOFF_v1.3.3-beta.md)。依赖、构建、私人素材、运行数据、技能和外部工作树不纳入迁移。旧路径仅供检索。

七阶段交付复核通过。三处表格逐字一致，17 个目标存在，旧路径均已迁移。根 README、AGENTS 与 docs 中共检查 92 处本地 Markdown 链接，失效 0 处。原审查 SHA-256 与迁移前一致。补入 Beyond 实驾路线和新绘路线图后再次检查 98 处本地链接，全部可达。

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
