"""Channel and routing contracts for the future persistent notification queue."""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum

from gpu_radar.core.models import validate_deep_link

type CheckBeforeSend = Callable[[], Awaitable[None]]


class DeliveryGroup(StrEnum):
    DESKTOP = "desktop"
    WECHAT = "wechat"


@dataclass(frozen=True, slots=True, kw_only=True)
class Notification:
    event_id: str
    recipient_id: str = field(repr=False)
    title: str = field(repr=False)
    body: str = field(repr=False)
    deep_link: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.deep_link is not None:
            validate_deep_link(self.deep_link)


class NotificationChannel(ABC):
    """The queue deduplicates on (event_id, recipient_id, channel)."""

    @property
    @abstractmethod
    def channel(self) -> str:
        """Stable, globally unique delivery channel name."""

    @property
    @abstractmethod
    def group(self) -> DeliveryGroup:
        """Group whose success this channel can acknowledge."""

    @abstractmethod
    async def send(self, message: Notification) -> bool:
        """Attempt once. True means accepted, False means confirmed failure."""

    async def send_checked(self, message: Notification, check: CheckBeforeSend) -> bool:
        await check()
        return await self.send(message)


@dataclass(frozen=True, slots=True, kw_only=True)
class DeliveryPlan:
    """Start both groups concurrently. Acknowledge each independently.

    Within WeChat, advance in order only on confirmed failure and stop on success.
    An absent desktop channel disables that group on headless systems.
    """

    desktop: NotificationChannel | None
    wechat_primary: NotificationChannel
    wechat_fallbacks: tuple[NotificationChannel, ...] = ()

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for group, channels in self.groups.items():
            for channel in channels:
                if channel.group != group or not channel.channel or channel.channel in seen:
                    raise ValueError("Invalid delivery group or duplicate channel name")
                seen.add(channel.channel)

    @property
    def groups(self) -> dict[DeliveryGroup, tuple[NotificationChannel, ...]]:
        routes = {DeliveryGroup.WECHAT: (self.wechat_primary, *self.wechat_fallbacks)}
        if self.desktop is not None:
            routes[DeliveryGroup.DESKTOP] = (self.desktop,)
        return routes
