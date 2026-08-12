"""
提交器 — 把生成的策略代码提交回比赛平台。

每个 adapter 实现 submit()，这里提供通用流程和日志。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from .code_writer import CodeChange

logger = logging.getLogger(__name__)


@dataclass
class SubmitResult:
    success: bool
    message: str = ""
    version: str = ""        # 平台返回的版本号/提交ID
    accepted: bool = False   # 平台是否接受
    timestamp: float = 0.0


class Submitter:
    """通用提交流程。"""

    def __init__(self, snapshot_dir: Path | None = None):
        self.snapshot_dir = snapshot_dir or Path("runtime/snapshots")
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._version = 0

    def snapshot(self, change: CodeChange, tactic_summary: str = "") -> Path:
        """保存代码快照，便于回溯。"""
        self._version += 1
        ts = time.strftime("%Y%m%d_%H%M%S")
        suffix = ".py" if change.language == "python" else ".js"
        path = self.snapshot_dir / f"v{self._version:04d}_{ts}{suffix}"
        header = f"/* tactic: {tactic_summary} | syntax_ok={change.syntax_ok} dry_ok={change.dry_run_ok} */\n"
        path.write_text(header + change.full_code, encoding="utf-8")
        return path

    def guard(self, change: CodeChange) -> tuple[bool, str]:
        """提交前安全检查。"""
        if not change.syntax_ok:
            return False, f"语法校验未通过: {change.error}"
        if not change.full_code.strip():
            return False, "空代码"
        # 防止危险操作（简单关键词检查，可扩展）
        dangerous = ["rm -rf", "shutdown", "format ", "del /f"]
        for kw in dangerous:
            if kw in change.full_code.lower():
                return False, f"检测到危险关键词: {kw}"
        return True, "ok"
