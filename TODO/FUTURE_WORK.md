# TODO / FUTURE_WORK — 本轮未做、留待后续的能力

> 规则：发现潜在改进但不属于本轮（AGENTS.md P0/P1）范围的内容，写入此处，**不要直接实现**。
> 详见根目录 `AGENTS.md` §11 / §12 / §17。

## P2 实验功能（明确暂缓）
- [ ] 轻量对手轨迹预测器（小模型/规则）
- [ ] 复杂 ToM / 心智理论推理模块
- [ ] Web dashboard / Flask UI（observer only，不得成为运行依赖）
- [ ] 更复杂的赛后学习（超越现有 ReplayLearner）
- [ ] 多 Agent 协同 / 博弈搜索

## 已识别但尚未动手的改进点
- [ ] `StateBriefer.brief_diff` 在异步多快照下可能与 latest 不完全对齐（当前用 per-snapshot brief）
- [ ] EventDetector 独立模块（Phase E）：把 is_critical_event / 阈值逻辑从 runner 抽到 core/event_detector.py，阈值交给 adapter
- [ ] OpponentModel（Phase F）：position/action 历史统计 + aggression/retreat 评分
- [ ] PatchPlan + 确定性模板执行器（Phase C/D）：参数级/函数级 patch 不走 LLM
- [ ] 真实 AgenTank 接入顺序（AGENTS.md §14）：trace → replay → shadow → param patch → code patch
- [ ] 指标持久化：当前 metrics 仅打印 + 附在 ReplayRecord，未落盘到 runtime/metrics.jsonl
- [ ] WebSocket / 事件流接入（当前仅 polling，collector 独立运行已满足解耦）
- [ ] 多后端负载（fallback 链之外，可并行探测延迟）——非本轮目标
