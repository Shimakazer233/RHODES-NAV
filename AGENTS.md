# RHODES-NAV 开发协作规范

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

从[主交接书](docs/MASTER_HANDOFF.md)与[资料索引](docs/INDEX.md)进入。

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
