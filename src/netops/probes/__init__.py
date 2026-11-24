"""监控探测器包。

``discover_probes()`` 会遍历本包下的所有模块，import 即完成 ``@register_probe``
注册——新增探测类型不需要改动任何调度代码。
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from netops.core.contracts import REGISTRY, Probe

__all__ = ["REGISTRY", "all_probes", "discover_probes"]

_log = logging.getLogger(__name__)


def discover_probes(package: str = "netops.probes") -> None:
    """遍历 ``package`` 下的模块，import 即完成注册。

    与 ``core/contracts.py`` 的 ``_Registry.discover`` 同一写法：跳过私有模块
    与子包，避免把辅助脚本当成探测器加载。
    """
    pkg = importlib.import_module(package)
    for info in pkgutil.iter_modules(pkg.__path__):
        if not info.ispkg and not info.name.startswith("_"):
            importlib.import_module(f"{package}.{info.name}")
            _log.debug("已加载探测器模块 %s.%s", package, info.name)


def all_probes() -> dict[str, type[Probe]]:
    """返回已注册探测器的副本，键为 ``type_id``。"""
    return dict(REGISTRY.probes)
