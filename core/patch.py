"""
PatchPlan 与确定性执行器 — P0.4 核心。

设计（AGENTS.md §3 / §8）：
  - Strategist 输出 tactic.patch_plan（list[PatchPlan]），描述"改什么、为什么"。
  - 如果 patch 可以模板化/参数化，由 PatchExecutor **确定性**应用，不调用 LLM。
  - 只有无法模板化的代码修改（kind="llm"/"function"）才进入 CodeWriter。

优先级（AGENTS.md §8）：
  parameter patch > function-level patch > structured diff > full rewrite
当前确定性支持：
  - kind="param"  ：修改代码里 `// ==PARAMS==` 标注块中的 PARAMS.<KEY>
  - kind="llm" / "function" ：交给 LLM（返回 None，由调用方走 CodeWriter）
"""

from __future__ import annotations

import logging
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .strategist import Tactic
from .code_writer import CodeChange

logger = logging.getLogger(__name__)


@dataclass
class PatchPlan:
    """一次最小改动计划。"""
    kind: str                  # "param" | "function" | "llm"
    payload: dict = field(default_factory=dict)
    reason: str = ""


class PatchExecutor:
    """确定性 patch 执行器（不调用 LLM）。"""

    def __init__(self, language: str = "javascript"):
        self.language = language

    def apply(self, plans: list[PatchPlan], current_code: str) -> CodeChange | None:
        """尝试确定性应用一组 plan。

        返回 CodeChange 表示成功（无需 LLM）；
        返回 None 表示存在需要 LLM 的 plan 或应用失败，应由调用方走 CodeWriter。
        """
        if not plans:
            return None
        # 任何需要 LLM 的 plan → 交给 CodeWriter
        if any(p.kind in ("llm", "function") for p in plans):
            return None

        new_code = current_code
        for p in plans:
            if p.kind == "param":
                ok, new_code = self._apply_param(new_code, p.payload)
                if not ok:
                    logger.warning(f"[PatchExecutor] param 应用失败，退回 LLM: {p.payload}")
                    return None
            else:
                # 未知 kind，保守退回 LLM
                return None

        change = CodeChange(language=self.language, full_code=new_code)
        change.syntax_ok, change.error = self._syntax_check(new_code)
        change.dry_run_ok = change.syntax_ok
        return change

    # ───────────── 确定性 patch 实现 ─────────────

    def _apply_param(self, code: str, payload: dict) -> tuple[bool, str]:
        """修改 `// ==PARAMS==` 标注块中的 PARAMS.<KEY> = <VALUE>。

        payload: {"key": "AGGRESSION", "value": 0.8}
        找不到 PARAMS 块或 key → 失败（退回 LLM）。
        """
        key = str(payload.get("key", "")).strip()
        if not key:
            return False, code
        value = payload.get("value", "")
        if isinstance(value, (dict, list)):
            import json as _json
            value = _json.dumps(value, ensure_ascii=False)
        else:
            value = str(value)

        # 定位 PARAMS 块
        m = re.search(r"//\s*==PARAMS==(.*?)//\s*==/PARAMS==", code, flags=re.DOTALL)
        if not m:
            return False, code
        block = m.group(1)
        # 在块内替换 KEY: ...
        pat = re.compile(rf"({re.escape(key)}\s*:\s*)([^\n,;]+)")
        if not pat.search(block):
            return False, code
        new_block = pat.sub(lambda mo: f"{mo.group(1)}{value}", block, count=1)
        new_code = code[:m.start(1)] + new_block + code[m.end(1):]
        return True, new_code

    # ───────────── 语法校验（best effort）─────────────

    def _syntax_check(self, code: str) -> tuple[bool, str]:
        try:
            if self.language == "python":
                compile(code, "<strategy>", "exec")
                return True, ""
            elif self.language == "javascript":
                tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".js", delete=False, encoding="utf-8")
                tmp.write(code)
                tmp.close()
                try:
                    import subprocess
                    r = subprocess.run(["node", "--check", tmp.name],
                                      capture_output=True, text=True, timeout=10)
                    if r.returncode != 0:
                        return False, r.stderr
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
                return True, ""
            return True, ""
        except FileNotFoundError:
            return True, ""   # node 没装，跳过
        except Exception as e:
            return False, str(e)
