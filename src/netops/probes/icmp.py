"""ICMP 探测器：调用系统 ``ping`` 判断目标是否可达。

本模块只做两件事：把 ``cfg`` 校验成 ``run_ping`` 需要的参数，把 ``PingResult``
翻译成面向用户的中文 ``ProbeResult``。真正的命令构造与输出解析在
``netops.platform_.os_layer``，因此这里不出现任何平台判断。

``run_ping`` 是阻塞函数，统一通过 ``asyncio.to_thread`` 挪到工作线程，
监控进程的事件循环不会被 ping 子进程拖住。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, ClassVar

from netops.core.contracts import ProbeResult, register_probe
from netops.core.monitor_db import MonitorTarget
from netops.platform_.os_layer import (
    DEFAULT_PING_PACKET_SIZE,
    DEFAULT_PING_TIMEOUT_MS,
    CommandError,
    run_ping,
)

__all__ = ["IcmpProbe"]

_log = logging.getLogger(__name__)

#: 探测器对单次探测次数的上限：监控场景不需要更多，避免频繁探测打高设备。
MAX_COUNT = 5
#: ``timeout_ms`` 的允许区间，与 ``os_layer.run_ping`` 的校验保持一致。
MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 10_000
#: ICMP 载荷长度上限（IPv4 报文最大 65535 字节减去 IP / ICMP 头部）。
MIN_PACKET_SIZE = 1
MAX_PACKET_SIZE = 65_507
#: 子进程总超时至少留这么久，保证单包探测不会被过早杀掉。
MIN_PROCESS_TIMEOUT_S = 10.0


@register_probe()
class IcmpProbe:
    """ICMP 连通性探测器。"""

    type_id: ClassVar[str] = "icmp"
    label: ClassVar[str] = "ICMP 连通性探测"

    config_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "title": "ICMP 探测参数",
        "properties": {
            "count": {
                "type": "integer",
                "title": "探测次数",
                "description": "单次探测发送的 ICMP 回显请求数量，次数越多越能反映丢包情况。",
                "default": 1,
                "minimum": 1,
                "maximum": MAX_COUNT,
            },
            "timeout_ms": {
                "type": "integer",
                "title": "单包等待（毫秒）",
                "description": "每个回显请求的等待时间，超时未回包即判定为丢包。",
                "default": DEFAULT_PING_TIMEOUT_MS,
                "minimum": MIN_TIMEOUT_MS,
                "maximum": MAX_TIMEOUT_MS,
            },
            "packet_size": {
                "type": "integer",
                "title": "载荷长度（字节）",
                "description": "ICMP 数据部分长度，默认 56 字节，可留空使用默认值。",
                "default": DEFAULT_PING_PACKET_SIZE,
                "minimum": MIN_PACKET_SIZE,
                "maximum": MAX_PACKET_SIZE,
            },
        },
    }

    async def check(self, target: MonitorTarget, cfg: dict[str, Any]) -> ProbeResult:
        """执行一次 ICMP 探测。

        参数非法时返回失败结果而不是抛异常；``asyncio.CancelledError``
        原样抛出，保证上层取消探测时能立即生效。
        """
        address = target.address.strip()
        if not address:
            return ProbeResult(ok=False, detail="目标地址不能为空")
        try:
            count = _int_param(
                cfg.get("count"),
                name="count",
                default=1,
                minimum=1,
                maximum=MAX_COUNT,
            )
            timeout_ms = _int_param(
                cfg.get("timeout_ms"),
                name="timeout_ms",
                default=DEFAULT_PING_TIMEOUT_MS,
                minimum=MIN_TIMEOUT_MS,
                maximum=MAX_TIMEOUT_MS,
            )
            packet_size = _int_param(
                cfg.get("packet_size"),
                name="packet_size",
                default=DEFAULT_PING_PACKET_SIZE,
                minimum=MIN_PACKET_SIZE,
                maximum=MAX_PACKET_SIZE,
            )
        except ValueError as exc:
            return ProbeResult(ok=False, detail=f"参数不合法：{exc}")

        process_timeout_s = max(
            MIN_PROCESS_TIMEOUT_S,
            count * timeout_ms / 1000.0 + 2.0,
        )
        try:
            result = await asyncio.to_thread(
                run_ping,
                address,
                count=count,
                timeout_ms=timeout_ms,
                packet_size=packet_size,
                process_timeout_s=process_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except CommandError as exc:
            _log.warning("ICMP 探测 %s 失败：%s", address, exc)
            return ProbeResult(ok=False, detail=str(exc) or "命令执行失败")
        except Exception as exc:
            _log.exception("ICMP 探测 %s 出现未预期异常", address)
            return ProbeResult(ok=False, detail=f"探测异常：{exc}")

        latency_ms = result.avg_ms
        metrics: dict[str, Any] = {
            "rtt_ms": latency_ms,
            "loss": result.packet_loss,
        }
        if not result.ok:
            detail = "超时" if result.packet_loss >= 100 else f"丢包 {result.packet_loss:.0f}%"
            return ProbeResult(ok=False, detail=detail, metrics=metrics)
        detail = f"回包 {latency_ms:.1f}ms" if latency_ms is not None else "收到回包"
        return ProbeResult(ok=True, latency_ms=latency_ms, detail=detail, metrics=metrics)


def _int_param(
    value: object,
    *,
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    """把配置值转成闭区间内的整数，非法时抛出中文 ``ValueError``。"""
    if value is None or value == "":
        number = default
    else:
        if isinstance(value, bool):
            raise ValueError(f"{name} 必须是整数")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{name} 必须是整数")
        try:
            number = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ValueError(f"{name} 必须是整数") from None
    if not minimum <= number <= maximum:
        raise ValueError(f"{name} 必须在 {minimum}-{maximum} 之间")
    return number
