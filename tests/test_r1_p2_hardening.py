"""Regression tests covering all 10 R1 P2 hardening items (P2-01 through P2-10)."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from pydantic import SecretStr

from gpu_radar.adapters.aigalaxy import (
    AIGALAXY_OPTIONS_URL,
    AIGALAXY_PRICEINFO_URL,
    AIGALAXY_SELECTOR_URL,
)
from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery, ReadOnlyAdapter
from gpu_radar.adapters.compshare import (
    COMPSHARE_API_URL,
    CompShareAdapter,
    CompShareConfig,
    default_compshare_query,
)
from gpu_radar.adapters.gpuhome import GPUHOME_DATACENTERS_URL, GPUHOME_PRODUCTS_URL
from gpu_radar.adapters.matpool import MATPOOL_MARKET_URL, parse_matpool_html
from gpu_radar.adapters.xiangongyun import XIANGONGYUN_LIST_URL
from gpu_radar.config import Settings
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.history import PriceInterval, evaluate_deal
from gpu_radar.core.models import (
    AccessMode,
    Availability,
    GPUOffer,
    PriceLevel,
    StockLevel,
)
from gpu_radar.core.scheduler import Scheduler, source_id
from gpu_radar.db.writer import Writer, event
from gpu_radar.main import MockAdapter, create_app, create_live_app
from gpu_radar.notifier.base import Notification
from gpu_radar.notifier.wechat_sandbox import (
    WECHAT_CREDENTIAL_URL,
    WECHAT_TEMPLATE_SEND_URL,
    WeChatSandboxChannel,
    WeChatSandboxConfig,
)

NOW = datetime(2026, 12, 24, 4, 0, tzinfo=UTC)
FRESH = NOW + timedelta(minutes=5)
APP_JS_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "gpu_radar" / "web" / "static" / "app.js"
)


def _offer(**changes: object) -> GPUOffer:
    return GPUOffer.model_validate(
        {
            "provider": "mock",
            "product": "mock-gpu",
            "region": "local",
            "offer_id": "o1",
            "config_hash": "cfg-1",
            "access_mode": "PUBLIC",
            "stock_level": "S2",
            "price_level": "P2",
            "availability": "available",
            "gpu_model_norm": "RTX 4090",
            "gpu_count": 1,
            "billing_type": "on_demand",
            "price_basis": "per_gpu",
            "raw_price": "2.00",
            "stock_expires_at": FRESH,
            "price_expires_at": FRESH,
            "fetched_at": NOW,
            **changes,
        }
    )


@pytest.mark.asyncio
async def test_p2_01_wechat_concurrent_expired_token_refreshes_once_and_clamps_ttl() -> None:
    current = [NOW]
    token_calls = 0
    post_barrier = asyncio.Event()
    saw_stale = 0

    def _token(_request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        token_calls += 1
        if token_calls == 1:
            return httpx.Response(200, json={"access_token": "tok-old", "expires_in": 9999999})
        if token_calls == 2:
            return httpx.Response(200, json={"access_token": "tok-new", "expires_in": 9999999})
        return httpx.Response(200, json={"access_token": "tok-ttl", "expires_in": 7200})

    async def _send(request: httpx.Request) -> httpx.Response:
        nonlocal saw_stale
        auth_val = request.url.params.get("access_token")
        if auth_val == "tok-old":
            saw_stale += 1
            if saw_stale == 3:
                post_barrier.set()
            await asyncio.wait_for(post_barrier.wait(), timeout=2)
            return httpx.Response(200, json={"errcode": 42001, "errmsg": "expired"})
        assert auth_val in ("tok-new", "tok-ttl")
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    cfg = WeChatSandboxConfig(
        app_id=SecretStr("a"),
        app_secret=SecretStr("s"),
        openid=SecretStr("o"),
        template_id=SecretStr("t"),
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(WECHAT_CREDENTIAL_URL).mock(side_effect=_token)
        send_route = mock.post(WECHAT_TEMPLATE_SEND_URL).mock(side_effect=_send)
        async with httpx.AsyncClient() as client:
            ch = WeChatSandboxChannel(client, cfg, clock=lambda: current[0])
            msgs = [
                Notification(
                    event_id=f"e-{i}",
                    recipient_id="local",
                    title="t",
                    body="A30 × 1，预计 4.38 元",
                )
                for i in range(3)
            ]
            results = await asyncio.gather(*(ch.send(m) for m in msgs))
            assert results == [True, True, True]
            assert token_calls == 2  # Initial + ONE shared refresh across 3 concurrent 42001s.

            # Absurd expires_in=9999999 must be clamped to <= 86400s, so advancing 86401s refreshes.
            current[0] = NOW + timedelta(seconds=86401)
            assert await ch.send(msgs[0]) is True

    assert token_calls == 3
    assert send_route.call_count == 7


def test_p2_02_history_low_precision_context_and_extreme_exponent() -> None:
    hour = timedelta(hours=1)
    rows = [
        PriceInterval(NOW, NOW + 4 * hour, Availability.AVAILABLE, Decimal(1)),
        PriceInterval(
            NOW + 4 * hour,
            NOW + 8 * hour - timedelta(microseconds=1),
            Availability.AVAILABLE,
            Decimal(2),
        ),
    ]
    with localcontext() as ctx:
        ctx.prec = 3
        deal = evaluate_deal(
            rows,
            current_price=Decimal(1),
            now=NOW + 10 * hour,
            window=10 * hour,
        )
    assert not deal.is_good_deal
    assert "low_query_coverage" in deal.reasons

    with pytest.raises(ValueError, match=r"exponent|range"):
        PriceInterval(NOW, NOW + 7 * hour, Availability.AVAILABLE, Decimal("1E+999999"))


@pytest.mark.asyncio
async def test_p2_03_corrupted_s4_rejected_in_evidence_and_scheduler(tmp_path: Path) -> None:
    valid_s4 = _offer(
        stock_level=StockLevel.S4,
        price_level=PriceLevel.P3,
        access_mode=AccessMode.AUTH_READONLY,
        account_id="acct-1",
    )
    corrupted = valid_s4.model_copy(update={"available_count": 2, "count_unit": "gpu"})
    decision = evaluate_evidence(corrupted, now=NOW)
    assert not decision.is_live
    assert "invalid_s4_count" in decision.reasons

    class CorruptingAdapter(ReadOnlyAdapter):
        call = 0

        async def fetch_offers(self, query: OfferQuery) -> OfferPage:
            self.call += 1
            if self.call == 1:
                return OfferPage(offers=(valid_s4,))
            return OfferPage(offers=(corrupted,))

    query = OfferQuery(
        product="mock-gpu", credential_scope="acct-1", region="local", endpoint="market"
    )
    async with Writer(tmp_path / "p203.sqlite3") as db:
        sched = Scheduler(db, {query: CorruptingAdapter()}, clock=lambda: NOW)
        await sched.start()
        try:
            r1 = await sched.refresh(query)
            assert r1.status == "published"
            r2 = await sched.refresh(query)
            assert r2.status == "unknown"
            version, valid, offers = await db.snapshot(source_id(query))
            assert version == 1 and not valid and offers[0].available_count is None
        finally:
            await sched.close()


@pytest.mark.asyncio
async def test_p2_04_retention_pruning_resync_and_sse_limit(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path), mock=True, clock=lambda: NOW)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as session,
    ):
        db: Writer = app.state.runtime.db
        old_time = NOW - timedelta(days=10)
        await db.transaction(
            event("snapshot", {"source": "s", "version": 0, "count": 0}, old_time, "old-evt"),
            ("INSERT INTO channel_limits VALUES('test','2026-12-01',1,10,0)", ()),
        )
        deleted = await db.prune_history(NOW, retention_days=7)
        assert deleted >= 1
        assert await db.pruned_seq() >= 1
        assert not await db.read("SELECT 1 FROM channel_limits WHERE day='2026-12-01'")

        # Cursor behind pruned_seq emits resync event.
        res = await session.get("events/stream?after=1&once=true")
        assert res.status_code == 200
        assert "event: resync" in res.text

        # Exceeding max_sse_clients returns 503.
        app.state.board.max_sse_clients = 0
        assert (await session.get("events/stream?once=true")).status_code == 503

    js = await asyncio.to_thread(APP_JS_PATH.read_text, encoding="utf-8")
    assert "MAX_KNOWN_MODELS" in js
    assert 'addEventListener("resync"' in js


def test_p2_05_reject_secret_as_scope_or_recipient(tmp_path: Path) -> None:
    sentinel = "SecretKeyValue12345"
    settings = Settings(
        data_dir=tmp_path,
        credentials={"COMPSHARE_PRIVATE_KEY": SecretStr(sentinel)},
    )
    with pytest.raises(ValueError, match="recipient_id"):
        create_app(settings, mock=True, recipient_id=sentinel)
    with pytest.raises(ValueError, match="recipient_id"):
        create_app(settings, mock=True, recipient_id="bad id with spaces")
    bad_query = OfferQuery(product="p", credential_scope=sentinel, region="r", endpoint="/e")
    with pytest.raises(ValueError, match="credential_scope"):
        create_app(settings, adapters={bad_query: MockAdapter()})


@pytest.mark.asyncio
async def test_p2_06_health_exposes_notification_degradation_states(tmp_path: Path) -> None:
    market_html = (
        '<script type="application/ld+json">{"@type":"ItemList","url":"https://matpool.com/host-market/gpu",'
        '"numberOfItems":1,"itemListElement":[{"@type":"ListItem","item":{"@type":"Product",'
        '"name":"A30 1区 GPU 云服务器","description":"显存 24GB，按小时计费",'
        '"offers":{"@type":"Offer","price":2.19,"priceCurrency":"CNY",'
        '"availability":"https://schema.org/InStock"}}}]}</script>'
    )
    keys = ("WECHAT_APP_ID", "WECHAT_APP_SECRET", "WECHAT_OPENID", "WECHAT_TEMPLATE_ID")
    cases = [
        (0, True, False, False, "missing_wechat_credentials"),
        (4, False, False, True, "unsupported_platform"),
        (4, True, True, True, "ok"),
    ]
    for idx, (count, desktop_ok, exp_desk, exp_wx, exp_desk_reason) in enumerate(cases):
        cfg = Settings(
            data_dir=tmp_path / f"case-{idx}",
            credentials={k: SecretStr("val") for k in keys[:count]},
        )
        app = create_live_app(cfg, clock=lambda: NOW)
        with (
            respx.mock(assert_all_called=True) as mock,
            patch("gpu_radar.main.is_desktop_toast_supported", return_value=desktop_ok),
        ):
            mock.get(MATPOOL_MARKET_URL).mock(return_value=httpx.Response(200, text=market_html))
            mock.get(GPUHOME_DATACENTERS_URL).respond(200, json={"code": 0, "data": []})
            mock.get(GPUHOME_PRODUCTS_URL).respond(200, json={"code": 0, "data": []})
            mock.post(AIGALAXY_OPTIONS_URL).respond(
                200, json={"status": 0, "data": {"district_selector": []}}
            )
            mock.post(AIGALAXY_SELECTOR_URL).respond(
                200, json={"status": 0, "data": {"all_gputypes": [], "gpu_resource_map": {}}}
            )
            mock.post(AIGALAXY_PRICEINFO_URL).respond(
                200, json={"status": 0, "data": {"gpuConfigsMap": {}}}
            )
            mock.post(XIANGONGYUN_LIST_URL).respond(200, json={"code": 200, "data": []})
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
                ) as session,
            ):
                health = (await session.get("health")).json()
                notif = health["notifications"]
                assert notif["desktop"]["enabled"] is exp_desk
                assert notif["desktop"]["reason"] == exp_desk_reason
                assert notif["wechat"]["enabled"] is exp_wx


def test_p2_07_matpool_rejects_unrepresentable_precision_at_parse_time() -> None:
    def _doc(price: object) -> str:
        payload = {
            "@type": "ItemList",
            "url": MATPOOL_MARKET_URL,
            "numberOfItems": 1,
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "item": {
                        "@type": "Product",
                        "name": "A30 1区 GPU 云服务器",
                        "description": "显存 24GB，按小时计费",
                        "offers": {
                            "@type": "Offer",
                            "price": price,
                            "priceCurrency": "CNY",
                            "availability": "https://schema.org/InStock",
                        },
                    },
                }
            ],
        }
        return f'<script type="application/ld+json">{json.dumps(payload)}</script>'

    with pytest.raises(AdapterError):
        parse_matpool_html(_doc("1e-7"), fetched_at=NOW)

    sci_offers = parse_matpool_html(_doc("1.5e0"), fetched_at=NOW)
    assert sci_offers[0].raw_price == Decimal("1.5")

    zero_offers = parse_matpool_html(_doc("0"), fetched_at=NOW)
    assert zero_offers[0].raw_price == Decimal(0)


@pytest.mark.asyncio
async def test_p2_08_compshare_cancels_siblings_and_enforces_available_image_ttl() -> None:
    cfg = CompShareConfig(
        public_key=SecretStr("pub"),
        private_key=SecretStr("priv"),
        account_id="acct-p208",
    )

    query = default_compshare_query("cn-wlcb", zone="cn-wlcb-01", account_id="acct-p208")
    single_type = {
        "RetCode": 0,
        "AvailableInstanceTypes": [
            {
                "Name": "4090",
                "Zone": "cn-wlcb-01",
                "MachineSizes": [{"Gpu": 1, "Collection": [{"Cpu": 16, "Memory": [64]}]}],
            }
        ],
    }

    # 1. Unavailable-only image list must fail instead of falling back to first entry.
    def _dead_images(request: httpx.Request) -> httpx.Response:
        action = parse_qs(request.content.decode("utf-8"))["Action"][0]
        if action == "DescribeAvailableCompShareInstanceTypes":
            return httpx.Response(200, json=single_type)
        if action == "DescribeCompShareImages":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "ImageSet": [{"CompShareImageId": "img-dead", "Status": "Deleted"}],
                },
            )
        raise AssertionError(f"Unexpected action {action}")

    with respx.mock(assert_all_called=True) as mock:
        mock.post(COMPSHARE_API_URL).mock(side_effect=_dead_images)
        async with httpx.AsyncClient() as client:
            adapter = CompShareAdapter(client, cfg, clock=lambda: NOW)
            with pytest.raises(AdapterError):
                await adapter.fetch_offers(query)

    # 2. Image cache expires after TTL and refreshes cleanly through public fetch_offers.
    current = [NOW]
    image_calls = 0

    def _ttl_flow(request: httpx.Request) -> httpx.Response:
        nonlocal image_calls
        action = parse_qs(request.content.decode("utf-8"))["Action"][0]
        if action == "DescribeAvailableCompShareInstanceTypes":
            return httpx.Response(200, json=single_type)
        if action == "DescribeCompShareImages":
            image_calls += 1
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "ImageSet": [{"CompShareImageId": f"img-{image_calls}", "Status": "Available"}],
                },
            )
        if action == "CheckCompShareResourceCapacity":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "Specs": [{"Gpu": 1, "Cpu": 16, "Mem": 64, "ResourceEnough": True}],
                },
            )
        if action == "GetCompShareInstancePrice":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "PriceDetails": [{"ChargeType": "Postpay", "Instance": 2.0, "SystemDisks": 0}],
                },
            )
        raise AssertionError(f"Unexpected action {action}")

    with respx.mock(assert_all_called=True) as mock:
        mock.post(COMPSHARE_API_URL).mock(side_effect=_ttl_flow)
        async with httpx.AsyncClient() as client:
            adapter = CompShareAdapter(
                client, cfg, image_cache_ttl_seconds=60, clock=lambda: current[0]
            )
            p1 = await adapter.fetch_offers(query)
            assert p1.offers[0].image == "img-1"
            current[0] = NOW + timedelta(seconds=30)
            p2 = await adapter.fetch_offers(query)
            assert p2.offers[0].image == "img-1"
            current[0] = NOW + timedelta(seconds=61)
            p3 = await adapter.fetch_offers(query)
            assert p3.offers[0].image == "img-2"
    assert image_calls == 2

    # 3. Batch failure cancels remaining sibling tasks and preserves 401 auth classification.
    started_slow = asyncio.Event()
    cancelled_slow = False

    async def _slow_or_401(request: httpx.Request) -> httpx.Response:
        nonlocal cancelled_slow
        form = parse_qs(request.content.decode("utf-8"))
        action = form["Action"][0]
        if action == "DescribeAvailableCompShareInstanceTypes":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "AvailableInstanceTypes": [
                        {
                            "Name": "3090",
                            "Zone": "cn-wlcb-01",
                            "MachineSizes": [
                                {"Gpu": 1, "Collection": [{"Cpu": 8, "Memory": [32]}]}
                            ],
                        },
                        {
                            "Name": "4090",
                            "Zone": "cn-wlcb-01",
                            "MachineSizes": [
                                {"Gpu": 1, "Collection": [{"Cpu": 16, "Memory": [64]}]}
                            ],
                        },
                    ],
                },
            )
        if action == "CheckCompShareResourceCapacity":
            if form["GpuType"][0] == "3090":
                await started_slow.wait()
                return httpx.Response(200, json={"RetCode": 171, "Message": "VerifyAC Error"})
            started_slow.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled_slow = True
                raise
        raise AssertionError(f"Unexpected action {action}")

    with respx.mock(assert_all_called=True) as mock:
        mock.post(COMPSHARE_API_URL).mock(side_effect=_slow_or_401)
        async with httpx.AsyncClient() as client:
            adapter = CompShareAdapter(client, cfg, image_id="img-1", clock=lambda: NOW)
            with pytest.raises(AdapterError) as caught:
                await adapter.fetch_offers(
                    default_compshare_query("cn-wlcb", zone="cn-wlcb-01", account_id="acct-p208")
                )
    assert caught.value.status_code == 401
    assert cancelled_slow is True


@pytest.mark.asyncio
async def test_p2_09_missing_count_unit_rejected_and_unranked_section_clear(
    tmp_path: Path,
) -> None:
    offer = _offer(gpu_count=4, same_host=True, available_count=1, count_unit=None)
    decision = evaluate_evidence(offer, now=NOW)
    assert not decision.is_live
    assert "missing_count_unit" in decision.reasons

    app = create_app(Settings(data_dir=tmp_path), mock=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as session,
    ):
        data = (await session.get("offers")).json()
        unranked_row = data["unranked"][0]
        assert unranked_row["section"] == "unranked"
        assert unranked_row["bucket"] == "unranked"
        assert unranked_row["evidence_live"] is True
        assert unranked_row["ranked"] is False


@pytest.mark.asyncio
async def test_p2_10_cross_process_writer_exclusivity_protects_inflight_state(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "exclusive.sqlite3"
    insert_sql = (
        "INSERT INTO notifications(event_id,recipient_id,channel,group_name,priority,"
        "message,status,attempts,due) VALUES("
        "'e1','local','wx','wechat','P1','{}','sending',1,'2026-12-24T00:00:00+00:00')"
    )
    holder_script = (
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from gpu_radar.db.writer import Writer\n"
        "async def run():\n"
        "  async with Writer(Path(sys.argv[1])) as db:\n"
        f"    await db.transaction(({insert_sql!r}, ()))\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
        "asyncio.run(run())\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-c",
        holder_script,
        str(db_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        ready = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
        assert ready.decode("utf-8").strip() == "LOCKED"

        # A second process (or Writer) must fail BEFORE modifying 'sending' rows.
        with pytest.raises(RuntimeError, match="locked by another process"):
            async with Writer(db_path):
                pytest.fail("Second process should not acquire exclusive DB lock")
    finally:
        if proc.stdin is not None:
            proc.stdin.write(b"\n")
            await proc.stdin.drain()
            proc.stdin.close()
        await asyncio.wait_for(proc.wait(), timeout=10)

    # After first process exits, reopening succeeds and 'sending' row was untouched while locked.
    async with Writer(db_path) as db:
        rows = await db.read("SELECT status FROM notifications WHERE event_id='e1'")
        assert rows[0][0] == "sending"
