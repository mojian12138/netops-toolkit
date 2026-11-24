"""日志初始化：控制台 + 轮转文件，UI 与 netmon 共用一套格式。

约定：任何模块只用 ``logging.getLogger(__name__)``，不在别处配 handler。
入口（``netops.app`` / ``netops.netmon``）调用一次 ``setup_logging`` 即可。
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

__all__ = ["DEFAULT_FORMAT", "log_dir", "setup_logging"]

DEFAULT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def log_dir(base: Path) -> Path:
    """日志目录（不自动创建）。"""
    return base / "logs"


def setup_logging(
    *,
    level: str = "INFO",
    directory: Path | None = None,
    filename: str = "netops.log",
    max_bytes: int = 2_000_000,
    backup_count: int = 5,
    to_stderr: bool = True,
) -> Path | None:
    """装配根 logger，返回日志文件路径（``directory`` 为空时只打控制台）。

    重复调用是幂等的：先清掉自己加的 handler，避免测试里反复叠加导致一行日志打三遍。
    """
    resolved_level = str(level).upper()
    if resolved_level not in _LEVELS:
        resolved_level = "INFO"
    root = logging.getLogger()
    root.setLevel(resolved_level)
    for handler in list(root.handlers):
        if getattr(handler, "_netops_handler", False):
            root.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(DEFAULT_FORMAT)
    if to_stderr:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        stream._netops_handler = True  # type: ignore[attr-defined]
        root.addHandler(stream)

    if directory is None:
        return None
    target_dir = log_dir(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / filename
    file_handler = RotatingFileHandler(
        path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler._netops_handler = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)
    return path
