# AGENTS.md — sim-agent 重构约束与实施方向

## 0. 本文件的作用

本文件是 `sim-agent` 仓库中所有 Coding Agent（WorkBuddy、Codex、Claude Code、其他子 Agent）的最高优先级工程约束之一。

本轮任务不是“继续堆功能”，也不是“把项目做得更像一个通用 Agent 平台”。

**本轮唯一目标：把已经跑通的实时仿真决策闭环，改造成更实时、更稳定、更可回退、更适合真实比赛运行的系统。**

任何修改都必须围绕：

> Observe → Snapshot → Decide → Patch → Validate → Submit → Evaluate → Rollback/Continue

这条闭环进行。

如果某项工作不能明显改善以下至少一项，则默认不做：

1. 实时性
2. 状态一致性
3. 决策稳定性
4. 修改安全性
5. 失败恢复能力
6. 真实比赛可部署性

---

# 1. 当前项目定位

`sim-agent` 是一个面向线上仿真/对抗比赛的实时决策 Agent 框架。

核心思想：

- 不把低信息密度的视频直接交给 LLM；
- 优先采集平台原生状态；
- 将状态压缩为高密度、可推理的结构；
- LLM 根据当前状态和历史变化做战术判断；
- 将战术转换为受约束的代码修改；
- 校验、提交并持续评估效果；
- 必要时自动回滚。

当前已有能力包括：

- `StateCollector`
- `StateBriefer`
- `Strategist`
- `CodeWriter`
- `Submitter`
- `ReplayLearner`
- Adapter / Registry
- DeepSeek / Ollama / fallback LLM 链
- mock 环境端到端闭环

**不要重写已经能工作的整体架构。**
本轮以增量重构为主。

---

# 2. 本轮修改的总原则

## 2.1 第一原则：先修闭环可靠性，再扩高级智能

优先级：

### P0 — 必须先完成

1. 采集与 LLM 推理解耦，避免 LLM 阻塞状态采集。
2. 引入不可变的 `StateSnapshot` / `snapshot_id`。
3. 所有决策、代码修改、提交必须绑定产生它们的 snapshot。
4. 检测 stale decision，并支持丢弃/重新规划。
5. 建立代码版本、运行表现与自动回滚机制。
6. 解析失败时禁止直接无脑 `hold`，改为安全的连续策略 fallback。
7. 强化结构化输出解析与 schema 校验。

### P1 — P0 稳定后完成

1. 事件驱动 / WebSocket 状态接入能力。
2. 状态表示升级为：
   - machine-readable structured state
   - compact spatial representation
   的双表示。
3. `OpponentModel` 基础统计建模。
4. 决策历史与状态历史 ring buffer。
5. 对关键事件进行 event-triggered replanning。

### P2 — 后续实验功能

1. 轻量对手轨迹预测器。
2. ToM 推理模块。
3. Web dashboard。
4. 更复杂的赛后学习。
5. 多 Agent 协同或博弈搜索。

**禁止为了 P2 推迟 P0。**

---

# 3. 一个关键架构判断：不要简单合并 Strategist 与 CodeWriter

不要把：

`Strategist -> CodeWriter`

粗暴改成一个“LLM 一次生成战术+完整代码”的大调用。

这不是解决 stale 的首选方案。

原因：

1. 战术推理与代码生成具有不同失败模式。
2. 合并后难以单独评估“决策错”还是“实现错”。
3. 输出更长、更难 schema 化。
4. 一次失败同时损失决策和代码。
5. prompt 更长，对小模型和 fallback 模型更不稳定。
6. 完整代码生成会增加无关改动风险。

### 推荐方向

保留逻辑分层：

`Strategist -> PatchPlan -> CodeWriter/Executor`

其中：

- `Strategist` 输出：
  - `intent`
  - `target`
  - `urgency`
  - `reason`
  - `constraints`
  - `patch_plan`
  - `snapshot_id`

- `CodeWriter` 不重新理解整个战场。
- `CodeWriter` 只根据：
  - immutable snapshot
  - tactic
  - patch_plan
  - 当前策略代码
  生成最小 patch。

如果某类修改可以模板化或参数化，则**优先不用第二次 LLM**：

`Strategist -> deterministic patch/template executor`

只有无法模板化的代码修改才进入 LLM CodeWriter。

### stale 的真正解决方法

使用：

- immutable snapshot
- snapshot_id
- asynchronous collection
- decision deadline
- stale detection
- cancellation / discard
- event-triggered replanning

而不是单纯减少一次 LLM 调用。

---

# 4. 目标运行架构

建议逐步重构为：

```text
Platform
   │
   ▼
Observation Adapter / WebSocket
   │
   ▼
State Store ─────────────► Event Detector
   │                         │
   │                         ▼
   │                    Replan Trigger
   │
   ▼
Immutable StateSnapshot
   │
   ├────────► Structured State
   │
   └────────► Spatial View
                 │
                 ▼
             Strategist
                 │
                 ▼
              Tactic
                 │
                 ▼
             PatchPlan
                 │
        ┌────────┴────────┐
        ▼                 ▼
Template Executor      CodeWriter
        │                 │
        └────────┬────────┘
                 ▼
              Validator
                 │
                 ▼
              Submitter
                 │
                 ▼
        Performance Monitor
           │           │
        continue     rollback
```

状态采集必须可以持续进行，不能等待 LLM。

---

# 5. 状态观测层修改要求

## 5.1 不要在“ASCII map vs JSON”中二选一

**JSON/结构化状态是事实源；ASCII/空间摘要是推理辅助。**

必须保持：

```text
Canonical Structured State
        │
        ├── JSON / dataclass / typed object
        │
        └── deterministic renderer
              └── ASCII / local spatial view
```

禁止让 ASCII 成为唯一状态源。

### structured state 至少包含

- tick / timestamp
- snapshot_id
- self state
- entities
- map/object information
- score
- recent events
- action cooldown / resource constraints
- platform-specific fields

### spatial view

仅对空间场景启用，例如 AgenTank。

优先使用：

- 以自己为中心的局部窗口；
- 固定方向；
- 固定 legend；
- 明确坐标轴；
- 不依赖 LLM 自己“猜”符号含义。

ASCII map 必须由代码确定性生成，不能让 LLM 生成地图。

---

# 6. 实时性与异步要求

## 6.1 采集不能被推理阻塞

当前同步结构应改为至少三个逻辑任务：

1. `collector_loop`
2. `decision_loop`
3. `submission/evaluation_loop`

优先使用 `asyncio`，除非平台 SDK 明确要求线程。

### collector_loop

持续：

- 获取状态；
- 生成 snapshot；
- 更新 state store；
- 记录事件。

### decision_loop

只在以下情况触发：

- 固定 decision interval；
- HP/比分/资源发生显著变化；
- 新敌人出现；
- 被攻击；
- 击杀；
- 路径阻塞；
- 当前策略失效；
- 其他 adapter 定义的 critical event。

### stale policy

每个 decision 都记录：

```text
source_snapshot_id
decision_started_at
decision_finished_at
```

提交前必须检查：

- 当前 snapshot 是否已经变化；
- 是否出现 critical event；
- 决策是否超过最大年龄；
- tactic 的前置条件是否仍成立。

若失效：

- 丢弃 patch；
- 不提交；
- 请求重新规划。

不要拿已经过期的“正确决策”继续执行。

---

# 7. 决策输出协议

不要依赖“从任意自然语言里猜 JSON”。

为 `Tactic` 建立明确 schema。

建议概念字段：

```json
{
  "snapshot_id": "...",
  "intent": "...",
  "target": "...",
  "urgency": 0.0,
  "reason": "...",
  "constraints": [],
  "patch_plan": [],
  "expected_effect": "...",
  "valid_until": "..."
}
```

具体实现可使用：

- dataclass
- TypedDict
- Pydantic

优先选项目现有依赖最少的方案。

## 7.1 解析失败策略

禁止：

```text
parse failed -> hold
```

改为分层 fallback：

1. 修复格式但不重新推理；
2. schema coercion；
3. 使用上一个仍有效的 tactic；
4. 使用 adapter-defined safe policy；
5. 最后才允许 `hold`。

`hold` 是末级安全策略，不是默认错误处理方式。

---

# 8. Patch 最小化原则

LLM 不应默认重写整个策略文件。

优先：

1. 参数修改；
2. 单函数修改；
3. AST / structured patch；
4. unified diff；
5. 最后才是完整文件重写。

每个 patch 必须记录：

- source snapshot
- tactic
- affected files
- affected functions
- diff
- validation result
- submission result
- resulting score / metrics

**任何与当前 tactic 无关的重构都应拒绝。**

---

# 9. 自动回滚

现有快照能力要升级为真正的策略版本机制。

每次提交生成：

```text
StrategyVersion
- version_id
- parent_version
- source_snapshot_id
- tactic
- patch
- created_at
- validation
- evaluation_window
- metrics_before
- metrics_after
- status
```

状态至少包括：

- candidate
- active
- accepted
- rejected
- rolled_back

## 9.1 不要只用“总分下降”作为立即回滚条件

因为比赛指标有噪声。

优先采用：

- 硬失败立即回滚；
- soft regression 在 evaluation window 后判断。

### 硬失败

例如：

- syntax/runtime error
- submission rejected
- strategy process crash
- illegal action spike
- catastrophic safety metric

### soft regression

根据 adapter 定义：

- score delta
- survival
- damage dealt/taken
- profit/drawdown
- win probability proxy
- task-specific KPI

需要最小观察窗口和容忍阈值。

---

# 10. OpponentModel 的边界

本轮 P1 只实现**低成本可验证的行为统计**。

不要一开始就做复杂人格、ToM 或多层 LLM 对手模拟。

基础字段可以包括：

```text
opponent_id
position_history
action_history
aggression_score
retreat_frequency
preferred_direction
attack_distance
target_preference
recent_pattern
confidence
```

输出必须区分：

- observed fact
- statistic
- inferred hypothesis

不要把推测伪装成事实。

---

# 11. 状态预测器暂缓为 P2

状态预测不是当前第一优先级。

原因：

- 如果实时采集和 stale control 没做好，预测只会在错误状态上继续外推；
- 规则预测容易实现但价值需要实测；
- 小模型预测会增加延迟和新故障点。

P0/P1 跑稳后，再用可量化实验决定是否加入。

如果实现，必须能关闭：

```text
prediction.enabled = false
```

并且不能覆盖真实观测。

---

# 12. Dashboard 暂缓

Web dashboard 不是当前核心能力。

在 P0 完成前，不得因为“方便看起来更完整”优先开发：

- Flask UI
- 大型前端
- 图表系统
- 用户系统
- 配置后台

先保证日志足够结构化。

如果后续做 dashboard，dashboard 必须只是 observer，不得成为核心运行依赖。

---

# 13. Adapter 设计要求

核心层不得硬编码 AgenTank / CField / Werewolf 规则。

平台差异继续通过 adapter 管理。

Adapter 可负责：

- state normalization
- event extraction
- spatial rendering config
- safe fallback policy
- performance metrics
- submission
- platform-specific validation

核心层负责通用机制。

---

# 14. 对 AgenTank 的落地顺序

如果开始接真实 AgenTank：

### Step 1
确认真实状态接口和提交接口。

### Step 2
实现真实 observation adapter。

优先：
- WebSocket
- event stream

如果平台只有 polling，保持 polling，但让 collector 独立运行。

### Step 3
记录真实比赛 state trace。

先不让 LLM 改代码。

### Step 4
离线 replay trace，验证：
- StateSnapshot
- EventDetector
- spatial renderer
- Strategist

### Step 5
shadow mode：
LLM 输出决策但不提交。

对比人工/现策略。

### Step 6
受限 live mode：
仅允许参数级/模板级 patch。

### Step 7
确认安全和收益后，开放 LLM code patch。

禁止从 mock 直接跳到 unrestricted live code rewrite。

---

# 15. 测试要求

任何核心重构必须补相应测试。

至少需要：

## Unit

- snapshot immutability
- stale decision detection
- schema parsing
- fallback policy
- patch validation
- rollback trigger
- event detection

## Integration

模拟：

1. collector 在 LLM 阻塞时仍持续采样；
2. 推理完成时 state 已变化；
3. critical event 使旧 decision 失效；
4. patch syntax failure；
5. 新版本表现恶化并回滚；
6. LLM 返回非法 JSON；
7. fallback backend 切换；
8. adapter-specific safe policy 生效。

## Replay

允许把历史 state trace 作为输入重放。

未来真实平台调试应优先依赖 replay，而不是直接在线碰运气。

---

# 16. 性能指标

不要只报告“跑通”。

至少记录：

- observation frequency
- decision latency p50 / p95
- code generation latency
- end-to-end action latency
- stale decision rate
- parse failure rate
- fallback rate
- validation failure rate
- rollback rate
- LLM calls per minute
- tokens per decision
- score/KPI delta after change

这些指标以后也是判断架构修改是否有效的依据。

---

# 17. 禁止事项

除非用户明确要求，本轮不要：

- 改项目定位；
- 新增无关比赛平台；
- 把项目扩成通用 AutoGPT/Agent OS；
- 引入大型数据库；
- 引入复杂消息队列；
- 引入 Kubernetes / Docker 编排体系；
- 重写所有模块；
- 做漂亮但非必要的 dashboard；
- 增加账号系统；
- 做云端 SaaS；
- 设计商业化功能；
- 大面积调整目录命名；
- 擅自替换已经工作的 LLM provider；
- 删除 DeepSeek/Ollama/fallback；
- 将代码生成和战术推理粗暴合并；
- 为“架构优雅”修改与本任务无关的代码。

如果发现潜在改进但不属于本轮范围：

**写入 `TODO/FUTURE_WORK.md`，不要直接实现。**

---

# 18. 工作方式

每次修改前：

1. 先读相关代码；
2. 明确当前行为；
3. 给出最小修改方案；
4. 修改；
5. 跑测试；
6. 报告测试结果；
7. 再进行下一项。

不要边读边大规模重构。

不要因为看到“可以顺手改”就顺手改。

---

# 19. 每个任务完成后的汇报格式

必须输出：

## Changed
具体改了什么。

## Why
为什么这是本轮目标所需要的。

## Files
修改了哪些文件。

## Tests
跑了哪些测试，结果如何。

## Metrics
如果可测，修改前后有什么变化。

## Not changed
明确指出有哪些相关但本轮故意没有做的内容。

## Risks
当前仍有哪些风险。

---

# 20. Definition of Done

本轮重构不是“代码更多了”就完成。

只有满足以下条件才算完成：

- 状态采集不被 LLM 阻塞；
- decision 与 snapshot 有明确版本绑定；
- stale decision 不会直接提交；
- LLM 解析失败不会频繁退化为无动作；
- 每次策略修改可追踪、可验证、可回滚；
- 状态同时具有 machine-readable 表示和必要的空间表示；
- mock/replay 测试覆盖关键失败路径；
- 原有三平台 adapter 与 fallback 链不被破坏；
- 可以安全进入真实 AgenTank 的 trace/shadow 测试阶段。

---

# 21. 最终原则

**不要追求“Agent 看起来更聪明”。**

先让系统做到：

> 状态永远是新的，决策知道自己基于哪个状态，改动尽可能小，错误可以检测，坏版本可以撤回。

在此基础上，再增加预测、心智理论和多 Agent 对抗能力。
