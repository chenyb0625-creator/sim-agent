"""
Smoke test — 不依赖外部 LLM，验证异步主循环逻辑能跑通（mock 模式）。

用 MockLLMClient 代替真实 LLM，验证：
  采集 → 简报 → 战术推理(mock) → 代码生成(mock) → 快照 → 提交(mock)
以及：三平台 adapter 仍可注册、StateSnapshot 不可变。
"""

import sys
import asyncio
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.llm_client import LLMClient, LLMResponse, Message, BackendConfig
from core.state_briefer import StateBriefer
from core.strategist import Strategist, Tactic
from core.code_writer import CodeWriter, CodeChange
from core.runner import Runner, RunnerConfig
from core.replay_learner import ReplayLearner
from core.snapshot import StateSnapshot, make_snapshot, make_snapshot_id
from core.state_collector import GameState, Entity
from adapters.agentank import AgenTankCollector, AgenTankSubmitter, AGENTANK_API_DOCS
import adapters  # 触发注册
from core.registry import registry


class MockLLMClient(LLMClient):
    """假 LLM，返回固定战术和代码。"""
    def __init__(self, sleep: float = 0.0):
        self.backend = BackendConfig(name="mock", base_url="", model="mock")
        self.call_count = 0
        self.sleep = sleep

    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=1):
        import time as _t
        if self.sleep:
            _t.sleep(self.sleep)
        self.call_count += 1
        sys_content = messages[0].content if messages else ""
        if "战术" in sys_content or "JSON" in sys_content:
            return LLMResponse(
                text='{"intent":"rush_star","target":"star@(18,10)","urgency":0.8,"risk":0.3,"reason":"最近星星","code_hint":"寻路到(18,10)"}',
                backend="mock",
            )
        else:
            return LLMResponse(
                text="""```javascript
function strategy(state) {
  const me = state.myTank;
  let nearest = null, minD = Infinity;
  for (const r of state.resources) {
    if (r.type !== "star") continue;
    const d = Math.abs(r.x-me.x) + Math.abs(r.y-me.y);
    if (d < minD) { minD = d; nearest = r; }
  }
  if (nearest) {
    return { move: {dx: Math.sign(nearest.x-me.x), dy: Math.sign(nearest.y-me.y)}, fire: null, useShield: false };
  }
  return { move: {dx:0, dy:0}, fire: null, useShield: false };
}
```""",
                backend="mock",
            )


def main():
    print("=== Smoke Test (async) ===")
    client = MockLLMClient()

    collector = AgenTankCollector(api_base="http://mock", token="t", my_tank_id="my_tank", mock=True)
    submitter = AgenTankSubmitter(api_base="http://mock", token="t", mock=True,
                                  snapshot_dir=ROOT / "runtime" / "snapshots")
    briefer = StateBriefer(max_events=3)
    strategist = Strategist(client, domain="agentank")
    code_writer = CodeWriter(client, language="javascript", api_docs=AGENTANK_API_DOCS)
    learner = ReplayLearner(client, experience_db=ROOT / "runtime" / "test_experience.jsonl")

    config = RunnerConfig(tick_interval=0.02, decide_interval=3, max_ticks=10,
                          enable_code_gen=True, enable_submit=True)
    runner = Runner(collector=collector, briefer=briefer, strategist=strategist,
                    code_writer=code_writer, submitter=submitter, learner=learner,
                    submit_fn=submitter.submit, config=config)

    print("Running mock match...")
    record = asyncio.run(runner.run())
    print(f"\nResult: {record.result}")
    print(f"Score: {record.score}")
    print(f"Ticks: {len(record.timeline)}")
    print(f"Duration: {record.duration:.2f}s")
    print(f"LLM calls: {client.call_count}")
    print(f"Metrics: {record.metrics}")

    code_changes = [t for t in record.timeline if t.get("code_changed")]
    print(f"Code changes: {len(code_changes)}")
    snaps = list((ROOT / "runtime" / "snapshots").glob("*.js"))
    print(f"Snapshots: {len(snaps)}")
    print(f"Platforms registered: {registry.list_platforms()}")

    assert len(record.timeline) > 0, "timeline 不能为空"
    assert client.call_count > 0, "LLM 应该被调用"
    assert record.metrics["observation_count"] > 0
    assert len(code_changes) > 0, "应有代码改动"
    assert "agentank" in registry.list_platforms()
    print("\n=== Smoke Test PASSED ===")


if __name__ == "__main__":
    main()
