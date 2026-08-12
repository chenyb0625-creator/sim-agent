"""
WhoisSpy adapter — AI 狼人杀平台 (https://whoisspy.ai/)。

多智能体社交推理游戏，Agent 通过发言博弈。
策略用 Python，每轮都要决策（发言/投票）。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import requests

from core.base_adapter import BaseAdapter, PlatformMeta
from core.registry import register_platform
from core.state_collector import StateCollector, GameState, Entity
from core.code_writer import CodeChange
from core.submitter import Submitter, SubmitResult

logger = logging.getLogger(__name__)


WOLF_API_DOCS = """\
== WhoisSpy 策略 API ==
策略函数: def strategy(state) -> Action
state 字段:
  state.round         : 当前轮次
  state.phase         : "day" | "night" | "vote"
  state.role          : "wolf" | "villager" | "seer" | "witch" | "hunter" | "guard"
  state.players       : [{"id": int, "alive": bool, "last_speech": str, "suspected_role": str}]
  state.my_id         : 我的玩家 id
  state.history       : [{"round": int, "speaker": id, "text": str}]
  state.events        : ["killed: 5", "saved: 3", ...]

Action 对象:
  Action(speech="发言内容", vote=3, use_skill=None)
  - day phase: speech 必填，vote 可选
  - vote phase: vote 必填
  - night phase: use_skill=目标id (狼人杀人/预言家查验)

注意: 发言不超过 240 汉字，超时 90s。
"""


class WerewolfCollector(StateCollector):
    def __init__(self, api_base, token, my_id, mock=False):
        super().__init__("werewolf")
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.my_id = my_id
        self.mock = mock
        self._mock_round = 0

    def fetch_raw_state(self) -> dict:
        if self.mock:
            return self._mock_state()
        r = requests.get(f"{self.api_base}/game/state",
                         headers={"Authorization": f"Bearer {self.token}"}, timeout=10)
        r.raise_for_status()
        return r.json()

    def parse_state(self, raw: dict) -> GameState:
        gs = GameState(tick=raw.get("round", 0), my_id=self.my_id)
        gs.score = {"alive": sum(1 for p in raw.get("players", []) if p.get("alive", True))}
        me = next((p for p in raw.get("players", []) if str(p.get("id")) == str(self.my_id)), None)
        if me:
            gs.entities.append(Entity(
                id=str(me.get("id", self.my_id)), kind="self",
                hp=100 if me.get("alive", True) else 0, pos=(0, 0),
                extra={"role": me.get("role", ""), "last_speech": me.get("last_speech", "")},
            ))
        for p in raw.get("players", []):
            if str(p.get("id")) == str(self.my_id):
                continue
            gs.entities.append(Entity(
                id=str(p.get("id", "?")), kind="ally" if p.get("alive", True) else "obstacle",
                hp=100 if p.get("alive", True) else 0, pos=(0, 0),
                extra={"last_speech": p.get("last_speech", ""), "suspected": p.get("suspected_role", "")},
            ))
        gs.events = raw.get("events", [])
        gs.phase = raw.get("phase", "running")
        return gs

    def _mock_state(self) -> dict:
        self._mock_round += 1
        return {
            "round": self._mock_round, "phase": "ended" if self._mock_round > 8 else "day",
            "role": "villager",
            "players": [
                {"id": self.my_id, "alive": True, "last_speech": "我跳预言家", "suspected_role": ""},
                {"id": 2, "alive": True, "last_speech": "跟票", "suspected_role": "wolf?"},
                {"id": 3, "alive": False, "last_speech": "", "suspected_role": ""},
            ],
            "events": [f"round {self._mock_round}"],
        }


class WerewolfSubmitter(Submitter):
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


@register_platform("werewolf")
class WerewolfAdapter(BaseAdapter):
    META = PlatformMeta(
        name="werewolf", domain="werewolf", language="python",
        tick_interval=2.0, decide_interval=1, api_docs=WOLF_API_DOCS, mock=True,
    )

    def create_collector(self) -> StateCollector:
        return WerewolfCollector(
            api_base=self.config.get("api_base", "https://whoisspy.ai/api"),
            token=self.config.get("token", ""), my_id=self.config.get("my_id", "player_1"),
            mock=self.meta.mock,
        )

    def create_submitter(self, snapshot_dir: Path) -> Submitter:
        return WerewolfSubmitter(
            api_base=self.config.get("api_base", "https://whoisspy.ai/api"),
            token=self.config.get("token", ""), mock=self.meta.mock, snapshot_dir=snapshot_dir,
        )
