from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from gpu_radar.core.models import ExtraCosts, GPUOffer, PackageTerms
from gpu_radar.core.pricing import calculate_task_cost


def _offer(**changes: object) -> GPUOffer:
    return GPUOffer.model_validate(
        {
            "provider": "mock",
            "product": "compute",
            "region": "test",
            "offer_id": "a",
            "config_hash": "config-1",
            "access_mode": "PUBLIC",
            "stock_level": "S2",
            "price_level": "P2",
            "gpu_model_norm": "A16",
            "gpu_count": 1,
            "billing_type": "on_demand",
            "price_basis": "per_gpu",
            "raw_price": "1.00",
            "extra_costs": _extras("0"),
            "fetched_at": datetime(2026, 12, 23, tzinfo=UTC),
            **changes,
        }
    )


def _extras(one_off: str) -> ExtraCosts:
    return ExtraCosts(
        included_items=frozenset({"disk_cost", "image_cost", "network_cost"}),
        one_off_cost=Decimal(one_off),
    )


@pytest.mark.parametrize(
    ("hourly", "setup", "extra", "expected"),
    [
        ("1.50", 60, "0.50", "5.00"),
        ("1.80", 10, "0.10", "4.00"),
        ("2.00", 0, "0", "4.00"),
    ],
    ids=["A", "B", "C"],
)
def test_two_hours(hourly: str, setup: int, extra: str, expected: str) -> None:
    offer = _offer(raw_price=hourly, setup_time_estimate=setup, extra_costs=_extras(extra))
    result = calculate_task_cost(offer, 120)
    assert result.billed_minutes == 120 + setup
    assert result.effective_task_cost == Decimal(expected)
    assert result.eligible_for_ranking
    assert not result.blocks_auto_purchase


def test_d_whole_package_and_overage() -> None:
    offer = _offer(
        billing_type="package",
        price_basis="package",
        package_terms=PackageTerms(
            package_price=Decimal("12"),
            package_duration=720,
            overage_rule="per_hour",
            overage_cny_per_hour=Decimal("3"),
        ),
    )
    assert calculate_task_cost(offer, 120).effective_task_cost == Decimal("12.00")
    assert calculate_task_cost(offer, 720).effective_task_cost == Decimal("12.00")
    assert calculate_task_cost(offer, 750).effective_task_cost == Decimal("13.50")


@pytest.mark.parametrize("field", ["disk_cost", "network_cost", "image_cost", "one_off_cost"])
def test_unknown_extra_is_not_zero(field: str) -> None:
    costs = dict.fromkeys(["disk_cost", "network_cost", "image_cost", "one_off_cost"], "0")
    del costs[field]
    result = calculate_task_cost(_offer(extra_costs=costs), 120)
    assert result.missing == (field,)
    assert result.status == "估价不完整"
    assert result.effective_task_cost is None
    assert not result.eligible_for_ranking
    assert result.blocks_auto_purchase


@pytest.mark.parametrize(("basis", "expected"), [("per_gpu", "10.00"), ("per_machine", "5.50")])
def test_minimum_then_round_up_and_charge_extras_once(basis: str, expected: str) -> None:
    offer = _offer(
        gpu_count=2,
        raw_price="3",
        price_basis=basis,
        minimum_duration=61,
        billing_granularity=30,
        extra_costs=ExtraCosts(
            included_items=frozenset({"disk_cost"}),
            disk_cost=Decimal("5"),
            network_cost=Decimal(".3"),
            image_cost=Decimal(".5"),
            one_off_cost=Decimal(".2"),
        ),
    )
    result = calculate_task_cost(offer, 20)
    assert result.billed_minutes == 90
    assert result.effective_task_cost == Decimal(expected)


def test_minimum_charge_and_decimal_precision() -> None:
    offer = _offer(minimum_charge="1.2345", extra_costs=_extras("0.01"))
    assert calculate_task_cost(offer, 1).effective_task_cost == Decimal("1.2445")
    assert calculate_task_cost(_offer(raw_price="0.00"), 1).effective_task_cost == Decimal("0")


@pytest.mark.parametrize("price", [1.2, True, "-1", "Infinity", "NaN"])
def test_invalid_money(price: object) -> None:
    with pytest.raises(ValidationError):
        _offer(raw_price=price)


def test_unknown_base_price_currency_or_overage_blocks_ranking() -> None:
    package = _offer(
        price_basis="package", package_terms={"package_duration": 60, "package_price": "2"}
    )
    for offer in (_offer(raw_price=None), _offer(currency="USD"), package):
        result = calculate_task_cost(offer, 61)
        assert result.effective_task_cost is None
        assert not result.eligible_for_ranking
        assert result.blocks_auto_purchase


def test_window_requires_confirmation() -> None:
    offer = _offer(
        price_basis="package",
        package_terms={"package_duration": 60, "package_price": "2", "valid_time_window": "night"},
    )
    assert not calculate_task_cost(offer, 60).complete
    assert calculate_task_cost(offer, 60, window_verified=True).effective_task_cost == Decimal(2)


def test_invalid_time() -> None:
    with pytest.raises(ValidationError):
        _offer(billing_granularity=0)
    with pytest.raises(ValueError, match="runtime_minutes"):
        calculate_task_cost(_offer(), 0)
