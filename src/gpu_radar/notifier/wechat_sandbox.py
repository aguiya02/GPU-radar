"""Native WeChat Official Account Sandbox template-message notification channel."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Final, Self
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from gpu_radar.config import Settings
from gpu_radar.core.models import validate_deep_link
from gpu_radar.notifier.base import (
    CheckBeforeSend,
    DeliveryGroup,
    Notification,
    NotificationChannel,
)

_sensitive = ContextVar("private_http", default=False)


class _PrivateHTTP(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _sensitive.get()


_filter = _PrivateHTTP()


def protect_http_logs() -> None:
    """Filters on parents do not apply to propagated records. Install at emitters."""
    names = {
        "httpx",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.proxy",
        "httpcore.socks_proxy",
    }
    names.update(
        name
        for name in logging.root.manager.loggerDict.copy()
        if name.startswith(("httpcore.", "httpx."))
    )
    for name in names:
        logging.getLogger(name).addFilter(_filter)


WECHAT_CHANNEL_NAME: Final[str] = "wechat_sandbox"
WECHAT_CREDENTIAL_URL: Final[str] = "https://api.weixin.qq.com/cgi-bin/token"
WECHAT_TEMPLATE_SEND_URL: Final[str] = "https://api.weixin.qq.com/cgi-bin/message/template/send"
DEFAULT_TOKEN_TTL_SECONDS: Final[int] = 7200
DEFAULT_TOKEN_BUFFER_SECONDS: Final[int] = 200
MIN_TOKEN_TTL_SECONDS: Final[int] = 60
MAX_TOKEN_TTL_SECONDS: Final[int] = 86400
_EXPIRED_TOKEN_ERRCODES: Final[frozenset[int]] = frozenset({40001, 40014, 42001})
_BEIJING_TZ: Final[timezone] = timezone(timedelta(hours=8))

_HOST_LABELS: Final[dict[str, str]] = {
    "matpool.com": "矩池云",
    "www.matpool.com": "矩池云",
    "compshare.cn": "优云智算",
    "www.compshare.cn": "优云智算",
    "console.compshare.cn": "优云智算",
    "aliyun.com": "阿里云 ECS",
    "www.aliyun.com": "阿里云 ECS",
    "ecs.console.aliyun.com": "阿里云 ECS",
    "cloud.tencent.com": "腾讯云 CVM",
    "console.cloud.tencent.com": "腾讯云 CVM",
    "autodl.com": "AutoDL",
    "www.autodl.com": "AutoDL",
    "gpuhome.cc": "智川云",
    "www.gpuhome.cc": "智川云",
    "ai-galaxy.cn": "智星云",
    "www.ai-galaxy.cn": "智星云",
    "gpu.ai-galaxy.com": "智星云",
    "gpu.ai-galaxy.cn": "智星云",
    "xiangongyun.com": "仙宫云",
    "www.xiangongyun.com": "仙宫云",
    "suanjiayun.com": "算家云",
    "www.suanjiayun.com": "算家云",
    "gpugeek.com": "算家云",
    "www.gpugeek.com": "算家云",
    "gpushare.com": "恒源云",
    "www.gpushare.com": "恒源云",
    "virtaicloud.com": "趋动云",
    "www.virtaicloud.com": "趋动云",
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, object] = {}
    for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(key, str):
            return None
        result[key] = item  # pyright: ignore[reportUnknownArgumentType]
    return result


def _as_int(value: object) -> int | None:
    if type(value) is int:
        return value
    return None


def _as_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


class WeChatSandboxConfig(BaseModel):
    """Redacted credential bundle for WeChat Sandbox template messages."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    app_id: SecretStr = Field(repr=False)
    app_secret: SecretStr = Field(repr=False)
    openid: SecretStr = Field(repr=False)
    template_id: SecretStr = Field(repr=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self | None:
        """Build config from Settings.credentials; return None if incomplete."""
        creds = settings.credentials
        required = (
            "WECHAT_APP_ID",
            "WECHAT_APP_SECRET",
            "WECHAT_OPENID",
            "WECHAT_TEMPLATE_ID",
        )
        if not all(key in creds and creds[key].get_secret_value().strip() for key in required):
            return None
        return cls(
            app_id=SecretStr(creds["WECHAT_APP_ID"].get_secret_value().strip()),
            app_secret=SecretStr(creds["WECHAT_APP_SECRET"].get_secret_value().strip()),
            openid=SecretStr(creds["WECHAT_OPENID"].get_secret_value().strip()),
            template_id=SecretStr(creds["WECHAT_TEMPLATE_ID"].get_secret_value().strip()),
        )


@dataclass(slots=True)
class _CachedToken:
    value: SecretStr
    expires_at: datetime
    generation: int


def platform_label(deep_link: str | None) -> str:
    if deep_link is None:
        return "GPU Radar"
    host = urlsplit(deep_link).netloc.lower()
    return _HOST_LABELS.get(host, "GPU Radar")


def _split_gpu_and_price(body: str) -> tuple[str, str]:
    for sep in ("，", ","):
        if sep in body:
            head, tail = body.split(sep, maxsplit=1)
            head_clean = head.strip()
            tail_clean = tail.strip()
            if head_clean and tail_clean:
                return head_clean[:120], tail_clean[:120]
    cleaned = body.strip()
    return cleaned[:120], "详见看板实时报价"


def _build_template_payload(
    message: Notification,
    *,
    openid: str,
    template_id: str,
    now: datetime,
    default_url: str | None,
) -> dict[str, object]:
    platform = platform_label(message.deep_link)
    gpu_text, price_text = _split_gpu_and_price(message.body)
    ts = now.astimezone(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    target_url = message.deep_link or default_url
    remark = (
        f"{message.title} · 点击卡片直达平台核验（{ts}）"
        if target_url
        else f"{message.title} · 请打开本地看板核验（{ts}）"
    )
    payload: dict[str, object] = {
        "touser": openid,
        "template_id": template_id,
        "data": {
            "platform": {"value": platform},
            "gpu": {"value": gpu_text},
            "price": {"value": price_text},
            "remark": {"value": remark[:180]},
        },
    }
    if target_url is not None:
        payload["url"] = target_url
    return payload


class WeChatSandboxChannel(NotificationChannel):
    """Official WeChat Sandbox template-message channel with ~7000s token cache."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: WeChatSandboxConfig,
        *,
        channel_name: str = WECHAT_CHANNEL_NAME,
        clock: Callable[[], datetime] = _utc_now,
        token_buffer_seconds: int = DEFAULT_TOKEN_BUFFER_SECONDS,
        default_url: str | None = None,
    ) -> None:
        protect_http_logs()
        if not channel_name.strip():
            raise ValueError("channel_name must be non-empty")
        if token_buffer_seconds < 0:
            raise ValueError("token_buffer_seconds must be non-negative")
        if default_url is not None:
            validate_deep_link(default_url)
        self._client = client
        self._config = config
        self._channel = channel_name
        self._clock = clock
        self._token_buffer = token_buffer_seconds
        self._default_url = default_url
        self._token_lock = asyncio.Lock()
        self._cached: _CachedToken | None = None
        self._token_gen: int = 0

    @property
    def channel(self) -> str:
        return self._channel

    @property
    def group(self) -> DeliveryGroup:
        return DeliveryGroup.WECHAT

    def __repr__(self) -> str:
        return f"WeChatSandboxChannel(channel={self._channel!r})"

    async def _get_access_token(
        self, *, failed_generation: int | None = None
    ) -> tuple[str, int] | None:
        now = self._clock()
        if failed_generation is None and self._cached is not None and now < self._cached.expires_at:
            return self._cached.value.get_secret_value(), self._cached.generation

        async with self._token_lock:
            now = self._clock()
            if (
                self._cached is not None
                and now < self._cached.expires_at
                and (failed_generation is None or self._cached.generation != failed_generation)
            ):
                return self._cached.value.get_secret_value(), self._cached.generation
            try:
                response = await self._client.get(
                    WECHAT_CREDENTIAL_URL,
                    params={
                        "grant_type": "client_credential",
                        "appid": self._config.app_id.get_secret_value(),
                        "secret": self._config.app_secret.get_secret_value(),
                    },
                )
            except Exception:
                # Token fetch failed before any push was attempted; confirmed not delivered.
                return None

            if response.status_code != 200:
                return None
            try:
                body: object = response.json()
            except ValueError:
                return None
            data = _as_dict(body)
            if data is None:
                return None

            token = _as_str(data.get("access_token"))
            if token is None:
                return None
            raw_ttl = _as_int(data.get("expires_in"))
            if raw_ttl is None or raw_ttl <= 0:
                ttl = DEFAULT_TOKEN_TTL_SECONDS
            else:
                ttl = min(MAX_TOKEN_TTL_SECONDS, max(MIN_TOKEN_TTL_SECONDS, raw_ttl))
            effective_ttl = max(1, ttl - self._token_buffer)
            self._token_gen += 1
            self._cached = _CachedToken(
                value=SecretStr(token),
                expires_at=self._clock() + timedelta(seconds=effective_ttl),
                generation=self._token_gen,
            )
            return token, self._token_gen

    async def _post_template(
        self, token: str, payload: dict[str, object]
    ) -> tuple[bool, int | None]:
        try:
            response = await self._client.post(
                WECHAT_TEMPLATE_SEND_URL,
                params={"access_token": token},
                json=payload,
            )
        except Exception:
            response = None
        if response is None:
            raise RuntimeError("WeChat template delivery outcome ambiguous")
        if 400 <= response.status_code < 500 and response.status_code not in (408, 499):
            return False, None
        if response.status_code != 200:
            raise RuntimeError("WeChat template delivery outcome ambiguous")
        try:
            body: object = response.json()
        except ValueError:
            body = None
        data = _as_dict(body)
        if data is None:
            raise RuntimeError("WeChat template response invalid") from None

        errcode = _as_int(data.get("errcode"))
        if errcode is None:
            raise RuntimeError("WeChat template receipt missing status")
        if errcode == 0:
            return True, 0
        return False, errcode

    async def send(self, message: Notification) -> bool:
        return await self._deliver(message, None)

    async def send_checked(self, message: Notification, check: CheckBeforeSend) -> bool:
        return await self._deliver(message, check)

    async def _deliver(self, message: Notification, check: CheckBeforeSend | None) -> bool:
        flag = _sensitive.set(True)
        try:
            return await self._send(message, check)
        finally:
            _sensitive.reset(flag)

    async def _send(self, message: Notification, check: CheckBeforeSend | None) -> bool:
        acquired = await self._get_access_token()
        if acquired is None:
            return False
        token, generation = acquired

        payload = _build_template_payload(
            message,
            openid=self._config.openid.get_secret_value(),
            template_id=self._config.template_id.get_secret_value(),
            now=self._clock(),
            default_url=self._default_url,
        )
        if check:
            await check()
        accepted, errcode = await self._post_template(token, payload)
        if accepted:
            return True
        if errcode in _EXPIRED_TOKEN_ERRCODES:
            refreshed = await self._get_access_token(failed_generation=generation)
            if refreshed is None:
                return False
            if check:
                await check()
            accepted_retry, _ = await self._post_template(refreshed[0], payload)
            return accepted_retry
        return False
