"""
C Field adapter — 交易沙盒平台。

C Field 是 Creek Labs 的 AI 交易沙盒，参赛者构建 Agent 在模拟美股环境中交易。
支持自选模型 API 接入，实时表现通过 Live Trading Board 展示。

策略用 Python，目标：最大化夏普比。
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


CFIELD_API_DOCS = """\
== C Field 策略 API ==
策略函数: def strategy(state) -> list[Order]
state 字段:
  state.tick          : 当前 tick
  state.timestamp     : 模拟时间
  state.positions     : {symbol: {"qty": int, "avg_price": float, "pnl": float}}
  state.orders        : [活跃订单]
  state.market        : {symbol: {"bid": float, "ask": float, "last": float, "volume": int}}
  state.cash          : 可用现金
  state.equity         : 总权益
  state.events        : ["fill: AAPL 100@150", "cancel: ..."]

Order 对象:
  Order(symbol="AAPL", side="buy"|"sell", qty=100, order_type="market"|"limit", limit_price=None)

示例:
  def strategy(state):
      orders = []
      for sym, quote in state.market.items():
          # 简单均值回归
          if quote["last"] < quote["bid"] * 1.01:
              orders.append(Order(sym, "buy", 100, "market"))
      return orders
"""


class CFieldCollector(StateCollector):
    def __init__(self, api_base, token, my_id, mock=False):
        super().__init__("cfield")
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.my_id = my_id
        self.mock = mock
        self._mock_tick = 0

    def fetch_raw_state(self) -> dict:
        if self.mock:
            return self._mock_state()
        r = requests.get(f"{self.api_base}/agent/state",
                         headers={"Authorization": f"Bearer {self.token}"}, timeout=10)
        r.raise_for_status()
        return r.json()

    def parse_state(self, raw: dict) -> GameState:
        gs = GameState(tick=raw.get("tick", 0), my_id=self.my_id)
        # 权益作为分数
        equity = raw.get("equity", 0)
        gs.score = {self.my_id: equity, "benchmark": raw.get("benchmark_equity", 100000)}
        # 持仓作为实体
        for sym, pos in raw.get("positions", {}).items():
            gs.entities.append(Entity(
                id=sym, kind="position", hp=float(pos.get("pnl", 0)),
                pos=(0, 0), extra={"qty": pos.get("qty", 0), "avg_price": pos.get("avg_price", 0)},
            ))
        # 行情
        for sym, quote in raw.get("market", {}).items():
            gs.entities.append(Entity(
                id=f"MKT_{sym}", kind="market", hp=0,
                pos=(float(quote.get("last", 0)), 0),
                extra={"bid": quote.get("bid", 0), "ask": quote.get("ask", 0), "volume": quote.get("volume", 0)},
            ))
        gs.events = raw.get("events", [])
        gs.phase = raw.get("phase", "running")
        return gs

    def _mock_state(self) -> dict:
        self._mock_tick += 1
        return {
            "tick": self._mock_tick, "phase": "running" if self._mock_tick < 30 else "ended",
            "equity": 100000 + self._mock_tick * 50, "benchmark_equity": 100000 + self._mock_tick * 30,
            "positions": {"AAPL": {"qty": 100, "avg_price": 150, "pnl": self._mock_tick * 5}},
            "market": {"AAPL": {"bid": 150, "ask": 150.5, "last": 150.2, "volume": 10000}},
            "events": ["tick"],
        }


class CFieldSubmitter(Submitter):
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


@register_platform("cfield")
class CFieldAdapter(BaseAdapter):
    META = PlatformMeta(
        name="cfield", domain="trading", language="python",
        tick_interval=5.0, decide_interval=3, api_docs=CFIELD_API_DOCS, mock=True,
    )

    def create_collector(self) -> StateCollector:
        return CFieldCollector(
            api_base=self.config.get("api_base", "https://cfield.example.com/api"),
            token=self.config.get("token", ""), my_id=self.config.get("my_id", "my_agent"),
            mock=self.meta.mock,
        )

    def create_submitter(self, snapshot_dir: Path) -> Submitter:
        return CFieldSubmitter(
            api_base=self.config.get("api_base", "https://cfield.example.com/api"),
            token=self.config.get("token", ""), mock=self.meta.mock, snapshot_dir=snapshot_dir,
        )
