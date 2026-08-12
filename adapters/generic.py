"""
通用 adapter 模板 — 接入任意 OpenAI 兼容的仿真比赛平台。

用法：
  1. 继承 GenericAdapter
  2. 实现 fetch_raw_state / parse_state / submit
  3. 配 API 文档

适合快速接入新比赛。
"""

from __future__ import annotations

import logging
from typing import Any

import requests

from core.state_collector import StateCollector, GameState, Entity
from core.code_writer import CodeChange
from core.submitter import Submitter, SubmitResult

logger = logging.getLogger(__name__)


class GenericCollector(StateCollector):
    """通用状态采集器。"""

    def __init__(self, name: str, api_base: str, token: str, my_id: str, mock: bool = False):
        super().__init__(name)
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.my_id = my_id
        self.mock = mock

    def fetch_raw_state(self) -> dict:
        if self.mock:
            return {"tick": 0, "phase": "ended", "score": {}, "entities": [], "events": []}
        url = f"{self.api_base}/state"
        r = requests.get(url, headers={"Authorization": f"Bearer {self.token}"}, timeout=10)
        r.raise_for_status()
        return r.json()

    def parse_state(self, raw: dict) -> GameState:
        gs = GameState(tick=raw.get("tick", 0), my_id=self.my_id, score=raw.get("score", {}))
        for e in raw.get("entities", []):
            gs.entities.append(Entity(
                id=str(e.get("id", "?")),
                kind=e.get("kind", "unit"),
                hp=float(e.get("hp", 100)),
                pos=(float(e.get("x", 0)), float(e.get("y", 0))),
                extra=e.get("extra", {}),
            ))
        gs.events = raw.get("events", [])
        gs.phase = raw.get("phase", "running")
        return gs


class GenericSubmitter(Submitter):
    """通用提交器。"""

    def __init__(self, api_base: str, token: str, submit_path: str = "/submit", mock: bool = False, snapshot_dir=None):
        super().__init__(snapshot_dir)
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.submit_path = submit_path
        self.mock = mock

    def submit(self, change: CodeChange) -> SubmitResult:
        if self.mock:
            return SubmitResult(success=True, accepted=True, timestamp=__import__("time").time())
        url = f"{self.api_base}{self.submit_path}"
        try:
            r = requests.post(
                url,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
                json={"code": change.full_code, "language": change.language},
                timeout=30,
            )
            r.raise_for_status()
            data = r.json()
            return SubmitResult(
                success=True,
                message=data.get("message", ""),
                version=str(data.get("version", "")),
                accepted=data.get("accepted", True),
            )
        except Exception as e:
            return SubmitResult(success=False, message=str(e))
