"""监控探测器单测：ICMP 用假 ``run_ping``，TCP 用本地回环服务，均不访问外网。"""

from __future__ import annotations

import asyncio
import socket
from typing import Any

import pytest

from netops.core.contracts import REGISTRY, Probe
from netops.core.monitor_db import MonitorTarget
from netops.platform_.os_layer import CommandError, PingResult
from netops.probes import all_probes, discover_probes
from netops.probes import icmp as icmp_module
from netops.probes import tcp as tcp_module
from netops.probes.icmp import IcmpProbe
from netops.probes.tcp import TcpProbe

ICMP = "icmp"
TCP = "tcp"


def _target(
    probe_type: str,
    params: dict[str, Any] | None = None,
    *,
    address: str = "127.0.0.1",
) -> MonitorTarget:
    return MonitorTarget(
        id=1,
        name="测试目标",
        address=address,
        probe_type=probe_type,
        params=params or {},
    )


def _ping_result(*, received: int, loss: float, avg_ms: float | None) -> PingResult:
    return PingResult(
        target="127.0.0.1",
        replies=(),
        transmitted=1,
        received=received,
        packet_loss=loss,
        min_ms=avg_ms,
        avg_ms=avg_ms,
        max_ms=avg_ms,
    )


# ---------------------------------------------------------------------------
# 注册与 Schema
# ---------------------------------------------------------------------------


def test_discover_registers_builtin_probes() -> None:
    discover_probes()
    probes = all_probes()
    assert probes["icmp"] is IcmpProbe
    assert probes["tcp"] is TcpProbe


def test_all_probes_returns_copy() -> None:
    discover_probes()
    probes = all_probes()
    probes.clear()
    assert all_probes(), "all_probes 必须返回副本，不能清空全局注册表"


def test_probes_satisfy_contract() -> None:
    discover_probes()
    assert isinstance(IcmpProbe(), Probe)
    assert isinstance(TcpProbe(), Probe)
    for cls in all_probes().values():
        assert isinstance(cls.type_id, str) and cls.type_id
        assert cls.config_schema["type"] == "object"


def test_icmp_config_schema_has_ui_fields() -> None:
    props = IcmpProbe.config_schema["properties"]
    for name in ("count", "timeout_ms", "packet_size"):
        spec = props[name]
        assert spec["type"] == "integer"
        for key in ("title", "description", "default", "minimum", "maximum"):
            assert key in spec, f"{name} 缺少 {key}"


def test_tcp_config_schema_requires_port() -> None:
    schema = TcpProbe.config_schema
    assert schema["required"] == ["port"]
    assert schema["properties"]["port"]["minimum"] == 1
    assert schema["properties"]["port"]["maximum"] == 65535


# ---------------------------------------------------------------------------
# ICMP
# ---------------------------------------------------------------------------


async def test_icmp_success(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_run_ping(target: str, **kwargs: Any) -> PingResult:
        calls.append((target, kwargs))
        return _ping_result(received=1, loss=0.0, avg_ms=12.34)

    monkeypatch.setattr(icmp_module, "run_ping", fake_run_ping)

    result = await IcmpProbe().check(_target(ICMP), {"count": 2})

    assert result.ok is True
    assert result.latency_ms == pytest.approx(12.34)
    assert result.detail == "回包 12.3ms"
    assert result.metrics["rtt_ms"] == pytest.approx(12.34)
    assert result.metrics["loss"] == 0.0
    assert len(calls) == 1
    address, kwargs = calls[0]
    assert address == "127.0.0.1"
    assert kwargs["count"] == 2
    assert kwargs["timeout_ms"] == 1000
    assert kwargs["packet_size"] == 56
    assert kwargs["process_timeout_s"] >= 10.0


async def test_icmp_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        icmp_module,
        "run_ping",
        lambda target, **kwargs: _ping_result(received=0, loss=100.0, avg_ms=None),
    )

    result = await IcmpProbe().check(_target(ICMP), {})

    assert result.ok is False
    assert result.latency_ms is None
    assert result.detail == "超时"
    assert result.metrics["loss"] == 100.0


async def test_icmp_command_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_ping(target: str, **kwargs: Any) -> PingResult:
        raise CommandError("命令执行超时（1.0s）：/sbin/ping")

    monkeypatch.setattr(icmp_module, "run_ping", fake_run_ping)

    result = await IcmpProbe().check(_target(ICMP), {})

    assert result.ok is False
    assert result.detail == "命令执行超时（1.0s）：/sbin/ping"


async def test_icmp_empty_address() -> None:
    result = await IcmpProbe().check(_target(ICMP, address="   "), {})
    assert result.ok is False
    assert result.detail == "目标地址不能为空"


@pytest.mark.parametrize(
    "cfg",
    [
        {"count": 0},
        {"count": 6},
        {"count": "abc"},
        {"timeout_ms": 99},
        {"timeout_ms": 10_001},
        {"packet_size": 0},
        {"packet_size": 1.5},
    ],
)
async def test_icmp_invalid_params(
    monkeypatch: pytest.MonkeyPatch,
    cfg: dict[str, Any],
) -> None:
    def fail_run_ping(*args: Any, **kwargs: Any) -> PingResult:
        raise AssertionError("参数校验失败时不应执行 ping")

    monkeypatch.setattr(icmp_module, "run_ping", fail_run_ping)

    result = await IcmpProbe().check(_target(ICMP), cfg)

    assert result.ok is False
    assert result.detail.startswith("参数不合法：")


async def test_icmp_cancelled_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_ping(target: str, **kwargs: Any) -> PingResult:
        raise asyncio.CancelledError

    monkeypatch.setattr(icmp_module, "run_ping", fake_run_ping)

    with pytest.raises(asyncio.CancelledError):
        await IcmpProbe().check(_target(ICMP), {})


# ---------------------------------------------------------------------------
# TCP
# ---------------------------------------------------------------------------


async def _close_immediately(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    writer.close()
    await writer.wait_closed()


async def test_tcp_success() -> None:
    server = await asyncio.start_server(_close_immediately, "127.0.0.1", 0)
    sockets = server.sockets
    assert sockets
    port = int(sockets[0].getsockname()[1])
    try:
        result = await TcpProbe().check(_target(TCP), {"port": port})
    finally:
        server.close()
        await server.wait_closed()

    assert result.ok is True
    assert result.latency_ms is not None
    assert 0 <= result.latency_ms < 2000
    assert result.detail.startswith("连接成功")
    assert result.metrics == {"port": port}


async def test_tcp_connection_refused() -> None:
    server = await asyncio.start_server(_close_immediately, "127.0.0.1", 0)
    sockets = server.sockets
    assert sockets
    port = int(sockets[0].getsockname()[1])
    server.close()
    await server.wait_closed()

    result = await TcpProbe().check(_target(TCP), {"port": port})

    assert result.ok is False
    assert result.detail == "连接被拒绝"
    assert result.metrics == {"port": port}


async def test_tcp_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_open_connection(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(tcp_module.asyncio, "open_connection", fake_open_connection)

    result = await TcpProbe().check(_target(TCP), {"port": 80, "timeout_s": 0.2})

    assert result.ok is False
    assert result.detail == "超时"


async def test_tcp_dns_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_open_connection(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(tcp_module.asyncio, "open_connection", fake_open_connection)

    result = await TcpProbe().check(_target(TCP, address="none.invalid"), {"port": 443})

    assert result.ok is False
    assert result.detail == "域名解析失败"


async def test_tcp_network_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_open_connection(*args: Any, **kwargs: Any) -> Any:
        raise OSError(51, "Network is unreachable")

    monkeypatch.setattr(tcp_module.asyncio, "open_connection", fake_open_connection)

    result = await TcpProbe().check(_target(TCP), {"port": 443})

    assert result.ok is False
    assert result.detail.startswith("网络不可达：")
    assert "Network is unreachable" in result.detail


@pytest.mark.parametrize(
    "cfg",
    [
        {},
        {"port": 0},
        {"port": 65_536},
        {"port": "abc"},
        {"port": 80, "timeout_s": 0.1},
        {"port": 80, "timeout_s": 31},
    ],
)
async def test_tcp_invalid_params(
    monkeypatch: pytest.MonkeyPatch,
    cfg: dict[str, Any],
) -> None:
    async def fail_open_connection(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("参数校验失败时不应建立连接")

    monkeypatch.setattr(tcp_module.asyncio, "open_connection", fail_open_connection)

    result = await TcpProbe().check(_target(TCP), cfg)

    assert result.ok is False
    assert result.detail.startswith("参数不合法：")


async def test_tcp_empty_address() -> None:
    result = await TcpProbe().check(_target(TCP, address=""), {"port": 80})
    assert result.ok is False
    assert result.detail == "目标地址不能为空"


def test_discover_is_idempotent() -> None:
    discover_probes()
    discover_probes()
    assert {"icmp", "tcp"} <= set(all_probes())


def test_registry_has_expected_probe_types() -> None:
    discover_probes()
    # 用子集断言，后续新增探测器（http / snmp 等）时本用例仍然成立。
    assert {"icmp", "tcp"} <= set(REGISTRY.probes)
