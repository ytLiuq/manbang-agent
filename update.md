# 代码改动记录 (Update Log)

> 基准：远程仓库 `origin/main` 初始提交 `9379e0f Initial competition package`
> 分支：`ytliu-dev`
> 更新日期：2026-05-24

---

## 改动总览

| 文件 | 改动类型 | 行数变化 | 说明 |
|------|----------|----------|------|
| `demo/agent/model_decision_service.py` | 重写 | +630 / -44 | P0+P1+P2+P3+P4 十八项优化 |
| `demo/数据分析报告.md` | 新增 | +200 | 数据集与司机约束分析 |

---

## 一、`demo/agent/model_decision_service.py` 改动详情

### 架构变化

```
Before (baseline):                  After (优化后):
┌─────────────────────┐            ┌──────────────────────────────┐
│ decide()            │            │ decide()                     │
│  ├─ get status      │            │  ├─ get status               │
│  ├─ query cargo     │            │  ├─ query history  ← P0-3   │
│  ├─ build prompt    │            │  ├─ query cargo              │
│  │  (flat JSON)     │            │  ├─ filter cargo   ← P0-1   │
│  ├─ hardcoded sys   │            │  ├─ build prompt  ← P1-3   │
│  │  prompt          │            │  │  (+time_context,         │
│  ├─ call LLM        │            │  │   +price_per_km)         │
│  └─ parse action    │            │  ├─ build system  ← P0-2   │
└─────────────────────┘            │  │  (+constraints,          │
                                   │  │   +tracking,             │
                                   │  │   +strategy   ← P1-2    │
                                   │  │   +CoT format ← P1-1)   │
                                   │  ├─ call LLM                │
                                   │  └─ parse action (+reason)  │
                                   └──────────────────────────────┘
```

### P0-1: 货物预过滤（第 192-252 行，新增 60 行）

**新增函数 `_filter_cargo_items(driver_id, items, lat, lng)`**，在 prompt 构建前对 100 个候选货物进行硬约束预过滤：

| 过滤层 | 适用司机 | 逻辑 |
|--------|----------|------|
| 车长匹配 | 全部 | 只保留 `truck_length` 含 `"4.2米"` 的货物（过滤 ~23.5% 不兼容货物） |
| 品类过滤 | D001/D002/D006/D007/D008/D009/D010 | 移除 `cargo_name` 在司机禁选集合中的货物 |
| 地理围栏 | D001 | 起终点均需在深圳市范围（22.42-22.89N, 113.74-114.66E）内 |
| 禁区过滤 | D003 | 起终点均不可在 (23.30,113.52) 半径 20km 内 |
| 运输距离 | D005/D006/D007 | 计算 `haversine(start, end)`，超过上限则过滤 |
| 提货距离 | D005/D008 | 使用 `item.distance_km`（已在 query_cargo 中计算），超过上限则过滤 |

**新增模块级常量**（第 17-52 行）：
- `DRIVER_FORBIDDEN_CATEGORIES` — 司机→禁选品类集合映射
- `DRIVER_HAUL_LIMIT_KM` — 司机→运输距离上限映射
- `DRIVER_PICKUP_LIMIT_KM` — 司机→提货空驶距离上限映射
- `SHENZHEN_LAT/SHENZHEN_LNG` — 深圳市地理围栏常量
- `D003_FORBIDDEN_*` — D003 禁区参数
- `DRIVER_TRUCK_LENGTH` — 统一车长 `"4.2米"`

**新增辅助函数**：`_in_shenzhen()`, `_in_forbidden_zone()`

**新增导入**：`from simkit.simulation_actions import haversine_km`

---

### P0-2: 司机偏好嵌入 System Prompt（第 316-371 行，新增 56 行）

**新增函数 `_build_system_prompt(driver_id, status, history_summary)`**，替代原来的硬编码通用 system prompt。

**System Prompt 结构**（5 个段落）：
1. **身份 + 目标**：`你是{司机名}({ID})的货运调度决策器。你的目标是最大化月度净收入...`
2. **约束条件**：从 `get_driver_status().preferences` 动态读取所有当前活跃偏好（含时间可见性过滤），每条标注罚金金额和月度上限
3. **当前追踪状态**：本月累计空驶里程、今日已完成订单数、今日首单是否在12:00前
4. **关键策略提示**（P1-2）：司机特定的高风险提示
5. **输出格式**（P1-1）：CoT 格式要求

**对比原始 prompt**：

```diff
- "你是货运调度决策器。只允许输出一个JSON对象..."
+ "你是张三(D001)的货运调度决策器。你的目标是最大化月度净收入。
+ 
+ ## 你的约束条件（违反将导致罚金）：
+ - 每天至少连续停车熄火休息满8小时（罚金：¥300，月度上限¥3000）
+ - 不接货源品类为「化工塑料」或「煤炭矿产」的订单（罚金：¥500，月度上限¥5000）
+ - 我就在深圳干活，不出市...（罚金：¥2000，月度上限¥2000）
+ 
+ ## 当前追踪状态：
+ - 本月累计空驶里程：0.0 km
+ - 今日已完成订单数：0
+ 
+ ## 关键策略提示：
+ - 优先选择 price/(pickup距离+运输距离) 比值高的货物
+ ..."
```

---

### P0-3: 历史决策查询（第 66-123 行，新增 58 行）

**新增函数 `_summarize_history(records, driver_id)`**，从仿真历史中提取关键统计量：

| 统计量 | 计算方式 | 用途 |
|--------|----------|------|
| `total_steps` | `len(records)` | 判断当前处于月初/月中/月末 |
| `today_orders` | 当天 `take_order` 成功次数 | D004 每日 ≤3 单检查 |
| `today_first_order_before_noon` | 当天首单 `action_start < 12:00` | D004 首单时间检查 |
| `monthly_deadhead_km` | 累计 `reposition.distance_km` + `take_order.pickup_deadhead_km` | D003 月度空驶 ≤100km 检查 |
| `taken_cargo_ids` | 所有成功接单的 `cargo_id` 集合 | D009 检查是否已接货 240646 |

**在 `decide()` 中启用**（第 138-148 行）：
- 调用 `query_decision_history(step=-1)` 获取全部历史
- 调用 `_summarize_history()` 提取统计量
- 结果注入 system prompt 和 user prompt

原始代码中此调用被注释掉（`# # 评测内需可查...`），现已启用并大幅扩展。

---

### P1-1: Chain-of-Thought 推理（第 362-371 行，新增 10 行）

**System Prompt 中要求 CoT 输出格式**：

```json
{
  "reasoning": "逐步分析：1.当前时间与禁行时段检查 2.剩余约束额度检查 3.候选货物逐项评估 4.最终决策理由",
  "action": "take_order|reposition|wait",
  "params": {...}
}
```

**`_parse_action()` 更新**（第 464 行）：
- 提取 `reasoning` 字段并包含在返回的 action dict 中
- `reasoning` 会被记录到 JSONL 结果文件，便于赛后分析

**`decide()` 日志更新**（第 182-189 行）：
- 输出 reasoning 前 120 字符用于实时监控

---

### P1-2: 主动 Reposition 策略引导（第 256-313 行，新增 58 行）

**新增函数 `_get_strategy_hints(driver_id, history_summary, sim_minutes)`**，针对不同司机类型生成策略提示：

**通用策略**（所有司机）：
- 优先选择 `price/(pickup+haul)` 比值高的货物（¥/km 效率）
- 禁行时段必须 `wait`
- 接单前确认装货时间窗有效

**司机特定策略**：

| 司机 | 策略提示 | 触发条件 |
|------|----------|----------|
| D003 | 本月空驶预算剩余 X/100 km；禁区警告 | 始终 |
| D004 | 今日已达 3 单上限 / 首单超时警告 | 根据追踪状态 |
| D005 | 两项距离限制均无罚金上限！ | 始终 |
| D008 | 提货空驶 ≤50km 严格限制 | 始终 |
| D009 | 每日 23:00 前回家计算；熟货 240646 紧急提示 | 始终 / 未接时 |
| D010 | 家事 3/10-3/13 提醒 | 始终 |
| D002/D006/D007/D008 | 月度休息日规划提示 | 始终 |

---

### P1-3: 时间感知上下文（第 375-446 行，新增 72 行）

**`_build_prompt()` 增强**：

**1. 候选货物增加计算字段**（第 387-413 行）：
- `haul_km`：装货点到卸货点的运输距离（haversine 计算）
- `price_per_km`：单位里程收益 = `price / (pickup_km + haul_km)`
- `pickup_km`：提货空驶距离（原来叫 `distance_km`，重命名更清晰）

**2. 新增 `time_context` 字段**（第 416-434 行）：

```json
{
  "time_context": {
    "wall_time": "2026-03-05 14:30:00",
    "day_of_month": 5,
    "hour_of_day": 14,
    "minute_of_hour": 30,
    "minutes_to_midnight": 570,
    "days_left_in_month": 27
  }
}
```

这使 LLM 可以直接感知：
- 当前是几号（帮助规划月度休息日）
- 距离午夜还有多久（帮助 D009 计算回家时间）
- 本月还剩几天（帮助规划休息日配额）

---

## 二、`demo/数据分析报告.md` 新增文件

完整的赛题数据分析文档，包含：
- `cargo_dataset.jsonl`（50万条）全维度统计
- `drivers.json`（10位司机）约束分类矩阵
- 司机风险等级评估
- Baseline 问题诊断

---

## 三、接口兼容性

| 对外接口 | 兼容性 | 说明 |
|----------|--------|------|
| `ModelDecisionService.__init__(api)` | ✅ 不变 | 构造参数一致 |
| `ModelDecisionService.decide(driver_id)` | ✅ 兼容 | 返回 dict 新增 `reasoning` 字段，不影响原有 `action`/`params` |
| `_parse_action()` 返回值 | ✅ 兼容 | 新增 `reasoning` 字段，`action`/`params` 语义不变 |
| 与 `SimulationOrchestrator` 交互 | ✅ 兼容 | orchestrator 只读取 `action`/`params`，忽略 `reasoning` |
| 与 `calc_monthly_income.py` 交互 | ✅ 待验证 | 收入计算器会遍历 action，需确认 `reasoning` 不影响解析 |

---

## 四、运行时间影响

### 单步决策额外耗时

| 优化 | 新增操作 | 耗时 (ms) | 占比 |
|------|----------|-----------|------|
| P0-1 货物过滤 | 100条遍历 + 最多200次 haversine | ~0.25 | 0.08% |
| P0-2 定制 Prompt | 字符串拼接（首次）/ 缓存命中（后续） | ~0.01 / 0 | ~0% |
| P0-3 历史查询 | 全量记录拷贝 + 单次遍历 | 0.1 ~ 2.5 | 0.03% ~ 0.8% |
| P1-1 CoT 格式 | 响应解析增加 reasoning 提取 | ~0.005 | ~0% |
| P1-2 策略提示 | 字符串拼接 + 条件判断 | ~0.01 | ~0% |
| P1-3 时间上下文 | Haversine 计算 × 20 + JSON 序列化 | ~0.3 | 0.1% |
| **合计（月初 ~100步）** | | **~0.6ms** | **0.2%** |
| **合计（月末 ~5000步）** | | **~3.1ms** | **~1.0%** |

### Token 增量

| 组件 | 额外 Token (约) | 说明 |
|------|-----------------|------|
| System prompt（偏好嵌入） | +200 ~ 400 | 首次调用，后续 prompt cache 命中 |
| System prompt（策略提示） | +80 ~ 200 | 同上，cache 命中后免费 |
| System prompt（CoT 格式） | +60 | 同上 |
| User prompt（time_context） | +100 | 每步均有 |
| User prompt（price_per_km/haul_km） | +200 | 每步均有 |
| LLM 输出（reasoning） | +100 ~ 300 | 额外输出 token |
| **每步总额外** | **~400 ~ 800 tokens** | 约占基线 prompt 的 20-40% |

### 间接收益（可能减少总步数）

高质量的决策带来的步数减少可能抵消甚至逆转额外开销：
- 过滤无效货物 → 减少"接单失败"浪费（每次失败 = 1min + 1 次 LLM 调用）
- LLM 知晓约束 → 减少违规动作（每次违规 = 罚金 + 无效推进）
- 更好的 wait 策略 → 减少不必要的频繁查询
- **若总步数从 ~3000 降至 ~2000，总运行时间反而减少 ~33%**

### 结论

六项优化的总计算开销 **< 3ms/步（月末最坏情况）**，占总步耗时（300-2000ms LLM 调用）的 **< 1%**。在实际运行中感知不到。而因决策质量提升可能带来的步数减少，反而会**缩短**总仿真运行时间。

---

## 五、P2 第二轮优化（2026-05-26）

### P2-1: 休息日主动规划（强制休息日过滤）

**问题**：D002/D006/D007/D008 需要月度休息日配额，但 LLM 是贪心的——当候选货物在面前时不会主动选择不接。结果整月无休、罚满。

**方案**：两层机制结合——

**A. 每日状态追踪（`_summarize_history` 增强）**：
- 新增 `days_with_orders`：出现过接单的日期集合
- 新增 `days_with_activity`：出现过非 wait 动作的日期集合
- 新增 `rest_days_completed`：过往完整日（不含今天）中无接单的天数
- 新增 `no_activity_days_completed`：过往完整日中无任何活动的天数

**B. 强制休息日判断（`_should_force_rest_day()`）**：
- 检查 `rest_needed >= days_left`：若剩余天数不够满足配额，且今天还没接单 → 返回 `True`
- 在 `_filter_cargo_items()` 中：若 `_should_force_rest_day` 为 `True` → 直接返回空列表 → Agent 被迫 `wait` → 自动获得一个休息日
- 配额映射：
  - `REST_DAY_QUOTA`: D002 需 4 天, D007 需 1 天（不接单日）
  - `NO_ACTIVITY_DAY_QUOTA`: D006 需 2 天, D008 需 2 天（完全不活动日）

**C. 策略提示增强**：显示当前配额完成进度，若 `needed >= days_left` 添加 ⚠️ 强制提醒。

---

### P2-2: 时间窗口可行性检查

**问题**：D009 必须在每天 23:00 前回到家 (23.12, 113.28)，但 LLM 可能接了完单后赶不回去的货。D010 在 3/10 家事窗口前可能接远离广州的长单。

**方案**：新增函数 `_check_cargo_feasibility()` 进行逐货可行性检查——

**D009 回家检查**：
- 对每个候选货物计算：`当前→装货(空驶) + 装货→卸货(运输) + 卸货→家(空驶)` 的总距离
- 按 60 km/h 估算总耗时 + 货物运输耗时
- 若 `estimated_minutes > minutes_to_23:00` → 标记 `home_feasible: false` + 警告文本
- 已过 23:00 → 所有需移动的货物均不可行
- 在 `_filter_cargo_items()` 中直接过滤掉不可回家的货物

**D010 家事检查**：
- 若当前时间 < 3/10 10:00：计算完单后卸货地到配偶位置的距离
- 若 > 150km → 标记 `family_risk: true` + 警告

**D009 策略提示增强**：增加"接单链"提示——优先选卸货地在广州方向的货。

---

### P2-3: 接单链评估 — 卸货地货物密度

**问题**：Agent 每步独立决策，不考虑"接完这单后我在哪、后续机会多少"。从东莞接一单去惠州深山，卸货后可能什么货都没有。

**方案**：
- 定义 `_CARGO_HOTSPOTS`：珠三角 9 大货物密集区（广州白云/番禺/天河、深圳龙岗/宝安/福田、东莞、佛山、中山）
- 新增函数 `_get_destination_region(lat, lng)`：判断卸货地是否在密集区 30km 内，返回区域名
- 在候选货物 prompt 中添加 `destination_region` 字段，帮助 LLM 感知"这单会把你带到哪"
- 无密集区的卸货地不显示该字段（暗示该方向不好）

---

### P2-4: 货物紧急度评分

**问题**：数据报告显示 P10 货物 ~30 分钟内下架。LLM 在面对两个价格相近的订单时不知道哪个快过期，可能犹豫中错失高价值货。

**方案**：
- 解析 `cargo.remove_time`，计算 `remove_minutes - current_minutes` 得到距下架分钟数
- 分级标记：
  - `urgency_minutes ≤ 30` → `"critical"`（30分钟内下架）
  - `urgency_minutes ≤ 120` → `"high"`（2小时内）
  - `urgency_minutes ≤ 480` → `"medium"`（8小时内）
  - 其他 → `"normal"`
- 在候选货物 prompt 中添加 `urgency` 和 `urgency_minutes` 字段

---

### P2-5: 休息捆绑提示

**问题**：多位司机有"夜间禁行窗口"和"每日休息要求"两个独立约束，但一次夜间 wait 可以同时满足两者。LLM 不知道这个合并技巧。

**方案**：在 `_get_strategy_hints()` 中为有夜间禁行的司机（D005/D007/D009/D003）添加：
- `【休息捆绑】你的禁行窗口 XX:XX-XX:XX 内 wait 既是禁行要求也可计为连续休息时间，不用额外再安排休息。`

**D004 接单名额提示**：当日已接 2 单时，提示"今日仅剩 1 个接单名额，务必选 price/km 最高的那个！"

---

### 改动统计

| 模块 | 改动类型 | 说明 |
|------|----------|------|
| `_summarize_history()` | 增强 | 新增每日状态追踪（days_with_orders/activity + rest stats） |
| `_should_force_rest_day()` | 新增 | 强制休息日判断逻辑 |
| `_check_cargo_feasibility()` | 新增 | D009 回家 + D010 家事可行性检查 |
| `_get_destination_region()` | 新增 | 卸货地货物密度判断 |
| `_filter_cargo_items()` | 增强 | 新增 sim_minutes + history_summary 参数；加入强制休息 + 回家可行性过滤 |
| `_get_strategy_hints()` | 增强 | 休息捆绑提示 + 休息日进度 + D010 倒计时 + D004 名额提示 |
| `_build_prompt()` | 增强 | 货物添加 urgency、destination_region、feasibility 字段 |
| `_build_system_prompt()` | 增强 | 追踪状态区添加休息日进度 |
| `decide()` | 微调 | 传递新参数给 `_filter_cargo_items` |

### 预期效果

| 司机 | 受影响约束 | 预期改善 |
|------|----------|----------|
| D002 | 4 天不接单 | 强制休息日避免 Y6,000 罚金 |
| D006 | 2 天不活动 | 同上，避免 Y3,000 罚金 |
| D007 | 1 天不接单 | 同上，避免 Y800 罚金 |
| D008 | 2 天不活动 | 同上，避免 Y1,500 罚金 |
| D009 | 每日 23:00 前回家 | 过滤不可行货物，避免每日 Y900 罚金 |
| D009 | 熟货 240646 | 接单链提示引导广州方向 |
| D010 | 家事 3/10-3/13 | 倒计时 + 长单风险标记，避免 Y9,000+ 罚金 |
| 全部 | 货物选择质量 | 紧急度 + 卸货地区域信息帮助更优决策 |

---

## 六、P3 第三轮优化（2026-05-26）

### P3-1: D010 到访日追踪与路由引导

**问题**：D010 要求"每月至少 5 天到过 (23.13, 113.26) 半径 1km"，但之前没有任何追踪或提示。靠 LLM 自己记住这个约束几乎不可能——前面 P2-1 已经证明了必须主动干预。

**方案**：

**A. `_summarize_history` 增强**：
- 遍历所有历史记录，对每条记录的 `position_after` 检查是否在目标点 1km 内
- 新增 `visit_days: set[int]` 字段记录已到访的日期

**B. System prompt 追踪状态**：
- 新增 `本月到访 (23.13,113.26) 次数：X/5 天`

**C. Strategy hints 引导**：
- 若到访不足，提示"优先选装/卸货地靠近该点的货物，或主动 reposition 过去"
- 家事窗口结束后（3/13+），若仍不足 5 天，到访目标点与 D010 老家 (23.19, 113.36) 仅 15km——可以在 wait 期间 reposition 过去"打卡"

---

### P3-2: D005 安全裕度过滤

**问题**：D005 运输 ≤100km、空驶 ≤90km **两项均无罚金上限**。当前过滤使用精确阈值——99km 的货可以通过，但 LLM 可能误判距离（haversine 计算精确到小数点）而接了个 101km 的货被罚 ¥100。数据报告也标记 D005 为 🔴高风险。

**方案**：对 `DRIVER_HAUL_LIMIT_KM["D005"]` 和 `DRIVER_PICKUP_LIMIT_KM["D005"]` 使用 **15% 安全裕度**：
- 运输上限：100km → **85km** 过滤
- 空驶上限：90km → **75km** 过滤

这不是作弊（过滤后的货物仍然是完全合法的），而是防御性设计——保证 LLM 在边界上即使选"最远的那单"也不会违规。

---

### P3-3: 卸货地货物密度预估（不额外调 API）

**问题**：P2-3 只给了卸货地一个"广州天河"标签，但 LLM 不知道后续有多少货可接。真正有价值的信息是"这单把你带到一个富矿区还是沙漠"。

**方案**：新增函数 `_estimate_cargo_density(lat, lng)`，基于到珠三角 9 大热点 (hotspot) 的距离计算密度等级：
- ≤10km → `"极高"`（如直接到白云/龙岗核心区）
- ≤30km → `"高"`（在密集区内）
- ≤80km → `"中"`（在密集区边缘）
- >80km → `"低"`（偏远地区）

同时在候选货物 prompt 中添加：
- `nearby_cargo_density.density`：密度等级
- `nearest_hotspot`：最近热点名称
- `hotspot_km`：距热点的精确距离
- `nearby_hotspot_count`：30km 内热点数量（>1 表示交叉覆盖区，货最多）

**设计考量**：不额外调用 `query_cargo` API，避免增加仿真扫描耗时。热点数据来自数据分析报告的静态结论。

---

### 改动统计

| 模块 | 改动类型 | 说明 |
|------|----------|------|
| `_summarize_history()` | 增强 | 新增 D010 到访日追踪 (visit_days) |
| `_estimate_cargo_density()` | 新增 | 基于热点距离的货物密度预估 |
| `DRIVER_HAUL_LIMIT_KM` | 修改 | D005: 100→85 (15% 安全裕度) |
| `DRIVER_PICKUP_LIMIT_KM` | 修改 | D005: 90→75 (15% 安全裕度) |
| `_build_prompt()` | 增强 | 候选货物添加 nearby_cargo_density 字段 |
| `_get_strategy_hints()` | 增强 | D010 到访配额进度 + 路由引导 |
| `_build_system_prompt()` | 增强 | 追踪状态区添加 D010 到访日计数 |

### 预期效果

| 司机 | 受影响约束 | 预期改善 |
|------|----------|----------|
| D010 | 到访点 ≥5 天 | 主动追踪 + 路由引导，避免 ¥3,000 罚金 |
| D005 | 无上限距离罚金 | 15% 裕度杜绝边界违规 |
| 全部 | 卸货地质量感知 | 密度信息帮助 LLM 选择"把自己带到富矿区"的订单 |

---

## 七、P4 第四轮优化 — 时间窗口全字段覆盖（2026-05-26）

### 问题

`cargo_dataset.jsonl` 每条货物有 10 个字段，其中 **`load_time`（装货时间窗口）** 是最被忽视的核心字段。simkit 的 `take_order` 明确写道：*"若早于装货时间窗则在装货地等待至窗口开始；晚于装货窗结束则本票失败"*。之前的代码只把 `load_time` 作为原始字符串传给 LLM，LLM 必须手动 parse 并对比 `wall_time`，极易出错。

同时 `cost_time_minutes`（运输耗时）和每日禁行时段的交叉检查完全缺失——D005 可能接了一个运输 4h 的货，途中跨越 23:00 禁行开始时间。

### P4-1: `load_time` 装货窗预过滤

**在 `_filter_cargo_items()` 中新增两层过滤**：

1. **窗已关闭过滤**：`sim_minutes > window_end` → 直接跳过（装货窗已过期）
2. **赶到时窗已关闭过滤**：`sim_minutes + pickup_km > window_end` → 跳过（按 60 km/h 估算，1 km ≈ 1 min）

同时增加 `remove_time` 安全过滤（防御性，simkit 已保证但多加一层）：
- `remove_minutes < sim_minutes` → 跳过（已下架）

### P4-2: `load_time` 数值化（供 LLM 直接使用）

**`_build_prompt()` 中候选货物新增 `lw` 字段**，将原始 `["2026-03-01 08:00:00", "2026-03-01 09:00:00"]` 转为 LLM 可直接使用的分钟数：

```json
{
  "lw": {
    "o": 120,   // window_opens_in_min: 窗还有多久开（0=已开）
    "c": 180,   // window_closes_in_min: 窗还有多久关
    "w": 15.5   // wait_at_pickup_min: 到达装货地后需等待多久（0=到了就能装）
  }
}
```

**设计考量**：
- `o > 0` 意味着赶到后需要等待，白白浪费时间
- `c < 30` 意味着窗口快关了，必须立刻行动
- `w > 0` 意味着到了要干等，机会成本高

三者结合，LLM 可以直接比较不同货物的时间效率。

### P4-3: 禁行时段重叠检查

**新增长量 `DRIVER_BAN_WINDOWS`**：定义每日禁行时段（minute_of_day 范围，跨午夜的分两段）：

| 司机 | 禁行时段 | 每日分钟范围 |
|------|----------|-------------|
| D003 | 02:00-05:00 | [120, 300) |
| D004 | 12:00-13:00 | [720, 780) |
| D005 | 23:00-06:00 | [1380, 1440) + [0, 360) |
| D007 | 23:00-04:00 | [1380, 1440) + [0, 240) |
| D009 | 23:00-08:00 | [1380, 1440) + [0, 480) |

**新增函数 `_overlaps_ban(sim_start, sim_end, driver_id)`**：按 15 分钟步长采样，检查时间段是否与禁行窗口重叠。

**在 `_check_cargo_feasibility()` 中新增两层检查**：
1. **装货窗与禁行重叠**：若 `load_time` 窗口落在禁行时段内 → `ban_overlap: true`
2. **运输过程跨越禁行**：从当前出发到运输完成的整个过程（`sim_minutes → transport_end`）若与禁行窗口重叠 → `ban_overlap: true`

**在 `_filter_cargo_items()` 中**：对所有 `DRIVER_BAN_WINDOWS` 中的司机调用 `_check_cargo_feasibility()`，若 `ban_overlap` → 过滤。

**在 `_build_prompt()` 中**：候选货物新增 `bo: true` 标记（禁行冲突，预过滤已筛掉，防御性残留标记）。

### P4-4: 辅助时间工具

**新增函数 `_time_str_to_minutes(text)`**：将 `"%Y-%m-%d %H:%M:%S"` 墙钟时间转为相对仿真纪元（2026-03-01 00:00）的分钟数。被 urgency、load_time、remove_time、ban check 通用使用。

**简化 urgency 计算**：`_build_prompt()` 中原来的 `datetime.strptime` + `epoch` 计算替换为 `_time_str_to_minutes()`。

### 改动统计

| 模块 | 改动类型 | 说明 |
|------|----------|------|
| `DRIVER_BAN_WINDOWS` | 新增 | 5 位司机每日禁行时段定义 |
| `_SIM_EPOCH` | 新增 | 仿真纪元基准 `datetime(2026,3,1)` |
| `_time_str_to_minutes()` | 新增 | 时间字符串→仿真分钟数转换 |
| `_overlaps_ban()` | 新增 | 禁行时段重叠检查（15min 采样） |
| `_check_cargo_feasibility()` | 增强 | 新增禁行时段重叠检查（装货窗 + 运输全程） |
| `_filter_cargo_items()` | 增强 | 新增 load_time 窗过滤 + remove_time 防御 + ban_overlap 过滤 |
| `_build_prompt()` | 增强 | 新增 `lw` (load_window) 字段；urgency 计算简化；`bo` 禁行标记 |
| `_get_strategy_hints()` | 增强 | load window 检查指引 + 禁行司机运输时段检查提醒 |

### 预期效果

| 场景 | 修复前 | 修复后 |
|------|--------|--------|
| 候选货物含已过期 load_time 窗 | LLM 可能选中→接单失败 | 预过滤直接剔除 |
| 赶到装货地需 2h 但窗 30min 后关 | LLM 可能选中→赶到已关→失败 | 预过滤直接剔除 |
| D005 接运输 4h 的货，途中 23:00 禁行 | 没检查→违规罚 ¥100 | `ban_overlap` 过滤 |
| D007 装货窗在 02:00-04:00（禁行内） | 没检查→违规罚 ¥500 | `ban_overlap` 过滤 |
| LLM 收到 `load_time: ["2026-03-05 08:00", ...]` | 需手动 parse、对比 wall_time | `lw: {o: 30, c: 90, w: 5}` 直接用 |
| urgency 计算 | 重复 `datetime.strptime` + `epoch` | `_time_str_to_minutes` 统一 |
