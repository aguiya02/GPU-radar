from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from gpu_radar.config import Settings
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import GPUOffer
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification, NotificationChannel

NOW = datetime(2026, 12, 23, tzinfo=UTC)
FRESH = NOW + timedelta(minutes=2)


def _offer(**changes: object) -> GPUOffer:
    return GPUOffer.model_validate(
        {
            "provider": "matpool",
            "product": "gpu",
            "region": "test",
            "offer_id": "test",
            "config_hash": "target",
            "access_mode": "PUBLIC",
            "stock_level": "S2",
            "price_level": "P2",
            "availability": "available",
            "gpu_model_norm": "A16",
            "gpu_count": 1,
            "billing_type": "on_demand",
            "price_basis": "per_gpu",
            "raw_price": "0.55",
            "stock_expires_at": FRESH,
            "price_expires_at": FRESH,
            "fetched_at": NOW,
            **changes,
        }
    )


def test_public_s2_p2_is_live() -> None:
    offer = _offer(deep_link="https://matpool.com/host-market/gpu")
    assert offer.available_count is None
    assert evaluate_evidence(offer, now=NOW).section == "实时有货榜"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("stock_level", "S0"),
        ("stock_level", "S1"),
        ("price_level", "P0"),
        ("price_level", "P1"),
        ("availability", "unknown"),
        ("availability", "unavailable"),
        ("access_mode", "MANUAL"),
        ("access_mode", "AUTH_GENERAL"),
        ("raw_price", None),
        ("available_count", 0),
        ("price_expires_at", NOW),
        ("stock_expires_at", NOW),
        ("expires_at", NOW),
        ("stock_expires_at", None),
        ("price_expires_at", None),
        ("fetched_at", FRESH),
    ],
)
def test_reference_only(field: str, value: object) -> None:
    result = evaluate_evidence(_offer(**{field: value}), now=NOW)
    assert result.section == "参考区"
    assert result.reasons


@pytest.mark.parametrize("same_host", [False, None])
def test_distributed_or_unknown_location_is_not_local(same_host: bool | None) -> None:
    offer = _offer(
        stock_level="S3", gpu_count=2, available_count=2, count_unit="gpu", same_host=same_host
    )
    assert not evaluate_evidence(offer, now=NOW).is_live


@pytest.mark.parametrize(("unit", "live"), [("gpu", False), ("machine", True)])
def test_count_unit_matters(unit: str, live: bool) -> None:
    offer = _offer(
        stock_level="S3", gpu_count=2, available_count=1, count_unit=unit, same_host=True
    )
    assert evaluate_evidence(offer, now=NOW).is_live is live


def test_s4_exact_combination_only() -> None:
    offer = _offer(
        stock_level="S4",
        gpu_count=2,
        price_level="P3",
        access_mode="AUTH_READONLY",
        account_id="account-a",
    )
    assert offer.available_count is None
    assert evaluate_evidence(
        offer, now=NOW, target_gpu_count=2, target_config_hash="target"
    ).is_live
    assert not evaluate_evidence(offer, now=NOW, target_gpu_count=4).is_live
    assert not evaluate_evidence(offer, now=NOW, target_config_hash="different").is_live
    negative = _offer(stock_level="S4", gpu_count=2, availability="unavailable")
    assert not evaluate_evidence(negative, now=NOW).is_live


def test_s4_does_not_override_known_split_placement() -> None:
    split = _offer(stock_level="S4", gpu_count=2, same_host=False)
    assert not evaluate_evidence(split, now=NOW).is_live


@pytest.mark.parametrize("count", [0, 1, 2])
def test_s4_cannot_report_counts(count: int) -> None:
    with pytest.raises(ValidationError, match="available_count"):
        _offer(stock_level="S4", available_count=count)


@pytest.mark.parametrize(
    "link",
    [
        "http://matpool.com/host-market/gpu",
        "https://matpool.com.example.org/",
        "https://unknown.matpool.com/",
        "https://matpool.com@evil.example/",
        "https://user:private-value@matpool.com/",
        "https://matpool.com/?token=private-value",
        "https://matpool.com/?%61ccess_token=private-value",
        "https://matpool.com/#token=private-value",
        "https://matpool.com/token/private-value",
        "https://matpool.com:8443/",
    ],
)
def test_reject_unsafe_links_without_echoing_input(link: str) -> None:
    with pytest.raises(ValidationError) as caught:
        _offer(deep_link=link)
    assert "private-value" not in str(caught.value)


@pytest.mark.parametrize("local", [False, True])
def test_config_uses_one_file_and_masks_credentials(local: bool) -> None:
    code = Path("example") / "code"
    source = (code if local else code.parent) / ".env"
    values = {"COMPSHARE_PRIVATE_KEY": "private-value", "GPU_RADAR_MODE": "simulate"}
    with (
        patch.object(Path, "exists", return_value=local),
        patch.object(Path, "is_file", return_value=True),
        patch("gpu_radar.config.dotenv_values", return_value=values) as read,
    ):
        settings = Settings.from_env(code_dir=code, environ={"GPU_RADAR_MODE": "watch"})
    read.assert_called_once_with(source, encoding="utf-8-sig", interpolate=False)
    assert settings.mode == "watch"
    assert settings.data_dir == code / "data"
    assert settings.credentials["COMPSHARE_PRIVATE_KEY"].get_secret_value() == "private-value"
    assert "private-value" not in repr(settings) + str(settings) + settings.model_dump_json()
    assert (settings.host, settings.port) == ("127.0.0.1", 8765)
    with pytest.raises(ValidationError):
        Settings.model_validate({"host": "example.org"})


def test_default_config_without_secrets() -> None:
    with (
        patch.object(Path, "exists", return_value=False),
        patch.object(Path, "is_file", return_value=False),
        patch("gpu_radar.config.dotenv_values") as read,
    ):
        settings = Settings.from_env(environ={})
    read.assert_not_called()
    assert settings.mode == "watch"
    assert not settings.credentials


class _MockChannel(NotificationChannel):
    def __init__(self, name: str, group: DeliveryGroup) -> None:
        self._name = name
        self._group = group

    @property
    def channel(self) -> str:
        return self._name

    @property
    def group(self) -> DeliveryGroup:
        return self._group

    async def send(self, message: Notification) -> bool:
        return bool(message.event_id)


def test_delivery_groups_have_independent_routes() -> None:
    desktop = _MockChannel("toast", DeliveryGroup.DESKTOP)
    primary = _MockChannel("official", DeliveryGroup.WECHAT)
    backup = _MockChannel("backup", DeliveryGroup.WECHAT)
    plan = DeliveryPlan(desktop=desktop, wechat_primary=primary, wechat_fallbacks=(backup,))
    assert plan.groups == {
        DeliveryGroup.DESKTOP: (desktop,),
        DeliveryGroup.WECHAT: (primary, backup),
    }
    with pytest.raises(ValueError, match="group"):
        DeliveryPlan(desktop=None, wechat_primary=primary, wechat_fallbacks=(desktop,))
