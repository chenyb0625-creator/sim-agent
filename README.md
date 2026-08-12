# sim-agent — 仿真比赛实时 Agent

> 解决线上仿真比赛（AgenTank 坦克对战 / C Field 交易沙盒 / WhoisSpy 狼人杀等）中
> "Codex 只能看事后日志、不能实时观测并改策略"的问题。

## 痛点

这类比赛要求 Agent 在**进行中实时根据战场状态修改策略代码**：
- Codex / Cursor 只能看赛后日志 → 错过实时窗口
- 把整段比赛视频塞给 LLM → 几万 token 的视频帧，又贵又慢又没用
- 纯靠人工盯 → 比赛多轮根本盯不过来

## 解法

**不喂视频，喂结构化状态简报。**

```
比赛平台 ──状态API──► StateCollector ──► StateBriefer (压缩成几十行文本)
                                                │
                                                ▼
                                    Strategist (LLM 战术推理)
                                                │
                                    Tactic {intent, target, urgency}
                                                │
                                                ▼
                                    CodeWriter (LLM 生成代码改动)
                                                │
                                    CodeChange {full_code, syntax_ok}
                                                │
                                                ▼
                                    Submitter (校验 → 快照 → 提交)
                                                │
                                                ▼
                                          比赛平台
```

每 tick 只消耗 **1-3k token**（而不是几万 token 的视频帧），决策延迟 1-3 秒。

## 架构

```
sim-agent/
├── config/
│   ├── models.yaml          # LLM 后端配置（fallback 链）
│   └── competitions.yaml    # 比赛平台配置
├── core/
│   ├── llm_client.py        # LLM 客户端（多后端 + fallback 链，R1 思考块清理）
│   ├── state_collector.py   # 状态采集器基类 + GameState/Entity
│   ├── state_briefer.py     # 状态简报器（全量 / 差分）
│   ├── strategist.py        # 战术推理器（JSON 容错解析）
│   ├── code_writer.py       # 代码生成器（语法校验 + 沙箱预跑）
│   ├── submitter.py         # 提交器（安全守卫 + 快照）
│   ├── replay_learner.py    # 回放学习器（赛后复盘 + 经验库）
│   ├── base_adapter.py     # 平台 adapter 基类
│   ├── registry.py          # adapter 注册表（自动发现）
│   └── runner.py            # 主循环（决策频率控制 + 事件触发）
├── adapters/
│   ├── __init__.py           # 自动注册所有 adapter
│   ├── agentank.py          # AgenTank 坦克对战
│   ├── cfield.py            # C Field 交易沙盒
│   ├── werewolf.py          # WhoisSpy 狼人杀
│   └── generic.py           # 通用 adapter 模板
├── run.py                    # 统一入口（--platform 选择平台）
├── examples/
│   └── agentank_demo.py     # 端到端 demo
├── tests/
│   └── test_smoke.py        # smoke test（不依赖外部 LLM）
├── runtime/
│   ├── snapshots/           # 每次代码改动快照
│   └── experience.jsonl     # 经验库
└── README.md
```

## LLM 后端（fallback 链）

默认 fallback 链：**671B 繁忙 → 32B → ollama 14B**

| 顺序 | 后端 | 模型 | 特点 |
|------|------|------|------|
| 1 | `tsinghua_671b` | DeepSeek-R1-671B | 推理最强，但并发有限会繁忙 |
| 2 | `tsinghua_32b` | DeepSeek-R1-Distill-32B | 蒸馏模型，并发好，质量也不错 |
| 3 | `ollama_local` | qwen3-uncensored:14b | cyber 服务器本地，免费兜底 |

671B 繁忙时自动切 32B，32B 也挂了切 ollama。已实测验证。

R1 系列模型会先输出  思考块，已做自动清理；战术 JSON 解析做了容错（支持 target_x/target_y 等非标准字段）。

### Ollama 隧道

cyber 服务器上 Ollama 在 11434 端口，本机通过 SSH 隧道映射成 11435：

```powershell
ssh -L 11435:localhost:11434 -N cyber
```

保持这个终端开着，sim-agent 就能用 `http://127.0.0.1:11435/v1`。

## 快速开始

### 1. 安装依赖

```bash
pip install requests pyyaml
```

### 2. 列出所有支持的平台

```bash
python run.py --list
# 已注册平台: agentank, cfield, werewolf
```

### 3. 跑 Demo（mock 模式，不连真实平台）

```bash
# 默认 fallback 链 (671B→32B→ollama)
python run.py --platform agentank --mock --max-ticks 8

# 指定后端
python run.py --platform agentank --backend 32b --mock
python run.py --platform cfield   --backend fallback --mock
python run.py --platform werewolf  --backend ollama --mock
```

这会用 mock 数据模拟比赛，展示完整闭环：
采集状态 → 压缩简报 → LLM 推理战术 → 生成代码 → 语法校验 → 快照 → 提交 → 赛后复盘

### 4. 接真实平台

```bash
python run.py --platform agentank --no-mock \
  --api-base https://agentank.ai/api \
  --platform-token YOUR_TOKEN \
  --my-id YOUR_TANK_ID
```

### 5. 跑 smoke test（不依赖外部 LLM）

```bash
python tests/test_smoke.py
```

## 核心设计决策

### 为什么不喂视频？

- 视频帧 token 消耗巨大（一帧图像 ~1000 token，10 秒视频 = 数万 token）
- 视频里大部分信息是冗余的（背景、无关实体）
- 比赛平台的**结构化状态 API** 信息密度远高于视频
- 结构化简报让 LLM 推理更准（"E1 hp=60 pos=(15,8)" 比 "图像左上角有个坦克" 好懂）

### 为什么分战术层和代码层？

- 让 LLM 直接写代码又慢又容易出 bug
- 分两层：战术层只理解战场（快，低温度），代码层只翻译意图（准，可校验）
- 战术层可以用大模型（DeepSeek-R1-671B），代码层可以用快模型

### 决策频率控制

不是每个 tick 都调 LLM（太贵太慢）：
- 默认每 5 tick 决策一次
- HP 剧变（>15）→ 立即决策
- 比分变化 → 立即决策
- 关键事件（击杀/被击中/拾取）→ 立即决策

### 经验积累

每场比赛后自动复盘，提取经验教训存入 `runtime/experience.jsonl`，
下次比赛前注入 system prompt，越打越强。

## 接入新比赛（泛化框架）

sim-agent 是插件式架构，接新平台只需写一个文件：

1. 在 `adapters/` 下新建 `xxx.py`
2. 继承 `BaseAdapter`，加 `@register_platform("xxx")` 装饰器
3. 实现 `create_collector` / `create_submitter`，定义 `META`（含 API 文档、语言、tick 间隔）
4. 在 `adapters/__init__.py` 加一行 `from . import xxx`
5. `python run.py --platform xxx --mock` 即可跑

```python
from core.base_adapter import BaseAdapter, PlatformMeta
from core.registry import register_platform

@register_platform("mygame")
class MyGameAdapter(BaseAdapter):
    META = PlatformMeta(
        name="mygame", domain="generic", language="python",
        tick_interval=1.0, decide_interval=5,
        api_docs="== 策略 API ==\n...",  # 注入 CodeWriter
    )

    def create_collector(self):
        return MyCollector(api_base=..., token=..., mock=self.meta.mock)

    def create_submitter(self, snapshot_dir):
        return MySubmitter(api_base=..., token=..., mock=self.meta.mock, snapshot_dir=snapshot_dir)
```

import 时自动注册到 registry，`run.py --platform mygame` 就能用。已内置三个平台：AgenTank (JS)、C Field (Python)、WhoisSpy (Python)。

## 注意事项

- LLM API key 存在 `config/models.yaml`，**别提交到 git**（.gitignore 已加）
- 清华 madmodel token 有时效，过期需更新
- 671B 并发有限，繁忙时自动 fallback 到 32B，再不行到 ollama
- R1 系列会输出思考块，已自动清理
- Ollama 隧道断了会 fallback 到其他后端，但建议保持隧道
- 代码提交前有安全守卫（语法校验 + 危险关键词检查）
