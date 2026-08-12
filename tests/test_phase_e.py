"""
Phase E 测试 — 双状态表示 + 事件检测（P1.2 / P1.5）。

覆盖：
  SpatialRenderer：
    - 渲染含 MAP 表头
    - 确定性：同一状态渲染结果完全相同（stale 比对 / 测试基础）
    - 实体字符落位正确（self/enemy/resource）
    - 越界实体不崩溃，渲染仍成功
    - flip_y 改变 y 方向落位
  EventDetector：
    - classify 单条事件分类（kill/death/hit/pickup/score/low_hp/critical/unknown）
    - is_critical / critical_events 关键性过滤
    - detect_transitions 结构性检出 击杀/死亡/受击/低血/比分变化
  Runner 集成：
    - 事件检测器已接入主循环，records 带 detected_events，metric 累加并在 record.metrics 暴露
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
from core.snapshot import make_snapshot
from core.state_collector import StateCollector, GameState, Entity
from core.spatial import SpatialRenderer, GridConfig
from core.event_detector import EventDetector, EventCategory
import adapters  # 触发注册


# ───────────── Mock 基础设施 ─────────────

class MockLLMClient(LLMClient):
    def __init__(self):
        self.backend = BackendConfig(name="mock", base_url="", model="mock")
        self.call_count = 0

    def chat(self, messages, *, stream=False, temperature=None, max_tokens=None, retries=1):
        self.call_count += 1
        sys_content = messages[0].content if messages else ""
        if "战术" in sys_content or "JSON" in sys_content:
            return LLMResponse(
                text='{"intent":"rush_star","target":"star@(18,10)","urgency":0.8,"risk":0.3,"reason":"最近星星"}',
                backend="mock",
            )
        return LLMResponse(
            text="```javascript\nfunction strategy(s){ return {move:{dx:0,dy:0},fire:null,useShield:false}; }\n```",
            backend="mock",
        )


class ScriptedCollector(StateCollector):
    """可控采集器：按预设状态序列逐 tick 返回，方便制造明确的事件。"""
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
    return GameState(
        tick=tick, my_id=my_id, score=score or {},
        entities=entities or [], events=events or [], phase=phase,
    )


# ───────────── SpatialRenderer 测试 ─────────────

def test_spatial_header():
    r = SpatialRenderer(GridConfig(width=10, height=6, bounds=(0, 10, 0, 6)))
    out = r.render(gs(3, entities=[Entity(id="me", kind="self", pos=(5, 3))]))
    assert out.startswith("# MAP t=3 10x6"), f"缺少 MAP 表头: {out!r}"
    assert len(out.splitlines()) == 1 + 6, "应有 1 表头 + 6 行网格"


def test_spatial_deterministic():
    st = gs(7, entities=[Entity(id="me", kind="self", pos=(2, 2)),
                         Entity(id="e1", kind="enemy", pos=(8, 4)),
                         Entity(id="s1", kind="resource", pos=(5, 5), extra={"type": "star"})])
    r = SpatialRenderer(GridConfig(width=12, height=8, bounds=(0, 12, 0, 8)))
    assert r.render(st) == r.render(st), "同一状态应渲染出完全相同的栅格"


def test_spatial_entity_chars():
    # 用 agentank 约定：24x14，坐标直接映射（flip_y=False）
    grid = GridConfig(width=24, height=14, bounds=(0, 24, 0, 14),
                      self_char="M", enemy_char="E",
                      resource_chars={"star": "*", "ammo": "+"})
    r = SpatialRenderer(grid)
    st = gs(0, entities=[
        Entity(id="me", kind="self", pos=(10, 5)),
        Entity(id="e1", kind="enemy", pos=(15, 8)),
        Entity(id="s1", kind="resource", pos=(18, 10), extra={"type": "star"}),
        Entity(id="a1", kind="resource", pos=(3, 2), extra={"type": "ammo"}),
    ])
    body = r.render(st).split("\n", 1)[1].splitlines()
    # 用渲染器自己的坐标映射反推期望落位，避免手算缩放/取整误差
    for ent in st.entities:
        gx, gy = r._to_cell(ent.pos[0], ent.pos[1])
        expected = r._char_for(ent.kind, ent.extra)
        assert body[gy][gx] == expected, \
            f"{ent.kind}@{ent.pos} 应落在格子 ({gx},{gy})={expected!r}，实际 {body[gy][gx]!r}"


def test_spatial_out_of_bounds_safe():
    r = SpatialRenderer(GridConfig(width=10, height=10, bounds=(0, 10, 0, 10)))
    st = gs(1, entities=[Entity(id="me", kind="self", pos=(9999, -50))])
    out = r.render(st)  # 不应抛异常
    assert "# MAP" in out
    # 越界实体不覆盖任何格子（仍为空地）
    body = out.split("\n", 1)[1]
    assert all(all(c == "." for c in line) for line in body.splitlines())


def test_spatial_flip_y():
    base = GridConfig(width=10, height=10, bounds=(0, 10, 0, 10), flip_y=False)
    flipped = GridConfig(width=10, height=10, bounds=(0, 10, 0, 10), flip_y=True)
    st = gs(0, entities=[Entity(id="me", kind="self", pos=(5, 1))])
    r0, rf = SpatialRenderer(base), SpatialRenderer(flipped)
    gx0, gy0 = r0._to_cell(5, 1)
    gxf, gyf = rf._to_cell(5, 1)
    body0 = r0.render(st).split("\n", 1)[1].splitlines()
    bodyf = rf.render(st).split("\n", 1)[1].splitlines()
    assert body0[gy0][gx0] == "M"
    assert bodyf[gyf][gx0] == "M"
    assert gyf != gy0, "flip_y 应改变 y 方向的落行"


# ───────────── EventDetector 分类测试 ─────────────

def test_event_classify_categories():
    d = EventDetector()
    cases = {
        "you killed enemy_2": EventCategory.KILL,
        "enemy_1 eliminated": EventCategory.DEATH,
        "self died": EventCategory.DEATH,
        "hit by enemy_1": EventCategory.HIT,
        "damaged 20": EventCategory.HIT,
        "picked up star": EventCategory.PICKUP,
        "pickup ammo": EventCategory.PICKUP,
        "score +5": EventCategory.SCORE,
        "star collected": EventCategory.SCORE,
        "self hp low": EventCategory.LOW_HP,
        "critical hit landed": EventCategory.CRITICAL,
        "match won": EventCategory.SCORE,
        "something random happened": EventCategory.UNKNOWN,
    }
    for raw, cat in cases.items():
        ev = d.classify(raw, tick=1)
        assert ev.category == cat, f"classify({raw!r}) 期望 {cat} 实际 {ev.category}"
        assert ev.tick == 1


def test_event_is_critical():
    assert EventDetector.is_critical("you killed enemy_2") is True
    assert EventDetector.is_critical("hit by enemy_1") is True
    assert EventDetector.is_critical("picked up star") is True  # pickup 在 CRITICAL_KEYWORDS
    assert EventDetector.is_critical("score +5") is True
    assert EventDetector.is_critical("low hp warning") is True
    assert EventDetector.is_critical("moved to (3,4)") is False
    assert EventDetector.is_critical("idle") is False


def test_event_critical_events():
    evs = ["moved east", "hit by enemy", "idle", "killed enemy_2"]
    crit = EventDetector.critical_events(evs)
    assert crit == ["hit by enemy", "killed enemy_2"], f"critical_events 过滤错误: {crit}"


# ───────────── EventDetector.transitions 测试 ─────────────

def test_detect_kill():
    prev = gs(1, entities=[Entity(id="me", kind="self", pos=(1, 1)),
                           Entity(id="e1", kind="enemy", pos=(5, 5))])
    cur = gs(2, entities=[Entity(id="me", kind="self", pos=(2, 2))])  # e1 消失
    evs = EventDetector().detect_transitions(prev, cur)
    kills = [e for e in evs if e.category == EventCategory.KILL]
    assert len(kills) == 1, f"应检出 1 个击杀: {evs}"
    assert kills[0].critical is True
    assert kills[0].target == "e1"


def test_detect_death_self():
    prev = gs(1, entities=[Entity(id="me", kind="self", pos=(1, 1))])
    cur = gs(2, entities=[])  # 自己消失
    evs = EventDetector().detect_transitions(prev, cur)
    deaths = [e for e in evs if e.category == EventCategory.DEATH]
    assert len(deaths) == 1 and deaths[0].target == "me" and deaths[0].critical


def test_detect_hit():
    prev = gs(1, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=100),
                           Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)])
    cur = gs(2, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=70),  # 掉 30
                          Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)])
    evs = EventDetector().detect_transitions(prev, cur)
    hits = [e for e in evs if e.category == EventCategory.HIT]
    # me 掉血 30 → HIT 且 critical；e1 掉血 0 → 不算
    me_hits = [e for e in hits if e.target == "me"]
    assert len(me_hits) == 1 and me_hits[0].critical is True


def test_detect_no_hit_on_small_drop():
    prev = gs(1, entities=[Entity(id="me", kind="self", hp=100)])
    cur = gs(2, entities=[Entity(id="me", kind="self", hp=99.5)])  # 掉 0.5，不触发
    evs = EventDetector().detect_transitions(prev, cur)
    assert not any(e.category == EventCategory.HIT for e in evs)


def test_detect_low_hp():
    prev = gs(1, entities=[Entity(id="me", kind="self", hp=30)])
    cur = gs(2, entities=[Entity(id="me", kind="self", hp=15)])  # <=20
    evs = EventDetector().detect_transitions(prev, cur)
    low = [e for e in evs if e.category == EventCategory.LOW_HP]
    assert len(low) == 1 and low[0].critical is True


def test_detect_score_change():
    prev = gs(1, score={"me": 10, "e1": 5})
    cur = gs(2, score={"me": 15, "e1": 5})
    evs = EventDetector().detect_transitions(prev, cur)
    sc = [e for e in evs if e.category == EventCategory.SCORE]
    assert len(sc) == 1 and sc[0].critical is False
    assert sc[0].raw == "me 10->15"


# ───────────── Runner 集成：事件检测器已接入 ─────────────

def test_runner_wires_event_detector():
    # 脚本化状态：tick0→tick1 自己掉血 30 + 比分变化；tick1→tick2 敌人消失(击杀)
    states = [
        gs(0, entities=[Entity(id="me", kind="self", pos=(1, 1), hp=100),
                        Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)],
           score={"me": 0, "e1": 0}),
        gs(1, entities=[Entity(id="me", kind="self", pos=(2, 2), hp=70),
                        Entity(id="e1", kind="enemy", pos=(5, 5), hp=80)],
           score={"me": 5, "e1": 0}),
        gs(2, entities=[Entity(id="me", kind="self", pos=(3, 3), hp=70)],  # e1 消失 = 击杀
           score={"me": 5, "e1": 0}),
    ]
    collector = ScriptedCollector(states)
    client = MockLLMClient()
    briefer = StateBriefer(max_events=5, spatial_renderer=None)
    strategist = Strategist(client, domain="generic")
    code_writer = CodeWriter(client, language="javascript")
    learner = ReplayLearner(client, experience_db=ROOT / "runtime" / "test_e_exp.jsonl")

    config = RunnerConfig(tick_interval=0.01, decide_interval=1, max_ticks=3,
                          enable_code_gen=False, enable_submit=False)
    runner = Runner(collector=collector, briefer=briefer, strategist=strategist,
                    code_writer=code_writer, learner=learner, config=config)
    # 显式注入一个能验证调用的检测器
    seen = {"transitions_called": 0}
    real_detect = runner.event_detector.detect_transitions

    def spy(prev, cur):
        seen["transitions_called"] += 1
        return real_detect(prev, cur)

    runner.event_detector.detect_transitions = spy

    record = asyncio.run(runner.run())

    # 1) 检测器确实被主循环调用（除第一个 tick 外每次都调）
    assert seen["transitions_called"] >= 2, f"detect_transitions 应被调用>=2次: {seen}"

    # 2) 每个记录都带了 detected_events 列表
    for rec in record.timeline:
        assert "detected_events" in rec and isinstance(rec["detected_events"], list)

    # 3) 指标累加并在 record.metrics 暴露
    assert runner.metrics["detected_event_count"] > 0, "应检出到结构性事件"
    assert record.metrics["detected_event_count"] == runner.metrics["detected_event_count"]

    # 4) 应至少包含一次击杀（tick2 敌人消失）
    all_evs = [e for rec in record.timeline for e in rec["detected_events"]]
    cats = {e["category"] for e in all_evs}
    assert "kill" in cats, f"应检出 kill: 实际 {cats}"


def main():
    tests = [
        test_spatial_header, test_spatial_deterministic, test_spatial_entity_chars,
        test_spatial_out_of_bounds_safe, test_spatial_flip_y,
        test_event_classify_categories, test_event_is_critical, test_event_critical_events,
        test_detect_kill, test_detect_death_self, test_detect_hit,
        test_detect_no_hit_on_small_drop, test_detect_low_hp, test_detect_score_change,
        test_runner_wires_event_detector,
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
    print(f"\n=== Phase E 测试: {len(tests)-failed}/{len(tests)} 通过 ===")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
