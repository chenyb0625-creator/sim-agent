"""
日志解析器（Phase G）— 把任意比赛日志/数据文件解析成 GameState。

这是"看日志"能力的核心：不管日志是 JSON、CSV、纯文本还是某种自定义格式，
都能解析成统一的 GameState 供决策引擎消费。

三种模式：
  1. 结构化模式：日志是 JSON/CSV，直接映射到 GameState（不调 LLM，快）
  2. 半结构化模式：日志有规律但不是标准格式，用 regex 提取关键字段
  3. LLM 模式：日志格式完全未知，让 LLM 阅读并提取结构化状态

模式选择策略：
  - 先尝试 JSON parse → 成功则结构化映射
  - 失败则尝试 CSV / key=value 正则
  - 都失败则调 LLM 理解（可选，可关闭以省 token）

设计原则：
  - 不假设特定比赛格式：泛化解析，adapter 可覆盖。
  - LLM 解析结果缓存：相同日志不重复调 LLM。
  - 增量解析：支持流式日志（只读新增行）。
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .state_collector import GameState, Entity
from .llm_client import LLMClient, Message

logger = logging.getLogger(__name__)


@dataclass
class LogParseResult:
    """日志解析结果。"""
    state: GameState
    mode: str = ""           # "structured" | "regex" | "llm" | "fallback"
    confidence: float = 1.0  # 0-1
    raw_snippet: str = ""    # 供调试的原始日志片段
    errors: list = field(default_factory=list)


class LogParser:
    """通用比赛日志解析器。

    用法：
        parser = LogParser()                           # 不带 LLM（只做结构化+regex）
        parser = LogParser(llm_client=my_client)       # 带 LLM（支持未知格式）
        result = parser.parse(json_str)
        state = result.state

    支持的日志格式：
      1. {"tick": 1, "score": {"me": 5}, "entities": [...], "events": [...]}
      2. {"tick": 1, "myTank": {...}, "enemies": [...], ...}  (agentank 风格)
      3. CSV: tick,score,hp,x,y,...
      4. key=value: tick=1 score=5 hp=80 ...
      5. 纯文本（需 LLM 理解）
    """

    def __init__(self, llm: LLMClient | None = None, my_id: str = "me"):
        self.llm = llm
        self.my_id = my_id
        self._llm_cache: dict[str, GameState] = {}
        self._last_line_count = 0  # 增量解析用

    def parse(self, raw: str | dict, tick: int = 0) -> LogParseResult:
        """解析一条日志记录。

        Args:
            raw: 原始日志（字符串或已解析的 dict）
            tick: 当前 tick 号（用于 GameState）

        Returns:
            LogParseResult 包含 GameState 和元信息
        """
        if isinstance(raw, dict):
            return self._parse_dict(raw, tick)

        raw_str = str(raw).strip()
        if not raw_str:
            return self._fallback(tick, raw_str, "empty log")

        # 尝试 JSON
        if raw_str.startswith("{"):
            try:
                d = json.loads(raw_str)
                return self._parse_dict(d, tick)
            except json.JSONDecodeError:
                pass  # 继续尝试其他格式

        # 尝试 CSV（有逗号分隔且至少 2 列）
        if "," in raw_str and "=" not in raw_str:
            result = self._parse_csv(raw_str, tick)
            if result.mode != "fallback":
                return result

        # 尝试 key=value
        if "=" in raw_str:
            result = self._parse_keyval(raw_str, tick)
            if result.mode != "fallback":
                return result

        # 尝试 LLM（如果可用）
        if self.llm is not None:
            return self._parse_with_llm(raw_str, tick)

        # 最后兜底
        return self._fallback(tick, raw_str, "no matching format")

    def parse_file(self, path: str | Path, tick: int = 0) -> LogParseResult:
        """解析日志文件。"""
        p = Path(path)
        if not p.exists():
            return self._fallback(tick, "", f"file not found: {p}")
        text = p.read_text(encoding="utf-8", errors="replace")
        # 取最后一行（或最后一段 JSON）
        lines = text.strip().split("\n")
        last = lines[-1].strip() if lines else text.strip()
        return self.parse(last, tick)

    def parse_incremental(self, path: str | Path) -> list[LogParseResult]:
        """增量解析日志文件：只解析自上次以来的新增行。"""
        p = Path(path)
        if not p.exists():
            return []
        lines = p.read_text(encoding="utf-8", errors="replace").strip().split("\n")
        new_lines = lines[self._last_line_count:]
        self._last_line_count = len(lines)
        results = []
        for i, line in enumerate(new_lines):
            line = line.strip()
            if not line:
                continue
            tick = self._last_line_count - len(new_lines) + i
            results.append(self.parse(line, tick))
        return results

    # ───────────── 结构化解析 ─────────────

    def _parse_dict(self, d: dict, tick: int) -> LogParseResult:
        """解析 JSON dict → GameState。

        支持多种 key 命名约定（camelCase / snake_case / 自由格式）。
        """
        errors = []
        gs = GameState(
            tick=d.get("tick", d.get("t", tick)),
            my_id=d.get("my_id", d.get("myId", d.get("player_id", self.my_id))),
            score=dict(d.get("score", d.get("scores", {}))),
            phase=d.get("phase", d.get("status", "running")),
        )

        # 实体提取：支持多种格式
        # 格式1: entities: [{id, kind, hp, pos/x,y}, ...]
        for e in d.get("entities", []):
            ent = self._entity_from_dict(e)
            if ent:
                gs.entities.append(ent)

        # 格式2: myTank + enemies + allies + resources (agentank 风格)
        if not gs.entities:
            me = d.get("myTank", d.get("self", d.get("player")))
            if me:
                gs.entities.append(Entity(
                    id=str(me.get("id", gs.my_id)), kind="self",
                    hp=float(me.get("hp", me.get("health", 100))),
                    pos=(float(me.get("x", me.get("pos_x", 0))),
                         float(me.get("y", me.get("pos_y", 0)))),
                    extra={k: v for k, v in me.items()
                           if k not in ("id", "hp", "health", "x", "y", "pos_x", "pos_y")},
                ))

        for e in d.get("enemies", d.get("opponents", [])):
            ent = self._entity_from_dict(e, default_kind="enemy")
            if ent:
                gs.entities.append(ent)

        for a in d.get("allies", d.get("teammates", [])):
            ent = self._entity_from_dict(a, default_kind="ally")
            if ent:
                gs.entities.append(ent)

        for r in d.get("resources", d.get("items", [])):
            ent = self._entity_from_dict(r, default_kind="resource")
            if ent:
                gs.entities.append(ent)

        # 事件
        gs.events = list(d.get("events", d.get("log", [])))

        # 如果 my_id 在 entities 里没找到，取第一个 kind=self 的
        if gs.my_id == self.my_id:
            for e in gs.entities:
                if e.kind == "self":
                    gs.my_id = e.id
                    break

        return LogParseResult(
            state=gs, mode="structured", confidence=0.95,
            raw_snippet=json.dumps(d, ensure_ascii=False)[:200],
            errors=errors,
        )

    def _entity_from_dict(self, e: dict, default_kind: str = "unit") -> Entity | None:
        """从 dict 提取一个 Entity，容忍多种 key 命名。"""
        if not isinstance(e, dict):
            return None
        eid = str(e.get("id", e.get("name", e.get("entity_id", "?"))))
        kind = e.get("kind", e.get("type", e.get("role", default_kind)))
        hp = float(e.get("hp", e.get("health", e.get("hp_value", 100))))
        x = float(e.get("x", e.get("pos_x", e.get("px", 0))))
        y = float(e.get("y", e.get("pos_y", e.get("py", 0))))
        extra = {k: v for k, v in e.items()
                 if k not in ("id", "name", "entity_id", "kind", "type", "role",
                              "hp", "health", "hp_value", "x", "y", "pos_x", "pos_y", "px", "py")}
        return Entity(id=eid, kind=str(kind), hp=hp, pos=(x, y), extra=extra)

    # ───────────── CSV / key=value 解析 ─────────────

    def _parse_csv(self, raw: str, tick: int) -> LogParseResult:
        """解析 CSV 格式日志。

        假定格式：tick,score_me,score_enemy,hp_me,x_me,y_me,...
        或有表头的 CSV。
        """
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) < 2:
            return self._fallback(tick, raw, "csv too short")

        # 尝试把第一列当 tick
        try:
            parsed_tick = int(parts[0])
        except ValueError:
            parsed_tick = tick

        gs = GameState(tick=parsed_tick, my_id=self.my_id, phase="running")

        # 如果有 4+ 列，假定有 score 和 hp
        try:
            if len(parts) >= 3:
                gs.score = {self.my_id: float(parts[1]), "opponent": float(parts[2])}
            if len(parts) >= 5:
                gs.entities.append(Entity(
                    id=self.my_id, kind="self",
                    hp=float(parts[3]),
                    pos=(float(parts[4]), float(parts[5]) if len(parts) > 5 else 0.0),
                ))
        except (ValueError, IndexError):
            pass

        return LogParseResult(
            state=gs, mode="regex", confidence=0.5,
            raw_snippet=raw[:200],
        )

    def _parse_keyval(self, raw: str, tick: int) -> LogParseResult:
        """解析 key=value 格式日志。

        例如：tick=1 score=5 hp=80 x=10 y=5 events="hit|pickup"
        """
        pairs = {}
        # 匹配 key=value（value 可引号包裹）
        for m in re.finditer(r'(\w+)=("([^"]*)"|(\S+))', raw):
            key = m.group(1)
            val = m.group(3) if m.group(3) is not None else m.group(4)
            pairs[key] = val

        if not pairs:
            return self._fallback(tick, raw, "no key=value pairs found")

        gs = GameState(
            tick=int(pairs.get("tick", tick)) if pairs.get("tick", "").isdigit() else tick,
            my_id=pairs.get("my_id", pairs.get("myId", self.my_id)),
            score={},
            phase=pairs.get("phase", pairs.get("status", "running")),
        )

        # score
        for key in pairs:
            if key.startswith("score_") or key.startswith("score"):
                val = pairs[key]
                try:
                    who = key.replace("score_", "").replace("score", "") or self.my_id
                    gs.score[who] = float(val)
                except ValueError:
                    pass

        # 自己的 hp / pos
        hp = 100.0
        x, y = 0.0, 0.0
        if "hp" in pairs:
            try: hp = float(pairs["hp"])
            except ValueError: pass
        if "x" in pairs:
            try: x = float(pairs["x"])
            except ValueError: pass
        if "y" in pairs:
            try: y = float(pairs["y"])
            except ValueError: pass

        gs.entities.append(Entity(id=gs.my_id, kind="self", hp=hp, pos=(x, y)))

        # events
        if "events" in pairs:
            gs.events = [e.strip() for e in pairs["events"].split("|")]

        return LogParseResult(
            state=gs, mode="regex", confidence=0.6,
            raw_snippet=raw[:200],
        )

    # ───────────── LLM 解析 ─────────────

    def _parse_with_llm(self, raw: str, tick: int) -> LogParseResult:
        """用 LLM 解析未知格式日志 → GameState。"""
        cache_key = raw[:500]  # 用前 500 字符做缓存 key
        if cache_key in self._llm_cache:
            gs = self._llm_cache[cache_key]
            gs.tick = tick
            return LogParseResult(state=gs, mode="llm", confidence=0.7,
                                  raw_snippet=raw[:200])

        sys = """你是比赛日志解析器。把任意格式的日志解析成结构化 JSON。
输出 JSON 格式：
{
  "tick": 0,
  "my_id": "me",
  "score": {"me": 0, "opponent": 0},
  "phase": "running",
  "entities": [{"id": "...", "kind": "self|enemy|ally|resource|obstacle", "hp": 100, "x": 0, "y": 0, "extra": {}}],
  "events": ["..."]
}
只输出 JSON。如果某个字段无法从日志中提取，用默认值。"""

        user = f"日志内容：\n{raw[:2000]}\n\n请解析为 JSON。"

        try:
            resp = self.llm.chat([
                Message("system", sys),
                Message("user", user),
            ], temperature=0.1, max_tokens=2048)

            text = resp.text.strip()
            # 提取 JSON
            s = text.find("{")
            e = text.rfind("}")
            if s >= 0 and e > s:
                d = json.loads(text[s:e + 1])
                result = self._parse_dict(d, tick)
                result.mode = "llm"
                result.confidence = 0.7
                self._llm_cache[cache_key] = result.state
                return result
        except Exception as e:
            logger.warning(f"[LogParser] LLM 解析失败: {e}")

        return self._fallback(tick, raw, "llm parse failed")

    # ───────────── 兜底 ─────────────

    def _fallback(self, tick: int, raw: str, reason: str) -> LogParseResult:
        """无法解析时的兜底：返回空状态。"""
        gs = GameState(tick=tick, my_id=self.my_id, phase="running")
        if raw:
            gs.events = [raw[:100]]  # 把原始日志当事件
        return LogParseResult(
            state=gs, mode="fallback", confidence=0.1,
            raw_snippet=raw[:200], errors=[reason],
        )
