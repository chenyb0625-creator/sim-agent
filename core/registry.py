"""
Adapter 注册表 — 统一管理所有平台 adapter。

用法：
    from core.registry import registry

    # 注册
    registry.register("agentank", AgenTankAdapter)

    # 创建
    adapter = registry.create("agentank", config={...})

    # 列出所有
    registry.list_platforms()

支持自动发现：import adapters 包时会自动注册带 @register 装饰器的 adapter。
"""

from __future__ import annotations

import importlib
import logging
from typing import Type

from .base_adapter import BaseAdapter

logger = logging.getLogger(__name__)


class AdapterRegistry:
    """adapter 注册表（单例）。"""

    def __init__(self):
        self._adapters: dict[str, Type[BaseAdapter]] = {}
        self._auto_discovered = False

    def register(self, name: str, cls: Type[BaseAdapter]) -> None:
        """注册一个 adapter 类。"""
        if not issubclass(cls, BaseAdapter):
            raise TypeError(f"{cls} 不是 BaseAdapter 子类")
        self._adapters[name] = cls
        logger.debug(f"[Registry] 注册 adapter: {name} -> {cls.__name__}")

    def create(self, name: str, config: dict) -> BaseAdapter:
        """创建指定平台的 adapter 实例。"""
        self._ensure_discovered()
        if name not in self._adapters:
            raise KeyError(f"未注册的平台: {name}，已注册: {self.list_platforms()}")
        cls = self._adapters[name]
        cfg = {"name": name, **config}
        return cls(cfg)

    def list_platforms(self) -> list[str]:
        """列出所有已注册平台。"""
        self._ensure_discovered()
        return list(self._adapters.keys())

    def is_registered(self, name: str) -> bool:
        self._ensure_discovered()
        return name in self._adapters

    def _ensure_discovered(self) -> None:
        """自动发现 adapters 包里所有 adapter。"""
        if self._auto_discovered:
            return
        self._auto_discovered = True
        try:
            importlib.import_module("adapters")
        except ImportError:
            pass


# 全局单例
registry = AdapterRegistry()


def register_platform(name: str):
    """装饰器：注册一个平台 adapter。

    用法：
        @register_platform("agentank")
        class AgenTankAdapter(BaseAdapter):
            ...
    """
    def decorator(cls: Type[BaseAdapter]) -> Type[BaseAdapter]:
        registry.register(name, cls)
        return cls
    return decorator
