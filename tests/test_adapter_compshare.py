from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from pydantic import SecretStr

from gpu_radar.adapters.base import AdapterError, OfferQuery
from gpu_radar.adapters.compshare import (
    COMPSHARE_API_URL,
    COMPSHARE_CONSOLE_URL,
    CompShareAdapter,
    CompShareConfig,
    default_compshare_query,
    encode_ucloud_params,
    normalize_compshare_gpu,
    sign_ucloud_params,
)
from gpu_radar.config import Settings
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost

NOW = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)


def _config() -> CompShareConfig:
    return CompShareConfig(
        public_key=SecretStr("pub-secret-id"),
        private_key=SecretStr("priv-super-secret"),
        account_id="acct-main",
    )


def test_ucloud_signature_matches_official_sdk_vector() -> None:
    signed = sign_ucloud_params(
        {"foo": "bar"},
        public_key="my_public_key",
        private_key="my_private_key",
    )
    assert signed["PublicKey"] == "my_public_key"
    assert signed["Signature"] == "d4411ab30953fb0bbcb1e7313081f05e4e91a394"

    flat = encode_ucloud_params(
        {"Disks": [{"IsBoot": True, "Type": "CLOUD_SSD", "Size": 100}], "Skip": None}
    )
    assert flat == {
        "Disks.0.IsBoot": "true",
        "Disks.0.Type": "CLOUD_SSD",
        "Disks.0.Size": "100",
    }


def test_gpu_normalization_and_config_redaction() -> None:
    assert normalize_compshare_gpu("4090") == "RTX 4090"
    assert normalize_compshare_gpu("4090D") == "RTX 4090D"
    assert normalize_compshare_gpu("3080Ti") == "RTX 3080 Ti"
    assert normalize_compshare_gpu("NVIDIA A100") == "A100"

    empty = Settings(credentials={"COMPSHARE_PUBLIC_KEY": SecretStr("only-pub")})
    assert CompShareConfig.from_settings(empty) is None

    full = Settings(
        credentials={
            "COMPSHARE_PUBLIC_KEY": SecretStr("pub-val"),
            "COMPSHARE_PRIVATE_KEY": SecretStr("priv-val"),
        }
    )
    cfg = CompShareConfig.from_settings(full)
    assert cfg is not None
    assert "priv-val" not in repr(cfg) + str(cfg)


@pytest.mark.asyncio
async def test_compshare_adapter_fetches_s4_capacity_and_p3_price() -> None:
    captured_price_forms: list[dict[str, list[str]]] = []

    def _dispatch(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        action = form["Action"][0]
        assert form["PublicKey"] == ["pub-secret-id"]
        assert "Signature" in form

        if action == "DescribeCompShareSupportZone":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "ZoneInfo": [
                        {"Region": "cn-wlcb", "Zone": "cn-wlcb-01", "Describe": "乌兰察布"}
                    ],
                },
            )
        if action == "DescribeAvailableCompShareInstanceTypes":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "AvailableInstanceTypes": [
                        {
                            "Name": "4090",
                            "Zone": "cn-wlcb-01",
                            "GraphicsMemory": {"Value": 24},
                            "MachineSizes": [
                                {
                                    "Gpu": 1,
                                    "Collection": [
                                        {
                                            "Cpu": 16,
                                            "Memory": [64, 128],
                                            "MinimalCpuPlatform": ["Auto"],
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "Name": "3090",
                            "Zone": "cn-wlcb-01",
                            "GraphicsMemory": {"Value": 24},
                            "MachineSizes": [
                                {
                                    "Gpu": 1,
                                    "Collection": [
                                        {
                                            "Cpu": 12,
                                            "Memory": [32],
                                            "MinimalCpuPlatform": ["Auto"],
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                },
            )
        if action == "DescribeCompShareImages":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "ImageSet": [{"CompShareImageId": "img-ubuntu-22", "Status": "Available"}],
                },
            )
        if action == "CheckCompShareResourceCapacity":
            gpu_type = form["GpuType"][0]
            assert form["Disks.0.IsBoot"] == ["true"]
            assert form["Disks.0.Size"] == ["100"]
            if gpu_type == "4090":
                return httpx.Response(
                    200,
                    json={
                        "RetCode": 0,
                        "Specs": [{"Gpu": 1, "Cpu": 16, "Mem": 64, "ResourceEnough": True}],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "Specs": [{"Gpu": 1, "Cpu": 12, "Mem": 32, "ResourceEnough": False}],
                },
            )
        if action == "GetCompShareInstancePrice":
            captured_price_forms.append(form)
            gpu_type = form["GpuType"][0]
            if gpu_type == "4090":
                assert form["Memory"] == ["65536"]  # 64 GiB -> MB
                return httpx.Response(
                    200,
                    json={
                        "RetCode": 0,
                        "PriceDetails": [
                            {"ChargeType": "Postpay", "Instance": 1.68, "SystemDisks": 0}
                        ],
                    },
                )
            assert form["Memory"] == ["32768"]  # 32 GiB -> MB
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "PriceDetails": [
                        {"ChargeType": "Postpay", "Instance": 1.15, "SystemDisks": 0.05}
                    ],
                },
            )
        raise AssertionError(f"Unexpected action: {action}")

    with respx.mock(assert_all_called=True) as mock:
        mock.post(COMPSHARE_API_URL).mock(side_effect=_dispatch)
        async with httpx.AsyncClient() as client:
            adapter = CompShareAdapter(client, _config(), clock=lambda: NOW)
            assert "priv-super-secret" not in repr(adapter)
            page = await adapter.fetch_offers(default_compshare_query(account_id="acct-main"))

    assert page.next_page is None
    assert len(page.offers) == 2
    assert len(captured_price_forms) == 2

    by_model = {o.gpu_model_norm: o for o in page.offers}
    rtx4090 = by_model["RTX 4090"]
    rtx3090 = by_model["RTX 3090"]

    assert rtx4090.provider == "compshare"
    assert rtx4090.account_id == "acct-main"
    assert rtx4090.access_mode == AccessMode.AUTH_READONLY
    assert rtx4090.stock_level == StockLevel.S4
    assert rtx4090.price_level == PriceLevel.P3
    assert rtx4090.availability == Availability.AVAILABLE
    assert rtx4090.available_count is None
    assert rtx4090.raw_price == Decimal("1.68")
    assert "network_cost" in rtx4090.extra_costs.excluded_items
    assert rtx4090.disk_note and "未报价扩展项另计" in rtx4090.disk_note
    assert rtx4090.deep_link == COMPSHARE_CONSOLE_URL
    assert evaluate_evidence(rtx4090, now=NOW).section == "实时有货榜"
    cost_4090 = calculate_task_cost(rtx4090, 120)
    assert cost_4090.complete and cost_4090.effective_task_cost == Decimal("3.36")

    # 3090 is ResourceEnough=False -> reference section; hourly price includes 0.05 SystemDisks.
    assert rtx3090.availability == Availability.UNAVAILABLE
    assert rtx3090.available_count is None
    assert rtx3090.raw_price == Decimal("1.20")
    assert evaluate_evidence(rtx3090, now=NOW).section == "参考区"


@pytest.mark.asyncio
async def test_compshare_auth_error_rate_limit_and_scope_mismatch() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.post(COMPSHARE_API_URL).mock(
            return_value=httpx.Response(
                200, json={"RetCode": 171, "Message": "Signature VerifyAC Error"}
            )
        )
        async with httpx.AsyncClient() as client:
            adapter = CompShareAdapter(client, _config(), clock=lambda: NOW)
            with pytest.raises(AdapterError) as caught:
                await adapter.fetch_offers(default_compshare_query(account_id="acct-main"))
    assert caught.value.status_code == 401
    assert "priv-super-secret" not in str(caught.value)

    with respx.mock(assert_all_called=True) as mock:
        mock.post(COMPSHARE_API_URL).mock(
            return_value=httpx.Response(429, headers={"Retry-After": "30"})
        )
        async with httpx.AsyncClient() as client:
            adapter = CompShareAdapter(client, _config(), clock=lambda: NOW)
            with pytest.raises(AdapterError) as caught_429:
                await adapter.fetch_offers(default_compshare_query(account_id="acct-main"))
    assert caught_429.value.status_code == 429
    assert caught_429.value.retry_after_seconds == 30

    async with httpx.AsyncClient() as client:
        adapter = CompShareAdapter(client, _config(), clock=lambda: NOW)
        with pytest.raises(AdapterError):
            await adapter.fetch_offers(
                OfferQuery(
                    product="compshare_gpu",
                    credential_scope="other-account",
                    region="all",
                    endpoint="/ucompshare",
                )
            )


@pytest.mark.asyncio
async def test_postpay_basis_and_configuration_identity() -> None:
    machine: dict[str, object] = {
        "Name": "4090",
        "Zone": "z",
        "MachineSizes": [{"Gpu": 1, "Collection": [{"Cpu": 4, "Memory": [8]}]}],
    }
    price: dict[str, str | int] = {
        "ChargeType": "Dynamic",
        "Instance": 2,
        "SystemDisks": 0,
        "CompShareImage": 0,
    }

    def respond(req: httpx.Request) -> httpx.Response:
        form = parse_qs(req.content.decode())
        action = form["Action"][0]
        if action == "DescribeAvailableCompShareInstanceTypes":
            return httpx.Response(200, json={"RetCode": 0, "AvailableInstanceTypes": [machine]})
        assert form["Zone"] == ["z"] and form["Region"] == ["r"]
        if action == "CheckCompShareResourceCapacity":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "Specs": [{"Gpu": 1, "Cpu": 4, "Mem": 8, "ResourceEnough": True}],
                },
            )
        return httpx.Response(200, json={"RetCode": 0, "PriceDetails": [price]})

    query = default_compshare_query("r", zone="z", account_id="acct-main")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ids: set[str] = set()
        for image in ("one", "two"):
            for disk in ("ssd", "hdd"):
                adapter = CompShareAdapter(client, _config(), image_id=image, boot_disk_type=disk)
                offer = (await adapter.fetch_offers(query)).offers[0]
                assert offer.raw_price == Decimal(2)
                ids.add(offer.config_hash)
        assert len(ids) == 4
        adapter = CompShareAdapter(client, _config(), image_id="one")
        for invalid in (
            {"ChargeType": "Monthly", "Instance": 15, "SystemDisks": 0, "CompShareImage": 0},
            {"ChargeType": "Postpay", "Instance": 1, "CompShareImage": 0},
            {"ChargeType": "Postpay", "Instance": 1, "Currency": "USD", "SystemDisks": 0},
        ):
            price = invalid
            offer = (await adapter.fetch_offers(query)).offers[0]
            assert not calculate_task_cost(offer, 60).complete
        machine["Zone"] = "other"
        with pytest.raises(AdapterError):
            await adapter.fetch_offers(query)
        machine.clear()
        with pytest.raises(AdapterError):
            await adapter.fetch_offers(query)


@pytest.mark.asyncio
async def test_p2_11_compshare_account_alias_validation_isolation_and_key_rotation() -> None:
    from gpu_radar.core.scheduler import source_id

    for bad_alias in ("", "   ", "public", "bad alias!", "acct/slash", "a" * 65):
        with pytest.raises(ValueError):
            default_compshare_query(account_id=bad_alias)
        with pytest.raises(ValueError):
            CompShareConfig(
                public_key=SecretStr("pub-1"),
                private_key=SecretStr("priv-1"),
                account_id=bad_alias,
            )

    # Raw credentials must never be accepted as the local alias.
    with pytest.raises(ValueError):
        CompShareConfig(
            public_key=SecretStr("pub-secret-1"),
            private_key=SecretStr("priv-secret-1"),
            account_id="pub-secret-1",
        )
    with pytest.raises(ValueError):
        CompShareConfig(
            public_key=SecretStr("pub-secret-1"),
            private_key=SecretStr("priv-secret-1"),
            account_id="priv-secret-1",
        )

    machine: dict[str, object] = {
        "Name": "4090",
        "Zone": "z",
        "MachineSizes": [{"Gpu": 1, "Collection": [{"Cpu": 4, "Memory": [8]}]}],
    }
    price: dict[str, str | int] = {
        "ChargeType": "Dynamic",
        "Instance": 2,
        "SystemDisks": 0,
        "CompShareImage": 0,
    }

    def respond(req: httpx.Request) -> httpx.Response:
        form = parse_qs(req.content.decode())
        action = form["Action"][0]
        if action == "DescribeAvailableCompShareInstanceTypes":
            return httpx.Response(200, json={"RetCode": 0, "AvailableInstanceTypes": [machine]})
        if action == "CheckCompShareResourceCapacity":
            return httpx.Response(
                200,
                json={
                    "RetCode": 0,
                    "Specs": [{"Gpu": 1, "Cpu": 4, "Mem": 8, "ResourceEnough": True}],
                },
            )
        return httpx.Response(200, json={"RetCode": 0, "PriceDetails": [price]})

    q_a = default_compshare_query("r", zone="z", account_id="acct-a")
    q_b = default_compshare_query("r", zone="z", account_id="acct-b")
    assert source_id(q_a) != source_id(q_b)

    cfg_a_v1 = CompShareConfig(
        public_key=SecretStr("pub-a1"), private_key=SecretStr("priv-a1"), account_id=" acct-a "
    )
    cfg_a_v2 = CompShareConfig(
        public_key=SecretStr("pub-a2"), private_key=SecretStr("priv-a2"), account_id="acct-a"
    )
    cfg_b = CompShareConfig(
        public_key=SecretStr("pub-b1"), private_key=SecretStr("priv-b1"), account_id="acct-b"
    )
    assert cfg_a_v1.account_id == "acct-a"

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        offer_a1 = (
            await CompShareAdapter(client, cfg_a_v1, image_id="img1").fetch_offers(q_a)
        ).offers[0]
        offer_a2 = (
            await CompShareAdapter(client, cfg_a_v2, image_id="img1").fetch_offers(q_a)
        ).offers[0]
        offer_b = (await CompShareAdapter(client, cfg_b, image_id="img1").fetch_offers(q_b)).offers[
            0
        ]

    assert offer_a1.account_id == "acct-a"
    assert offer_a2.account_id == "acct-a"
    assert offer_b.account_id == "acct-b"
    # Same alias rotating keys keeps source_id and config_hash continuous;
    # distinct aliases isolate source_id even on identical GPU specs.
    assert offer_a1.config_hash == offer_a2.config_hash == offer_b.config_hash
    assert source_id(
        default_compshare_query("r", zone="z", account_id=cfg_a_v1.account_id)
    ) == source_id(default_compshare_query("r", zone="z", account_id=cfg_a_v2.account_id))
