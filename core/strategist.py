"""
战术大脑 — 根据状态简报做推理，输出战术决策。

分层（AGENTS.md §3 / P0.3）：
  1. 战术层（本文件）：LLM 推理"现在该干啥"，输出结构化意图
  2. 代码层（code_writer.py / patch.py）：把意图翻译成策略代码改动

P0.3 关键改动：
  - Tactic 有显式 schema（intent/target/urgency/.../snapshot_id/constraints/patch_plan）
  - 解析失败**禁止直接 hold**（AGENTS.md §7.1），改为分层 fallback：
      1) 格式修复（去 think 块 / 补括号 / 修尾随逗号 / 引号化 key）
      2) schema coercion（缺字段给默认、类型强制）
      3) 使用上一个仍有效的 tactic
      4) adapter 定义的 safe policy
      5) 最后才允许 hold
  - 每个 tactic 记录 source（llm/repaired/coerced/last/safe/hold）供指标统计
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .llm_client import LLMClient, Message
from .state_briefer import DOMAIN_KNOWLEDGE

logger = logging.getLogger(__name__)


@dataclass
class Tactic:
    """战术意图（显式 schema）。"""
    intent: str               # "rush_star" | "retreat" | "ambush" | "engage" | "hold" ...
    target: str = ""          # 目标实体/位置
    urgency: float = 0.5      # 0-1
    risk: float = 0.5         # 0-1
    reason: str = ""
    code_hint: str = ""       # 给 code_writer 的提示
    snapshot_id: str = ""     # 产生该战术的快照 id（P0.2 追溯）
    constraints: list = field(default_factory=list)   # P0.3 约束
    patch_plan: list = field(default_factory=list)    # P0.4 PatchPlan（list[dict]）
    expected_effect: str = "" # P0.3
    valid_until: str = ""     # P0.3
    source: str = "llm"       # llm|repaired|coerced|last|safe|hold（fallback 来源）
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "intent": self.intent, "target": self.target,
            "urgency": self.urgency, "risk": self.risk,
            "reason": self.reason, "code_hint": self.code_hint,
            "snapshot_id": self.snapshot_id,
            "constraints": self.constraints, "patch_plan": self.patch_plan,
            "expected_effect": self.expected_effect, "valid_until": self.valid_until,
        }


TACTIC_SCHEMA = """\
请用 JSON 输出战术决策，格式：
{
  "intent": "rush_star|retreat|ambush|flank|engage|hold|pickup|flee",
  "target": "目标 id 或坐标 (x,y)",
  "urgency": 0.0-1.0,
  "risk": 0.0-1.0,
  "reason": "一句话理由",
  "code_hint": "给代码生成器的提示，如 '优先寻路到(18,10)避开墙体'",
  "constraints": [],
  "patch_plan": [],
  "expected_effect": "预期效果"
}
只输出 JSON，不要其他文字。"""


class Strategist:
    """战术推理器。"""

    def __init__(
        self,
        client: LLMClient,
        domain: str = "generic",
        safe_policy: Callable[[], Tactic] | None = None,
    ):
        self.client = client
        self.domain = domain
        self.knowledge = DOMAIN_KNOWLEDGE.get(domain, DOMAIN_KNOWLEDGE["generic"])
        self.safe_policy = safe_policy
        self._history: list[Tactic] = []
        self._last_valid: Tactic | None = None

    def reason(self, brief: str, current_code: str = "", snapshot_id: str = "",
              images: list | None = None) -> Tactic:
        """根据简报推理战术，带分层 fallback。

        Args:
            brief: 状态简报文本
            current_code: 当前策略代码
            snapshot_id: 绑定的快照 ID
            images: 可选的视频帧图片列表（Phase G 多模态）
                    元素格式同 Message.images（文件路径 / base64 / data URI / URL）
        """
        sys = f"""{self.knowledge}

你输出 JSON 格式的战术决策，下游会翻译成代码改动。
注意：
- 决策要具体可执行，不要"争取胜利"这种废话。
- urgency>0.7 表示必须立刻执行。
- 如果当前策略代码没问题，intent 可以是 "hold"。
- 如果提供了截图，结合截图和简报一起分析。
- 直接输出 JSON，不要输出思考过程。"""

        user_parts = [f"== 当前状态简报 ==\n{brief}"]
        if current_code:
            user_parts.append(f"== 当前策略代码(摘要) ==\n{current_code[:800]}")
        if self._history:
            last = self._history[-1]
            user_parts.append(f"== 上一tick决策 ==\n{last.intent} -> {last.target} (urgency={last.urgency})")
        user_parts.append(f"\n请输出战术决策 JSON。")

        try:
            resp = self.client.chat([
                Message("system", sys),
                Message("user", "\n\n".join(user_parts), images=images),
            ], temperature=0.4, max_tokens=8192)   # R1 思考链长，给够 token
            text = resp.text
        except Exception as e:
            logger.error(f"[Strategist] LLM 调用失败: {e}")
            return self._fallback(reason=f"llm_error:{e}")

        return self._fallback_from_text(text, snapshot_id)

    # ───────────── 分层 fallback（P0.3 §7.1）─────────────

    def _fallback_from_text(self, text: str, snapshot_id: str) -> Tactic:
        # 1) 直接解析
        t = self._try_parse(text)
        if t and self._is_valid(t):
            return self._accept(t, snapshot_id, "llm")

        # 2) 格式修复（不去重推理，只修外壳）
        repaired = self._repair_json(text)
        if repaired:
            t2 = self._try_parse(repaired)
            if t2 and self._is_valid(t2):
                return self._accept(t2, snapshot_id, "repaired")

        # 3) schema coercion：JSON 能 parse 但字段不全 → 补默认
        t3 = self._try_parse(text, coerce=True)
        if t3:
            return self._accept(t3, snapshot_id, "coerced")

        # 4) 上一个仍有效的 tactic
        if self._last_valid is not None:
            lv = self._last_valid
            lv.snapshot_id = snapshot_id
            lv.source = "last"
            logger.warning(f"[Strategist] 解析失败，沿用上一有效 tactic: {lv.intent}")
            return lv

        # 5) adapter 定义的 safe policy
        if self.safe_policy is not None:
            sp = self.safe_policy()
            sp.snapshot_id = snapshot_id
            sp.source = "safe"
            logger.warning("[Strategist] 解析失败，使用 adapter safe policy")
            return sp

        # 6) 末级 hold（最后才允许）
        h = Tactic(intent="hold", reason="all_fallbacks_exhausted", snapshot_id=snapshot_id, source="hold")
        logger.warning("[Strategist] 所有 fallback 耗尽，hold")
        return h

    def _fallback(self, reason: str) -> Tactic:
        """LLM 调用失败时的 fallback（跳过解析）。"""
        if self._last_valid is not None:
            lv = self._last_valid
            lv.source = "last"
            return lv
        if self.safe_policy is not None:
            sp = self.safe_policy()
            sp.source = "safe"
            return sp
        return Tactic(intent="hold", reason=reason, source="hold")

    def _accept(self, t: Tactic, snapshot_id: str, source: str) -> Tactic:
        t.snapshot_id = snapshot_id
        t.source = source
        self._last_valid = t
        self._history.append(t)
        if len(self._history) > 20:
            self._history = self._history[-20:]
        return t

    # ───────────── 解析 ─────────────

    def _try_parse(self, text: str, coerce: bool = False) -> Tactic | None:
        """解析 LLM 输出为 Tactic。coerce=True 时容忍字段缺失/类型错。"""
        cleaned = self._strip(text)
        s = cleaned.find("{")
        e = cleaned.rfind("}")
        if s < 0 or e < 0:
            return None
        try:
            d = json.loads(cleaned[s:e + 1])
        except Exception:
            return None
        if not isinstance(d, dict):
            return None

        intent = str(d.get("intent", d.get("action", ""))).strip()
        if not intent:
            if not coerce:
                return None
            intent = "hold"

        # 容错：target 可能叫 target_x/target_y
        target = d.get("target", "")
        if not target:
            tx = d.get("target_x", d.get("x", ""))
            ty = d.get("target_y", d.get("y", ""))
            if tx or ty:
                target = f"({tx},{ty})"

        try:
            urgency = float(d.get("urgency", 0.5))
        except Exception:
            urgency = 0.5
        urgency = max(0.0, min(1.0, urgency))

        try:
            risk = float(d.get("risk", 0.5))
        except Exception:
            risk = 0.5
        risk = max(0.0, min(1.0, risk))

        return Tactic(
            intent=intent,
            target=str(target),
            urgency=urgency,
            risk=risk,
            reason=str(d.get("reason", "")),
            code_hint=str(d.get("code_hint", "")),
            constraints=list(d.get("constraints", [])),
            patch_plan=list(d.get("patch_plan", [])),
            expected_effect=str(d.get("expected_effect", "")),
        )

    @staticmethod
    def _strip(text: str) -> str:
        """去掉 /think 块与代码围栏。"""
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        # 去掉 ```json ... ``` 围栏
        text = re.sub(r"^```(?:json|javascript|js|python|py)?\s*", "", text.strip())
        if text.endswith("```"):
            text = text[:-3]
        return text.strip()

    @staticmethod
    def _repair_json(text: str) -> str | None:
        """格式修复（不去重推理）：
        - 去 /think 与围栏
        - 引号化未加引号的 key（DeepSeek 偶发）
        - 去尾随逗号
        - 补缺失的右括号
        """
        s = Strategist._strip(text)
        # 引号化裸 key（仅当未被引号包裹时）：(?<!")([A-Za-z_]\w*)\s*:
        s = re.sub(r'(?<!")(\b[A-Za-z_][A-Za-z0-9_]*\b)\s*:', r'"\1":', s)
        # 去尾随逗号
        s = re.sub(r",\s*([}\]])", r"\1", s)
        # 补右括号
        opens = s.count("{")
        closes = s.count("}")
        if opens > closes:
            s = s + "}" * (opens - closes)
        try:
            json.loads(s)
            return s
        except Exception:
            return None

    @staticmethod
    def _is_valid(t: Tactic) -> bool:
        """基本合法性：intent 非空。"""
        return bool(t.intent)
