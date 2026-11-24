"""TCP 端口探测器：用普通 ``asyncio`` 连接判断服务端口是否可达。

只发起标准 TCP connect，不构造原始报文、无需提权。目标可以是 IPv4、
IPv6 或域名，地址解析交给 ``asyncio.open_connection``。

耗时统一用 ``time.monotonic()`` 计算，避免系统时间跳变影响监控延迟数据。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from typing import Any, ClassVar

from netops.core.contracts import ProbeResult, register_probe
from netops.core.monitor_db import MonitorTarget

__all__ = ["TcpProbe"]

_log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 3.0
MIN_TIMEOUT_S = 0.2
MAX_TIMEOUT_S = 30.0
MIN_PORT = 1
MAX_PORT = 65_535


@register_probe()
class TcpProbe:
    """TCP 端口连通性探测器。"""

    type_id: ClassVar[str] = "tcp"
    label: ClassVar[str] = "TCP 端口探测"

    config_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "title": "TCP 探测参数",
        "required": ["port"],
        "properties": {
            "port": {
                "type": "integer",
                "title": "目标端口",
                "description": "要探测的 TCP 服务端口。",
                "minimum": MIN_PORT,
                "maximum": MAX_PORT,
            },
            "timeout_s": {
                "type": "number",
                "title": "连接超时（秒）",
                "description": "建立 TCP 连接的最长等待时间。",
                "default": DEFAULT_TIMEOUT_S,
                "minimum": MIN_TIMEOUT_S,
                "maximum": MAX_TIMEOUT_S,
            },
        },
    }

    async def check(self, target: MonitorTarget, cfg: dict[str, Any]) -> ProbeResult:
        """执行一次 TCP 连接探测。

        参数非法时返回失败结果而不是抛异常；``asyncio.CancelledError``
        原样抛出，保证上层取消探测时能立即生效。
        """
        address = target.address.strip()
        if not address:
            return ProbeResult(ok=False, detail="目标地址不能为空")
        try:
            port = _port_param(cfg.get("port"))
            timeout_s = _timeout_param(cfg.get("timeout_s"))
        except ValueError as exc:
            return ProbeResult(ok=False, detail=f"参数不合法：{exc}")

        metrics = {"port": port}
        started = time.monotonic()
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(address, port),
                timeout=timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except ConnectionRefusedError:
            return ProbeResult(ok=False, detail="连接被拒绝", metrics=metrics)
        except TimeoutError:
            return ProbeResult(ok=False, detail="超时", metrics=metrics)
        except socket.gaierror:
            return ProbeResult(ok=False, detail="域名解析失败", metrics=metrics)
        except OSError as exc:
            reason = exc.strerror or str(exc) or "未知错误"
            return ProbeResult(ok=False, detail=f"网络不可达：{reason}", metrics=metrics)
        except Exception as exc:
            _log.exception("TCP 探测 %s:%s 出现未预期异常", address, port)
            return ProbeResult(ok=False, detail=f"探测异常：{exc}", metrics=metrics)

        latency_ms = (time.monotonic() - started) * 1000.0
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return ProbeResult(
            ok=True,
            latency_ms=latency_ms,
            detail=f"连接成功 {latency_ms:.1f}ms",
            metrics=metrics,
        )


def _port_param(value: object) -> int:
    """校验必填端口，非法时抛出中文 ``ValueError``。"""
    if value is None or value == "":
        raise ValueError("port 必填")
    if isinstance(value, bool):
        raise ValueError("port 必须是整数")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("port 必须是整数")
    try:
        port = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("port 必须是整数") from None
    if not MIN_PORT <= port <= MAX_PORT:
        raise ValueError(f"port 必须在 {MIN_PORT}-{MAX_PORT} 之间")
    return port


def _timeout_param(value: object) -> float:
    """校验连接超时，非法时抛出中文 ``ValueError``。"""
    if value is None or value == "":
        return DEFAULT_TIMEOUT_S
    if isinstance(value, bool):
        raise ValueError("timeout_s 必须是数字")
    try:
        timeout_s = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("timeout_s 必须是数字") from None
    if not MIN_TIMEOUT_S <= timeout_s <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s 必须在 {MIN_TIMEOUT_S:g}-{MAX_TIMEOUT_S:g} 秒之间")
    return timeout_s
