"""
回放学习器 — 赛后复盘，从胜负中学习。

把整场比赛的 tick 序列压缩成"关键转折点"，喂给 LLM 做 after-action review，
输出可复用的经验教训，存入经验库供下次比赛注入 system prompt。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .llm_client import LLMClient, Message

logger = logging.getLogger(__name__)


@dataclass
class ReplayRecord:
    """一场比赛记录。"""
    result: str              # "win" | "lose" | "draw"
    score: dict
    timeline: list[dict] = field(default_factory=list)     # [{tick, brief, tactic, outcome}]
    duration: float = 0.0
    competition: str = ""
    metrics: dict = field(default_factory=dict)            # P0 运行指标（观测/决策/stale/...）
    raw: Any = None


class ReplayLearner:
    """回放学习器。"""

    def __init__(self, client: LLMClient, experience_db: Path | None = None):
        self.client = client
        self.db_path = experience_db or Path("runtime/experience.jsonl")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def extract_key_moments(self, timeline: list[dict], top_k: int = 8) -> list[dict]:
        """从时间线提取关键转折点（HP 剧变/得分变化/战术切换）。"""
        if not timeline:
            return []
        key: list[dict] = []
        prev = None
        for item in timeline:
            if prev is None:
                prev = item
                continue
            # 比分变化
            prev_score = prev.get("score", {})
            curr_score = item.get("score", {})
            delta = sum(abs(curr_score.get(k, 0) - prev_score.get(k, 0)) for k in set(prev_score) | set(curr_score))
            # HP 剧变
            prev_hp = prev.get("my_hp", 100)
            curr_hp = item.get("my_hp", 100)
            hp_delta = abs(curr_hp - prev_hp)
            # 战术切换
            tac_changed = prev.get("tactic_intent") != item.get("tactic_intent")

            if delta > 0 or hp_delta > 15 or tac_changed:
                key.append(item)
            prev = item
        return key[-top_k:]

    def review(self, record: ReplayRecord) -> dict:
        """赛后复盘，输出经验教训。"""
        moments = self.extract_key_moments(record.timeline)

        sys = """你是赛后复盘教练。从比赛关键转折点中提炼可复用的经验教训。
输出 JSON：
{
  "verdict": "一句话总评",
  "what_went_well": ["..."],
  "what_went_wrong": ["..."],
  "lessons": ["可复用的经验教训，每条独立"],
  "next_time": "下次该怎么做"
}"""

        user = f"""比赛结果: {record.result}
比分: {record.score}
比赛时长: {record.duration:.0f}s

关键转折点 ({len(moments)} 个):
{json.dumps(moments, ensure_ascii=False, indent=2)}

请复盘。"""

        resp = self.client.chat([
            Message("system", sys),
            Message("user", user),
        ], temperature=0.5, max_tokens=1024)

        try:
            s = resp.text.find("{")
            e = resp.text.rfind("}")
            result = json.loads(resp.text[s:e+1]) if s >= 0 and e >= 0 else {"raw": resp.text}
        except Exception:
            result = {"raw": resp.text}

        # 持久化
        entry = {
            "ts": time.time(),
            "competition": record.competition,
            "result": record.result,
            "score": record.score,
            "review": result,
        }
        with self.db_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        return result

    def load_lessons(self, competition: str = "", limit: int = 5) -> list[str]:
        """加载历史经验，注入下次比赛的 system prompt。"""
        if not self.db_path.exists():
            return []
        lessons: list[str] = []
        lines = self.db_path.read_text(encoding="utf-8").strip().split("\n")
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                if competition and entry.get("competition") != competition:
                    continue
                review = entry.get("review", {})
                for l in review.get("lessons", []):
                    lessons.append(l)
                    if len(lessons) >= limit:
                        return lessons
            except Exception:
                continue
        return lessons
