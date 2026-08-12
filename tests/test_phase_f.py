"""
Phase F 测试 — 对手建模（P1.6）。

覆盖：
  EntityProfile：
    - avg_speed 由位置序列正确计算
    - aggression_score 随战斗卷入升高
  OpponentModel：
    - observe 累积位置/血量
    - observe 通过状态 diff 检测死亡
    - 原始事件文本命中实体 id → 战斗卷入计数
    - summary 按攻击性降序、只返回敌人
    - most_aggressive / nearest_low_hp 辅助
  Runner 集成：
    - 对手模型接入主循环，brief 含 OPP 段，opponent_entities 指标暴露
"""

import sys
import asyncio
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.llm_client import LLMClient, LLMResponse, BackendConfig
from core.state_briefer import StateBriefer
from core.strategist import Strategist
from core.code_writer import CodeWriter
from core.runner import Runner, RunnerConfig
from core.replay_learner import ReplayLearner
from core.opponent_model import OpponentModel, EntityProfile
from core.state_collector import StateCollector, GameState, Entity
import adapters


class MockLLMClient(LLMClient):
    def __init__(self):
        self.backend = BackendConfig(name="mock", base_url="", model="mock")

    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=1):
        return LLMResponse(
            text='{"intent":"engage","target":"e1","urgency":0.7,"risk":0.4,"reason":"test"}',
            backend="mock",
        )


class ScriptedCollector(StateCollector):
    def __init__(self, states):
        super().__init__("scripted")
        self._states = states
        self._i = 0

    def fetch_raw_state(self):
        return {}

    def parse_state(self, raw):
        st = self._states[min(self._i, len(self._states) - 1)]
        self._i += 1
        return st

    def collect(self):
        return self.parse_state({})


def gs(tick, my_id="me", score=None, entities=None, events=None, phase="running"):
    return GameState(tick=tick, my_id=my_id, score=score or {},
                     entities=entities or [], events=events or [], phase=phase)


# ───────────── EntityProfile 单元测试 ─────────────

def test_profile_avg_speed():
    p = EntityProfile(entity_id="e1", kind="enemy")
    # 每 tick 向右移动 3 单位
    p.positions = [(0, 0.0, 0.0), (1, 3.0, 0.0), (2, 6.0, 0.0)]
    assert abs(p.avg_speed() - 3.0) < 1e-6, f"avg_speed 期望 3.0 实际 {p.avg_speed()}"


def test_profile_aggression_rises_with_combat():
    a = EntityProfile(entity_id="aggr", kind="enemy", combat_events=5)
    a.positions = [(0, 0.0, 0.0), (1, 1.0, 0.0)]
    b = EntityProfile(entity_id="calm", kind="enemy", combat_events=0)
    b.positions = [(0, 0.0, 0.0), (1, 1.0, 0.0)]
    assert a.aggression_score() > b.aggression_score()


# ───────────── OpponentModel 单元测试 ─────────────

def test_observe_accumulates_and_detects_death():
    m = OpponentModel()
    s0 = gs(0, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=100),
                         Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)],
           events=["start"])
    s1 = gs(1, entities=[Entity(id="me", kind="self", pos=(2, 2), hp=100),
                         Entity(id="e1", kind="enemy", pos=(6, 5), hp=80)],
           events=["move"])
    s2 = gs(2, entities=[Entity(id="me", kind="self", pos=(3, 3), hp=100)],  # e1 消失
           events=["you killed e1"])
    m.observe(None, s0)
    m.observe(s0, s1)
    m.observe(s1, s2)

    assert "e1" in m.profiles
    e1 = m.profiles["e1"]
    assert e1.alive is False, "e1 应被判定为死亡"
    assert e1.deaths == 1
    assert e1.combat_events >= 1, "events 含 'you killed e1' 应给 e1 记一次战斗卷入"
    # e1 移动了 (5,5)->(6,5)，avg_speed>0
    assert e1.avg_speed() > 0


def test_observe_combat_event_counting():
    m = OpponentModel()
    s0 = gs(0, entities=[Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)],
           events=["start"])
    s1 = gs(1, entities=[Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)],
           events=["hit by e1", "e1 attacked me"])
    m.observe(None, s0)
    m.observe(s0, s1)
    assert m.profiles["e1"].combat_events == 2, \
        f"e1 应被记 2 次战斗卷入，实际 {m.profiles['e1'].combat_events}"


def test_summary_sorted_by_aggression_and_enemies_only():
    m = OpponentModel()
    s0 = gs(0, entities=[
        Entity(id="me", kind="self", pos=(1, 1), hp=100),
        Entity(id="e1", kind="enemy", pos=(5, 5), hp=80),
        Entity(id="e2", kind="enemy", pos=(8, 8), hp=80),
        Entity(id="a1", kind="ally", pos=(2, 2), hp=100),
    ], events=[])
    s1 = gs(1, entities=[
        Entity(id="me", kind="self", pos=(1, 1), hp=100),
        Entity(id="e1", kind="enemy", pos=(5, 5), hp=80),   # 卷入战斗
        Entity(id="e2", kind="enemy", pos=(8, 8), hp=80),   # 无战斗
        Entity(id="a1", kind="ally", pos=(2, 2), hp=100),
    ], events=["hit by e1"])
    m.observe(None, s0)
    m.observe(s0, s1)
    summ = m.summary(only_enemies=True)
    ids = [o["id"] for o in summ]
    assert "a1" not in ids, "ally 不应出现在敌人摘要"
    assert ids[0] == "e1", f"攻击性最高的敌人应排第一，实际 {ids}"


def test_helpers():
    m = OpponentModel()
    s0 = gs(0, entities=[
        Entity(id="me", kind="self", pos=(1, 1), hp=100),
        Entity(id="e1", kind="enemy", pos=(5, 5), hp=10),  # 低血
        Entity(id="e2", kind="enemy", pos=(8, 8), hp=90),
    ], events=["hit by e1"])
    s1 = gs(1, entities=[
        Entity(id="me", kind="self", pos=(1, 1), hp=100),
        Entity(id="e1", kind="enemy", pos=(5, 5), hp=10),
        Entity(id="e2", kind="enemy", pos=(8, 8), hp=90),
    ], events=["hit by e1"])
    m.observe(None, s0)
    m.observe(s0, s1)
    assert m.most_aggressive(kind="enemy").entity_id == "e1"
    assert m.nearest_low_hp(kind="enemy").entity_id == "e1"


# ───────────── Runner 集成 ─────────────

def test_runner_wires_opponent_model():
    states = [
        gs(0, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=100),
                        Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)],
           score={"me": 0, "e1": 0}, events=["start"]),
        gs(1, entities=[Entity(id="me", kind="self", pos=(2, 2), hp=90),
                        Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)],
           score={"me": 0, "e1": 0}, events=["hit by e1"]),
        gs(2, entities=[Entity(id="me", kind="self", pos=(3, 3), hp=90)],  # e1 阵亡
           score={"me": 5, "e1": 0}, events=["you killed e1"]),
    ]
    collector = ScriptedCollector(states)
    client = MockLLMClient()
    opponent_model = OpponentModel()
    briefer = StateBriefer(max_events=5, spatial_renderer=None, opponent_model=opponent_model)
    strategist = Strategist(client, domain="generic")
    code_writer = CodeWriter(client, language="javascript")
    learner = ReplayLearner(client, experience_db=ROOT / "runtime" / "test_f_exp.jsonl")

    config = RunnerConfig(tick_interval=0.01, decide_interval=1, max_ticks=3,
                          enable_code_gen=False, enable_submit=False)
    runner = Runner(collector=collector, briefer=briefer, strategist=strategist,
                    code_writer=code_writer, learner=learner, config=config,
                    opponent_model=opponent_model)

    record = asyncio.run(runner.run())

    # 1) 对手实体被建模
    assert runner.metrics["opponent_entities"] >= 2, \
        f"至少 me+e1 两个实体，实际 {runner.metrics['opponent_entities']}"
    assert record.metrics["opponent_entities"] == runner.metrics["opponent_entities"]

    # 2) 后续 tick 的 brief 含 OPP 段且出现 e1
    opp_briefs = [r["brief"] for r in record.timeline if "OPP" in r["brief"]]
    assert opp_briefs, "至少有一条 brief 应含 OPP 段"
    assert any("e1" in b for b in opp_briefs), "OPP 段应出现敌人 e1"

    # 3) OPP 段格式含 aggr/spd 字段
    assert "aggr=" in opp_briefs[-1] and "spd=" in opp_briefs[-1]


def main():
    tests = [
        test_profile_avg_speed, test_profile_aggression_rises_with_combat,
        test_observe_accumulates_and_detects_death,
        test_observe_combat_event_counting,
        test_summary_sorted_by_aggression_and_enemies_only,
        test_helpers,
        test_runner_wires_opponent_model,
    ]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"[PASS] {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"[FAIL] {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"[ERR ] {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n=== Phase F 测试: {len(tests)-failed}/{len(tests)} 通过 ===")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
