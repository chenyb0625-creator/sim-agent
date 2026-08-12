"""
状态采集器基类 — 抽象"从比赛平台拿状态"这件事。

每接一个新平台，子类实现 fetch_raw_state() 和 parse_state() 即可。
统一产出 GameState 结构，供简报器 / 策略器消费。
"""

from __future__ import annotations

import time
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class Entity:
    """通用实体（坦克/交易标的/玩家...）。"""
    id: str
    kind: str = "unit"        # "self" | "enemy" | "ally" | "resource" | "obstacle" ...
    hp: float = 100.0
    pos: tuple[float, float] = (0.0, 0.0)
    extra: dict = field(default_factory=dict)   # 平台特有字段


@dataclass
class GameState:
    """跨平台统一的状态快照。"""
    tick: int = 0
    timestamp: float = 0.0
    phase: str = "running"     # "prep" | "running" | "ended"
    score: dict = field(default_factory=dict)   # {"self": 10, "enemy_1": 5}
    entities: list[Entity] = field(default_factory=list)
    events: list[str] = field(default_factory=list)   # 近期事件 ["hit by enemy_2", "picked up star"]
    my_id: str = ""
    raw: Any = None           # 原始 API 返回，调试用

    def my_entity(self) -> Entity | None:
        for e in self.entities:
            if e.id == self.my_id:
                return e
        return None


class StateCollector(ABC):
    """状态采集器基类。"""

    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    def fetch_raw_state(self) -> dict:
        """从平台拉原始状态（HTTP / WS / 文件均可）。"""
        ...

    @abstractmethod
    def parse_state(self, raw: dict) -> GameState:
        """把原始状态解析成统一的 GameState。"""
        ...

    def collect(self) -> GameState:
        """采集 + 解析，带计时和异常保护。"""
        t0 = time.time()
        raw = self.fetch_raw_state()
        state = self.parse_state(raw)
        state.raw = raw
        state.timestamp = time.time()
        logger.debug(f"[{self.name}] 采集耗时 {time.time()-t0:.3f}s tick={state.tick}")
        return state
