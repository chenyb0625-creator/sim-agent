"""
仿真比赛平台 adapter 基类 — 泛化框架的核心。

一个 adapter 封装"某个具体比赛平台"的全部对接逻辑：
  - 状态采集（从平台拿状态）
  - 状态解析（转成统一 GameState）
  - 代码提交（把生成好的策略代码推回平台）
  - 平台 API 文档（供 CodeWriter 参考）
  - 平台元信息（语言、tick 间隔、领域知识 key）

接新平台只需继承 BaseAdapter 并实现抽象方法，无需改动核心。
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .state_collector import StateCollector, GameState
from .code_writer import CodeChange
from .submitter import Submitter, SubmitResult
from .strategist import Tactic

logger = logging.getLogger(__name__)


@dataclass
class PlatformMeta:
    """平台元信息。"""
    name: str                       # "agentank" | "cfield" | "werewolf" | ...
    domain: str = "generic"        # 领域知识 key（对应 state_briefer.DOMAIN_KNOWLEDGE）
    language: str = "javascript"   # 策略代码语言
    tick_interval: float = 1.0     # 状态采集间隔
    decide_interval: int = 5       # 决策间隔
    api_docs: str = ""             # 平台 API 文档（注入 CodeWriter）
    template_code: str = ""        # 策略代码模板
    mock: bool = False             # mock 模式


class BaseAdapter(ABC):
    """仿真比赛平台 adapter 基类。

    接新平台：
      1. 继承 BaseAdapter
      2. 实现 create_collector / create_submitter
      3. 可选覆写 customize_runner / extra_knowledge
    """

    META: PlatformMeta = PlatformMeta(name="base")

    def __init__(self, config: dict):
        self.config = config
        self.meta = self._build_meta()

    def _build_meta(self) -> PlatformMeta:
        """从 config 构建元信息。"""
        m = PlatformMeta(
            name=self.config.get("name", self.META.name),
            domain=self.config.get("domain", self.META.domain),
            language=self.config.get("language", self.META.language),
            tick_interval=float(self.config.get("tick_interval", self.META.tick_interval)),
            decide_interval=int(self.config.get("decide_interval", self.META.decide_interval)),
            api_docs=self.config.get("api_docs", self.META.api_docs),
            template_code=self.config.get("template_code", self.META.template_code),
            mock=bool(self.config.get("mock", self.META.mock)),
        )
        return m

    @abstractmethod
    def create_collector(self) -> StateCollector:
        """创建状态采集器。"""
        ...

    @abstractmethod
    def create_submitter(self, snapshot_dir: Path) -> Submitter:
        """创建提交器。"""
        ...

    def create_submit_fn(self, submitter: Submitter) -> Callable[[CodeChange], SubmitResult]:
        """创建提交回调。默认调 submitter.submit。"""
        return submitter.submit

    def extra_knowledge(self) -> str:
        """额外注入的领域知识（可覆写）。"""
        return ""

    def customize_runner_config(self, config) -> None:
        """允许 adapter 修改 RunnerConfig。默认不修改。"""
        pass

    def safe_tactic(self) -> Tactic:
        """解析失败时的末级前安全策略（AGENTS.md §7.1 第4级）。

        默认保守 hold；各平台可覆写为符合自身规则的防御动作。
        """
        return Tactic(intent="hold", reason="adapter safe policy", source="safe")

    @property
    def spatial_renderer(self):
        """双状态表示用的空间渲染器（Phase E）。默认通用栅格，各平台可覆写。"""
        from .spatial import SpatialRenderer, GridConfig
        return SpatialRenderer(GridConfig(), domain=self.meta.domain)
