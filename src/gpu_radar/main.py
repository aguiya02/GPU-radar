"""Single-process composition root. The CLI stays offline unless --live is explicit."""

import argparse
import asyncio
import json
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException

from gpu_radar.adapters.aigalaxy import (
    AIGALAXY_CONSOLE_URL,
    AIGALAXY_PROVIDER,
    AigalaxyAdapter,
    default_aigalaxy_query,
)
from gpu_radar.adapters.autodl import (
    AUTODL_MACHINE_LIST_URL,
    AUTODL_PROVIDER,
    AutoDLAdapter,
    default_autodl_query,
)
from gpu_radar.adapters.base import OfferPage, OfferQuery, ReadOnlyAdapter
from gpu_radar.adapters.compshare import (
    COMPSHARE_API_URL,
    COMPSHARE_PROVIDER,
    CompShareAdapter,
    CompShareConfig,
    default_compshare_query,
)
from gpu_radar.adapters.gpuhome import GPUHOME_PROVIDER, GpuhomeAdapter, default_gpuhome_query
from gpu_radar.adapters.gpushare import (
    GPUSHARE_MACHINE_LIST_URL,
    GPUSHARE_PROVIDER,
    GpushareAdapter,
    default_gpushare_query,
)
from gpu_radar.adapters.matpool import MATPOOL_PROVIDER, MatPoolAdapter, default_matpool_query
from gpu_radar.adapters.suanjiayun import (
    SUANJIAYUN_PROVIDER,
    SuanjiayunAdapter,
    default_suanjiayun_query,
)
from gpu_radar.adapters.xiangongyun import (
    XIANGONGYUN_PROVIDER,
    XiangongyunAdapter,
    default_xiangongyun_query,
)
from gpu_radar.config import Settings
from gpu_radar.core.health import Clock, Failure, HealthKey, utcnow
from gpu_radar.core.models import Availability, GPUOffer, Intent
from gpu_radar.core.relay import (
    RELAY_PROVIDERS,
    KeyringSecretStore,
    MemorySecretStore,
    RelayManager,
    RelaySecretStore,
    RelayService,
)
from gpu_radar.core.scheduler import (
    Priority,
    Refresh,
    RelayPolicy,
    Scheduler,
    scope_of,
    source_id,
    validate_identifier_alias,
)
from gpu_radar.db.writer import Statement, Writer, event, invalidate_history, stamp
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification
from gpu_radar.notifier.desktop import DesktopToastChannel, is_desktop_toast_supported
from gpu_radar.notifier.queue import Limit, NotificationQueue, Quiet, Review, enqueue_sql
from gpu_radar.notifier.queue import Priority as NoticePriority
from gpu_radar.notifier.wechat_sandbox import (
    WECHAT_CREDENTIAL_URL,
    WECHAT_TEMPLATE_SEND_URL,
    WeChatSandboxChannel,
    WeChatSandboxConfig,
    protect_http_logs,
)
from gpu_radar.web.routes import Board, ProbeRequest, install_routes

_MATCH_WAIT_SECONDS = 0.25


def _endpoint(url: httpx.URL) -> tuple[str, bytes, bytes]:
    # HTTPX sends "/" for an empty path. Ignore query parameters such as tokens.
    return url.scheme, url.netloc, url.raw_path.partition(b"?")[0]


_PRIVATE_ENDPOINTS = frozenset(
    _endpoint(httpx.URL(url))
    for url in (
        COMPSHARE_API_URL,
        GPUSHARE_MACHINE_LIST_URL,
        WECHAT_CREDENTIAL_URL,
        WECHAT_TEMPLATE_SEND_URL,
        AUTODL_MACHINE_LIST_URL,
        "https://autodl.com/api/v1/user/machine/list",
    )
)


async def _isolate_public_request(request: httpx.Request) -> None:
    """Run after HTTPX merges client headers and cookies, including on redirects."""
    if _endpoint(request.url) not in _PRIVATE_ENDPOINTS:
        for header in ("Cookie", "Authorization", "X-Token", "X-Auth-Token", "Token"):
            request.headers.pop(header, None)


MOCK_QUERY = OfferQuery(
    product="mock-gpu", credential_scope="public", region="local", endpoint="market"
)


class MockAdapter(ReadOnlyAdapter):
    def __init__(self, clock: Clock = utcnow) -> None:
        self.clock = clock

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        now = self.clock()
        expiry = now + timedelta(minutes=5)

        def make(
            name: str, hourly: str, setup: int, extra: str | None, *, reference: bool = False
        ) -> GPUOffer:
            return GPUOffer.model_validate(
                {
                    "provider": "mock",
                    "region": query.region,
                    "product": query.product,
                    "offer_id": name,
                    "config_hash": f"mock-{name}",
                    "gpu_model_norm": "RTX4090",
                    "gpu_count": 1,
                    "vram_gb": 24,
                    "billing_type": "on_demand",
                    "price_basis": "per_gpu",
                    "raw_price": Decimal(hourly),
                    "setup_time_estimate": setup,
                    "extra_costs": {
                        "included_items": ["disk_cost", "network_cost", "image_cost"],
                        "one_off_cost": extra,
                    },
                    "access_mode": "PUBLIC",
                    "stock_level": "S1" if reference else "S2",
                    "price_level": "P0" if reference else "P2",
                    "availability": "available",
                    "fetched_at": now,
                    "price_expires_at": expiry,
                    "stock_expires_at": expiry,
                }
            )

        return OfferPage(
            offers=(
                make("A", "1.50", 60, "0.50"),
                make("B", "1.80", 10, "0.10"),
                make("unknown-fee", "1", 0, None),
                make("catalog", "0.50", 0, "0", reference=True),
            )
        )


async def _seed_mock_history(db: Writer, now: datetime) -> None:
    """Only the offline database gets examples, and only before its first observation."""
    source = source_id(MOCK_QUERY)
    examples = (
        ("mock-A", 168, 48, 1_500_000),
        # Leave two hours unobserved, followed by four hours confirmed out of stock.
        ("mock-A", 46, 42, None),
        ("mock-A", 42, 0, 1_500_000),
        ("mock-B", 168, 96, 2_200_000),
        ("mock-B", 96, 24, 2_000_000),
        ("mock-B", 24, 0, 1_800_000),
    )
    await db.transaction(
        ("SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM price_intervals)", ()),
        *(
            (
                "INSERT INTO price_intervals(source,config_hash,starts_at,ends_at,"
                "price_micro,availability) "
                "VALUES(?,?,?,?,?,?)",
                (
                    source,
                    config,
                    stamp(now - timedelta(hours=left)),
                    stamp(now - timedelta(hours=right)),
                    units,
                    "available" if units is not None else "unavailable",
                ),
            )
            for config, left, right, units in examples
        ),
        guarded=True,
    )


class Runtime:
    def __init__(
        self,
        db: Writer,
        scheduler: Scheduler,
        settings: Settings,
        mock: bool,
        plan: DeliveryPlan | None,
        recipient: str,
        quiet: Quiet | None,
        limits: Mapping[str, Limit] | None,
        notification_info: dict[str, dict[str, object]] | None = None,
        relay_store: RelaySecretStore | None = None,
        *,
        relay_manager: RelayManager | None = None,
    ) -> None:
        self.db = db
        self.scheduler = scheduler
        self.clock = scheduler.clock
        self.recipient = recipient
        self._notification_info = notification_info or _describe_notifications(
            plan, live=False, desktop_supported=is_desktop_toast_supported()
        )
        self.queue = (
            NotificationQueue(db, plan, self.recheck, clock=self.clock, quiet=quiet, limits=limits)
            if plan
            else None
        )
        if relay_manager is None:
            relay_manager = RelayManager(
                relay_store if relay_store is not None else MemorySecretStore()
            )
        self.relay = RelayService(
            relay_manager,
            scheduler,
            frozenset(v.get_secret_value() for v in settings.credentials.values()),
        )
        if self.queue:
            scheduler.relay_alert = self.relay_alert
            scheduler.wake_notifications = self.queue.wake
        self.board = Board(
            db,
            scheduler.health,
            {source_id(q): scope_of(q) for q in scheduler.adapters},
            self.clock,
            settings.mode,
            mock,
            self.refresh,
            self.save,
            self.probe,
            self.background,
            asyncio.Lock(),
            notifications=self.notifications,
        )
        self.stop = asyncio.Event()
        self.probe_lock = asyncio.Lock()
        self.poll_task: asyncio.Task[None] | None = None
        self.intent_error = False
        self.poll_error = False

    def notifications(self) -> dict[str, dict[str, object]]:
        info = {k: dict(v) for k, v in self._notification_info.items()}
        for name, group in info.items():
            group["queue_status"] = (
                self.queue.group_status(DeliveryGroup(name)) if self.queue else "disabled"
            )
        return info

    def relay_alert(
        self, scope: HealthKey, reason: Failure, now: datetime
    ) -> tuple[Statement, ...]:
        if not self.queue:
            return ()
        platform = RELAY_PROVIDERS[scope.product]
        label = {"auth": "身份验证失败", "captcha": "需要验证码", "rate_limit": "请求限流"}[reason]
        uid = "relay:" + uuid4().hex
        message = Notification(
            event_id=uid,
            recipient_id=self.recipient,
            title="GPU Radar 登录态熔断提醒",
            body=(
                f"{platform.display_name} 登录态已过期或触发风控（{label}），"
                "请在 Chrome 登录后点一键接力恢复"
            ),
            deep_link=platform.console_url,
        )
        return (
            event(
                "relay_circuit",
                {"provider": scope.product, "account_alias": scope.account_id},
                now,
                uid,
            ),
            *enqueue_sql(self.queue.plan, message, NoticePriority.P1, now),
        )

    async def recheck(self, message: Notification) -> Review | bool | None:
        if message.event_id.startswith("relay:"):
            # Quiet hours and quotas can delay delivery beyond recovery or even a new cycle.
            return bool(
                await self.db.read(
                    """SELECT 1 FROM events e JOIN relay_sessions s
                   ON s.provider=json_extract(e.payload,'$.provider')
                   AND s.account_alias=json_extract(e.payload,'$.account_alias')
                   WHERE e.event_id=? AND e.kind='relay_circuit' AND s.status='circuit_open'
                   AND NOT EXISTS (SELECT 1 FROM events later WHERE later.seq>e.seq
                       AND later.kind=e.kind AND later.payload=e.payload)""",
                    message.event_id,
                )
            )
        async with self.board.lock:
            rows = await self.db.read(
                "SELECT m.intent_id,m.target,e.payload FROM matches m "
                "JOIN events e USING(event_id) "
                "WHERE m.event_id=?",
                message.event_id,
            )
            if not rows:
                return False
            intent_id, target, raw = rows[0]
            hit = json.loads(raw)
            revision = await self.db.revision(intent_id)
            if hit.get("revision") != revision or hit.get("target") != target:
                return False
            item = next((i for i in await self.db.intents() if i.intent_id == intent_id), None)
            if item is None or not item.enabled:
                return False
            match = await self.board.match(item)
            if match is None:
                return None if await self._uncertain(target) else False
            if match.target != target or match.cost_micro != hit["cost_micro"]:
                return False
            offer = match.offer
            expires = min(
                t
                for t in (offer.expires_at, offer.stock_expires_at, offer.price_expires_at)
                if t is not None
            )
            if expires <= self.clock():
                return False
            return Review(match.source, match.version, revision, expires)

    async def _uncertain(self, target: str) -> bool:
        source, offer_id, config_hash = json.loads(target)
        _, valid, items = await self.db.snapshot(source)
        return not valid or any(
            o.offer_id == offer_id
            and o.config_hash == config_hash
            and o.availability == Availability.UNKNOWN
            for o in items
        )

    async def _effects(
        self, item: Intent, revision: int, *, first_pass_after: int | None = None
    ) -> tuple[Statement, ...]:
        rows = await self.db.read(
            "SELECT m.target,m.event_id,e.payload,e.seq FROM matches m "
            "JOIN events e USING(event_id) "
            "WHERE intent_id=?",
            item.intent_id,
        )
        previous: dict[str, str | int] = json.loads(rows[0][2]) if rows else {}
        target: str = rows[0][0] if rows else ""
        prior_id: str = rows[0][1] if rows else ""
        match = await self.board.match(item)
        actions: list[Statement] = []
        if match is None:
            if not rows or (item.enabled and await self._uncertain(target)):
                return ()
            return (
                (
                    "UPDATE notifications SET status='void' WHERE event_id=? "
                    "AND status IN ('pending','waiting')",
                    (prior_id,),
                ),
                ("DELETE FROM matches WHERE intent_id=?", (item.intent_id,)),
            )
        units = match.cost_micro
        same = match.target == target
        unchanged = (
            same and previous.get("revision") == revision and previous.get("cost_micro") == units
        )
        uid = prior_id if unchanged else uuid4().hex
        # If the first batch already created a hit, a late cheaper target revises
        # that hit. Unsent groups get the new text, accepted groups stay settled.
        same_series = same or (
            first_pass_after is not None
            and bool(rows)
            and rows[0][3] > first_pass_after
            and previous.get("revision") == revision
        )
        series = previous.get("series_id", prior_id) if same_series else uid
        now = self.clock()
        offer = match.offer
        excluded: frozenset[str] = frozenset()
        if same_series and self.queue:
            # Preserve acknowledgements across price revisions, including an ambiguous old send.
            delivered = await self.db.read(
                "SELECT DISTINCT n.group_name FROM notifications n JOIN events e USING(event_id) "
                "WHERE e.kind='intent_hit' AND (e.event_id=? OR "
                "json_extract(e.payload,'$.series_id')=?) "
                "AND n.recipient_id=? AND (n.status IN ('sent','unknown','sending','error') "
                "OR (n.event_id=? AND n.status NOT IN ('void','skipped')))",
                series,
                series,
                self.recipient,
                uid,
            )
            excluded = frozenset(row[0] for row in delivered)
        if not unchanged:
            if prior_id:
                actions.append(
                    (
                        "UPDATE notifications SET status='void' WHERE event_id=? "
                        "AND status IN ('pending','waiting')",
                        (prior_id,),
                    )
                )
            actions.extend(
                (
                    event(
                        "intent_hit",
                        {
                            "intent_id": item.intent_id,
                            "event_id": uid,
                            "source": match.source,
                            "offer_id": offer.offer_id,
                            "cost_micro": units,
                            "revision": revision,
                            "target": match.target,
                            "series_id": series,
                            "version": match.version,
                            "observed_at": stamp(now),
                        },
                        now,
                        uid,
                    ),
                    (
                        "INSERT INTO matches VALUES(?,?,?) ON CONFLICT(intent_id) DO UPDATE SET "
                        "target=excluded.target,event_id=excluded.event_id",
                        (item.intent_id, match.target, uid),
                    ),
                )
            )
        if self.queue:
            platform = {
                MATPOOL_PROVIDER: "矩池云",
                GPUHOME_PROVIDER: "智川云",
                AIGALAXY_PROVIDER: "智星云",
                XIANGONGYUN_PROVIDER: "仙宫云",
                COMPSHARE_PROVIDER: "优云智算",
                AUTODL_PROVIDER: "AutoDL",
                SUANJIAYUN_PROVIDER: "算家云",
                GPUSHARE_PROVIDER: "恒源云",
            }.get(offer.provider, offer.provider)
            label = f"{platform}/{offer.region}/{offer.gpu_model_norm}".replace("，", " ")
            cost = Decimal(units).scaleb(-6)
            msg = Notification(
                event_id=uid,
                recipient_id=self.recipient,
                title="GPU Radar 愿望单命中",
                body=f"{label} × {offer.gpu_count}，预计 {cost.normalize():f} 元",
                deep_link=offer.deep_link,
            )
            actions.extend(
                enqueue_sql(self.queue.plan, msg, NoticePriority.P1, now, exclude=excluded)
            )
        return tuple(actions)

    async def save(self, item: Intent, update: bool) -> bool:
        # Board.lock protects planning. Commit revision, hit and routes with CRUD.
        revision = await self.db.revision(item.intent_id) + 1
        effects = await self._effects(item, revision)
        saved = await self.db.save_intent(item, update=update, effects=effects)
        if saved and self.queue:
            self.queue.wake()
        return saved

    async def check_intents(self, *, first_pass_after: int | None = None) -> None:
        self.intent_error = False
        for item in await self.db.intents():
            try:
                actions = await self._effects(
                    item, await self.db.revision(item.intent_id), first_pass_after=first_pass_after
                )
                if actions:
                    await self.db.transaction(*actions)
                    if self.queue:
                        self.queue.wake()
            except (ArithmeticError, ValueError):
                self.intent_error = True

    def background(self) -> dict[str, str]:
        poll = (
            "starting"
            if self.poll_task is None
            else (
                "failed"
                if self.poll_task.done()
                else "degraded"
                if self.poll_error or self.intent_error
                else "running"
            )
        )
        return {"poll": poll, "queue": self.queue.status if self.queue else "disabled"}

    async def probe(self, item: ProbeRequest) -> Refresh:
        query = next((q for q in self.scheduler.adapters if source_id(q) == item.source), None)
        if query is None:
            raise HTTPException(404, "Unknown source")
        if query in self.scheduler.relay_policies:
            raise HTTPException(409, "Sync a new relay session first")
        async with self.probe_lock:
            saved = await self.db.health(scope_of(query).key)
            if not saved or saved[0].status != "red":
                raise HTTPException(409, "Source is not paused")
            if saved[0].auth_status == "invalid" and not item.credentials_updated:
                raise HTTPException(409, "Confirm refreshed credentials first")
            if saved[2] and saved[2] > self.clock():
                return Refresh(item.source, "backoff", retry_at=saved[2])
            result = await self.scheduler.probe(query)
            async with self.board.lock:
                await self.check_intents()
            return result

    async def check_relay_intents(self) -> None:
        async with self.board.lock:
            await self.check_intents()

    async def refresh(
        self, priority: Priority = Priority.MANUAL, *, startup: bool = False
    ) -> list[Refresh]:
        async def fetch(query: OfferQuery) -> Refresh:
            try:
                return await self.scheduler.refresh(query, priority, startup=startup)
            except Exception:
                source = source_id(query)
                scope = scope_of(query)
                now = self.clock()
                await self.db.transaction(
                    ("UPDATE snapshots SET valid=0 WHERE health_key=?", (scope.key,)),
                    *invalidate_history(scope.key, now),
                    (
                        "UPDATE provider_health SET payload=json_set(payload,'$.status','yellow') "
                        "WHERE health_key=? AND json_extract(payload,'$.status')='green'",
                        (scope.key,),
                    ),
                    event(
                        "alert",
                        {
                            "product": query.product,
                            "endpoint": query.endpoint,
                            "reason": "refresh_error",
                        },
                        now,
                    ),
                )
                return Refresh(source, "error")

        first_pass_after = None
        if len(self.scheduler.adapters) > 1:
            first_pass_after = int(
                (await self.db.read("SELECT COALESCE(MAX(seq),0) FROM events"))[0][0]
            )
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(fetch(q)) for q in self.scheduler.adapters]
            pending = set(tasks)
            while pending:
                _, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if pending:
                    _, pending = await asyncio.wait(pending, timeout=_MATCH_WAIT_SECONDS)
                if pending:
                    async with self.board.lock:
                        await self.check_intents(first_pass_after=first_pass_after)
        async with self.board.lock:
            await self.check_intents(first_pass_after=first_pass_after)
        return [task.result() for task in tasks]

    async def poll(self) -> None:
        while not self.stop.is_set():
            try:
                await self._poll()
            except Exception:
                self.poll_error = True
                await asyncio.sleep(1)

    async def _poll(self) -> None:
        # Re-evaluate the interval promptly when a wishlist is enabled.
        elapsed = 0
        prune_elapsed = 0
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=5)
                return
            except TimeoutError:
                elapsed += 5
                prune_elapsed += 5
            for scope in set(self.board.sources.values()):
                saved = await self.db.health(scope.key)
                if saved and saved[0].status == "green" and saved[1] and saved[1] <= self.clock():
                    await self.scheduler.health.get(scope)
            if self.scheduler.relay_policies and await self.relay.probe_due():
                await self.check_relay_intents()
            active = any(i.enabled for i in await self.db.intents())
            if elapsed >= (30 if active else 120):
                await self.refresh(Priority.WISHLIST if active else Priority.SCAN)
                self.poll_error = False
                elapsed = 0
            if prune_elapsed >= 3600:
                await self.db.prune_history(self.clock())
                prune_elapsed = 0


def create_app(
    settings: Settings | None = None,
    *,
    adapters: Mapping[OfferQuery, ReadOnlyAdapter] | None = None,
    delivery_plan: DeliveryPlan | None = None,
    clock: Clock = utcnow,
    mock: bool = False,
    recipient_id: str = "local",
    quiet: Quiet | None = None,
    limits: Mapping[str, Limit] | None = None,
    relay_store: RelaySecretStore | None = None,
    relay_policies: Mapping[OfferQuery, RelayPolicy] | None = None,
) -> FastAPI:
    if mock and adapters:
        raise ValueError("Select either mock or injected adapters")
    config = settings or (Settings() if mock else Settings.from_env())
    registry: dict[OfferQuery, ReadOnlyAdapter] = dict(adapters or {})
    if mock:
        registry[MOCK_QUERY] = MockAdapter(clock)
    return _build_app(
        config,
        clock,
        registry=registry,
        delivery_plan=delivery_plan,
        mock=mock,
        recipient_id=recipient_id,
        quiet=quiet,
        limits=limits,
        relay_store=relay_store,
        relay_policies=relay_policies,
    )


def create_live_app(
    settings: Settings | None = None,
    *,
    clock: Clock = utcnow,
    relay_store: RelaySecretStore | None = None,
) -> FastAPI:
    """Query MatPool, GpuHome, AI Galaxy, Xiangongyun and Suanjiayun (算家云) without login.

    Enable CompShare and alerts when configured, and AutoDL and Gpushare (恒源云)
    after local relay.
    """
    return _build_app(settings or Settings.from_env(), clock, live=True, relay_store=relay_store)


def _describe_notifications(
    plan: DeliveryPlan | None, *, live: bool, desktop_supported: bool
) -> dict[str, dict[str, object]]:
    if plan is not None:
        desktop_enabled = plan.desktop is not None
        desktop_reason = (
            "ok"
            if desktop_enabled
            else ("unsupported_platform" if live and not desktop_supported else "disabled")
        )
        return {
            "desktop": {"enabled": desktop_enabled, "reason": desktop_reason},
            "wechat": {"enabled": True, "reason": "ok"},
        }
    reason = "missing_wechat_credentials" if live else "disabled"
    return {
        "desktop": {"enabled": False, "reason": reason},
        "wechat": {"enabled": False, "reason": reason},
    }


def _build_app(
    config: Settings,
    clock: Clock,
    *,
    registry: Mapping[OfferQuery, ReadOnlyAdapter] | None = None,
    delivery_plan: DeliveryPlan | None = None,
    mock: bool = False,
    live: bool = False,
    recipient_id: str = "local",
    quiet: Quiet | None = None,
    limits: Mapping[str, Limit] | None = None,
    relay_store: RelaySecretStore | None = None,
    relay_policies: Mapping[OfferQuery, RelayPolicy] | None = None,
) -> FastAPI:
    secrets = frozenset(v.get_secret_value() for v in config.credentials.values())
    validate_identifier_alias(recipient_id, field_name="recipient_id", forbidden_secrets=secrets)
    for query in registry or ():
        validate_identifier_alias(
            query.credential_scope, field_name="credential_scope", forbidden_secrets=secrets
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        path = config.data_dir / ("mock.sqlite3" if mock else "radar.sqlite3")
        async with AsyncExitStack() as stack:
            store = relay_store
            if store is None:
                store = KeyringSecretStore() if live else MemorySecretStore()
            relay_manager = RelayManager(store)
            sources = dict(registry or {})
            plan = delivery_plan
            desktop_supported = is_desktop_toast_supported()
            if live:
                protect_http_logs()
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        timeout=20, event_hooks={"request": [_isolate_public_request]}
                    )
                )
                sources[default_matpool_query()] = MatPoolAdapter(client, clock=clock)
                sources[default_gpuhome_query()] = GpuhomeAdapter(client, clock=clock)
                sources[default_aigalaxy_query()] = AigalaxyAdapter(
                    client, clock=clock, deep_link=AIGALAXY_CONSOLE_URL
                )
                sources[default_xiangongyun_query()] = XiangongyunAdapter(client, clock=clock)
                sources[default_suanjiayun_query()] = SuanjiayunAdapter(client, clock=clock)
                alias = config.compshare_account_alias
                compshare = CompShareConfig.from_settings(config, account_id=alias)
                if compshare:
                    sources[default_compshare_query(account_id=alias)] = CompShareAdapter(
                        client, compshare, clock=clock
                    )
                sources[default_autodl_query()] = AutoDLAdapter(
                    client,
                    lambda alias: relay_manager.get_credentials(AUTODL_PROVIDER, alias),
                    clock=clock,
                )
                sources[default_gpushare_query()] = GpushareAdapter(
                    client,
                    lambda alias: relay_manager.get_credentials(GPUSHARE_PROVIDER, alias),
                    clock=clock,
                )
                wechat = WeChatSandboxConfig.from_settings(config)
                if wechat is not None:
                    plan = DeliveryPlan(
                        desktop=DesktopToastChannel() if desktop_supported else None,
                        wechat_primary=WeChatSandboxChannel(client, wechat, clock=clock),
                    )
            notify_info = _describe_notifications(
                plan, live=live, desktop_supported=desktop_supported
            )
            db = await stack.enter_async_context(Writer(path))
            if mock:
                await _seed_mock_history(db, clock())
            policies = dict(relay_policies or {})
            for query in sources:
                if platform := RELAY_PROVIDERS.get(query.product):
                    policies.setdefault(
                        query, RelayPolicy(platform.min_interval_seconds, platform.jitter_seconds)
                    )
            scheduler = Scheduler(
                db,
                sources,
                clock=clock,
                forbidden_secrets=secrets,
                relay_policies=policies,
                relay_unconfigured=set(policies),
            )
            runtime = Runtime(
                db,
                scheduler,
                config,
                mock,
                plan,
                recipient_id,
                quiet,
                limits,
                notification_info=notify_info,
                relay_manager=relay_manager,
            )
            app.state.board = runtime.board
            app.state.runtime = runtime
            app.state.relay = runtime.relay
            await runtime.relay.restore()
            await scheduler.start()
            try:
                await runtime.refresh(Priority.SCAN, startup=True)
                if runtime.queue:
                    await runtime.queue.start()
                async with asyncio.TaskGroup() as tasks:
                    runtime.poll_task = tasks.create_task(runtime.poll())
                    try:
                        yield
                    finally:
                        runtime.stop.set()
            finally:
                try:
                    if runtime.queue:
                        await runtime.queue.close()
                finally:
                    await scheduler.close()

    app = FastAPI(title="GPU Radar", lifespan=lifespan)
    install_routes(app)
    return app


def create_mock_app() -> FastAPI:
    return create_app(mock=True)


def main(argv: Sequence[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="GPU Radar", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mock", action="store_true", help="Use offline sample data (default)")
    mode.add_argument(
        "--live",
        action="store_true",
        help="Query MatPool, GpuHome, AI Galaxy, Xiangongyun and Suanjiayun (算家云) "
        "without login. Enable CompShare and alerts when configured. "
        "Use local relay for AutoDL and Gpushare (恒源云).",
    )
    args = parser.parse_args(argv)
    app = create_live_app() if args.live else create_mock_app()
    uvicorn.run(app, host="127.0.0.1", port=8765, access_log=False)


if __name__ == "__main__":
    main()
