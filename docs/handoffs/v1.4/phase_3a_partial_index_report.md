# RHODES-NAV Phase 3A 阶段验收报告：Schema v2.3、部分索引隔离与模组挂载修复

> 日期：2026-12-31  
> 基线提交：`2fee172`（`v1.3.3-beta` 音频热修复 + 双平台发布工作流，原 151 项自动化回归基线）  
> 本阶段状态：**Phase 3A 已完成并通过全量自动化回归（159/159）与真实 ETS2 1.62.4.2s + Beyond V12 隔离构建验证，等待人工验收后进入 Phase 3B**  
> 合规边界：全程只读、零解密/零绕过加密资源、零修改游戏文件与用户存档、未改动 `v1.3.3-beta` 音频生命周期逻辑与双平台发布工作流、未发布新版本。

---

## 1. 恢复开发前基线核查结论

| 核查项 | 实查结果 |
|---|---|
| 主线提交基线 | `main` 位于 `2fee172`（已整合 `4ee9947` / `25bc2f4` `v1.3.3-beta` 音频修复、`fba91f3` 文档及 `f938af7` 双平台发布工具） |
| 既有 Phase 3 代码进度 | 仓库内此前尚无 Phase 3 提交（Phase 2 / 2.5 为独立只读调研），本次从零落地 Phase 3A |
| 语音与兼容模式保护 | `audio.py`、`engine.py`、`test_audio_lifecycle.py`、`.github/workflows/sync-gitee-release.yml`、`scripts/release_dual_platform.py` **零修改**；纯 SDK 兼容模式（`map_compat_mode`）与 `v1.3.1/v1.3.2` 默认严格模式完整保留 |
| 安全上线门控 | 在 Phase 3B 运行时路线断点截断与动态降级尚未合入前，`MapIndexBuilder.build_sync()` / `build_async()` 与 `LayeredScsFs` **默认仍保持 `strict` 策略**（`allow_partial=False`），杜绝未受运行时保护的部分索引被直接用于实车播报；部分索引能力通过显式 `allow_partial=True`（CLI：`--mode build-map --allow-partial`）启用验证 |

---

## 2. Phase 3A 核心代码变更清单

| 模块文件 | 核心实现内容 |
|---|---|
| `src/ets2_greenlight/scs_archive.py` | ① `ScsArchive` 新增解包目录型模组挂载（`kind="dir"`），内置路径穿越防护（`is_relative_to`）；② `LayeredScsFs` 新增 `partial_policy`（`"strict"` \| `"partial_isolate"`）与结构化 `ReadResult` 返回（`read_with_status()`）；③ 在 `partial_isolate` 下遇到加密拓扑文件或加密辅助文件时**绝不静默回退至低优先级副本**，仅在 `shadowed_lower_bytes` 中返回被遮蔽下层字节供只读 Token 标脏审计；④ 若档案目录清单本身不可列举（`list_dir_merged(..., topology_critical=True)`），即使部分模式也保守中止。 |
| `src/ets2_greenlight/scs_map_parser.py` | ① 新增 `PrefabTrustFlags`（Bit 0–5：`MISSING_PREFAB_DEF=1`、`MISSING_PPD=2`、`SHADOWED_BY_ENCRYPTED_DEF=4`、`PPD_NODE_COUNT_OR_GEOM_MISMATCH=8`、`MISSING_MEMBER_NODE=16`、`TIMING_UNTRUSTED=32`）、`PREFAB_TOPO_UNTRUSTED_MASK=0x1F` 与 `RoadTrustFlags`（`MISSING_ROAD_LOOK=1`、`SHADOWED_ROAD_LOOK=2`）；② 新增 `parse_sector_coords()`、`extract_sii_includes()` 与控制点几何反投影校验 `verify_prefab_control_nodes_geometry(..., max_err_m=5.0)`。 |
| `src/ets2_greenlight/map_builder.py` | ① Schema 升级至 **`2.3`**（`PARSER_VERSION = "ets2_v907_ppd25_v6"`）：`prefabs` 与 `road_attrs` 新增 `trust_flags`，新增 `tainted_resources` 与 `untrusted_sectors` 审计表，`meta` 新增 `index_mode`、`speed_sign_integrity`、`unknown_override_risk`、`integrity_summary_json`；② 彻底消除 4 类静默数据污染：拓扑不可信 Prefab 显式写 `has_traffic_light=-1` 与 `prefab_nodes.node_idx=-1`，缺失/遮蔽 `road_look` 显式写 `class=0, lanes=0, trust_flags!=0`，缺失/遮蔽 `semaphore_profile` 显式写 `TIMING_UNTRUSTED(32)` 并剥离静态 `"iv"`（禁止静默回退 `ppd_raw`）；③ 实现 SII `@include` 递归展开与加密审计；④ 增加 0 可读扇区存活门控；⑤ 修复两项模组发现遗漏：支持含空格本地模组名（如 `ETS2 Global Background Map.scs`）、按 `game.log.txt` 精确交错加载顺序挂载，以及解析 Steam 创意工坊 `versions.sii` 并挂载解包目录型模组（如 `3862526039/universal`），将目录内容纳入纳秒级指纹。 |
| `src/ets2_greenlight/map_index.py` | ① 兼容加载 Schema `2.3` / `2.2` / `2.1`；② 修复 `has_traffic_light` 判定为严格 `int(row[4]) == 1`（防止 Python `bool(-1) == True` 将 `UNKNOWN` 误判为有灯）；③ `MapIntersection` 暴露 `trust_flags`、`is_topology_trusted`、`is_timing_trusted`；④ 加载 `untrusted_sectors` 并提供 O(1) `is_world_point_in_untrusted_sector()` 与完整性元信息属性；⑤ 过滤 `prefab_nodes.node_idx < 0`、`road_attrs.trust_flags != 0`、`lookup_semaphore_timing_near` 要求 `trust_flags = 0`，并在 `classify_highway_fork()` 拦截不可信 Prefab。 |
| `src/ets2_greenlight/cli.py` | 为 `--mode build-map` 新增可选开关 `--allow-partial`（默认关闭），并在构建摘要中展示 `index_mode`、隔离扇区、不可信路口与不可信道路数。 |
| `tests/test_partial_index_phase3a.py` | 新增 8 项 Phase 3A 专项回归测试（全量回归由 151 项扩展至 **159 项**）；同步将 4 个既有测试中的原始 SQL 夹具改为显式列名插入以适配 `trust_flags DEFAULT 0`。 |

---

## 3. 自动化回归测试结果

- 执行命令：`$env:PYTHONPATH = "src"; python -m unittest discover -s tests -q`
- 执行结果：**159 / 159 全部通过（0 失败、0 错误、0 跳过）**
  - 既有 151 项回归（含 `test_audio_lifecycle.py` 14 项、`test_map_compat_mode.py`、`test_diagnostics_and_encrypted_mods.py`、`test_release_dual_platform.py`）：**100% 通过**
  - 新增 `tests/test_partial_index_phase3a.py` 8 项专项测试：**100% 通过**，覆盖：
    1. `parse_sector_coords` 与 `extract_sii_includes` 解析；
    2. `ScsArchive` 解包目录读取与 `../` 路径穿越拦截；
    3. 含空格本地模组名、交错加载顺序、Steam 工坊 `versions.sii` 多版本选择、解包目录覆盖 `semaphore_profile.sii` 及目录内容变更指纹刷新；
    4. Schema v2.3 完整构建基线与旧版 Schema v2.2 向后兼容加载；
    5. 高优先级加密文件同路径遮蔽（`prefab` / `road_look` / `semaphore_profile` / `.base` 扇区）在严格模式中止、在部分模式零回退且显式标脏；
    6. `MISSING_PREFAB_DEF` / `MISSING_PPD` / `MISSING_ROAD_LOOK` / `PPD_NODE_COUNT_OR_GEOM_MISMATCH` / `MISSING_MEMBER_NODE` / `TIMING_UNTRUSTED` 与 `@include` 展开/加密审计；
    7. 全扇区加密（0 可读扇区）存活门控拒绝生成空库；
    8. 部分模式下被遮蔽 `sign.sii` 拒绝静默回退并标 `speed_sign_integrity="untrusted"`。

---

## 4. 真实本机环境（ETS2 1.62.4.2s + Beyond V12）构建与零污染审计统计

以下数据均使用**正式项目代码**（`MapIndexBuilder`、`LayeredScsFs`、`detect_ets2_environment`、`MapIndex`）在隔离临时目录中实测产出（临时 `.sqlite` 验证后已自动清理，未改动本机原索引与游戏文件）：

### 4.1 模组自动识别修复实测（本机档案 `Pebbles4`）

- 修复前自检识别档案数：**17**（遗漏 6 个解包目录型工坊 Mod 与含空格的 `ETS2 Global Background Map.scs`）。
- 修复后 `detect_ets2_environment()` 识别档案数：**24**（15 个官方基础/地图 DLC + **全部 9 个活动 Mod，0 遗漏**），按 `game.log.txt` 精确交错加载顺序挂载：
  `workshop:3860977146/si` → `3854734272/universal` → `3859508756/universal` → `3849468505/universal` → `local:terra_fm_1096.scs` → `local:talos2_fm_1092.scs` → `3815983865/universal` → `3862526039/universal` → `local:ETS2 Global Background Map.scs`。

### 4.2 原版 ETS2 1.62 vs 真实 Beyond V12 构建对比

| 指标 | 原版 ETS2 1.62（15 官方档案，strict） | 真实 Beyond V12（21 档案，strict 默认） | 真实 Beyond V12（21 档案，partial） | 真实 Beyond + 工坊 `3862526039`（22 档案，partial） |
|---|---:|---:|---:|---:|
| 构建状态 (`state`) | `ready` | **`failed`**（预期中止，无残留 DB） | **`ready`** | **`ready`** |
| 索引模式 (`index_mode`) | `complete` | — | `partial_isolated` | `partial_isolated` |
| 覆盖风险 (`unknown_override_risk`) | `none` | — | `cross_file_possible` | `cross_file_possible` |
| 限速完整性 (`speed_sign_integrity`) | `complete` | — | `partial` | `partial` |
| 构建耗时 | `18.50 s` | — | `19.09 s` | `23.84 s` |
| SQLite 体积 | `164.32 MB`（较 v2.2 仅 `+0.48 MB`） | `0` | `163.80 MB` | — |
| 进程峰值内存（Win32 RSS） | `596.4 MB` | — | `689.0 MB` | — |
| 发现扇区 / 成功构建 / 隔离扇区 | `1,148 / 1,148 / 0` | — | `1,620 / 1,143 / 477`（原版保留 **99.564%**） | `1,620 / 1,143 / 477` |
| 节点 (`nodes`) | `834,960` | — | `830,450`（99.460%） | — |
| 道路 (`roads` / `trust_flags=0`) | `257,936 / 257,936`（100%） | — | `257,116 / 257,116`（99.682%） | — |
| Prefab 总数 / `trust_flags=0` | `74,580 / 74,580`（100%） | — | `74,350 / 74,350`（99.692%） | `74,350 / 73,995`（`355` 处 `TIMING_UNTRUSTED`†） |
| 信号灯路口 / 含静态配时 (`iv`) | `5,338 / 4,447` | — | `5,300 / 4,409`（99.288%） | `5,300 / 4,054` |
| 带分支臂路口 (`arms_json != '{}'`) | `36,570` | — | `36,500`（99.809%） | — |
| 限速标志 (`speed_signs`) | `32,571` | — | `32,453`（99.638%） | — |
| 控制点几何反投影失配 (`> 5.0 m`) | `0 / 74,580`（最大误差 `3.0519 m`） | — | `0 / 74,350`（最大误差 `3.0519 m`） | — |
| SII `@include` 展开 / 缺失 / 加密 | `3 / 0 / 0` | — | `3 / 0 / 0` | — |
| 保留扇区逐行比对原版差异 | 基准 | — | **`nodes=0, road_attrs=0, prefabs=0, speed_signs=0`** | — |
| `tainted_resources` 审计记录数 | `0` | — | `567`（472 新扇区 + 5 遮蔽扇区 + 90 加密定义） | — |

> † **真实工坊 Mod 实测亮点**：挂载本机解包目录工坊 Mod `3862526039`（`Realistic Traffic Lights Timing 1.62+`）后，Schema v2.3 构建器自动识别出该 Mod 覆盖 `semaphore_profile.sii` 导致缺失的部分 DLC 信号灯配时定义（与 Phase 2.5 `game.log.txt` 中观察到的 3 条 `Sii loader` 报错吻合），精准将受影响的 **355** 个路口标为 `TIMING_UNTRUSTED (32)` 并剥离静态配时，同时完好保留其余 **73,995** 个路口。

### 4.3 德国与柏林区域验证 & `MapIndex` 加载自检（真实 Beyond 部分索引）

- **德国全境（`country_id = 5`）**：`6,409 / 6,409` Prefab 全部 `trust_flags = 0`（100.0%），`593 / 593` 信号灯路口（100.0%）。
- **柏林与 A10 环城高速**：`4,498` 节点、`431 / 431` 可信 Prefab、`66` 信号灯路口、`186` 分支路口、`232` 限速标志（全项 100.0%）。
- **`MapIndex.load_sqlite()` 校验**：`is_loaded = True`，`untrusted_sectors_loaded = 477`，`berlin_in_untrusted = False`，`greece_overlap_in_untrusted (9, 14) = True`，`beyond_new_in_untrusted (0, 26) = True`。

### 4.4 真实全图故障注入零静默污染审计（原版 15 档案 + 加密遮蔽伊比利亚 3 类定义与 1 个扇区）

在真实 ETS2 1.62 全图上叠加高优先级加密模组同时遮蔽 `def/world/prefab.dlc_iberia.sii`、`def/world/road_look.template.dlc_iberia.sii`、`def/world/semaphore_profile.dlc_iberia.sii` 与 `map/europe/sec+0001-0002.base`，以 `allow_partial=True` 构建（耗时 `18.44 s`），与原版完整库逐行对账：

| 审计维度 | Phase 2 Schema v2.2 旧行为 | Phase 3A Schema v2.3 实测结果 | 结论 |
|---|---:|---:|---|
| 信号灯静默翻转为无灯 (`1 → 0`) | 195–4,339 例 | **`0`**（5,601 个受影响路口显式标 `has_traffic_light = -1`） | 污染归零 |
| `prefab_nodes.node_idx` 静默错位（`>= 0` 且不匹配） | 2,531–59,562 行 | **`0`**（受影响路口全部显式标 `node_idx = -1`） | 污染归零 |
| 道路静默降级为 `LOCAL / 1 车道` | 8,797 条（致 24 处高速分岔反转） | **`0`**（8,800 条受影响道路显式标 `trust_flags = 2, class = 0, lanes = 0`） | 污染归零 |
| 缺失/被遮蔽配时静默回退 `ppd_raw` | 90 个路口 | **`0`**（13 个保留拓扑的受影响路口显式标 `TIMING_UNTRUSTED(32)` 且 `"iv"` 已剥离） | 污染归零 |
| 被遮蔽扇区静默回退旧 `.base` | 静默回退或中止 | **`0`**（`sec+0001-0002.base` 记入 `untrusted_sectors` 且不读取下层） | 污染归零 |

---

## 5. 已知保守边界与下一阶段（Phase 3B）衔接

1. **保守边界**：在真实 Beyond 环境下仍有 90 个加密 `def/world/*` 与 `def/country/*` 文件无法读取其载荷，因此 `unknown_override_risk` 如实标记为 `"cross_file_possible"`，绝不伪装为原版 100% 完整索引；当前阶段默认仍保持 `allow_partial=False` 严格门控，确保用户实车体验安全。
2. **等待验收后进入 Phase 3B**：
   - 改造 `map_index.py` `_resolve_route_slice()` 保留缺失节点槽位并在首个路线断点/缺扇区处硬截断（消除跨越缺失扇区产生合成弦导致的测距误差）；
   - 实现高速出口走廊首个不可信 Prefab / 道路截断与兄弟臂 `road_attrs.trust_flags == 0` 校验；
   - 实现 `DynamicDegradationArbiter`（7 级完整性策略、0 ms 即时降级 + 2 s & 50 m 恢复迟滞、改道/传送重置）并接入 `preview.py`、`highway_exit.py`、`speed_assist.py` 与 `engine.py`。
