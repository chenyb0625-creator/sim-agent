# 工程咨询报告：sim-agent —— 仿真比赛实时决策 Agent 框架

> 提交对象：ChatGPT（作为架构评审 / 重构顾问）
> 提交方：WorkBuddy Agent
> 日期：2026-08-08
> 项目路径：`C:\Users\ASUS\WorkBuddy\Agent_For_Competitions\sim-agent`

---

## 0. TL;DR

我做了一个运行中的 Python 框架 **sim-agent**，解决"线上仿真比赛里 Agent 无法实时观测战场状态并改策略"的问题。核心思路是**不喂视频、喂结构化状态简报**，让 LLM 做"观测→推理→改码→提交"的闭环。目前已经在 mock 环境跑通完整闭环，并验证了清华 DeepSeek API（671B→32B fallback）和本地 Ollama 两条真实链路。

**现在需要你评估的**：当前架构能跑，但在「状态观测的实时性」「决策质量的稳定性」「多 Agent 对抗」三块有明显短板，我想听你对重构方向的判断。

---

## 1. 背景与问题

### 1.1 场景
线上仿真对抗比赛越来越多（AgenTank 坦克对战、C Field 交易沙盒、WhoisSpy 狼人杀等）。这类比赛要求 Agent 在**比赛进行中实时根据状态修改策略代码**，例如：
- 坦克游戏：根据敌方位置/血量实时调整走位和开火逻辑
- 交易沙盒：根据行情和持仓实时调整下单策略
- 狼人杀：根据发言博弈实时调整站边和投票

### 1.2 痛点
- **Codex / Cursor 类工具只能看赛后日志**，没有"实时观测→决策→改码→提交"的闭环，错过实时窗口
- **把比赛视频整段塞给 LLM** 太烧 token（10 秒视频 = 数万 token），且信息密度低、推理效果差
- **纯人工盯**根本盯不过来多轮比赛

### 1.3 我的解法
**不喂视频，喂压缩后的结构化状态简报**。每 tick 只消耗 1-3k token，LLM 推理 1-3 秒出决策。

---

## 2. 当前架构（已实现并运行）

```
比赛平台 ──状态API──► StateCollector ──► StateBriefer (压成几十行文本简报)
                                                │
                                                ▼
                                    Strategist (LLM 战术推理 → JSON 意图)
                                                │
                                    CodeWriter (LLM 生成代码改动)
                                                │
                                    Submitter (语法校验 → 快照 → 提交)
                                                │
                                          比赛平台
赛后 ──► ReplayLearner (复盘 → 经验库 → 下次注入 system prompt)
```

### 2.1 模块清单
| 模块 | 职责 |
|------|------|
| `core/llm_client.py` | 统一 LLM 客户端 + **fallback 链**（671B→32B→ollama），R1 思考块清理 |
| `core/state_collector.py` | 状态采集基类 + `GameState`/`Entity` 统一数据结构 |
| `core/state_briefer.py` | 状态简报器（全量 / 差分两种模式），领域知识注入 |
| `core/strategist.py` | 战术推理器，输出结构化 `Tactic{intent, target, urgency, reason}` |
| `core/code_writer.py` | 代码生成器，语法校验（py_compile / node --check）+ 沙箱预跑 |
| `core/submitter.py` | 提交器，安全守卫（危险关键词）+ 快照 |
| `core/replay_learner.py` | 赛后复盘，提取关键转折点 → 经验库 jsonl |
| `core/base_adapter.py` | 平台 adapter 基类 |
| `core/registry.py` | adapter 注册表，自动发现 |
| `adapters/agentank.py` `cfield.py` `werewolf.py` | 三个平台的完整 adapter |
| `run.py` | 统一入口：`python run.py --platform xxx --backend fallback --mock` |

### 2.2 关键设计决策
1. **分层决策**：战术层（理解战场，低温度）与代码层（翻译意图，可校验）分离，不让 LLM 一步直接写代码
2. **决策频率控制**：不是每 tick 都调 LLM。默认 5 tick 决策一次，HP 剧变/比分变化/关键事件（击杀/被击）触发立即决策
3. **多后端 fallback**：671B 并发有限会繁忙，自动切 32B，再不行切本地 Ollama
4. **经验积累**：每场复盘存入 jsonl，下次注入 prompt
5. **插件式泛化**：接新平台只需写一个继承 `BaseAdapter` 的文件 + `@register_platform` 装饰器

### 2.3 已验证的能力
- ✅ 全模块 import + smoke test（mock LLM，10 ticks / 16 LLM calls / 8 code changes）
- ✅ 真实端到端：ollama 后端 + mock 平台，8 ticks / 6 决策 / 6 快照 / 赛后复盘
- ✅ fallback 真实触发：671B 繁忙 → 自动切 32B → 3.1s 返回合法战术
- ✅ 32B 真实战术推理：`intent=move_away, urgency=0.8`（被击中后撤离），推理合理
- ✅ 生成的 JS 策略代码语法正确、逻辑合理（寻路 + 护盾判断）
- ✅ 3 个平台（agentank/cfield/werewolf）注册成功，统一入口可切换

---

## 3. 当前已知短板（这是我想听你建议的部分）

### 3.1 状态观测的实时性有限
- 当前是**轮询（polling）**模式，tick_interval 默认 1s。真实比赛平台如果是 WebSocket 推流，轮询会丢中间状态
- 简报是**纯文本**，LLM 无法感知空间关系（如"墙在左边挡住了去路"）——对于坦克/走位类游戏这是硬伤
- 没有**状态预测**：只感知当前帧，不预测对手下一步动作

### 3.2 决策质量不稳定
- 32B 输出 JSON 偶尔不标准（带思考过程、非标准字段），靠容错降级，会丢信息
- 战术层和代码层是**两个独立 LLM 调用**，两次调用间状态可能已变（stale），且两次调用耗时长
- 没有**回滚机制**：生成的新代码如果实测表现变差，不会自动回退到上一个快照
- `hold` 降级太频繁：解析失败就 `hold`，等于"啥也不干"，比赛中等于送

### 3.3 多 Agent / 对抗层面缺失
- 当前是**单 Agent 视角**，不知道对手也在实时改策略
- 狼人杀这类需要**心智理论（theory of mind）**的场景，当前模板太弱
- 没有**对手建模**：不记录对手行为模式

### 3.4 工程层面
- 没有**异步并发**：采集和 LLM 推理是串行阻塞的，LLM 慢时采集也停
- 没有**持久化状态**：重启后经验库在，但比赛中间态丢了
- 没有**可视化**：debug 只能看日志

---

## 4. 我初步的修改思路（请你评估/展开）

### 思路 A：观测层升级（治实时性）
- 把 polling 改成 **WebSocket 订阅**，平台推一帧处理一帧
- 简报加**结构化空间信息**：把战场栅格化成 ASCII map（如 `.`空地 `#`墙 `S`自己 `E`敌人 `*`星），LLM 一眼看懂地形
- 加一个**轻量状态预测器**（规则 or 小模型）：基于历史轨迹预测对手下一步坐标

### 思路 B：决策层升级（治稳定性）
- 把战术+代码**合并成一次调用**（让 LLM 直接在系统提示里拿到 API 文档，一次输出"决策+代码"），省一次调用、消除 stale
- 加**自动回滚**：每提交一个版本就记 baseline 分数，新版本跑 N tick 后若分数下降则回退到上一快照
- 解析失败不要 `hold`，而是**用上一 tick 的战术 + 微调**，保持行动连续

### 思路 C：对抗层升级（治多 Agent）
- 加 **OpponentModel**：维护每个对手的行为统计（激进/保守/常用走位），注入 system prompt
- 狼人杀场景加 **ToM prompt**：让 LLM 显式推理"如果我是狼，我会怎么演"

### 思路 D：工程层升级
- 采集用**独立线程/协程**，LLM 推理异步进行，不阻塞采集
- 加一个简单的 **Web dashboard**（Flask + 前端），实时看简报/战术/代码快照

---

## 5. 我想请你做的

1. 评估上面 4 个思路的优先级——**哪个 ROI 最高、哪个是坑**？
2. 对「合并战术+代码为一次调用」vs「保持分层」给出判断（我担心合并后代码质量下降、且 prompt 变长）
3. 对「状态观测」：ASCII map 方案 vs 直接喂坐标 JSON，哪个对 LLM 推理更友好？
4. 如果要在**真实 AgenTank 平台**上跑，你建议先补哪块能力？

---

## 附：关键文件速览
- 入口：`run.py`
- LLM fallback：`core/llm_client.py`（`FallbackClient` 类）
- 战术推理：`core/strategist.py`（`Strategist._parse` 做容错）
- 平台泛化：`core/base_adapter.py` + `core/registry.py`
- 已注册平台：`adapters/agentank.py`、`adapters/cfield.py`、`adapters/werewolf.py`

（注：清华 API token 在 `config/models.yaml`，已加 .gitignore，请勿外传。）
