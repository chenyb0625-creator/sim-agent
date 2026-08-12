"""
对手建模（Phase F / P1.6）— 轻量行为统计，给 LLM 提供"对手情报"。

为什么需要它：
  双状态表示（Phase E）解决了"空间布局"直觉，但仍缺"对手是谁、多凶、在哪"
  这类情报。OpponentModel 跨 tick 累积每个实体的基础行为统计：
    - 位置序列 → 平均速度（机动性）
    - 战斗事件卷入次数（hit/attack/fire/kill 的文本出现）→ 攻击性
    - 低血量 tick 数 → 是否快死了（可收割）
    - 存活/死亡（靠状态 diff，比事件文本可靠）
  这些信息压缩成 OPP 段塞进 StateBriefer，让决策有"敌情"依据。

设计原则：
  - 纯统计、无 LLM、毫秒级。
  - 只用 GameState 已有字段（entities/events），不依赖平台私有协议。
  - 维度可后续扩充（瞄准频率、走位模式等），这里只做 baseline。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state_collector import GameState

from .event_detector import EventDetector, EventCategory

# 位置/血量样本上限，避免长局无限增长
_MAX_SAMPLES = 200


@dataclass
class EntityProfile:
    """单个实体的行为档案。"""
    entity_id: str
    kind: str = "unit"
    first_seen_tick: int = 0
    last_seen_tick: int = 0
    positions: list = field(default_factory=list)        # [(tick, x, y), ...]
    hp_samples: list = field(default_factory=list)       # [(tick, hp), ...]
    combat_events: int = 0        # 卷入战斗的事件数（hit/attack/fire/kill 文本出现）
    kills: int = 0
    deaths: int = 0
    low_hp_ticks: int = 0
    alive: bool = True

    def last_pos(self):
        return self.positions[-1][1:] if self.positions else None

    def avg_speed(self) -> float:
        """每 tick 平均位移（世界坐标单位/tick）。"""
        if len(self.positions) < 2:
            return 0.0
        total, n = 0.0, 0
        for i in range(1, len(self.positions)):
            _, x0, y0 = self.positions[i - 1]
            _, x1, y1 = self.positions[i]
            total += ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
            n += 1
        return total / max(1, n)

    def aggression_score(self) -> float:
        """攻击性综合分：战斗卷入为主，机动性为辅（归一化到可读区间）。"""
        return round(self.combat_events * 1.0 + self.avg_speed() * 0.2, 3)

    def to_dict(self) -> dict:
        return {
            "id": self.entity_id,
            "kind": self.kind,
            "alive": self.alive,
            "avg_speed": round(self.avg_speed(), 2),
            "combat_events": self.combat_events,
            "kills": self.kills,
            "deaths": self.deaths,
            "low_hp_ticks": self.low_hp_ticks,
            "aggression": self.aggression_score(),
            "last_pos": list(self.last_pos()) if self.last_pos() else None,
        }


class OpponentModel:
    """跨 tick 的对手行为模型。"""

    def __init__(self):
        self.profiles: dict[str, EntityProfile] = {}
        self._detector = EventDetector()

    def observe(self, prev: "GameState | None", cur: "GameState") -> None:
        """用前后两帧状态更新模型（prev 为 None 时只做增量登记）。"""
        my_id = cur.my_id

        # 1) 当前在场实体：更新位置/血量/低血计数
        for e in cur.entities:
            p = self.profiles.get(e.id)
            if p is None:
                p = EntityProfile(entity_id=e.id, kind=e.kind, first_seen_tick=cur.tick)
                self.profiles[e.id] = p
            p.kind = e.kind
            p.last_seen_tick = cur.tick
            p.alive = True
            p.positions.append((cur.tick, e.pos[0], e.pos[1]))
            p.hp_samples.append((cur.tick, e.hp))
            if len(p.positions) > _MAX_SAMPLES:
                p.positions.pop(0)
            if len(p.hp_samples) > _MAX_SAMPLES:
                p.hp_samples.pop(0)
            if e.hp <= 20.0:
                p.low_hp_ticks += 1

        # 2) 战斗卷入：扫描原始事件文本，按实体 id 命中计数（忽略自己）
        for raw in cur.events:
            cat = self._detector.classify(raw, cur.tick).category
            if cat in (EventCategory.HIT, EventCategory.KILL, EventCategory.CRITICAL):
                for eid, p in self.profiles.items():
                    if eid != my_id and eid in raw:
                        p.combat_events += 1

        # 3) 死亡检测：靠状态 diff（比事件文本可靠）。
        #    上一帧在场、这一帧消失的实体 → 记为死亡。
        if prev is not None:
            cur_ids = {e.id for e in cur.entities}
            for pe in prev.entities:
                if pe.id not in cur_ids:
                    p = self.profiles.get(pe.id)
                    if p is not None:
                        p.alive = False
                        p.deaths += 1

    def summary(self, only_enemies: bool = True) -> list[dict]:
        """返回按攻击性降序的档案列表（默认只看敌人）。"""
        profs = [p for p in self.profiles.values()
                 if (not only_enemies) or p.kind == "enemy"]
        return [p.to_dict() for p in
                sorted(profs, key=lambda p: p.aggression_score(), reverse=True)]

    def most_aggressive(self, kind: str = "enemy") -> "EntityProfile | None":
        cands = [p for p in self.profiles.values() if p.kind == kind and p.alive]
        return max(cands, key=lambda p: p.aggression_score(), default=None)

    def nearest_low_hp(self, kind: str = "enemy") -> "EntityProfile | None":
        """返回当前存活、低血 tick>0 的敌人中平均血量最低的（可收割目标）。"""
        cands = [p for p in self.profiles.values()
                 if p.kind == kind and p.alive and p.low_hp_ticks > 0]
        if not cands:
            return None
        # 用最近一次 hp 样本比较
        def last_hp(p):
            return p.hp_samples[-1][1] if p.hp_samples else 100.0
        return min(cands, key=last_hp)
