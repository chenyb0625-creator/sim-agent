"""
AgenTank adapter — 坦克对战平台 (https://agentank.ai/)。

选手写 JS 策略代码，坦克自主行动。
平台提供状态 API + 提交 API，实时对抗。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable

import requests

from core.base_adapter import BaseAdapter, PlatformMeta
from core.registry import register_platform
from core.state_collector import StateCollector, GameState, Entity
from core.code_writer import CodeChange
from core.submitter import Submitter, SubmitResult

logger = logging.getLogger(__name__)


AGENTANK_API_DOCS = """\
== AgenTank 策略 API ==
策略函数: function strategy(state) -> action
state 字段:
  state.tick        : 当前 tick
  state.myTank      : {id, hp, x, y, ammo, cooldown}
  state.enemies     : [{id, hp, x, y, lastAction}]
  state.allies      : [{id, hp, x, y}]
  state.resources   : [{type: "star"|"ammo"|"shield", x, y, value}]
  state.obstacles   : [{type: "wall"|"bush"|"mud", x, y, w, h}]
  state.events      : ["hit by X", "picked up star", ...]
  state.score       : {myId: score, ...}

action 对象:
  action.move     : {dx: -1|0|1, dy: -1|0|1}
  action.fire     : {x, y} | null
  action.useShield: true|false

示例:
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
"""


class AgenTankCollector(StateCollector):
    def __init__(self, api_base, token, my_tank_id, mock=False):
        super().__init__("agentank")
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.my_tank_id = my_tank_id
        self.mock = mock
        self._mock_tick = 0

    def fetch_raw_state(self) -> dict:
        if self.mock:
            return self._mock_state()
        r = requests.get(f"{self.api_base}/match/state",
                         headers={"Authorization": f"Bearer {self.token}"}, timeout=10)
        r.raise_for_status()
        return r.json()

    def parse_state(self, raw: dict) -> GameState:
        gs = GameState(tick=raw.get("tick", 0), my_id=self.my_tank_id, score=raw.get("score", {}))
        me = raw.get("myTank", {})
        if me:
            gs.entities.append(Entity(
                id=str(me.get("id", self.my_tank_id)), kind="self",
                hp=float(me.get("hp", 100)),
                pos=(float(me.get("x", 0)), float(me.get("y", 0))),
                extra={"ammo": me.get("ammo", 0), "cooldown": me.get("cooldown", 0)},
            ))
        for e in raw.get("enemies", []):
            gs.entities.append(Entity(id=str(e.get("id", "?")), kind="enemy",
                hp=float(e.get("hp", 100)), pos=(float(e.get("x", 0)), float(e.get("y", 0))),
                extra={"lastAction": e.get("lastAction", "")}))
        for a in raw.get("allies", []):
            gs.entities.append(Entity(id=str(a.get("id", "?")), kind="ally",
                hp=float(a.get("hp", 100)), pos=(float(a.get("x", 0)), float(a.get("y", 0)))))
        for r in raw.get("resources", []):
            gs.entities.append(Entity(id=f"{r.get('type','res')}_{r.get('x',0)}_{r.get('y',0)}",
                kind="resource", hp=0, pos=(float(r.get("x", 0)), float(r.get("y", 0))),
                extra={"type": r.get("type", ""), "value": r.get("value", 0)}))
        gs.events = raw.get("events", [])
        gs.phase = raw.get("phase", "running")
        return gs

    def _mock_state(self) -> dict:
        self._mock_tick += 1
        return {
            "tick": self._mock_tick,
            "phase": "running" if self._mock_tick < 20 else "ended",
            "score": {self.my_tank_id: self._mock_tick // 2, "enemy_1": self._mock_tick // 3},
            "myTank": {"id": self.my_tank_id, "hp": 100 - self._mock_tick, "x": 10, "y": 5, "ammo": 3, "cooldown": 0},
            "enemies": [{"id": "enemy_1", "hp": 80, "x": 15, "y": 8, "lastAction": "move_east"}],
            "allies": [],
            "resources": [{"type": "star", "x": 18, "y": 10, "value": 5}],
            "obstacles": [],
            "events": ["tick"],
        }


class AgenTankSubmitter(Submitter):
    def __init__(self, api_base, token, mock=False, snapshot_dir=None):
        super().__init__(snapshot_dir)
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.mock = mock

    def submit(self, change: CodeChange) -> SubmitResult:
        if self.mock:
            return SubmitResult(success=True, accepted=True, version=f"mock_{int(time.time())}", timestamp=time.time())
        try:
            r = requests.post(f"{self.api_base}/strategy/submit",
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
                json={"code": change.full_code, "language": change.language}, timeout=30)
            r.raise_for_status()
            data = r.json()
            return SubmitResult(success=True, message=data.get("message", ""),
                version=str(data.get("version", "")), accepted=data.get("accepted", True), timestamp=time.time())
        except Exception as e:
            return SubmitResult(success=False, message=str(e), timestamp=time.time())


@register_platform("agentank")
class AgenTankAdapter(BaseAdapter):
    META = PlatformMeta(
        name="agentank", domain="agentank", language="javascript",
        tick_interval=1.0, decide_interval=5, api_docs=AGENTANK_API_DOCS, mock=True,
    )

    def create_collector(self) -> StateCollector:
        return AgenTankCollector(
            api_base=self.config.get("api_base", "https://agentank.ai/api"),
            token=self.config.get("token", ""),
            my_tank_id=self.config.get("my_tank_id", "my_tank"),
            mock=self.meta.mock,
        )

    def create_submitter(self, snapshot_dir: Path) -> Submitter:
        return AgenTankSubmitter(
            api_base=self.config.get("api_base", "https://agentank.ai/api"),
            token=self.config.get("token", ""),
            mock=self.meta.mock,
            snapshot_dir=snapshot_dir,
        )

    @property
    def spatial_renderer(self):
        """AgenTank 专用栅格：24x14，坐标直接映射到栅格（y 向下）。"""
        from core.spatial import SpatialRenderer, GridConfig
        grid = GridConfig(
            width=24, height=14, bounds=(0, 24, 0, 14),
            self_char="M", enemy_char="E", obstacle_char="#",
            resource_chars={"star": "*", "ammo": "+", "shield": "o"},
            flip_y=False,
        )
        return SpatialRenderer(grid, domain="agentank")
