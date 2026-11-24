"""监控引擎进程入口：``python -m netops.netmon``。

与 UI 进程完全独立（**不 import PyQt**）：UI 关闭、崩溃都不影响告警。

用法::

    python -m netops.netmon                 # 前台常驻，Ctrl-C 退出
    python -m netops.netmon --once          # 跑一轮就退出（自检 / launchd 探活）
    python -m netops.netmon --status        # 打印引擎心跳与目标状态后退出
    python -m netops.netmon --foreground    # 与默认行为一致，保留给 launchd plist 兼容

退出码：0 正常，1 参数或配置错误，2 数据库不可用，130 被 Ctrl-C 中断。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Any

from netops.core.config import AppConfig, ConfigError, default_config, load_config
from netops.core.db import Database
from netops.core.monitor_db import MonitorStore
from netops.core.scheduler import MonitorEngine, engine_status
from netops.platform_.os_layer import data_dir
from netops.utils.logging_setup import setup_logging

__all__ = ["main", "run_engine", "StatusReport"]

_log = logging.getLogger("netops.netmon")

DB_FILENAME = "netops.sqlite3"


class StatusReport(dict):
    """``--status`` 的返回结构：既是 dict，也便于直接打印。"""


def _paths(config_path: Path | None) -> tuple[Path, Path]:
    """返回 (数据目录, 配置文件路径)。"""
    directory = data_dir()
    path = config_path or (directory / "config.yaml")
    return directory, path


def _open_store(directory: Path) -> MonitorStore:
    database = Database(directory / DB_FILENAME)
    database.connect()
    return MonitorStore(database)


def _load_config(path: Path) -> AppConfig:
    try:
        return load_config(path)
    except ConfigError as exc:
        _log.error("配置文件不可用，改用内置默认值：%s", exc)
        return default_config()


def engine_status_report(store: MonitorStore, config: AppConfig) -> StatusReport:
    """汇总引擎心跳与目标状态，供 ``--status`` 与 UI 状态栏使用。"""
    report = StatusReport(engine_status(store))
    states = store.states()
    rows: list[dict[str, Any]] = []
    for target in store.targets():
        state = states.get(target.id)
        rows.append(
            {
                "id": target.id,
                "name": target.name,
                "endpoint": target.endpoint,
                "probe_type": target.probe_type,
                "enabled": target.enabled,
                "state": state.state if state else "UNKNOWN",
                "last_check_ts": state.last_check_ts if state else None,
                "latency_ms": state.last_latency_ms if state else None,
                "detail": state.last_detail if state else "",
            }
        )
    report["targets"] = rows
    report["queue"] = store.queue_counts()
    report["config_path"] = str(config.source_path) if config.source_path else "（内置默认值）"
    return report


async def run_engine(
    *,
    config: AppConfig,
    store: MonitorStore,
    stop: asyncio.Event | None = None,
    max_ticks: int | None = None,
    config_path: Path | None = None,
) -> int:
    """常驻运行监控引擎，返回 0。``max_ticks`` 只跑指定轮数（测试 / ``--once``）。"""
    event = stop or asyncio.Event()
    engine = MonitorEngine(config=config, store=store, config_path=config_path)
    _log.info(
        "监控引擎启动：%s 个目标，并发上限 %s，配置 %s",
        engine.reload_targets(),
        config.monitor.max_concurrency,
        config.source_path or "（默认）",
    )
    try:
        await engine.serve(event, max_ticks=max_ticks)
    finally:
        total = sum(1 for _ in engine.runtimes)
        _log.info("监控引擎退出，残留目标 %s 个", total)
    return 0


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # pragma: no cover - 非 POSIX
            signal.signal(sig, lambda *_: stop.set())


async def _run_once(
    *, config: AppConfig, store: MonitorStore, config_path: Path | None = None
) -> int:
    """``--once``：跑一轮就退。信号处理器必须在事件循环内安装。"""
    stop = asyncio.Event()
    _install_signal_handlers(stop)
    return await run_engine(
        config=config, store=store, stop=stop, max_ticks=1, config_path=config_path
    )


async def _run_forever(
    *, config: AppConfig, store: MonitorStore, config_path: Path | None = None
) -> int:
    stop = asyncio.Event()
    _install_signal_handlers(stop)
    return await run_engine(config=config, store=store, stop=stop, config_path=config_path)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="netops.netmon", description="NetOps 监控告警引擎（独立进程，无 GUI）"
    )
    parser.add_argument("--config", type=Path, default=None, help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="只跑一轮探测后退出")
    parser.add_argument("--status", action="store_true", help="打印引擎状态与目标列表后退出")
    parser.add_argument("--foreground", action="store_true", help="前台运行（默认行为）")
    parser.add_argument("--log-level", default="", help="覆盖日志级别：DEBUG/INFO/WARNING/ERROR")
    parser.add_argument("--data-dir", type=Path, default=None, help="覆盖数据目录")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    directory = args.data_dir or data_dir()
    _, config_path = _paths(args.config)
    config = _load_config(config_path)
    setup_logging(
        level=args.log_level or config.app.log_level,
        directory=directory,
        filename="netmon.log",
        max_bytes=config.app.log_max_bytes,
        backup_count=config.app.log_backup_count,
    )

    try:
        store = _open_store(directory)
    except Exception as exc:  # noqa: BLE001 - 入口边界
        _log.error("数据库不可用：%s", exc)
        return 2

    if args.status:
        report = engine_status_report(store, config)
        _print_status(report)
        return 0

    if args.once:
        return asyncio.run(_run_once(config=config, store=store, config_path=config_path))

    try:
        return asyncio.run(_run_forever(config=config, store=store, config_path=config_path))
    except KeyboardInterrupt:  # pragma: no cover - 交互式退出
        return 130


def _print_status(report: StatusReport) -> None:
    """``--status`` 的输出：故意用 print——这是 CLI 交互，不违反日志规范。"""
    beat = report.get("heartbeat_ts")
    age = report.get("age_s")
    running = report.get("running")
    if beat and age is not None:
        print(
            f"引擎：运行中，心跳 {age:.0f}s 前" if running else f"引擎：心跳已过期（{age:.0f}s 前）"
        )
    else:
        print("引擎：从未启动")
    print(f"配置文件：{report.get('config_path')}")
    print(f"队列：{report.get('queue')}")
    print(f"{'ID':<4}{'名称':<18}{'地址':<24}{'探测':<6}{'状态':<10}延迟")
    for row in report.get("targets", []):
        latency = f"{row['latency_ms']:.1f}ms" if row["latency_ms"] else "—"
        print(
            f"{row['id']:<4}{row['name']:<18}{row['endpoint']:<24}"
            f"{row['probe_type']:<6}{row['state']:<10}{latency}"
        )
    print(f"共 {len(report.get('targets', []))} 个目标")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
