# RHODES-NAV Phase 3B 阶段验收报告：运行时路线断点截断、分功能动态降级与自动恢复

> 日期：2026-12-31  
> 前置提交：`ca0190a`（Phase 3A Schema v2.3 与模组挂载修复，159 项回归基线）  
> 本阶段状态：**Phase 3B 已完成并通过全量自动化回归（166/166）、真实 WinMM 语音生命周期交叉测试及原版 / 真实 Beyond V12 离线模拟验证，等待人工验收后进入 Phase 3C**  
> 边界声明：**本报告全部真实地图验证均为基于本机真实 ETS2 1.62.4.2s 与 Beyond V12 档案的离线模拟验证（Offline Simulation），尚未进行游戏内实车驾驶验证（留待 Phase 3C 完成）。** 未发布新版本，未将部分索引设为默认构建模式，`cross_file_possible` 默认仍保持保守降级策略。

---

## 1. Phase 3B 核心架构与代码变更清单

| 模块文件 | 核心实现内容 |
|---|---|
| `src/ets2_greenlight/map_index.py` | ① **保留缺失节点槽位与硬截断**：以 `_resolve_route_slots()` + `_match_truck_in_slots()` + `_extract_contiguous_corridor()` 替代旧版跳过缺失节点的 `_resolve_route_slice()`，遇到缺失节点、进入/跨越 `untrusted_sectors` 或 SQLite 无道路/非同 Prefab 的 `> 250 m` 断开跳变时，**在首个断点处立即硬截断**，彻底杜绝合成弦；② **高速出口完整拓扑校验**：`project_ahead_highway_exits()` 逐段校验 `road_attrs.trust_flags`、前方路口 `is_topology_trusted` 及分岔所有兄弟出口臂连通道路（`has_untrusted_outgoing_road_from_node()`），任一不可信立即截断并禁止输出断点之后的出口；上游 350 m 主路车道连续性回溯遇缺节点/不可信道路时保守退回中性直行；③ **限速预告走廊门控**：`project_ahead_speed_limits()` 遇到 `speed_sign_integrity == "untrusted"`、缺失节点、不可信扇区或 `road_attrs.trust_flags != 0` 时立即截断，绝不跨越不可信道路预测（但前方仅 Prefab 缺失时**不误杀**限速预告）；④ **信号灯预览截断与静态配时隔离**：`project_ahead_intersections_detailed()` 遇到 `not is_topology_trusted` 时**绝不当作“无信号灯”跳过**，而是截断并触发 SDK 走廊回落；仅 `TIMING_UNTRUSTED(32)` 时保持几何与绑灯，但显式传递 `timing_trusted=False` 并清零静态 `bound_semaphore_timing`。 |
| `src/ets2_greenlight/degradation.py`（新增） | 实现 `DynamicDegradationArbiter` 与 `_ChannelHysteresis`：① **最高优先级门控**：用户手动启用 `cfg.map_compat_mode=True` 永远优先，直接锁定 `overall_mode="forced_pure_sdk"`；② **`cross_file_possible` 保守处理**：默认 `cross_file_policy="conservative"` 整图保守降级为 `degraded_pure_sdk` 且保留 `cross_file_risk_preserved=True`；即使显式切换至 `"cautious_partial"`，也**绝不**因扇区保留率高或几何校验 0 失配而消除 `unknown_override_risk="cross_file_possible"` 或宣称 `full_map`（最高仅显示 `partial_map_cautious`）；③ **按功能独立降级**：`preview`、`highway_exit`、`speed_ahead` 分别维护独立迟滞状态机；④ **非对称迟滞防抖**：进入不可信区 **0 ms 即时降级**（仅在状态跃迁单帧产生取消沿，**严禁每帧重复取消语音**）；恢复需连续满足 **行驶 `>= 2.0 s` 且 `>= 50 m`**（或 **停车 `>= 3.0 s`**），期间任何单帧异常立即清零重计；⑤ **即时状态重置**：车辆传送/读档、路线重算、取消导航（自由驾驶）或热切换地图索引时立即清空迟滞状态与路线追踪锚点。 |
| `src/ets2_greenlight/preview.py` | 接入 `degradation_arbiter`：① 不可信走廊/不可读扇区自动无缝切入 `_compute_corridor_preview()`（实时 SDK 匹配，标签 `自动降级(纯SDK)`，并强制 `allow_map_timing=False` 防止静态配时泄漏）；② 仅 `TIMING_UNTRUSTED(32)` 路口关闭 `use_map_timing` 同时保留实时 SDK 倒计时与绿波当前绿灯/实时学习能力；③ 在 `cross_file_possible` 谨慎模式下，即使 `ppd_pos_and_id_bound` 匹配也强制开启近场 `matcher` 实时多相位交叉核验，补齐“控制点几何相同但加密修改灯组绑定”的静态盲区。 |
| `src/ets2_greenlight/highway_exit.py` | 接入 `degradation_arbiter`：完整保留 `no_active_route` 逻辑；动态降级时**仅在从活跃态跃迁至降级态的单帧**触发 `cancel_pending_audio=True`（经 `cancel_by_tag("highway_exit")` 隔离取消），后续稳定降级帧 `cancel_pending_audio=False`，绝不重复打断其他模块语音；恢复时重置瞬态确认计时且不追播旧出口。 |
| `src/ets2_greenlight/speed_assist.py` | 接入 `degradation_arbiter`：仅作用于前方降限预告（`_step_ahead_preview`），**100% 保留当前 SDK 限速变化提醒（`speed_limit_current`）与无声超速视觉**；降级跃迁时仅当存在待播/在播的 `ahead:` 预告事件才发出取消，绝不误伤正在播放的 `speed_limit_current` 语音。 |
| `src/ets2_greenlight/models.py` & `src/ets2_greenlight/engine.py` | 新增 `DynamicDegradationSnapshot` 并挂接至 `EngineFrame.degradation`；在 `CoreEngine.step_once()` 中按 `begin_frame -> preview / highway_exit / speed_assist -> finalize_frame` 顺序协同，在 `set_map_compat_mode` 与异步热替换中同步更新仲裁器；**`audio.py` 与既有 `v1.3.3-beta` 音频仲裁分支零回退**。 |
| `tests/test_dynamic_degradation_phase3b.py`（新增） | 新增 7 项 Phase 3B 专项回归（全量回归由 159 项扩展至 **166 项**），含真实 Windows `waveOut` 音频交叉测试。 |

---

## 2. 自动化回归与 `v1.3.3-beta` 音频生命周期保护验证

- 全量测试命令：`$env:PYTHONPATH = "src"; python -m unittest discover -s tests -q`
- 全量测试结果：**166 / 166 全部通过（0 失败、0 错误、0 跳过）**
  - 既有 **159 项**（含 `tests/test_audio_lifecycle.py` 全部 **14 项** WinMM 音频测试、`test_map_compat_mode.py`、`test_partial_index_phase3a.py`、`test_release_dual_platform.py`）：**100% 通过**。
  - 新增 `tests/test_dynamic_degradation_phase3b.py` **7 项**专项测试：**100% 通过**，具体覆盖：
    1. 缺失节点缺口硬截断与 ~3 km 合成弦污染消除；
    2. 上游不可信 Prefab 及兄弟出口臂不可信道路截断（消除“第二出口误报第一出口”），同时证明无关的前方限速预告不被误杀；
    3. 不可信道路截断前方降限预告（不跨坏路预测）与 `TIMING_UNTRUSTED(32)` 保留实时 SDK 信号灯与绿波；
    4. 完整/部分可信区 ↔ 不可读扇区双向切换、0 ms 即时降级、`< 2.0 s / < 50 m` 防抖保持、单帧毛刺重计、`>= 2.0 s & >= 50 m` 自动恢复、车辆传送即时重置、取消导航自由驾驶、以及用户强制纯 SDK 兼容模式最高优先级；
    5. 停车稳定 `>= 3.0 s` 恢复与路线重算（`rerouted=True`）即时重置；
    6. `cross_file_possible` 默认保守降级至纯 SDK，及 `cautious_partial` 模式下永不宣称 `full_map` 且保留未知风险标志；
    7. **真实 Windows `waveOut` 音频交叉回归**（4 组场景）：
       - 场景 A：绿波 `hold_speed` 在不可读扇区播报期间连续刷 20 帧降级状态，`highway_exit.cancel_pending_audio` 触发次数 = **0**，`waveOutReset` 调用次数 = **0**，语音正常播完（`reason == "ok"`）；
       - 场景 B：当前 SDK 限速骤降 `80 → 50`（`speed_limit_current`）在同步跨入不可读扇区（触发 `highway_exit` 与 `speed_ahead` 降级）时，`waveOutReset` 调用次数 = **0**，完整播完；
       - 场景 C：降级态下手动试听（`audition`）全程不被打断（`waveOutReset` = **0**）；
       - 场景 D：降级态下停车红灯提前 5 秒提醒（`PRIORITY_STOP=10`）仍可正常触发播报。

---

## 3. 第二阶段真实地图污染复现与消除实测（离线模拟）

使用正式 `MapIndexBuilder` 与 `MapIndex` 在本机真实 **ETS2 1.62.4.2s** 全图索引上复现 Phase 2 报告中的两类致命运行时污染：

| 真实 ETS2 1.62 故障场景 | Phase 2（Schema v2.2 旧运行时）实测错误 | Phase 3B（Schema v2.3 + 断点截断）实测结果 | 验收结论 |
|---|---|---|---|
| **Bug #1：单个上游出口 Prefab 缺失**<br>真实连续出口走廊：`PF_368783150420131857`（`token=369`，`219.7 m`）→ `PF_368783152056959029`（`516.66 m`，原版 `intermediate_same_side_exits = 1`） | 静默吞掉上游出口，下游目标出口 `intermediate_same_side_exits` 由 `1 → 0`，将“第二出口右转”误报为立即右转（`highway_exit_right`） | 在 `219.7 m` 处立即硬截断（`truncated_by_integrity=True`，`break_reason="untrusted_prefab_topology"`），`emitted_forks_count = 0`，**下游出口零误报** | **彻底消除** |
| **Bug #2：途径单个地图扇区不可读**<br>真实 62 节点高速路线途径加密隔离扇区 `sec+0001-0002.base`（27 节点缺失，原弧长 `2,979.9 m`） | 跳过 27 缺失节点拉出 `23.6 m` 合成弦，下游 `PF_6282991570888100246` 测距偏短 **`-2,957.0 m`**（真实 `5,608.57 m` 误报为 `2,651.6 m`） | 高速出口与前方降限均在 `2,627.95 m` 缺失扇区边界硬截断（`break_reason="missing_route_node"`），完整保留缺口前的 **1 个**合法出口，**`> 1 m` 测距误差数量 = 0**，零合成弦 | **彻底消除** |

---

## 4. 真实 Beyond V12 环境离线运行时模拟验证（离线模拟 vs 实车测试明确区分）

> **测试性质说明**：以下验证基于本机真实 ETS2 `1.62.4.2s` 官方 15 档案 + 真实 `Beyond_by_TerraMaps_5..1.scs` 构建的 Schema v2.3 部分索引（`1,143` 可信扇区、`477` 隔离扇区、`unknown_override_risk = "cross_file_possible"`），通过注入真实柏林 A10 环城高速路线与希腊/阿尔巴尼亚衔接扇区 `(9, 14)` 坐标驱动 `CoreEngine.step_once()` 完成**离线模拟测试**；**真实游戏进程内实车联调属于 Phase 3C 范围，尚未执行。**

| 模拟场景 | 输入条件 | Phase 3B 实测输出 | 结论 |
|---|---|---|---|
| **C1. 默认保守策略（柏林 A10）** | `cross_file_policy="conservative"`（默认），车辆位于柏林 A10 真实高速（`PF_2808473533213900899`） | `overall_mode = "degraded_pure_sdk"`，`cross_file_risk_preserved = True`（不因柏林 100% 保留率消除跨文件风险） | 符合保守原则 |
| **C2. 显式谨慎部分模式（柏林 A10）** | 显式设置 `cross_file_policy="cautious_partial"` | `overall_mode = "partial_map_cautious"`（**绝不宣称 `full_map`**），`unknown_override_risk = "cross_file_possible"` 持续保留，`highway_exit_mode = "cautious"`，正常检出柏林 A10 分岔 | 风险透明 + 功能恢复 |
| **C3. 驶入真实 Beyond 遮蔽扇区 `(9, 14)`** | 车辆坐标切入 `sec+0009+0014.base`（希腊/阿尔巴尼亚边界） | **0 ms 即时降级**：`overall_mode = "degraded_pure_sdk"`，`in_untrusted_sector = True`，`preview.route_mode = "road_corridor"`，高速出口与前方降限静默 | 符合预期 |
| **C4. 返回柏林 A10 可信高速（迟滞验证）** | 离开 `(9, 14)` 沿柏林 A10 以 90 km/h 连续行驶 | `1.0 s` 时保持 `highway_exit_mode = "degraded_sdk"`（防跳变）；连续行驶 `2.5 s` / `62.5 m` 后自动恢复 `overall_mode = "partial_map_cautious"` | 迟滞与自动恢复通过 |
| **C5. Beyond `(9, 14)` 传送至柏林 A10** | `teleport_or_reload = True` 跨区传送 | 迟滞与追踪即时清零，下一有效帧直接恢复 `overall_mode = "partial_map_cautious"` | 传送重置通过 |
| **C6. 取消导航（自由驾驶）** | `route.status = ONLINE_EMPTY` | `highway_exit.reject_reason = "no_active_route"`，安全切入自由驾驶 SDK 模式，零误取消 | 自由驾驶通过 |
| **C7. 用户强制纯 SDK 兼容模式** | `set_map_compat_mode(True)` | `overall_mode = "forced_pure_sdk"`，最高优先级覆盖全部策略 | 最高优先级通过 |

---

## 5. 待 Phase 3C 衔接事项

1. **UI 状态透明度展示**：在主界面顶栏、诊断抽屉与地图设置中清晰呈现 `complete / partial_map_cautious / partial_degraded / degraded_pure_sdk / forced_pure_sdk` 与 `unknown_override_risk` 说明，同时保留一键纯 SDK 兼容模式与默认安全门控策略。
2. **真实游戏实车验收**：在 ETS2 `1.62.4.2s` + Beyond V12 真实游戏进程中执行柏林可信区、希腊边界跨界往返、Beyond 内部降级区及自由驾驶/手动试听四维实车验收；并在获取 `ProMods + Beyond + RIW + WBPD` 组合样本后执行多图同路径遮蔽门禁复测。
