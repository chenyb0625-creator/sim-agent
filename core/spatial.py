"""
双状态表示 · 空间渲染器（Phase E / P1.2）— 确定性、可复现的空间简图。

为什么需要它：
  GameState 是"机器可读的结构化状态"（实体列表 + 分数 + 事件），
  适合程序处理与 LLM 的结构化推理；但它丢失了"空间布局"直觉。
  把战场渲染成一张小的 ASCII 栅格，能让 LLM 一眼看到敌我相对位置、
  资源点、障碍分布——这种空间上下文对走位/抢点决策很有用，且 token 极省。

设计原则：
  - 纯函数式、确定性：同一状态永远渲染出同一张图（便于 stale 比对与测试）。
  - 不依赖 LLM，毫秒级。
  - 每个平台用各自的 GridConfig（坐标范围、字符约定），适配不同游戏。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state_collector import GameState


@dataclass
class GridConfig:
    """栅格渲染配置。"""
    width: int = 24
    height: int = 14
    # 世界坐标范围 (min_x, max_x, min_y, max_y)，用于把世界坐标缩放到栅格
    bounds: tuple = (0, 24, 0, 14)
    self_char: str = "M"          # 自己
    ally_char: str = "A"          # 友军
    enemy_char: str = "E"         # 敌人
    obstacle_char: str = "#"      # 障碍
    empty_char: str = "."         # 空地
    # 资源类型 -> 字符
    resource_chars: dict = field(default_factory=lambda: {
        "star": "*", "ammo": "+", "shield": "o", "resource": "?",
    })
    # y 轴方向：True 表示世界 y 向上（渲染时翻转），False 表示 y 向下
    flip_y: bool = False


class SpatialRenderer:
    """把 GameState 渲染成紧凑 ASCII 栅格。"""

    def __init__(self, grid: GridConfig | None = None, domain: str = "generic"):
        self.grid = grid or GridConfig()
        self.domain = domain

    def _to_cell(self, x: float, y: float) -> tuple[int, int]:
        """世界坐标 → 栅格坐标。"""
        w, h = self.grid.width, self.grid.height
        min_x, max_x, min_y, max_y = self.grid.bounds
        gx = int(round((x - min_x) / (max_x - min_x) * (w - 1))) if max_x > min_x else int(round(x))
        gy = int(round((y - min_y) / (max_y - min_y) * (h - 1))) if max_y > min_y else int(round(y))
        if self.grid.flip_y:
            gy = h - 1 - gy
        return gx, gy

    def _char_for(self, kind: str, extra: dict) -> str:
        if kind == "self":
            return self.grid.self_char
        if kind == "ally":
            return self.grid.ally_char
        if kind == "enemy":
            return self.grid.enemy_char
        if kind == "obstacle":
            return self.grid.obstacle_char
        if kind == "resource":
            rtype = (extra or {}).get("type", "resource")
            return self.grid.resource_chars.get(rtype, "?")
        return "?"

    def render(self, state: "GameState") -> str:
        """渲染为多行字符串（含一行表头）。

        超出栅格范围的实体被忽略（不报错），保证渲染永远成功。
        """
        w, h = self.grid.width, self.grid.height
        cells = [[self.grid.empty_char for _ in range(w)] for _ in range(h)]

        # 资源/障碍先画，实体后画（避免被空地覆盖顺序问题）
        for e in state.entities:
            gx, gy = self._to_cell(e.pos[0], e.pos[1])
            if 0 <= gx < w and 0 <= gy < h:
                cells[gy][gx] = self._char_for(e.kind, e.extra)

        header = f"# MAP t={state.tick} {w}x{h}"
        body = "\n".join("".join(row) for row in cells)
        return header + "\n" + body

    def render_boxed(self, state: "GameState") -> str:
        """带边框的版本（更直观，但 token 略多）。"""
        inner = self.render(state).split("\n", 1)
        w = self.grid.width
        top = "+" + "-" * w + "+"
        lines = [inner[0], top]
        for row in inner[1].split("\n"):
            lines.append("|" + row + "|")
        lines.append(top)
        return "\n".join(lines)
