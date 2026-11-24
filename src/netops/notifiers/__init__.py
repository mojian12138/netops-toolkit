"""告警推送渠道包。

``discover_notifiers()`` 会遍历本包下的所有模块，import 即完成
``@register_notifier`` 注册——新增渠道不需要改动任何调度代码。
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from netops.core.contracts import REGISTRY, Notifier

__all__ = ["REGISTRY", "all_notifiers", "discover_notifiers"]

_log = logging.getLogger(__name__)


def discover_notifiers(package: str = "netops.notifiers") -> None:
    """遍历 ``package`` 下的模块，import 即完成注册。

    与 ``core/contracts.py`` 的 ``_Registry.discover`` 同一写法：跳过私有模块
    与子包，避免把辅助脚本当成推送渠道加载。
    """
    pkg = importlib.import_module(package)
    for info in pkgutil.iter_modules(pkg.__path__):
        if not info.ispkg and not info.name.startswith("_"):
            importlib.import_module(f"{package}.{info.name}")
            _log.debug("已加载推送渠道模块 %s.%s", package, info.name)


def all_notifiers() -> dict[str, type[Notifier]]:
    """返回已注册推送渠道的副本，键为 ``channel_id``。"""
    return dict(REGISTRY.notifiers)
