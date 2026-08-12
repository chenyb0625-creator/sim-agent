"""
事件检测器（Phase E / P1.5）— 把"原始事件字符串"升级为结构化事件。

背景：
  AGENTS.md 要求"关键事件触发重规划"。原来只用关键字匹配
  `is_critical_event(raw)` 判断要不要重规划，粗糙且拿不到结构化信息
  （谁杀了谁、扣了多少血、捡了什么）。

本模块提供：
  - EventCategory：事件类别枚举（kill/death/hit/pickup/score/low_hp/critical/unknown）
  - GameEvent：结构化事件（类别 + 原文 + actor/target + 是否关键 + tick）
  - EventDetector.classify(raw)：把一行原始事件文本分类成 GameEvent
  - EventDetector.detect_transitions(prev, cur)：对比前后两个 GameState，
    结构性地检出 击杀/死亡/受击/拾取/比分变化/低血量（不依赖平台是否给事件文本）
  - EventDetector.is_critical(raw)：作为"关键事件"判定的统一入口（取代 snapshot.is_critical_event）

设计要点：
  - 双来源：既有"平台给的事件文本"分类，也有"前后状态 diff"推断，互补。
  - 关键性（critical）决定是否触发重规划；kill/death/hit/low_hp/critical 视为关键。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state_collector import GameState

# 与 AGENTS.md / snapshot.is_critical_event 保持一致的"关键事件"关键字
# 注意：平台原始事件可能是 "hp low" / "low hp" 这种自然语言写法，
# 而不只是连写的 "low_hp"，所以两者都纳入关键集合。
CRITICAL_KEYWORDS = (
    "kill", "death", "hit", "damaged", "attacked", "pickup",
    "critical", "eliminated", "score", "star", "lose", "win",
    "low_hp", "hp low", "low hp", "won",
)


class EventCategory(str, Enum):
    KILL = "kill"
    DEATH = "death"
    HIT = "hit"
    PICKUP = "pickup"
    SCORE = "score"
    LOW_HP = "low_hp"
    CRITICAL = "critical"
    UNKNOWN = "unknown"


# 命中这些类别的事件视为"关键"，应触发重规划
CRITICAL_CATEGORIES = {
    EventCategory.KILL,
    EventCategory.DEATH,
    EventCategory.HIT,
    EventCategory.LOW_HP,
    EventCategory.CRITICAL,
}

# 关键字 -> 类别（用于 classify 单行原始事件）
# 顺序即优先级：更严重的类别放在前面（classify 命中首个即返回）。
# 例如 "critical hit landed" 应判为 CRITICAL 而非 HIT，故 critical 先于 hit。
_KEYWORD_MAP = {
    "critical": EventCategory.CRITICAL,
    "kill": EventCategory.KILL,
    "eliminated": EventCategory.DEATH,
    "death": EventCategory.DEATH,
    "die": EventCategory.DEATH,
    "dead": EventCategory.DEATH,
    "hit": EventCategory.HIT,
    "damaged": EventCategory.HIT,
    "attack": EventCategory.HIT,
    "pickup": EventCategory.PICKUP,
    "picked": EventCategory.PICKUP,
    "score": EventCategory.SCORE,
    "star": EventCategory.SCORE,
    "low_hp": EventCategory.LOW_HP,
    "hp low": EventCategory.LOW_HP,
    "low hp": EventCategory.LOW_HP,
    "lose": EventCategory.SCORE,
    "win": EventCategory.SCORE,
    "won": EventCategory.SCORE,
}


@dataclass
class GameEvent:
    """一个结构化事件。"""
    category: EventCategory
    raw: str
    actor: str = ""
    target: str = ""
    critical: bool = False
    tick: int = 0

    def to_dict(self) -> dict:
        return {
            "category": self.category.value,
            "raw": self.raw,
            "actor": self.actor,
            "target": self.target,
            "critical": self.critical,
            "tick": self.tick,
        }


class EventDetector:
    """事件检测器。"""

    def classify(self, raw: str, tick: int = 0) -> GameEvent:
        """把一行原始事件文本分类为结构化 GameEvent。"""
        e = (raw or "").lower()
        cat = EventCategory.UNKNOWN
        for kw, c in _KEYWORD_MAP.items():
            if kw in e:
                cat = c
                break
        critical = cat in CRITICAL_CATEGORIES
        return GameEvent(category=cat, raw=raw, critical=critical, tick=tick)

    def detect_transitions(self, prev: "GameState", cur: "GameState") -> list[GameEvent]:
        """对比前后两个 GameState，结构性地检出事件。

        能检出平台可能没主动报的事件：
          - 实体消失 → 击杀(敌人) / 死亡(自己或友军)
          - HP 下降 → 受击
          - 自身 HP 过低 → 低血量
          - 分数变化 → 比分变化
        """
        events: list[GameEvent] = []
        prev_ids = {e.id: e for e in prev.entities}
        cur_ids = {e.id: e for e in cur.entities}
        my_id = cur.my_id

        # 1) 实体消失
        for eid, pe in prev_ids.items():
            if eid in cur_ids:
                continue
            if eid == my_id or pe.kind == "self":
                events.append(GameEvent(EventCategory.DEATH, raw="self destroyed",
                                         target=eid, critical=True, tick=cur.tick))
            elif pe.kind == "enemy":
                events.append(GameEvent(EventCategory.KILL, raw=f"{eid} eliminated",
                                         actor=my_id, target=eid, critical=True, tick=cur.tick))
            else:
                events.append(GameEvent(EventCategory.DEATH, raw=f"{eid} disappeared",
                                         target=eid, critical=True, tick=cur.tick))

        # 2) HP 下降 → 受击
        for eid, ce in cur_ids.items():
            pe = prev_ids.get(eid)
            if pe is not None and (pe.hp - ce.hp) > 1.0:
                critical = (eid == my_id)
                events.append(GameEvent(
                    EventCategory.HIT,
                    raw=f"{eid} hp {pe.hp:.0f}->{ce.hp:.0f}",
                    target=eid, critical=critical, tick=cur.tick,
                ))

        # 3) 自身低血量
        me = cur.my_entity()
        if me is not None and me.hp <= 20.0:
            events.append(GameEvent(EventCategory.LOW_HP, raw=f"self hp low {me.hp:.0f}",
                                     critical=True, tick=cur.tick))

        # 4) 分数变化
        for k, v in cur.score.items():
            old = prev.score.get(k, v)
            if old != v:
                events.append(GameEvent(EventCategory.SCORE, raw=f"{k} {old}->{v}",
                                         critical=False, tick=cur.tick))

        return events

    @staticmethod
    def is_critical(raw: str) -> bool:
        """统一的关键事件判定入口（取代 snapshot.is_critical_event）。

        与 AGENTS.md 的关键字集合保持一致，保证行为可预期。
        """
        e = (raw or "").lower()
        return any(kw in e for kw in CRITICAL_KEYWORDS)

    @staticmethod
    def critical_events(events: list[str]) -> list[str]:
        """返回给定事件列表中关键的那部分。"""
        return [e for e in events if EventDetector.is_critical(e)]
