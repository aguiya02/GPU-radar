"""Windows Toast via a fixed WinRT program. No user data is PowerShell source."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Final
from xml.etree import ElementTree as ET

from gpu_radar.notifier.base import DeliveryGroup, Notification, NotificationChannel

DEFAULT_APP_ID: Final[str] = "GPU Radar"
DEFAULT_CHANNEL_NAME: Final[str] = "desktop_winotify"
type ToastSender = Callable[[Notification], None]
_SAFE = re.compile(r"[\u3400-\u9fffA-Za-z0-9_ /.,，。:：×+()（）%-]+")
_PROGRAM = """
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,\
 ContentType = WindowsRuntime] > $null
[Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications,\
 ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument,\
 ContentType = WindowsRuntime] > $null
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($env:RADAR_TOAST)
$toast = [Windows.UI.Notifications.ToastNotification]::new($doc)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:RADAR_APP)
if ($notifier.Setting.ToString() -ne 'Enabled') { [Console]::WriteLine('DISABLED'); exit 2 }
$notifier.Show($toast)
[Console]::WriteLine('ACCEPTED')
"""


def _shell() -> Path:
    return (
        Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )


def is_desktop_toast_supported(*, platform: str | None = None) -> bool:
    return (platform or sys.platform) == "win32" and _shell().is_file()


def _safe(value: str, limit: int, fallback: str) -> str:
    return value if len(value) <= limit and _SAFE.fullmatch(value) else fallback


def _send_native(message: Notification, *, app_id: str, duration: str, with_sound: bool) -> bool:
    root = ET.Element("toast", duration=duration)
    binding = ET.SubElement(ET.SubElement(root, "visual"), "binding", template="ToastGeneric")
    for text in (message.title, message.body):
        ET.SubElement(binding, "text").text = text
    if message.deep_link:
        root.set("activationType", "protocol")
        root.set("launch", message.deep_link)
        ET.SubElement(
            ET.SubElement(root, "actions"),
            "action",
            content="打开平台",
            activationType="protocol",
            arguments=message.deep_link,
        )
    if not with_sound:
        ET.SubElement(root, "audio", silent="true")
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "PROGRAMFILES",
        }
    }
    env.update(
        RADAR_APP=_safe(app_id, 64, DEFAULT_APP_ID),
        RADAR_TOAST=ET.tostring(root, encoding="unicode"),
    )
    result = subprocess.run(  # noqa: S603
        [str(_shell()), "-NoProfile", "-NonInteractive", "-Command", _PROGRAM],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000000,
        timeout=10,
        check=False,
    )
    if result.returncode == 2 and result.stdout.strip() == b"DISABLED":
        return False
    if result.returncode != 0 or result.stdout.strip() != b"ACCEPTED":
        raise RuntimeError("Desktop acceptance unconfirmed")
    return True


class DesktopToastChannel(NotificationChannel):
    """Windows native Toast channel. Safely degrades to False off Windows."""

    def __init__(
        self,
        *,
        app_id: str = DEFAULT_APP_ID,
        channel_name: str = DEFAULT_CHANNEL_NAME,
        duration: str = "short",
        with_sound: bool = True,
        platform: str | None = None,
        sender: ToastSender | None = None,
    ) -> None:
        if not channel_name.strip():
            raise ValueError("channel_name must be non-empty")
        if duration not in ("short", "long"):
            raise ValueError("duration must be 'short' or 'long'")
        self._app_id = app_id
        self._channel = channel_name
        self._duration = duration
        self._with_sound = with_sound
        self._platform = sys.platform if platform is None else platform
        self._sender = sender

    @property
    def channel(self) -> str:
        return self._channel

    @property
    def group(self) -> DeliveryGroup:
        return DeliveryGroup.DESKTOP

    def __repr__(self) -> str:
        return f"DesktopToastChannel(channel={self._channel!r})"

    async def send(self, message: Notification) -> bool:
        """Display a local Windows Toast notification without blocking the event loop."""
        message = replace(
            message,
            title=_safe(message.title, 64, "GPU Radar"),
            body=_safe(message.body, 240, "愿望单命中，请打开本地看板核验。"),
        )
        if self._sender is not None:
            try:
                await asyncio.to_thread(self._sender, message)
            except Exception:
                return False
            return True

        if self._platform != "win32":
            return False

        try:
            return await asyncio.to_thread(
                _send_native,
                message,
                app_id=self._app_id,
                duration=self._duration,
                with_sound=self._with_sound,
            )
        except Exception:
            # Discard any OS exception containing command or environment details.
            raise RuntimeError("Desktop acceptance unconfirmed") from None
