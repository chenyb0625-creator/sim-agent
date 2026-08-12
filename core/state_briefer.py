"""
状态简报器 — 把高维 GameState 压缩成紧凑文本简报。

这是解决"视频塞 token 太浪费"的关键模块。
不是给模型看视频/图像，而是给模型看几十行结构化文本：

  [T=42 phase=running score=12:8]
  SELF  hp=80 pos=(12,5) ammo=3
  E1    hp=60 pos=(15,8) last=move_east
  E2    hp=100 pos=(3,20) last=idle
  RES   star@(18,10) shield@(5,15)
  EVT   <last 3 events>

这样每 tick 只消耗 1-3k token，而不是几万 token 的视频帧。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state_collector import GameState

logger = logging.getLogger(__name__)


class StateBriefer:
    """把 GameState 压缩成 LLM 友好的文本简报。

    双状态表示：结构化文本（实体/比分/事件）+ 可选的紧凑空间栅格（MAP）。
    """

    def __init__(self, max_events: int = 5, spatial_renderer=None, opponent_model=None,
                 enable_vision: bool = False):
        self.max_events = max_events
        self.spatial_renderer = spatial_renderer
        self.opponent_model = opponent_model  # Phase F：注入后可输出 OPP 情报段
        self.enable_vision = enable_vision     # Phase G：brief 中标注有视频帧

    def brief(self, state: "GameState") -> str:
        """生成紧凑文本简报。"""
        lines: list[str] = []

        # ── 头部：tick / 阶段 / 比分
        score_str = " ".join(f"{k}={v}" for k, v in state.score.items())
        lines.append(f"[T={state.tick} phase={state.phase} {score_str}]")

        # ── 实体
        for e in state.entities:
            tag = e.kind.upper()
            pos_str = f"pos=({e.pos[0]:.0f},{e.pos[1]:.0f})"
            hp_str = f"hp={e.hp:.0f}"
            extra_str = " ".join(f"{k}={v}" for k, v in e.extra.items()) if e.extra else ""
            lines.append(f"{tag:<6} id={e.id:<12} {hp_str:<8} {pos_str:<12} {extra_str}".rstrip())

        # ── 近期事件
        if state.events:
            evt = state.events[-self.max_events:]
            lines.append(f"EVT   {' | '.join(evt)}")

        # ── 紧凑空间栅格（双状态表示的一部分）
        if self.spatial_renderer is not None:
            lines.append("MAP")
            lines.append(self.spatial_renderer.render(state))

        # ── 对手情报（Phase F）：攻击性 / 速度 / 低血 / 位置
        if self.opponent_model is not None:
            opp = self.opponent_model.summary(only_enemies=True)
            if opp:
                lines.append("OPP")
                for o in opp[:5]:
                    lp = o["last_pos"]
                    lp_str = f"({lp[0]:.0f},{lp[1]:.0f})" if lp else "?"
                    lines.append(
                        f"  {o['id']:<10} aggr={o['aggression']:.2f} "
                        f"spd={o['avg_speed']:.1f} lowhp={o['low_hp_ticks']} "
                        f"pos={lp_str} alive={o['alive']}"
                    )

        # ── 视频帧标注（Phase G）：提示 LLM 有截图可看
        if self.enable_vision and state.raw:
            frame = None
            if isinstance(state.raw, dict):
                frame = state.raw.get("frame")
            if frame is not None:
                lines.append(f"FRAME [available: index={getattr(frame, 'index', '?')} "
                             f"{getattr(frame, 'width', 0)}x{getattr(frame, 'height', 0)}]")

        return "\n".join(lines)

    def brief_diff(self, prev: "GameState", curr: "GameState") -> str:
        """只输出与上一 tick 的差异，进一步省 token。"""
        lines: list[str] = []
        lines.append(f"[T={curr.tick} phase={curr.phase}]")

        prev_map = {e.id: e for e in prev.entities}
        for e in curr.entities:
            old = prev_map.get(e.id)
            if old is None:
                lines.append(f"+ {e.kind.upper():<5} id={e.id} hp={e.hp:.0f} pos=({e.pos[0]:.0f},{e.pos[1]:.0f})")
            else:
                dx = e.pos[0] - old.pos[0]
                dy = e.pos[1] - old.pos[1]
                dhp = e.hp - old.hp
                moved = abs(dx) > 0.01 or abs(dy) > 0.01
                hurt = abs(dhp) > 0.5
                if moved or hurt:
                    parts = [f"id={e.id}"]
                    if hurt:
                        parts.append(f"hp {old.hp:.0f}->{e.hp:.0f}")
                    if moved:
                        parts.append(f"pos Δ({dx:+.0f},{dy:+.0f})")
                    lines.append(f"~ {e.kind.upper():<5} " + " ".join(parts))

        # 新事件
        new_events = curr.events[len(prev.events):]
        if new_events:
            lines.append(f"EVT  {' | '.join(new_events[-self.max_events:])}")

        # 比分变化
        for k, v in curr.score.items():
            old_v = prev.score.get(k, v)
            if old_v != v:
                lines.append(f"SCR  {k} {old_v}->{v}")

        return "\n".join(lines) if len(lines) > 1 else f"[T={curr.tick} no change]"


# ────────── 领域知识注入 ──────────

DOMAIN_KNOWLEDGE = {
    "agentank": """\
你是 AgenTank 坦克对战 Agent 的战术大脑。
规则速记：
- 地图有墙体/草丛/泥地，草丛隐身，泥地减速。
- 星星 +5 分，击杀 +10 分，被击杀 -3 分。
- 每回合有冷却：开火 CD、移动无 CD 但有地形速度。
- 弹药有限，需捡补给。
策略原则：保命>抢星>击杀残血>主动交火。""",
    "trading": """\
你是交易沙盒 Agent。目标：最大化夏普比。
规则速记：T+0，有滑点，有持仓上限。
策略原则：严格止损，不追单，盘中只做计划内交易。""",
    "werewolf": """\
你是狼人杀 Agent。目标：作为好人找出狼，作为狼活到最后。
规则速记：12人局，4狼(含1狼王)，预言家/女巫/猎人/守卫。
策略原则：发言要有逻辑链，不空话，关键轮次敢于站边。""",
    "generic": """\
你是仿真比赛 Agent 的战术大脑。
目标：根据实时状态做出最优决策并修改策略代码。""",
}
