# 绿波车速算法说明文档

本文档整理自项目当前源码，完整说明绿波车速建议（Green Wave Speed Advisory）的数据来源、数学公式、运动学校验、双路口求解与语音播报控制逻辑。

## 1. 相关源码与模块分工

| 模块 | 文件路径 | 职责 |
| :--- | :--- | :--- |
| 绿波核心算法与控制器 | `src/ets2_greenlight/green_wave.py` | 绿灯窗构造、速度区间计算、A+B 求交、运动学校验、建议决策、稳定性防抖与撤销 |
| 信号灯配时验证与学习 | `src/ets2_greenlight/timing.py` | 倒计时速率监控、冻结/跳变检测、周期学习与持久化、地图配时实时交叉校验 |
| 前方路口双行预览 | `src/ets2_greenlight/preview.py` | 产出前方当前路口 A 与下一路口 B 的距离、误差、灯色、方向及配时快照 |
| 地图索引与停止线估算 | `src/ets2_greenlight/map_index.py` | 按导航路线投影路口、估算停止线距离 `distance_along_route_m` 与误差 `distance_error_m` |
| 主引擎调度 | `src/ets2_greenlight/engine.py` | 10 Hz 主循环串联预览、绿波、停车提醒优先级与语音包能力查询 |
| 参数配置 | `src/ets2_greenlight/config.py` / `config/default_config.json` | 绿波算法阈值、安全裕量与防抖参数 |
| 单元测试向量 | `tests/test_green_wave.py` | 单路口、双路口、当前绿灯、离散语音档与安全熔断测试向量 |

---

## 2. 设计原则与核心约束

1. **纯建议、零介入**：只提供视觉与语音建议，绝不控制油门、刹车或定速巡航。
2. **禁止主动加速（v1 策略）**：优先建议「保持车速」，其次「平缓减速」；若必须加速才能赶上绿灯，则直接隐藏建议。
3. **保守安全边界**：所有计算均计入距离误差 $e$、启绿/末段安全裕量，且严格不超过当前道路限速。
4. **不确定即抑制**：限速未知、距离误差过大、多相位/车道不明确、配时未验证、倒计时冻结/跳变、急刹、重算路线或停车状态时，一律不编造车速。
5. **优先级让位**：停车等待时的「即将绿灯」提醒优先级严格高于绿波车速建议。

---

## 3. 整体计算流程

```mermaid
flowchart TD
    A["10 Hz 实时输入<br/>遥测 / 路线 / 预览槽位 A、B"] --> B{"前置驾驶状态门控<br/>遥测健康、非倒车/停车/急刹、有限速、非急弯"}
    B -- 未通过 --> R["立即撤销建议<br/>并取消待播绿波语音"]
    B -- 通过 --> C["构造路口 A（及可选 B）的<br/>有效绿灯通行窗 [a, b]"]
    C -- A 无有效窗 --> R
    C -- 有有效窗 --> D["计算单路口匀速可行速度区间<br/>计入距离误差 e 与限速截断"]
    D --> E{"路口 B 同样有效且<br/>A、B 区间交集非空?"}
    E -- 是 --> F["双路口绿波模式 (ab)<br/>取 A 与 B 两两交集"]
    E -- 否 --> G["单路口绿波模式 (a_only)<br/>自动降级为仅前方路口 A"]
    F --> H["运动学校验与目标速度选择<br/>(优先保持车速 -> 平缓减速 -> 仅参考区间)"]
    G --> H
    H -- 无可行解 --> R
    H -- 有可行解 --> I["UI 实时展示区间与建议"]
    I --> J{"语音稳定防抖 >= 2.0s<br/>且本窗口未播报?"}
    J -- 是 --> K["触发绿波语音播报并记录去重 Key"]
    J -- 否 --> L["保持静默展示"]
```

---

## 4. 详细算法步骤

### 4.1 步骤一：前置驾驶状态门控（`GreenWaveController.step`）

在进入数学计算前，控制器会执行以下硬性门控，任一条件触发都会立即撤销建议并发送 `cancel_pending_audio=True`：

- 绿波总开关关闭（`greenwave_enabled = False`）；
- 遥测不健康（离线、超时、暂停、传送或读档重载；传送/重载会清空已播报去重记录）；
- 导航发生重算（`route.rerouted = True`，同步清空已播报去重记录）；
- 正在倒车（`gear < 0` 或 `speed_mps < -0.15`）；
- 已停车或极低速（`is_stopped = True` 或 $|v| < 5.0\text{ km/h}$），将交互权完全让给停车提醒；
- 检测到急刹：相邻帧（$0.05\,\text{s} \le \Delta t \le 1.0\,\text{s}$）实测减速度超过 $2.5\,\text{m/s}^2$；
- 当前道路限速缺失或无效（`speed_limit_mps <= 0.1`）；
- 前方急转弯抑制：路口 A 方向为左转或右转、距离 $< 75\,\text{m}$ 且当前车速 $> 38\,\text{km/h}$。

---

### 4.2 步骤二：构造绿灯通行时间窗 $[a, b]$（`build_green_windows_from_slot`）

对每个路口槽位（A 或 B），先校验基础可信度：
- 信号灯在线且状态有效（排除 `OFF` 熄灭、`SLEEP` 黄闪）；
- 车道明确（`lane_uncertain = False`）且方向明确（非「方向待确认」、非「多相位」）；
- 距离与误差有效：$d > 0$、$e < d$，且当 $d \ge 40\,\text{m}$ 时满足相对误差 $e / d \le 0.35$（`greenwave_max_distance_error_ratio`）；
- 配时健康：倒计时不处于 `frozen` / `jump` / `paused`，且实测倒计时递减速率在 $[0.65, 1.35]$ 之间。

校验通过后，最多构造两个相对当前时刻（单位：秒）的绿灯窗：

#### （1）当前绿灯窗（`window_id = "cur"`）
若当前灯色为 `GREEN`（绿灯），起点直接为 $0$（不扣启绿裕量，避免当前本来就能走却白等），终点扣除末段安全裕量 $m_{\text{end}}$（默认 `2.0 s`）：

$$a_{\text{cur}} = 0, \qquad b_{\text{cur}} = \text{rem} - m_{\text{end}}$$

当 $b_{\text{cur}} > 0$ 时加入候选窗口列表。

#### （2）下一个未来绿灯窗（`window_id = "next"`）
允许预测未来绿灯窗的前提是**具备可信周期配时**（满足以下两条之一，且绿灯总时长 $T_{\text{green}} > m_{\text{start}} + m_{\text{end}} + 0.5$）：
1. **实测学习就绪（优先）**：该路口/相位已在 `TimingEstimator` 中观测到连续一致的完整周期数 $\ge$ `greenwave_min_verified_cycles`（默认 `2`，跨会话保存在 `data/verified_timings.json`）；
2. **地图配时兜底**：开启 `greenwave_use_map_timing = True` 且地图索引提供了该信号灯配时 `(T_green, T_otr, T_red, T_otg)`，并在 `apply_map_timing_fallback` 中通过了实时倒计时交叉校验（当前灯色剩余秒数不超过地图对应相位时长 $+ 1.5\,\text{s}$）。

按当前灯色计算下一次变绿起点 $t_{\text{next}}$：

| 当前灯色 | 下一次变绿起点 $t_{\text{next}}$ |
| :--- | :--- |
| 红灯（`RED`） | 优先 `eta_to_green_sec`（实测校准值）；若使用地图兜底则为 $\text{rem} + T_{\text{otg}}$ |
| 红黄转绿（`ORANGE_TO_GREEN`） | $\text{rem}$ |
| 黄灯转红（`ORANGE_TO_RED`） | $\text{rem} + T_{\text{red}} + T_{\text{otg}}$ |
| 绿灯（`GREEN`） | $\text{rem} + T_{\text{otr}} + T_{\text{red}} + T_{\text{otg}}$ |

再扣除启绿安全裕量 $m_{\text{start}}$（默认 `1.0 s`）与末段安全裕量 $m_{\text{end}}$（默认 `2.0 s`）：

$$a_{\text{next}} = t_{\text{next}} + m_{\text{start}}, \qquad b_{\text{next}} = t_{\text{next}} + T_{\text{green}} - m_{\text{end}}$$

仅保留满足 $b_{\text{next}} > a_{\text{next}}$ 且 $a_{\text{next}} \le 90\,\text{s}$（`greenwave_max_horizon_sec`）的窗口。

---

### 4.3 步骤三：单路口匀速可行速度区间（`compute_uniform_speed_interval`）

已知路口距离 $d$（米）、距离误差 $e \ge 0$（米，路线模式停止线估算一般为 `4.5 m` 或 `10 m`，道路走廊回退模式为 `10–12 m`）及绿灯窗 $[a, b]$（秒）。

为保证在距离最远估算值 $d + e$ 时不晚于 $b$ 到达、在最近估算值 $d - e$ 时不早于 $a$ 到达，匀速通过的速度边界（单位：$\text{km/h}$）为：

$$v_{\text{lo}} = \frac{3.6\,(d + e)}{b}$$

$$v_{\text{hi}} = \begin{cases} v_{\text{limit}}, & a \le 0 \quad (\text{当前绿灯，防止除零}) \\ \dfrac{3.6\,(d - e)}{a}, & a > 0 \end{cases}$$

再与系统最低建议车速 $v_{\min}$（默认 `20 km/h`）和当前道路限速 $v_{\text{limit}}$ 求交截断：

$$\text{lo} = \max(v_{\text{lo}},\, v_{\min}), \qquad \text{hi} = \min(v_{\text{hi}},\, v_{\text{limit}})$$

若 $\text{lo} \le \text{hi}$，则得到该窗口的可行匀速区间 $[\text{lo}, \text{hi}]$；否则无解。

---

### 4.4 步骤四：双路口（A + B）区间求交（`intersect_speed_intervals`）

当下一路口 B 同时满足：
- 在线且与 A 不是同一路口；
- 沿路线/道路距离满足 $d_B > d_A + 20\,\text{m}$；
- 能够构造出至少一个有效绿灯窗并算出非空速度区间集合；

算法会对 A 的区间集合与 B 的区间集合做**两两求交**（绝不跨断层合并区间）：

$$[\text{lo}_{AB},\; \text{hi}_{AB}] = \big[\max(\text{lo}_A, \text{lo}_B),\; \min(\text{hi}_A, \text{hi}_B)\big] \quad (\text{当 } \text{lo}_{AB} \le \text{hi}_{AB})$$

- **存在至少一个非空交集**：采用双路口模式（`scope = "ab"`，界面文案前缀「连续 2 个路口」）；
- **交集为空或 B 不可用**：自动降级为单路口模式（`scope = "a_only"`，界面文案前缀「仅前方路口」）。

---

### 4.5 步骤五：运动学校验与建议车速选择（`kinematic_arrival_within_window` & `evaluate_green_wave_math`）

匀速区间仅是理想边界，实际从当前车速 $v_0$ 过渡到目标车速 $v_t$ 需要减速过程。因此，每个候选目标速度都必须通过运动学校验（双路口模式下须同时通过 A 和 B 的校验）：

#### （1）运动学到达时间模型
设 $v_0 = \text{current\_speed\_kmh} / 3.6$，$v_t = \text{target\_speed\_kmh} / 3.6$，$d_{\text{near}} = d - e$，$d_{\text{far}} = d + e$：

1. **禁止主动加速**：若 $v_t > v_0 + \frac{0.5}{3.6}$（即目标速度比当前车速高出超过 `0.5 km/h`），直接判为不可行。
2. **保持车速**（$|v_0 - v_t| \le \frac{0.5}{3.6}$）：
   $$t_{\text{near}} = \frac{d_{\text{near}}}{v_0}, \qquad t_{\text{far}} = \frac{d_{\text{far}}}{v_0}$$
3. **平缓减速后匀速**（$v_t < v_0$）：取最大平缓减速度 $a_{\text{dec}} = \max(0.3,\; \text{greenwave\_max\_decel\_mps2})$（默认 `1.2 m/s²`）：
   $$t_{\text{dec}} = \frac{v_0 - v_t}{a_{\text{dec}}}, \qquad d_{\text{dec}} = \frac{v_0^2 - v_t^2}{2\,a_{\text{dec}}}$$
   要求减速距离不超过最近停止线距离（$d_{\text{dec}} \le d_{\text{near}}$，否则停止线前无法平缓降速），随后以 $v_t$ 匀速到达：
   $$t_{\text{near}} = t_{\text{dec}} + \frac{d_{\text{near}} - d_{\text{dec}}}{v_t}, \qquad t_{\text{far}} = t_{\text{dec}} + \frac{d_{\text{far}} - d_{\text{dec}}}{v_t}$$

校验通过条件：到达时间区间 $[t_{\text{near}}, t_{\text{far}}]$ 完全落在绿灯窗 $[a, b]$ 内，即 $t_{\text{near}} \ge a$ 且 $t_{\text{far}} \le b$。

#### （2）目标车速与动作选择优先级
遍历所有有效区间，按以下顺序决策：

1. **最高优先级：`hold_speed`（保持车速）**
   - 若当前车速直接落在某个有效区间内（$\text{lo} \le v_0 \le \text{hi}$，且在 $[v_{\min}, v_{\text{limit}}]$ 内）并通过运动学校验，立即选定该区间，动作记为「保持车速」，语音事件为 `hold_speed`。
2. **次优先级：`decelerate_to`（平缓减速到目标车速）**
   - 先对区间向内取整（`format_integer_bounds`）：
     $$d_{\text{lo}} = \lceil \text{lo} \rceil, \qquad d_{\text{hi}} = \lfloor \text{hi} \rfloor$$
     保证推荐整数严格位于合法区间内部。
   - **当语音包仅支持离散整档录音（不支持数字拼接）**：只在严格落入 $[\text{lo}, \text{hi}]$ 且 $\le v_0 + 0.5$ 的离散档位中，挑选通过运动学校验的最高档位；若区间内没有任何可用离散档位（例如区间为 `[41, 44]` 而录音只有 `40 / 45`），**绝不向区间外四舍五入**，而是退化为 `range_only`。
   - **当语音包支持精确整数拼接（或通用模式）**：在 $[d_{\text{lo}}, d_{\text{hi}}]$ 中筛选所有 $\le v_0 + 0.5$ 且通过运动学校验的整数，优先取**最高可行速度**（所需减速度最小）；若该最高速度下方 `3 km/h` 内恰好有 5 km/h 整档也在可行集合中，则优先选该整档，语音播报更清爽。
   - 在多个候选区间之间，选择与当前车速差值 $|v_0 - v_{\text{pick}}|$ 最小的方案。
3. **保底模式：`range_only`（仅参考区间）**
   - 若区间不含整数（如 `[40.2, 40.8]`）但中点可通过运动学校验，或离散语音档未命中但区间内存在可行整数，仅在 UI 显示速度区间，不触发具体数值语音。
4. **无解隐藏**
   - 若所有区间都需要加速或急刹，返回 `active = False`（原因 `cannot_reach_without_accelerating_or_hard_braking`）。

---

### 4.6 步骤六：稳定防抖与去重播报（`GreenWaveController.step`）

- **界面展示**：只要 `advice.active = True`，UI 立即实时显示（例如：`连续 2 个路口 · 36–43 km/h · 保持车速`）。
- **语音防抖**：必须连续稳定达到 `greenwave_stable_sec`（默认 `2.0 s`）才允许触发语音。
  - 若路口/窗口 Key 或语音事件类型变化，重置稳定计时；
  - 若仅目标车速在 `±2 km/h` 范围内微幅波动，不重置计时，防止临界抖动导致反复重算。
- **窗口去重**：构造全局窗口标识 `window_key = "{A_id}(+{B_id}):{scope}:{win_a}(+{win_b})"`，记录于 `_spoken_window_keys`，同一个通行窗最多播报一次。

---

## 5. 典型数值算例

以下算例与单元测试 `tests/test_green_wave.py` 一致（假设 $e = 0$，限速 $50\text{ km/h}$，$v_{\min} = 20\text{ km/h}$）：

1. **双路口 A + B 绿波交集**：
   - 路口 A：$d_A = 300\,\text{m}$，窗 $[24, 30]\,\text{s}$ $\Rightarrow$ $[36.0,\; 45.0]\,\text{km/h}$；
   - 路口 B：$d_B = 600\,\text{m}$，窗 $[50, 60]\,\text{s}$ $\Rightarrow$ $[36.0,\; 43.2]\,\text{km/h}$；
   - 交集：$[36.0,\; 43.2]\,\text{km/h}$，向内取整展示 `36–43 km/h`；
   - 当前车速 `40 km/h` $\Rightarrow$ 输出「连续 2 个路口 · 36–43 km/h · 保持车速」；
   - 当前车速 `48 km/h`（离散 5 km/h 语音档）$\Rightarrow$ 推荐减速至 `40 km/h`（不会选区间外的 `45`）。
2. **双路口无交集自动降级**：
   - 若 B 窗变为 $[70, 80]\,\text{s}$（速度区间 $[27.0, 30.86]$），与 A 无交集 $\Rightarrow$ 自动降级为「仅前方路口 · 36–45 km/h」。
3. **当前绿灯（$a = 0$）**：
   - $d_A = 100\,\text{m}$，当前绿灯窗 $[0, 10]\,\text{s}$ $\Rightarrow$ 下界 $36.0\,\text{km/h}$，上界直接封顶限速 $50.0\,\text{km/h}$，不发生除零。
4. **窄区间不乱凑整档**：
   - 可行区间为 `[41, 44] km/h`，语音包仅有 `30/35/40/45/50` 档且不支持拼接：
     - 当前车速 `48 km/h` $\Rightarrow$ `range_only`（仅显示区间，绝不播报 `40` 或 `45`）；
     - 当前车速 `42 km/h` $\Rightarrow$ `hold_speed`（可正常播报「保持车速」）。

---

## 6. 关键配置参数一览

默认值定义于 `src/ets2_greenlight/config.py` 与 `config/default_config.json`：

| 参数名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `greenwave_enabled` | `true` | 绿波车速功能总开关 |
| `greenwave_voice_enabled` | `true` | 绿波语音播报开关 |
| `greenwave_min_verified_cycles` | `2` | 实测周期学习允许外推未来窗口所需的最低一致周期数 |
| `greenwave_use_map_timing` | `true` | 是否允许使用经实测交叉校验的地图配时作为首次经过兜底 |
| `greenwave_margin_start_sec` | `1.0` | 未来绿灯窗启绿安全裕量（秒） |
| `greenwave_margin_end_sec` | `2.0` | 绿灯结束前安全裕量（秒） |
| `greenwave_max_horizon_sec` | `90.0` | 未来绿灯窗最大前瞻时间（秒） |
| `greenwave_min_speed_kmh` | `20.0` | 绿波建议车速下限（km/h） |
| `greenwave_max_decel_mps2` | `1.2` | 运动学校验允许的最大平缓减速度（$\text{m/s}^2$） |
| `greenwave_stable_sec` | `2.0` | 语音触发前的连续稳定防抖时长（秒） |
| `greenwave_max_distance_error_ratio` | `0.35` | 距离误差占比上限（距离 $\ge 40\,\text{m}$ 时生效） |
