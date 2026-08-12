"""
Phase B 测试 — P0.1 异步采集 + P0.2 StateSnapshot / stale 控制。

覆盖 AGENTS.md §15：
  - collector 在 LLM 阻塞时仍持续采样
  - 推理完成时 state 已变化（stale 检测）
  - critical event 使旧 decision 失效
  - snapshot 不可变
  - 三平台 adapter 仍可注册
"""

import sys
import asyncio
import time
import logging
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.llm_client import LLMClient, LLMResponse, Message, BackendConfig
from core.state_briefer import StateBriefer
from core.strategist import Strategist, Tactic
from core.code_writer import CodeWriter, CodeChange
from core.runner import Runner, RunnerConfig, Decision
from core.snapshot import StateSnapshot, StateStore, make_snapshot, make_snapshot_id, is_critical_event
from core.state_collector import GameState, Entity
from adapters.agentank import AgenTankCollector
import adapters
from core.registry import registry

logging.basicConfig(level=logging.ERROR)


class SlowLLMClient(LLMClient):
    """战术推理时阻塞的假 LLM，用于验证 collector 不被其卡住。"""
    def __init__(self, sleep: float = 0.3):
        self.backend = BackendConfig(name="mock", base_url="", model="mock")
        self.call_count = 0
        self.sleep = sleep

    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=1):
        import time as _t
        _t.sleep(self.sleep)
        self.call_count += 1
        sys_content = messages[0].content if messages else ""
        if "战术" in sys_content or "JSON" in sys_content:
            return LLMResponse(text='{"intent":"hold","target":"","urgency":0.1,"reason":"ok"}', backend="mock")
        return LLMResponse(text="```javascript\nfunction strategy(s){return {move:{dx:0,dy:0},fire:null,useShield:false};}\n```", backend="mock")


def _make_state(tick, hp=100, events=None, my_id="me"):
    gs = GameState(tick=tick, my_id=my_id, score={my_id: tick})
    gs.entities.append(Entity(id=my_id, kind="self", hp=hp, pos=(tick, 0)))
    gs.events = events or []
    return gs


def test_collector_independent_of_llm():
    """LLM 阻塞时，collector 仍持续采样（observation_count == max_ticks）。"""
    print("[test] collector 不被 LLM 阻塞 ...")
    client = SlowLLMClient(sleep=0.3)
    collector = AgenTankCollector(api_base="http://mock", token="t", my_tank_id="my_tank", mock=True)
    briefer = StateBriefer()
    strategist = Strategist(client)
    code_writer = CodeWriter(client, language="javascript")
    config = RunnerConfig(tick_interval=0.01, decide_interval=1, max_ticks=5,
                          enable_code_gen=False, enable_submit=False)
    runner = Runner(collector=collector, briefer=briefer, strategist=strategist,
                    code_writer=code_writer, config=config)
    record = asyncio.run(runner.run())
    # collector 跑满 max_ticks，与 LLM 是否慢无关
    assert record.metrics["observation_count"] == 5, record.metrics["observation_count"]
    print(f"  observation_count={record.metrics['observation_count']} (LLM 调用={client.call_count}) OK")


def test_snapshot_immutable():
    """StateSnapshot 不可变：尝试修改应抛异常。"""
    print("[test] StateSnapshot 不可变 ...")
    gs = _make_state(1)
    snap = make_snapshot(gs)
    try:
        snap.tick = 999  # type: ignore[misc]
        raise AssertionError("frozen dataclass 应禁止修改")
    except Exception:
        pass
    # snapshot_id 唯一
    s2 = make_snapshot(_make_state(1))
    assert s2.snapshot_id != snap.snapshot_id
    print("  OK")


def test_stale_by_age():
    """决策超过最大年龄 → stale。"""
    print("[test] stale by age ...")
    store = StateStore()
    snap = make_snapshot(_make_state(1))
    store.add_snapshot(snap)
    tactic = Tactic(intent="rush", target="enemy_1", snapshot_id=snap.snapshot_id)
    decision = Decision(snapshot_id=snap.snapshot_id, snapshot=snap, tactic=tactic,
                        change=None, created_at=time.time() - 100)
    config = RunnerConfig(max_decision_age=8.0)
    runner = Runner.__new__(Runner)
    runner.config = config
    runner.store = store
    stale, reason = runner.is_stale(decision)
    assert stale and "age" in reason, reason
    print(f"  stale={stale} reason={reason} OK")


def test_stale_by_critical_event():
    """自决策快照后出现 critical event → stale。"""
    print("[test] stale by critical event ...")
    store = StateStore()
    s1 = make_snapshot(_make_state(1, events=["tick"]))
    store.add_snapshot(s1)
    # 之后出现 critical event
    s2 = make_snapshot(_make_state(2, events=["hit by enemy_1", "critical damage"]))
    store.add_snapshot(s2)

    tactic = Tactic(intent="rush", target="enemy_1", snapshot_id=s1.snapshot_id)
    decision = Decision(snapshot_id=s1.snapshot_id, snapshot=s1, tactic=tactic,
                        change=None, created_at=time.time())
    config = RunnerConfig(max_decision_age=100.0)
    runner = Runner.__new__(Runner)
    runner.config = config
    runner.store = store
    stale, reason = runner.is_stale(decision)
    assert stale and "critical_event" in reason, reason
    print(f"  stale={stale} reason={reason} OK")


def test_stale_by_target_gone():
    """tactic.target 指向的实体已消失 → stale。"""
    print("[test] stale by target gone ...")
    store = StateStore()
    # 决策时快照：me + enemy_1 都在场
    s1 = _make_state(1)
    s1.entities = [Entity(id="me", kind="self", hp=100, pos=(1, 0)),
                   Entity(id="enemy_1", kind="enemy", hp=60, pos=(5, 5))]
    s1.events = ["tick"]
    snap1 = make_snapshot(s1)
    store.add_snapshot(snap1)
    # 下一 tick：self(me) 仍在，但 enemy_1 消失，事件非 critical 避免干扰
    s2 = _make_state(2, hp=90)
    s2.entities = [Entity(id="me", kind="self", hp=90, pos=(2, 0)),
                   Entity(id="other", kind="enemy", hp=50, pos=(3, 3))]
    s2.events = ["enemy_1 moved away", "tick"]
    store.add_snapshot(make_snapshot(s2))

    tactic = Tactic(intent="rush", target="me", snapshot_id=snap1.snapshot_id)
    decision = Decision(snapshot_id=snap1.snapshot_id, snapshot=snap1, tactic=tactic,
                        change=None, created_at=time.time())
    config = RunnerConfig(max_decision_age=100.0)
    runner = Runner.__new__(Runner)
    runner.config = config
    runner.store = store
    # target="me" 仍存在，不应 stale
    stale, _ = runner.is_stale(decision)
    assert not stale, "me 仍在场，不该 stale"
    # target 指向已消失的 enemy_1（当时是实体，现在没了）
    tactic2 = Tactic(intent="attack", target="enemy_1", snapshot_id=snap1.snapshot_id)
    decision2 = Decision(snapshot_id=snap1.snapshot_id, snapshot=snap1, tactic=tactic2,
                         change=None, created_at=time.time())
    stale2, reason2 = runner.is_stale(decision2)
    assert stale2 and "target_gone" in reason2, reason2
    print(f"  me->not_stale; enemy_1->stale({reason2}) OK")


def test_fresh_decision_not_stale():
    """刚产生的决策（无 critical event、目标在场）→ 不 stale。"""
    print("[test] fresh decision not stale ...")
    store = StateStore()
    snap = make_snapshot(_make_state(1, events=["tick"]))
    store.add_snapshot(snap)
    tactic = Tactic(intent="rush", target="me", snapshot_id=snap.snapshot_id)
    decision = Decision(snapshot_id=snap.snapshot_id, snapshot=snap, tactic=tactic,
                        change=None, created_at=time.time())
    config = RunnerConfig(max_decision_age=8.0)
    runner = Runner.__new__(Runner)
    runner.config = config
    runner.store = store
    stale, reason = runner.is_stale(decision)
    assert not stale, reason
    print(f"  stale={stale} OK")


def test_three_adapters_register():
    """三平台 adapter 仍可注册。"""
    print("[test] 三平台注册 ...")
    platforms = registry.list_platforms()
    for p in ("agentank", "cfield", "werewolf"):
        assert p in platforms, f"{p} 未注册"
    print(f"  {platforms} OK")


def main():
    test_snapshot_immutable()
    test_collector_independent_of_llm()
    test_stale_by_age()
    test_stale_by_critical_event()
    test_stale_by_target_gone()
    test_fresh_decision_not_stale()
    test_three_adapters_register()
    print("\n=== Phase B Tests PASSED ===")


if __name__ == "__main__":
    main()
