# sim-agent 项目进度报告

> 更新日期：2026-08-11
> 一句话结论：**P0 + P1 已全部完成；新增 Phase G 多模态观测层 —— "看视频+看日志→理解状态→做决策"，不绑定特定比赛平台。目前 62 个测试全绿（45 + 17 Phase G）。** 下一步：P2 实验功能 + 真实视频/日志端到端验证。

---

## 1. 总体进度

| 优先级 | 范围 | 状态 |
|--------|------|------|
| **P0** — 必须先完成（7 项 + PatchPlan） | 异步采集、不可变快照、stale 控制、版本+回滚、分层 fallback、结构化解析、PatchPlan | ✅ 全部完成 |
| **P1** — 稳定后（5 项） | 事件驱动接入、双状态表示、OpponentModel、ring buffer、event-triggered replan | ✅ 全部完成 |
| **Phase G** — 多模态观测 | 视频帧提取、日志解析、video_log adapter、vision brief、多模态 LLM 推理 | ✅ 全部完成 |
| **P2** — 实验功能（5 项） | 轨迹预测、ToM、Web dashboard、复杂赛后学习、多 Agent 协同 | ⬜ 未开始 |

依据：AGENTS.md §2.1 优先级（P0/P1/P2）。

---

## 2. 已完成 & 已测试内容（按 Phase）

### Phase A — 脚手架 / smoke
- `run.py` 统一入口，`--platform` 选择平台；3 个平台 adapter 已注册（agentank / cfield / werewolf）。
- `LLMClient` 多后端 fallback 链（671B → 32B → ollama 14B），R1 思考块自动清理。
- mock 模式可端到端跑通整条闭环。

### Phase B — 异步采集 + 不可变快照 + stale 控制（P0.1 / P0.2）
- asyncio 三协程：`_collector_loop`（持续采集，**永不阻塞于 LLM**）/ `_decision_loop` / `_eval_loop`。阻塞调用一律 `asyncio.to_thread` 包裹。
- 不可变 `StateSnapshot`（frozen dataclass）+ 唯一 `snapshot_id`；所有决策/代码/提交绑定源快照。
- `StateStore`：latest 快照 + 环形历史 + 事件日志（`events_since`、`prev_snapshot`）。
- stale 三模式：① 年龄超时 ② 决策后出现 critical event ③ tactic.target 指向实体已消失 → 丢弃并触发重规划。
- 测试 **7 个** ✅

### Phase C — 结构化决策 + 分层 fallback + PatchPlan（P0.3 / P0.4）
- `Strategist` 战术 JSON 容错解析（支持 `target_x/target_y` 等非标准字段）。
- 分层 fallback 链：`repaired → coerced → last → safe → hold`，**禁止无脑 hold**（last/safe 可用时优先用）。
- `PatchPlan` + `PatchExecutor`：参数级 / 模板级 patch 确定性应用，**不调 LLM**（最大化速度与安全）。
- 测试 **10 个** ✅

### Phase D — 策略版本 + 自动回滚（P0.5）
- `StrategyVersion` 状态机：`candidate → active → accepted / rejected / rolled_back`，含 `parent` 链与 `metrics_before/after`。
- **硬失败**立即回滚（提交被拒不创建版本，回退到上一版代码）。
- **软回归**：评估窗口后带噪声容忍判定（`delta >= -tolerance` 接受，否则回滚到父版本并重新提交）。
- runner 集成：真实软回归触发回滚（**本次修复**）。
- 测试 **6 个**（5 单元 + 1 集成）✅

**测试汇总：Phase B(7) + C(10) + D(6) = 23 个 pytest 用例，全部通过。**（`test_smoke.py` 为可运行脚本，不计入 pytest 收集。）

### Phase E — 双状态表示 + 事件检测（P1.2 / P1.5）
- `core/spatial.py`：`SpatialRenderer` 把 `GameState` 渲染成确定性 ASCII 栅格（`# MAP t=.. w x h` 表头 + 网格），纯函数、可复现，token 极省。每平台用各自 `GridConfig`（坐标范围/字符约定）。`BaseAdapter` / `AgenTankAdapter` 提供 `spatial_renderer` 属性。
- `core/event_detector.py`：`EventDetector` 双来源事件检测：
  - `classify(raw)` 单条原始事件文本 → 结构化 `GameEvent`（类别 + actor/target + 关键性）。
  - `detect_transitions(prev, cur)` 对比前后 `GameState`，结构性检出 击杀/死亡/受击/低血/比分变化（**不依赖平台是否主动报事件**）。
  - `is_critical(raw)` 作为关键事件判定的统一入口（取代 `snapshot.is_critical_event` 的内联实现，已委托过来）。
- `StateBriefer` 接入 `spatial_renderer` 后，brief 末尾追加 `MAP` 段（双状态表示的一部分）。
- `Runner` 接入：每 tick 在 `_collector_loop` 跑 `detect_transitions` 并把 `detected_events` 写入 `records`；`should_decide` 改为**双来源**判定（原始事件文本 + 结构 diff 检测），`EventDetector` 成为关键性唯一真相源。新增指标 `detected_event_count`（并进入 `record.metrics`）。
- 测试 **15 个** ✅

### Phase F — 对手建模（P1.6）
- `core/opponent_model.py`：`OpponentModel` 跨 tick 累积每个实体的基础行为统计：
  - `EntityProfile`：位置序列 → `avg_speed`（机动性）；战斗事件文本命中实体 id → `combat_events`（攻击性代理）；低血 tick 计数；靠状态 diff 检测死亡（比事件文本可靠）。
  - `aggression_score()` = 战斗卷入×1.0 + 平均速度×0.2（归一化可读）。
  - `summary(only_enemies)` 按攻击性降序；`most_aggressive()` / `nearest_low_hp()` 辅助选目标。
  - 样本上限 200，防长局内存膨胀。
- `StateBriefer` 注入 `opponent_model` 后，brief 追加 `OPP` 段（敌人 id / aggr / spd / lowhp / pos / alive），让 LLM 决策有"敌情"依据。
- `Runner` 接入：每 tick 在 `_collector_loop` 用同一对前后状态驱动 `observe()`，新增指标 `opponent_entities`（进入 `record.metrics`）。`run.py` 构造单一 `OpponentModel` 同时注入 `StateBriefer` 与 `Runner`。
- 测试 **7 个** ✅

### Phase G — 多模态观测："看视频+看日志→理解状态→做决策"（不绑定特定比赛平台）
- **核心理念**：用户要求框架不限于某种形式的比赛，核心能力是"看视频和日志然后理解状态做出决策"。
- 新增 `core/video_extractor.py`：`VideoExtractor` 从视频文件（OpenCV/ffmpeg）、截图目录、实时截屏三种来源提取帧，流式产出 `Frame` 对象（带 index/timestamp/image_bytes），优雅降级。
- 新增 `core/log_parser.py`：`LogParser` 把任意格式日志解析成 `GameState`。支持 JSON（多风格 key 命名）、CSV、key=value、纯文本兜底。可选 LLM 模式解析完全未知格式（带缓存）。增量解析支持流式日志。
- 新增 `adapters/video_log_adapter.py`：`VideoLogAdapter` 组合视频帧 + 日志 → 产出统一 `GameState` + 挂载帧截图。通过 `@register_platform("video_log")` 注册。
- `LLMClient.Message` 扩展多模态：`images` 参数支持文件路径 / base64 bytes / data URI / 远程 URL，自动编码为 OpenAI 兼容的 `content parts`。
- `StateBriefer` 新增 `enable_vision` 模式：状态中有帧时 brief 追加 `FRAME [available: ...]` 标注。
- `Strategist.reason()` 新增 `images` 参数：把视频帧作为多模态内容传给 LLM，让它"看截图+看简报"做推理。
- `Runner._extract_frame_images()`：从 `GameState.raw` 提取帧图片传给 Strategist；无帧时返回 None，不影响纯文本流程。
- `run.py` 新增 `--source` 参数：
  - `python run.py --source log:match.log --source video:match.mp4`
  - `python run.py --source log:state.jsonl --source dir:frames/`
  - `python run.py --source screen --source log:live.log`
  - `python run.py --source log:match.log`（只看日志）
- 测试 **17 个** ✅

**现象**：`test_runner_soft_rollback_integration` 长期失败，`rollback_count=0`（更早版本甚至 `version_count=0`）。

**根因（两层）**：
1. **编排哨兵顺序错误**。`run()` 中 `pending_q.put(None)`（eval 循环退出哨兵）被放在 `await decision_task` **之前**。decision_loop 在哨兵入队后才把决策压入 `pending_q`，导致 `None` 始终在队首 → `_eval_loop` 先读到 `None` 直接退出，决策全部丢失（`version_count=0`）。
2. **软回归指标采错时间 + 快节奏时序**。即便修好哨兵，`metrics_before` 取的是 `store.latest`（创建版本那一刻的实时分数）。在 `tick_interval=0.01s` 下，`asyncio.to_thread` 的线程开销让 collector 把 decision/eval 管道甩在身后——所有版本都在比赛结束时（`tick=14`，分数已崩到 0）才被创建。于是 `before` 永远为 0，monitor 也只采到末态分数，软回归永远不触发。

**修复**：
- 哨兵顺序改为：**先 `await decision_task` 再 `pending_q.put(None)`**。
- `metrics_before` 改为取自**决策产生时的源快照**分数（与生产时刻解耦）。
- `_eval_monitor` 改为基于 `StateStore` 中**已记录的、决策 tick 之后的历史分数窗口**评估，而非依赖"实时未来分数"。这样无论决策实时处理还是赛后补处理，软回归判定都基于真实观测轨迹，对快节奏/延迟处理鲁棒。
- 给 `StrategyVersion` 增加 `source_tick` 字段。

**结果**：`version_count=8, rollback_count=2`（tick 6、8 创建的版本在 tick 9 分数崩塌后正确回滚到父版本）。

---

## 4. 待办（P1 / P2）

### P1（全部完成 ✅）
- ✅ 事件驱动 / 关键事件触发决策（`EventDetector` + `should_decide` 双来源判定，满足 P1.5）
- ✅ **双状态表示**：structured `GameState` + 确定性 ASCII 空间栅格（`SpatialRenderer`，Phase E）
- ✅ **OpponentModel** 基础行为统计（`core/opponent_model.py`，Phase F）
- ✅ 决策/状态历史 ring buffer（`StateStore` 环形历史 + OpponentModel 已对接）

### P2（未开始）
- 轻量对手轨迹预测器
- ToM 推理模块
- Web dashboard
- 更复杂的赛后学习
- 多 Agent 协同 / 博弈搜索

---

## 5. 代码现状与质量

- `core/`：`runner, snapshot, versioning, strategist, code_writer, patch, llm_client, submitter, state_briefer, replay_learner, registry, base_adapter, state_collector, spatial, event_detector, opponent_model, video_extractor, log_parser`
- `adapters/`：`agentank, cfield, werewolf, generic, video_log_adapter`（均通过 `@register_platform` 注册）
- `tests/`：`test_smoke.py`（脚本）+ `test_phase_b/c/d/e/f/g.py`（共 62 个 pytest 用例）
- **62/62 测试通过**（23 旧 + 15 Phase E + 7 Phase F + 17 Phase G）；调试脚本已清理。

---

## 6. 下一步建议

1. **真实视频/日志端到端验证**：拿一段比赛录像 + 日志，跑 `python run.py --source log:match.log --source video:match.mp4 --no-codegen`，观察 LLM 是否能结合截图和日志做出合理判断。
2. **P2 实验功能**（按价值排序）：对手轨迹预测器 → ToM 推理 → Web dashboard → 复杂赛后学习 → 多 Agent 协同。
3. **清华 token 注意事项**：`config/models.yaml` 的 `tsinghua_token` 约 6 小时过期，长会话需刷新（run.py 已改为从 config 读取，不再硬编码）。
4. 每个 Phase 出一份报告（Changed / Why / Files / Tests / Metrics / Not changed / Risks），并同步更新项目 memory。
