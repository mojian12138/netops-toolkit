"""PushPlus 渠道单测：全部走 ``httpx.MockTransport``，不产生真实网络请求。"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from netops.core.contracts import REGISTRY, Notifier, NotifyMessage
from netops.core.secrets import KeyringSecrets
from netops.notifiers import all_notifiers, discover_notifiers
from netops.notifiers.pushplus import PushPlusNotifier, build_payload, parse_response

REF = "keyring:netops/pushplus"
TOKEN = "token-123"
CFG: dict[str, Any] = {
    "token_ref": REF,
    "channel": "wechat",
    "template": "html",
    "timeout_s": 5.0,
}

Handler = Callable[[httpx.Request], httpx.Response]


class _MemoryBackend:
    """内存钥匙串后端，行为与 ``tests/test_secrets.py`` 一致。"""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service_name: str, username: str) -> str | None:
        return self.store.get((service_name, username))

    def set_password(self, service_name: str, username: str, password: str) -> None:
        self.store[(service_name, username)] = password

    def delete_password(self, service_name: str, username: str) -> None:
        self.store.pop((service_name, username), None)


def _secrets(*, token: str | None = TOKEN) -> KeyringSecrets:
    secrets = KeyringSecrets(backend=_MemoryBackend())
    if token is not None:
        secrets.set(REF, token)
    return secrets


@pytest.fixture()
def secrets() -> KeyringSecrets:
    return _secrets()


def _notifier(handler: Handler, secrets: KeyringSecrets | None = None) -> PushPlusNotifier:
    return PushPlusNotifier(
        transport=httpx.MockTransport(handler),
        secrets=secrets or _secrets(),
    )


def _message() -> NotifyMessage:
    return NotifyMessage(
        title="核心交换机 DOWN",
        body="<p>10.0.0.1 连续 3 次探测失败</p>",
        severity="critical",
        refs={"target": "1"},
    )


# ---------------------------------------------------------------------------
# 注册与 Schema
# ---------------------------------------------------------------------------


def test_discover_registers_pushplus() -> None:
    discover_notifiers()
    notifiers = all_notifiers()
    assert notifiers["pushplus"] is PushPlusNotifier


def test_all_notifiers_returns_copy() -> None:
    discover_notifiers()
    notifiers = all_notifiers()
    notifiers.clear()
    assert all_notifiers(), "all_notifiers 必须返回副本，不能清空全局注册表"


def test_notifiers_satisfy_contract() -> None:
    discover_notifiers()
    assert isinstance(PushPlusNotifier(secrets=_secrets()), Notifier)
    for cls in all_notifiers().values():
        assert isinstance(cls.channel_id, str) and cls.channel_id
        assert cls.config_schema["type"] == "object"


def test_discover_is_idempotent() -> None:
    discover_notifiers()
    discover_notifiers()
    assert "pushplus" in all_notifiers()


def test_config_schema_mentions_keyring_and_enums() -> None:
    schema = PushPlusNotifier.config_schema
    props = schema["properties"]
    assert "keyring:netops/pushplus" in props["token_ref"]["description"]
    assert props["channel"]["enum"] == ["wechat", "webhook", "cp", "mail", "sms"]
    assert props["template"]["enum"] == ["html", "txt", "json", "markdown"]
    assert schema["required"] == ["token_ref"]


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def test_build_payload_defaults() -> None:
    payload = build_payload(NotifyMessage(title="", body=""), {}, TOKEN)

    assert payload == {
        "token": TOKEN,
        "title": "NetOps 告警",
        "content": "NetOps 告警",
        "template": "html",
        "channel": "wechat",
    }


def test_build_payload_keeps_html_and_topic() -> None:
    msg = NotifyMessage(title="  链路抖动  ", body="<b>丢包 40%</b>")
    payload = build_payload(
        msg,
        {"template": "markdown", "channel": "mail", "topic": " ops-group "},
        TOKEN,
    )

    assert payload["title"] == "链路抖动"
    assert payload["content"] == "<b>丢包 40%</b>"
    assert payload["template"] == "markdown"
    assert payload["channel"] == "mail"
    assert payload["topic"] == "ops-group"


def test_build_payload_falls_back_for_unknown_enum() -> None:
    payload = build_payload(_message(), {"channel": "pager", "template": "xml"}, TOKEN)
    assert payload["channel"] == "wechat"
    assert payload["template"] == "html"


def test_parse_response_success() -> None:
    result = parse_response({"code": 200, "msg": "ok", "data": "42"}, 200)
    assert result.ok is True
    assert result.error == ""
    assert result.retryable is False


def test_parse_response_business_error_uses_msg() -> None:
    result = parse_response({"code": 400, "msg": "token 无效"}, 200)
    assert result.ok is False
    assert result.error == "token 无效"
    assert result.retryable is False


def test_parse_response_http_500_is_retryable() -> None:
    result = parse_response({"code": 500, "msg": "服务繁忙"}, 500)
    assert result.ok is False
    assert result.retryable is True
    assert "服务繁忙" in result.error


def test_parse_response_http_401_is_not_retryable() -> None:
    result = parse_response({"code": 401, "msg": "token 无效"}, 401)
    assert result.ok is False
    assert result.retryable is False
    assert result.error == "token 无效"


# ---------------------------------------------------------------------------
# send
# ---------------------------------------------------------------------------


async def test_send_success(secrets: KeyringSecrets) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://www.pushplus.plus/send"
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 200, "msg": "ok", "data": "42"})

    result = await _notifier(handler, secrets).send(_message(), dict(CFG))

    assert result.ok is True
    assert result.error == ""
    assert len(seen) == 1
    assert seen[0] == {
        "token": TOKEN,
        "title": "核心交换机 DOWN",
        "content": "<p>10.0.0.1 连续 3 次探测失败</p>",
        "template": "html",
        "channel": "wechat",
    }


async def test_send_uses_defaults() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 200, "msg": "ok"})

    result = await _notifier(handler).send(
        NotifyMessage(title="", body=""),
        {"token_ref": REF},
    )

    assert result.ok is True
    assert seen[0]["title"] == "NetOps 告警"
    assert seen[0]["channel"] == "wechat"
    assert seen[0]["template"] == "html"


async def test_send_business_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 400, "msg": "token 无效"})

    result = await _notifier(handler).send(_message(), dict(CFG))

    assert result.ok is False
    assert result.error == "token 无效"
    assert result.retryable is False


async def test_send_timeout_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    result = await _notifier(handler).send(_message(), dict(CFG))

    assert result.ok is False
    assert result.retryable is True
    assert result.error.startswith("请求超时：")
    assert "timed out" in result.error


async def test_send_network_error_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    result = await _notifier(handler).send(_message(), dict(CFG))

    assert result.ok is False
    assert result.retryable is True
    assert result.error.startswith("网络不可达：")


async def test_send_http_429_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"code": 429, "msg": "请求过于频繁"})

    result = await _notifier(handler).send(_message(), dict(CFG))

    assert result.ok is False
    assert result.retryable is True
    assert "请求过于频繁" in result.error


async def test_send_http_401_is_not_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "msg": "token 无效"})

    result = await _notifier(handler).send(_message(), dict(CFG))

    assert result.ok is False
    assert result.retryable is False
    assert result.error == "token 无效"


@pytest.mark.parametrize(
    "cfg",
    [
        {},
        {"token_ref": ""},
        {"token_ref": "plain-token"},
        {"token_ref": "keyring:"},
    ],
)
async def test_send_without_secret_ref(cfg: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("未配置 token 时不应发起请求")

    result = await _notifier(handler, _secrets(token=None)).send(_message(), cfg)

    expected = "未配置 PushPlus token（应写成 keyring:service/key）"
    assert result.ok is False
    assert result.error == expected
    assert result.retryable is False


async def test_send_missing_key_is_not_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("钥匙串缺条目时不应发起请求")

    result = await _notifier(handler, _secrets(token=None)).send(_message(), {"token_ref": REF})

    assert result.ok is False
    assert result.retryable is False
    assert REF in result.error


async def test_send_accepts_injected_client() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 200, "msg": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = PushPlusNotifier(client, secrets=_secrets())
        result = await notifier.send(_message(), dict(CFG))
        assert client.is_closed is False

    assert result.ok is True
    assert seen[0]["token"] == TOKEN


def test_registry_has_expected_channel_ids() -> None:
    discover_notifiers()
    assert "pushplus" in REGISTRY.notifiers
