"""
不可变状态快照 + 状态仓库 — P0.1 / P0.2 的核心数据结构。

设计要点（遵循 AGENTS.md）：
  - StateSnapshot 是 frozen dataclass，一旦创建不可变。
  - 每个快照有唯一 snapshot_id，所有决策/代码/提交都绑定它。
  - StateStore 保存 latest 快照 + 环形历史 + 事件日志，
    供 decision loop 做 stale 判定、EventDetector(后续) 消费。
  - 不引入重型消息队列；asyncio 单线程下无需加锁。
"""

from __future__ import annotations

import time
import uuid
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Iterable

from .state_collector import GameState

logger = logging.getLogger(__name__)


# critical event 关键词（P0.2 先用，Phase E 由 EventDetector 接管）
CRITICAL_EVENT_KEYWORDS = (
    "kill", "death", "hit", "damaged", "attacked", "pickup",
    "critical", "eliminated", "score", "star", "lose", "win",
)


def is_critical_event(event: str) -> bool:
    """判断事件是否关键（用于 stale / replan 触发）。

    统一委托给 EventDetector.is_critical，避免与 AGENTS.md 的关键字集合出现两份。
    """
    from .event_detector import EventDetector
    return EventDetector.is_critical(event)


def make_snapshot_id(tick: int) -> str:
    """生成唯一快照 id。"""
    return f"snap-{tick:06d}-{uuid.uuid4().hex[:8]}"


@dataclass(frozen=True)
class StateSnapshot:
    """不可变状态快照。

    一旦创建不能修改；决策、代码改动、提交都引用这个 snapshot_id。
    """

    snapshot_id: str
    tick: int
    timestamp: float
    state: GameState
    recent_events: tuple = field(default_factory=tuple)

    def to_summary(self) -> dict:
        me = self.state.my_entity()
        return {
            "snapshot_id": self.snapshot_id,
            "tick": self.tick,
            "timestamp": self.timestamp,
            "my_id": self.state.my_id,
            "my_hp": me.hp if me else None,
            "my_pos": list(me.pos) if me else None,
            "entities": [
                {"id": e.id, "kind": e.kind, "hp": e.hp,
                 "pos": list(e.pos), "extra": e.extra}
                for e in self.state.entities
            ],
            "score": dict(self.state.score),
            "recent_events": list(self.recent_events),
        }


class StateStore:
    """状态仓库：latest 快照 + 环形历史 + 事件日志。

    单线程 asyncio 下无需加锁。
    """

    def __init__(self, history_size: int = 500):
        self._latest: StateSnapshot | None = None
        self._history: deque[StateSnapshot] = deque(maxlen=history_size)
        # 事件日志：(tick, event)
        self._events: deque[tuple[int, str]] = deque(maxlen=history_size * 5)

    @property
    def latest(self) -> StateSnapshot | None:
        return self._latest

    def add_snapshot(self, snap: StateSnapshot) -> None:
        self._latest = snap
        self._history.append(snap)
        for e in snap.recent_events:
            self._events.append((snap.tick, e))

    def prev_snapshot(self, snap: StateSnapshot) -> StateSnapshot | None:
        """返回给定快照在历史上的前一个快照。"""
        for i, s in enumerate(self._history):
            if s.snapshot_id == snap.snapshot_id:
                return self._history[i - 1] if i > 0 else None
        return None

    def events_since(self, snapshot_id: str) -> list[str]:
        """返回在指定快照之后发生的所有事件。

        用于 stale 判定：如果自某决策产生后又出现了 critical event，
        该决策应被丢弃。
        """
        idx = None
        for i, s in enumerate(self._history):
            if s.snapshot_id == snapshot_id:
                idx = i
                break
        if idx is None:
            # 未知快照（可能已被环形缓冲挤出），保守返回全部事件
            return [e for _, e in self._events]
        later: list[str] = []
        for s in list(self._history)[idx + 1:]:
            later.extend(s.recent_events)
        return later

    def history(self, n: int | None = None) -> list[StateSnapshot]:
        h = list(self._history)
        return h[-n:] if n else h


def make_snapshot(state: GameState, max_events: int = 5) -> StateSnapshot:
    """从 GameState 生成一个不可变快照。"""
    recent = tuple(state.events[-max_events:]) if state.events else ()
    return StateSnapshot(
        snapshot_id=make_snapshot_id(state.tick),
        tick=state.tick,
        timestamp=state.timestamp or time.time(),
        state=state,
        recent_events=recent,
    )
