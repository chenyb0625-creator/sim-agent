"""
策略版本管理 + 自动回滚 — P0.5 核心。

设计（AGENTS.md §9）：
  - 每次成功提交生成一个 StrategyVersion（可评估、可追踪、可回滚）。
  - 版本状态：candidate / active / accepted / rejected / rolled_back。
  - 两类回滚：
      * hard failure  → 立即回滚（syntax/runtime/submit rejected/illegal spike）
      * soft regression → 在 evaluation window 后比较 KPI，带噪声容忍再决定。

注意：score 有噪声，禁止简单 `if score < old: rollback()`。
"""

from __future__ import annotations

import time
import logging
from dataclasses import dataclass, field
from typing import Any

from .strategist import Tactic

logger = logging.getLogger(__name__)


@dataclass
class StrategyVersion:
    """一次策略版本（可评估、可回滚）。"""
    version_id: str
    parent_version: str
    source_snapshot_id: str
    tactic: Tactic
    patch_summary: str
    code: str
    validation_result: str          # "ok" | error message
    created_at: float
    source_tick: int = 0            # 决策产生时的 tick（软回归评估用）
    metrics_before: dict = field(default_factory=dict)
    metrics_after: list = field(default_factory=list)   # 采样序列
    status: str = "candidate"        # candidate|active|accepted|rejected|rolled_back
    evaluation_window: int = 5


class VersionManager:
    """策略版本管理器。"""

    def __init__(self):
        self.versions: dict[str, StrategyVersion] = {}
        self.active_version: str | None = None
        self._counter = 0

    # ───────────── 创建 ─────────────

    def create_version(
        self, *, parent_version: str, source_snapshot_id: str,
        tactic: Tactic, patch_summary: str, code: str,
        validation_result: str, metrics_before: dict, evaluation_window: int = 5,
        source_tick: int = 0,
    ) -> StrategyVersion:
        self._counter += 1
        vid = f"v{self._counter:04d}"
        v = StrategyVersion(
            version_id=vid, parent_version=parent_version,
            source_snapshot_id=source_snapshot_id, source_tick=source_tick, tactic=tactic,
            patch_summary=patch_summary, code=code,
            validation_result=validation_result, created_at=time.time(),
            metrics_before=dict(metrics_before), status="candidate",
            evaluation_window=evaluation_window,
        )
        self.versions[vid] = v
        # 旧的 active 版本保持 active（等评估），新版本成为当前 active
        if self.active_version is not None:
            old = self.versions[self.active_version]
            if old.status == "candidate":
                old.status = "active"
        self.active_version = vid
        return v

    # ───────────── 采样 / 评估 ─────────────

    def record_metrics(self, version_id: str, metrics: dict) -> None:
        v = self.versions.get(version_id)
        if v is not None:
            v.metrics_after.append(metrics)

    def evaluate_soft(
        self, version_id: str, *, metric_key: str = "score",
        window: int | None = None, tolerance: float = 0.1,
    ) -> str:
        """软回归评估。

        返回 "accepted" | "rolled_back" | "pending"。
        带噪声容忍：delta >= -tolerance 视为可接受。
        """
        v = self.versions.get(version_id)
        if v is None:
            return "pending"
        window = window or v.evaluation_window
        if len(v.metrics_after) < window:
            return "pending"

        before = float(v.metrics_before.get(metric_key, 0.0))
        after = float(v.metrics_after[-1].get(metric_key, 0.0))
        delta = after - before
        logger.info(f"[Version] {version_id} 软评估: before={before:.2f} after={after:.2f} "
                    f"delta={delta:+.2f} tol={tolerance}")
        if delta >= -tolerance:
            v.status = "accepted"
            return "accepted"
        # 回归 → 回滚
        self.rollback(version_id)
        return "rolled_back"

    # ───────────── 回滚 ─────────────

    def rollback(self, version_id: str) -> str:
        """回滚指定版本，返回父版本代码（供重新提交）。"""
        v = self.versions.get(version_id)
        if v is None:
            return ""
        parent = v.parent_version
        v.status = "rolled_back"
        if parent and parent in self.versions:
            self.active_version = parent
            self.versions[parent].status = "active"
            logger.warning(f"[Version] 回滚 {version_id} -> {parent}")
            return self.versions[parent].code
        self.active_version = None
        logger.warning(f"[Version] 回滚 {version_id}（无父版本）")
        return ""

    def hard_rollback(self, version_id: str) -> str:
        """硬失败立即回滚（同 rollback，语义区分）。"""
        return self.rollback(version_id)
