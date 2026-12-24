import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from pydantic import SecretStr

from gpu_radar.config import Settings
from gpu_radar.db.writer import Writer
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification
from gpu_radar.notifier.desktop import DesktopToastChannel
from gpu_radar.notifier.queue import NotificationQueue, Priority
from gpu_radar.notifier.wechat_sandbox import (
    WECHAT_CREDENTIAL_URL,
    WECHAT_TEMPLATE_SEND_URL,
    WeChatSandboxChannel,
    WeChatSandboxConfig,
)

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def _sample_message(event_id: str = "evt-1") -> Notification:
    return Notification(
        event_id=event_id,
        recipient_id="local",
        title="GPU Radar 愿望单命中",
        body="RTX 3090 × 1，预计 3.70 元",
        deep_link="https://matpool.com/host-market/gpu",
    )


def _wechat_config() -> WeChatSandboxConfig:
    return WeChatSandboxConfig(
        app_id=SecretStr("wx-app-secret-id"),
        app_secret=SecretStr("wx-super-secret"),
        openid=SecretStr("wx-user-openid"),
        template_id=SecretStr("wx-tpl-id"),
    )


@pytest.mark.asyncio
async def test_desktop_channel_sends_and_degrades_cleanly() -> None:
    received: list[Notification] = []
    channel = DesktopToastChannel(sender=received.append)
    assert channel.group == DeliveryGroup.DESKTOP
    assert channel.channel == "desktop_winotify"

    msg = _sample_message()
    assert await channel.send(msg) is True
    assert received == [msg]

    def _fail(_msg: Notification) -> None:
        raise OSError("toast failed")

    failing = DesktopToastChannel(sender=_fail)
    assert await failing.send(msg) is False

    linux_channel = DesktopToastChannel(platform="linux")
    assert await linux_channel.send(msg) is False


def test_wechat_config_from_settings_and_redaction() -> None:
    incomplete = Settings(credentials={"WECHAT_APP_ID": SecretStr("a")})
    assert WeChatSandboxConfig.from_settings(incomplete) is None

    complete = Settings(
        credentials={
            "WECHAT_APP_ID": SecretStr("wx-app-id"),
            "WECHAT_APP_SECRET": SecretStr("wx-secret-value"),
            "WECHAT_OPENID": SecretStr("wx-openid-value"),
            "WECHAT_TEMPLATE_ID": SecretStr("wx-tpl-value"),
        }
    )
    cfg = WeChatSandboxConfig.from_settings(complete)
    assert cfg is not None
    dumped = repr(cfg) + str(cfg)
    assert "wx-secret-value" not in dumped
    assert "wx-openid-value" not in dumped


@pytest.mark.asyncio
async def test_wechat_channel_caches_token_and_formats_payload() -> None:
    current = [NOW]
    captured_payloads: list[dict[str, object]] = []

    def _handle_send(request: httpx.Request) -> httpx.Response:
        parsed: dict[str, object] = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(parsed)
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok", "msgid": 1001})

    with respx.mock(assert_all_called=True) as mock:
        token_route = mock.get(WECHAT_CREDENTIAL_URL).mock(
            return_value=httpx.Response(
                200, json={"access_token": "tok-123456", "expires_in": 7200}
            )
        )
        send_route = mock.post(WECHAT_TEMPLATE_SEND_URL).mock(side_effect=_handle_send)
        async with httpx.AsyncClient() as client:
            channel = WeChatSandboxChannel(client, _wechat_config(), clock=lambda: current[0])
            assert "wx-super-secret" not in repr(channel)
            assert await channel.send(_sample_message("evt-1")) is True

            # Within ~7000s TTL: must reuse cached access_token without another token GET.
            current[0] = NOW + timedelta(seconds=6900)
            assert await channel.send(_sample_message("evt-2")) is True

            # After TTL expires: must refresh access_token.
            current[0] = NOW + timedelta(seconds=7001)
            assert await channel.send(_sample_message("evt-3")) is True

    assert token_route.call_count == 2
    assert send_route.call_count == 3

    first_payload = captured_payloads[0]
    assert first_payload["touser"] == "wx-user-openid"
    assert first_payload["template_id"] == "wx-tpl-id"
    assert first_payload["url"] == "https://matpool.com/host-market/gpu"
    data = first_payload["data"]
    assert isinstance(data, dict)
    assert data["platform"] == {"value": "矩池云"}
    assert data["gpu"] == {"value": "RTX 3090 × 1"}
    assert data["price"] == {"value": "预计 3.70 元"}


@pytest.mark.asyncio
async def test_wechat_channel_refreshes_once_on_expired_token_errcode() -> None:
    with respx.mock(assert_all_called=True) as mock:
        token_route = mock.get(WECHAT_CREDENTIAL_URL).mock(
            side_effect=[
                httpx.Response(200, json={"access_token": "tok-stale", "expires_in": 7200}),
                httpx.Response(200, json={"access_token": "tok-fresh", "expires_in": 7200}),
            ]
        )
        send_route = mock.post(WECHAT_TEMPLATE_SEND_URL).mock(
            side_effect=[
                httpx.Response(200, json={"errcode": 42001, "errmsg": "access_token expired"}),
                httpx.Response(200, json={"errcode": 0, "errmsg": "ok"}),
            ]
        )
        async with httpx.AsyncClient() as client:
            channel = WeChatSandboxChannel(client, _wechat_config(), clock=lambda: NOW)
            assert await channel.send(_sample_message()) is True

    assert token_route.call_count == 2
    assert send_route.call_count == 2


@pytest.mark.asyncio
async def test_wechat_channel_business_rejection_and_redacted_timeout() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(WECHAT_CREDENTIAL_URL).mock(
            return_value=httpx.Response(
                200, json={"access_token": "tok-secret-val", "expires_in": 7200}
            )
        )
        mock.post(WECHAT_TEMPLATE_SEND_URL).mock(
            return_value=httpx.Response(200, json={"errcode": 43004, "errmsg": "require subscribe"})
        )
        async with httpx.AsyncClient() as client:
            channel = WeChatSandboxChannel(client, _wechat_config(), clock=lambda: NOW)
            assert await channel.send(_sample_message()) is False

    with respx.mock(assert_all_called=True) as mock:
        mock.get(WECHAT_CREDENTIAL_URL).mock(
            return_value=httpx.Response(
                200, json={"access_token": "tok-secret-val", "expires_in": 7200}
            )
        )
        mock.post(WECHAT_TEMPLATE_SEND_URL).mock(side_effect=httpx.ReadTimeout("timed out"))
        async with httpx.AsyncClient() as client:
            channel = WeChatSandboxChannel(client, _wechat_config(), clock=lambda: NOW)
            with pytest.raises(RuntimeError) as caught:
                await channel.send(_sample_message())

    assert "tok-secret-val" not in str(caught.value)
    assert "wx-super-secret" not in str(caught.value)


@pytest.mark.asyncio
async def test_desktop_and_wechat_deliver_independently_through_queue(tmp_path: Path) -> None:
    toast_hits: list[str] = []
    desktop = DesktopToastChannel(sender=lambda msg: toast_hits.append(msg.event_id))

    with respx.mock(assert_all_called=True) as mock:
        mock.get(WECHAT_CREDENTIAL_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "tok-ok", "expires_in": 7200})
        )
        send_route = mock.post(WECHAT_TEMPLATE_SEND_URL).mock(
            return_value=httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})
        )
        async with (
            httpx.AsyncClient() as client,
            Writer(tmp_path / "notify.sqlite3") as db,
        ):
            wechat = WeChatSandboxChannel(client, _wechat_config(), clock=lambda: NOW)
            plan = DeliveryPlan(desktop=desktop, wechat_primary=wechat)

            async def _still_valid(_msg: Notification) -> bool:
                return True

            queue = NotificationQueue(db, plan, _still_valid, clock=lambda: NOW)
            msg = _sample_message("evt-dual-1")
            await queue.enqueue(msg, priority=Priority.P1)
            await queue.drain()
            statuses = await db.deliveries("evt-dual-1", "local")

    assert toast_hits == ["evt-dual-1"]
    assert send_route.call_count == 1
    assert statuses == {"desktop_winotify": "sent", "wechat_sandbox": "sent"}


@pytest.mark.asyncio
async def test_toast_data_boundary_and_receipt() -> None:
    channel = DesktopToastChannel(platform="win32")
    with patch("gpu_radar.notifier.desktop.subprocess.run") as invoke:
        invoke.return_value.returncode = 0
        invoke.return_value.stdout = b"ACCEPTED\r\n"
        original = _sample_message()
        assert await channel.send(original)
        program = invoke.call_args.args[0][-1]
        assert original.body not in program and original.title not in program
        assert original.body in invoke.call_args.kwargs["env"]["RADAR_TOAST"]
        for char in ("$()", "`", '"', "'", ";", "|", "\n", "\x00", "x" * 241):
            msg = replace(original, title="title" + char, body="text" + char)
            assert await channel.send(msg)
            assert program == invoke.call_args.args[0][-1]
            xml = invoke.call_args.kwargs["env"]["RADAR_TOAST"]
            assert "请打开本地看板核验" in xml and msg.body not in xml and msg.title not in xml
        invoke.return_value.returncode = 2
        invoke.return_value.stdout = b"DISABLED"
        assert not await channel.send(original)
        invoke.return_value.returncode = 0
        invoke.return_value.stdout = b""
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await channel.send(original)


@pytest.mark.asyncio
async def test_private_http_logs_and_timeout_chain(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")
    marker = "example-private-token"
    calls = 0

    def respond(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        logging.getLogger("httpcore.connection").debug("url %s", req.url)
        if req.method == "GET":
            return httpx.Response(200, json={"access_token": marker})
        calls += 1
        if calls == 3:
            raise httpx.ReadTimeout(str(req.url))
        return httpx.Response(200, json={"errcode": 40001 if calls == 1 else 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        channel = WeChatSandboxChannel(client, _wechat_config())
        assert await channel.send(_sample_message())
        with pytest.raises(RuntimeError) as exc:
            await channel.send(_sample_message())
        assert exc.value.__context__ is None and exc.value.__cause__ is None
        for value in ("wx-app-secret-id", "wx-super-secret", "wx-user-openid", "wx-tpl-id", marker):
            assert value not in caplog.text + repr(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_at", [1, 2])
async def test_recheck_after_each_token(stop_at: int) -> None:
    posts = 0
    gets = 0

    def respond(req: httpx.Request) -> httpx.Response:
        nonlocal gets, posts
        if req.method == "GET":
            gets += 1
            return httpx.Response(200, json={"access_token": "test"})
        posts += 1
        return httpx.Response(200, json={"errcode": 42001})

    async def check() -> None:
        if gets == stop_at:
            raise ValueError("expired")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        channel = WeChatSandboxChannel(client, _wechat_config())
        with pytest.raises(ValueError, match="expired"):
            await channel.send_checked(_sample_message(), check)
        assert posts == stop_at - 1
