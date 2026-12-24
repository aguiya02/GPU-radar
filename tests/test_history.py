from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from gpu_radar.core.history import (
    PriceInterval,
    evaluate_deal,
    normalize_intervals,
    weighted_mean,
    weighted_percentile,
)
from gpu_radar.core.models import Availability

START = datetime(2026, 12, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
AVAILABLE = Availability.AVAILABLE


def span(
    first: int, last: int, price: str | None, stock: Availability = AVAILABLE
) -> PriceInterval:
    return PriceInterval(
        START + first * HOUR,
        START + last * HOUR,
        stock,
        Decimal(price) if price is not None else None,
    )


def test_gold_standard_and_default_week() -> None:
    rows = [span(0, 23, "2"), span(23, 24, "1")]
    end = START + DAY
    expected = Decimal(47) / Decimal(24)
    result = evaluate_deal(iter(rows), current_price=Decimal(2), now=end, window=DAY)
    assert result.weighted_mean == expected == weighted_mean(rows, start=START, end=end)
    assert (
        result.p20 == Decimal(2) == weighted_percentile(rows, Decimal("0.2"), start=START, end=end)
    )
    assert result.is_good_deal and not result.reasons
    week = evaluate_deal(rows, current_price=Decimal(2), now=end)
    assert week.query_coverage == Decimal(1) / 7
    assert week.reasons == ("low_query_coverage",)
    full = evaluate_deal(
        [span(-144, 23, "2"), span(23, 24, "1")], current_price=Decimal(2), now=end
    )
    assert full.is_good_deal and full.priced_duration == 7 * DAY


def test_missing_two_hours_not_filled() -> None:
    rows = [span(0, 10, "2"), span(10, 11, "1", Availability.UNKNOWN), span(12, 24, "2")]
    result = evaluate_deal(rows, current_price=Decimal(1), now=START + DAY, window=DAY)
    assert result.query_coverage == Decimal(22) / Decimal(24)
    assert result.price_coverage == 1
    assert result.priced_duration == 22 * HOUR
    assert result.weighted_mean == Decimal(2)


def test_constant_price_never_a_deal() -> None:
    result = evaluate_deal(
        [span(0, 10, "2"), span(10, 24, "2.00")],
        current_price=Decimal(1),
        now=START + DAY,
        window=DAY,
    )
    assert result.query_coverage == result.price_coverage == 1
    assert not result.is_good_deal and result.reasons == ("constant_price",)


@pytest.mark.parametrize("state", [Availability.UNAVAILABLE, Availability.UNKNOWN])
def test_no_available_duration(state: Availability) -> None:
    result = evaluate_deal(
        [span(0, 24, "1", state)], current_price=None, now=START + DAY, window=DAY
    )
    assert result.price_coverage is None
    assert result.query_coverage == (1 if state == Availability.UNAVAILABLE else 0)
    assert result.weighted_mean is result.p20 is None
    assert result.priced_duration == timedelta() and not result.is_good_deal
    assert "no_available_time" in result.reasons
    assert "missing_current_price" in result.reasons


def test_price_and_stock_expire_independently() -> None:
    rows = [
        PriceInterval(
            START,
            START + DAY,
            AVAILABLE,
            Decimal(3),
            stock_expires_at=START + 18 * HOUR,
            price_expires_at=START + 12 * HOUR,
        )
    ]
    assert normalize_intervals(rows, start=START, end=START + DAY) == (
        span(0, 12, "3"),
        span(12, 18, None),
    )
    result = evaluate_deal(rows, current_price=Decimal(2), now=START + DAY, window=DAY)
    assert result.query_coverage == Decimal("0.75")
    assert result.price_coverage == Decimal(2) / 3
    assert result.priced_duration == 12 * HOUR
    assert {"low_query_coverage", "low_price_coverage"} <= set(result.reasons)
    assert not result.is_good_deal


def test_overlap_clipping_priority_and_merging() -> None:
    rows = [
        span(-2, 2, "1"),
        span(-5, 26, "3"),
        span(2, 3, "1"),
        span(2, 3, "1"),
        span(4, 9, "2"),
        span(4, 6, None, Availability.UNAVAILABLE),
        span(6, 7, None, Availability.UNKNOWN),
        span(24, 30, "5"),
        span(-8, 0, "9"),
    ]
    expected = (
        span(0, 3, "1"),
        span(3, 4, "3"),
        span(4, 6, None, Availability.UNAVAILABLE),
        span(7, 9, "2"),
        span(9, 24, "3"),
    )
    assert normalize_intervals(rows, start=START, end=START + DAY) == expected
    assert normalize_intervals(expected, start=START, end=START + DAY) == expected
    result = evaluate_deal(rows, current_price=Decimal(1), now=START + DAY, window=DAY)
    assert result.query_coverage == Decimal(23) / 24 and result.price_coverage == 1
    assert result.priced_duration == 21 * HOUR
    assert result.weighted_mean == Decimal(55) / 21


def test_both_coverage_thresholds_inclusive() -> None:
    rows = [span(0, 2, "1"), span(2, 16, "2"), span(16, 20, None)]
    result = evaluate_deal(rows, current_price=Decimal(2), now=START + 25 * HOUR, window=25 * HOUR)
    assert result.query_coverage == result.price_coverage == Decimal("0.8")
    assert result.is_good_deal


def test_exactly_six_hours_and_one_microsecond_short() -> None:
    for delta in (timedelta(), timedelta(microseconds=1)):
        rows = [
            span(0, 1, "1"),
            PriceInterval(START + HOUR, START + 6 * HOUR - delta, AVAILABLE, Decimal(2)),
        ]
        result = evaluate_deal(
            rows, current_price=Decimal(2), now=START + 6 * HOUR, window=6 * HOUR
        )
        assert result.priced_duration == 6 * HOUR - delta
        assert result.is_good_deal == (not delta)
        assert result.reasons == (("insufficient_priced_duration",) if delta else ())


def test_weighted_quantile_exact_cutoff_and_free_price() -> None:
    rows = [span(0, 1, "0"), span(1, 9, "2"), span(9, 10, "0")]
    end = START + 10 * HOUR
    assert weighted_percentile(rows, Decimal("0.2"), start=START, end=end) == 0
    assert weighted_percentile(rows, Decimal("0.200001"), start=START, end=end) == 2
    assert weighted_percentile(rows, Decimal(1), start=START, end=end) == 2
    result = evaluate_deal(rows, current_price=Decimal("0.01"), now=end, window=10 * HOUR)
    assert not result.is_good_deal and result.reasons == ("above_p20",)


def test_utc_and_subsecond_precision() -> None:
    local = START.astimezone(timezone(timedelta(hours=8)))
    tick = timedelta(microseconds=1)
    end = START + 3 * tick
    rows = [
        PriceInterval(local, START + tick, AVAILABLE, Decimal("3.000001")),
        PriceInterval(START + tick, end, AVAILABLE, Decimal("0.000001")),
    ]
    assert weighted_mean(rows, start=local, end=end) == Decimal("1.000001")
    assert weighted_mean([], start=START, end=end) is None


@pytest.mark.parametrize("value", [Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_invalid_price(value: Decimal) -> None:
    with pytest.raises(ValueError):
        PriceInterval(START, START + DAY, AVAILABLE, value)


def test_invalid_window_and_quantile() -> None:
    with pytest.raises(ValueError):
        span(2, 2, "1")
    with pytest.raises(ValueError):
        evaluate_deal([], current_price=None, now=START, window=timedelta())
    with pytest.raises(ValueError):
        normalize_intervals([], start=START.replace(tzinfo=None), end=START + DAY)
    with pytest.raises(ValueError):
        weighted_percentile([], Decimal("1.1"), start=START, end=START + DAY)
