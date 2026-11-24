"""PushPlus 推送渠道：调用官方 ``/send`` 接口把告警送到微信等终端。

Token 只从系统钥匙串读取：配置里存 ``keyring:service/key`` 引用，真实值不落盘。
发送结果统一翻译成 ``SendResult``，可重试性按 HTTP 语义判定：

- 429 / 5xx：可重试（限流或服务端临时故障）；
- 其它 4xx：不可重试（Token 无效、参数错误等，重试也不会成功）；
- 网络超时 / 连接失败：可重试，交由通知队列做指数退避。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, ClassVar

import httpx

from netops.core.contracts import NotifyMessage, SendResult, register_notifier
from netops.core.secrets import KeyringSecrets, SecretError, is_secret_ref, parse_ref

__all__ = [
    "API_URL",
    "CHANNELS",
    "DEFAULT_CHANNEL",
    "DEFAULT_TEMPLATE",
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_TITLE",
    "MAX_TIMEOUT_S",
    "MIN_TIMEOUT_S",
    "TEMPLATES",
    "PushPlusNotifier",
    "build_payload",
    "parse_response",
]

_log = logging.getLogger(__name__)

API_URL = "https://www.pushplus.plus/send"
DEFAULT_TITLE = "NetOps 告警"
DEFAULT_CHANNEL = "wechat"
DEFAULT_TEMPLATE = "html"
DEFAULT_TIMEOUT_S = 10.0
MIN_TIMEOUT_S = 1.0
MAX_TIMEOUT_S = 60.0
#: 官方支持的推送渠道与消息模板。
CHANNELS = ("wechat", "webhook", "cp", "mail", "sms")
TEMPLATES = ("html", "txt", "json", "markdown")

#: ``token_ref`` 缺失或不是密钥引用时的固定文案。
_TOKEN_MISSING = "未配置 PushPlus token（应写成 keyring:service/key）"
#: 异常摘要最长保留的字符数，避免把整段报文塞进日志与通知队列。
_MAX_ERROR_CHARS = 160


@register_notifier()
class PushPlusNotifier:
    """PushPlus（微信推送）渠道。"""

    channel_id: ClassVar[str] = "pushplus"
    label: ClassVar[str] = "PushPlus（微信推送）"

    config_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "title": "PushPlus 推送配置",
        "required": ["token_ref"],
        "properties": {
            "token_ref": {
                "type": "string",
                "title": "Token 密钥引用",
                "description": "真实 token 存系统钥匙串，这里必须写成 keyring:netops/pushplus。",
                "default": "keyring:netops/pushplus",
                "pattern": "^keyring:",
            },
            "channel": {
                "type": "string",
                "title": "推送渠道",
                "description": "消息送达方式，默认微信公众号。",
                "enum": list(CHANNELS),
                "default": DEFAULT_CHANNEL,
            },
            "template": {
                "type": "string",
                "title": "消息模板",
                "description": "消息正文格式，HTML 模板可直接渲染告警卡片。",
                "enum": list(TEMPLATES),
                "default": DEFAULT_TEMPLATE,
            },
            "timeout_s": {
                "type": "number",
                "title": "请求超时（秒）",
                "description": "单次调用 PushPlus 接口的最长等待时间。",
                "default": DEFAULT_TIMEOUT_S,
                "minimum": MIN_TIMEOUT_S,
                "maximum": MAX_TIMEOUT_S,
            },
            "topic": {
                "type": "string",
                "title": "群组编码",
                "description": "一对多消息的群组编码，留空表示发给 Token 绑定的默认接收人。",
                "default": "",
            },
        },
    }

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        secrets: KeyringSecrets | None = None,
    ) -> None:
        """构造渠道。

        ``client`` / ``transport`` 供测试注入 ``httpx.MockTransport``；生产环境
        两者都留空，按配置里的超时创建一次性客户端。``secrets`` 同理，默认使用
        系统钥匙串。
        """
        if client is not None and transport is not None:
            raise ValueError("client 与 transport 只能注入一个")
        self._client = client
        self._transport = transport
        self._secrets = secrets or KeyringSecrets()

    async def send(self, msg: NotifyMessage, cfg: dict[str, Any]) -> SendResult:
        """发送一条告警，返回是否成功、错误文案与是否值得重试。"""
        ref = cfg.get("token_ref")
        if not isinstance(ref, str) or not is_secret_ref(ref):
            return SendResult(ok=False, error=_TOKEN_MISSING, retryable=False)
        try:
            parse_ref(ref)
        except SecretError:
            return SendResult(ok=False, error=_TOKEN_MISSING, retryable=False)
        try:
            # 钥匙串访问是阻塞调用，挪到线程里，避免拖住监控事件循环。
            token = await asyncio.to_thread(self._secrets.get, ref)
        except SecretError as exc:
            return SendResult(ok=False, error=str(exc), retryable=False)
        except Exception as exc:
            _log.warning("读取 PushPlus token 失败：%s", _exception_summary(exc))
            return SendResult(
                ok=False,
                error=f"读取密钥失败：{_exception_summary(exc)}",
                retryable=False,
            )

        payload = build_payload(msg, cfg, token)
        client = self._client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(
                timeout=_timeout_s(cfg.get("timeout_s")),
                transport=self._transport,
            )
        try:
            try:
                response = await client.post(API_URL, json=payload)
            except asyncio.CancelledError:
                raise
            except httpx.TimeoutException as exc:
                return SendResult(
                    ok=False,
                    error=f"请求超时：{_exception_summary(exc)}",
                    retryable=True,
                )
            except httpx.TransportError as exc:
                return SendResult(
                    ok=False,
                    error=f"网络不可达：{_exception_summary(exc)}",
                    retryable=True,
                )
            except httpx.HTTPError as exc:
                return SendResult(
                    ok=False,
                    error=f"请求失败：{_exception_summary(exc)}",
                    retryable=True,
                )
            try:
                body = response.json()
            except ValueError:
                return SendResult(
                    ok=False,
                    error=f"服务端返回非 JSON（HTTP {response.status_code}）",
                    retryable=True,
                )
            if not isinstance(body, dict):
                return SendResult(ok=False, error="服务端返回格式不符", retryable=True)
            return parse_response(body, response.status_code)
        finally:
            if owns_client:
                await client.aclose()


def build_payload(msg: NotifyMessage, cfg: dict[str, Any], token: str) -> dict[str, Any]:
    """构造 PushPlus 请求体；纯函数，便于单测逐字段核对。

    HTML 模板下 ``msg.body`` 本身就是渲染好的告警卡片，直接作为 ``content``。
    标题为空时用 ``NetOps 告警`` 兜底，避免推送一条没有抬头的消息。
    """
    title = msg.title.strip() or DEFAULT_TITLE
    content = msg.body if msg.body.strip() else title
    payload: dict[str, Any] = {
        "token": token,
        "title": title,
        "content": content,
        "template": _choice(cfg.get("template"), TEMPLATES, DEFAULT_TEMPLATE),
        "channel": _choice(cfg.get("channel"), CHANNELS, DEFAULT_CHANNEL),
    }
    topic = str(cfg.get("topic") or "").strip()
    if topic:
        payload["topic"] = topic
    return payload


def parse_response(payload: dict[str, Any], status_code: int) -> SendResult:
    """把 HTTP 状态码与 PushPlus 响应体翻译成 ``SendResult``。

    ``code == 200`` 才算成功；失败时优先使用响应体里的中文 ``msg``，
    这样通知队列与日志里出现的是「token 无效」这类可读原因。
    """
    message = _message_of(payload)
    raw_code = payload.get("code")
    code = _as_code(raw_code)

    if 200 <= status_code < 300 and code == 200:
        return SendResult(ok=True, retryable=False)

    if status_code == 429:
        return SendResult(ok=False, error=message or "请求过于频繁（HTTP 429）", retryable=True)
    if status_code >= 500:
        detail = message or f"HTTP {status_code}"
        return SendResult(ok=False, error=f"服务端错误：{detail}", retryable=True)
    if 400 <= status_code < 500:
        detail = message or f"HTTP {status_code}"
        return SendResult(ok=False, error=detail, retryable=False)
    if not 200 <= status_code < 300:
        return SendResult(ok=False, error=message or f"接口返回 HTTP {status_code}", retryable=True)

    # 走到这里是 HTTP 成功但业务码不为 200。
    if code == 429:
        return SendResult(ok=False, error=message or "请求过于频繁", retryable=True)
    if code is not None and code >= 500:
        return SendResult(ok=False, error=message or f"服务端错误：code={code}", retryable=True)
    return SendResult(ok=False, error=message or f"接口返回 code={raw_code}", retryable=False)


def _as_code(value: object) -> int | None:
    """把响应体里的 ``code`` 归一成整数，无法解析时返回 ``None``。"""
    if isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _message_of(payload: dict[str, Any]) -> str:
    """取响应体里的中文提示，兼容 ``msg`` 与 ``message`` 两种字段名。"""
    for key in ("msg", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _choice(value: object, allowed: tuple[str, ...], default: str) -> str:
    """枚举值校验：不在允许集合内就回落到默认值，避免把非法参数发给官方接口。"""
    text = str(value or "").strip().lower()
    return text if text in allowed else default


def _timeout_s(value: object) -> float:
    """解析请求超时；非法值回落到默认值，并夹在允许区间内。"""
    if isinstance(value, bool) or value is None or value == "":
        return DEFAULT_TIMEOUT_S
    try:
        timeout_s = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    return min(max(timeout_s, MIN_TIMEOUT_S), MAX_TIMEOUT_S)


def _exception_summary(exc: BaseException) -> str:
    """异常摘要：类型名 + 消息，超长截断，避免日志与队列里出现大段报文。"""
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    summary = f"{type(exc).__name__}: {text}"
    if len(summary) > _MAX_ERROR_CHARS:
        return f"{summary[:_MAX_ERROR_CHARS]}…"
    return summary
