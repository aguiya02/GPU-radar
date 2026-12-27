"""Time-weighted history for one source and configuration, over half-open UTC intervals."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from heapq import heappop, heappush
from itertools import pairwise

from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import Availability, GPUOffer, PriceBasis, PriceLevel, StockLevel
from gpu_radar.core.money import micro, yuan

_WEEK = timedelta(days=7)
_MIN_PRICED = timedelta(hours=6)
_P20 = Decimal("0.2")
_MAX_PRICE_EXP = 18
_MIN_PRICE_EXP = -12
_MAX_PRICE_DIGITS = 32


def _utc(at: datetime) -> datetime:
    if at.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return at.astimezone(UTC)


def _check_price(price: object) -> None:
    if price is None:
        return
    if not isinstance(price, Decimal) or not price.is_finite() or price < 0:
        raise ValueError("Expected a finite nonnegative Decimal price or None")
    if price and not _MIN_PRICE_EXP <= price.adjusted() <= _MAX_PRICE_EXP:
        raise ValueError("Price exponent outside supported history range")
    if len(price.as_tuple().digits) > _MAX_PRICE_DIGITS:
        raise ValueError("Price precision outside supported history range")


def _micros_int(duration: timedelta) -> int:
    return duration // timedelta(microseconds=1)


def _micros(duration: timedelta) -> Decimal:
    return Decimal(_micros_int(duration))


@dataclass(frozen=True, slots=True)
class PriceInterval:
    """Evidence for [start, end). Price and stock may expire independently."""

    start: datetime
    end: datetime
    availability: Availability
    price: Decimal | None = None
    stock_expires_at: datetime | None = None
    price_expires_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", _utc(self.start))
        object.__setattr__(self, "end", _utc(self.end))
        object.__setattr__(self, "availability", Availability(self.availability))
        for name, expiry in (
            ("stock_expires_at", self.stock_expires_at),
            ("price_expires_at", self.price_expires_at),
        ):
            if expiry is not None:
                object.__setattr__(self, name, _utc(expiry))
        if self.end <= self.start:
            raise ValueError("An interval must have positive duration")
        _check_price(self.price)


def price_unit(offer: GPUOffer) -> str:
    return "cny_per_package" if offer.price_basis == PriceBasis.PACKAGE else "cny_per_hour"


def history_price(offer: GPUOffer) -> Decimal | None:
    """Comparable configuration price, independent of a user's task duration."""
    if (
        offer.availability != Availability.AVAILABLE
        or offer.price_level not in (PriceLevel.P2, PriceLevel.P3)
        or offer.currency != "CNY"
        or offer.billing_type.casefold() == "unknown"
        or offer.price_expires_at is None
        or offer.price_expires_at <= offer.fetched_at
    ):
        return None
    amount = offer.base_price
    if amount is None or amount < 0:
        return None
    try:
        if offer.price_basis == PriceBasis.PER_GPU:
            with localcontext() as ctx:
                ctx.prec = max(28, len(amount.as_tuple().digits) + len(str(offer.gpu_count)))
                amount *= offer.gpu_count
        return yuan(micro(amount))
    except (ArithmeticError, ValueError):
        return None


def quote_intervals(offer: GPUOffer) -> tuple[PriceInterval, ...]:
    """Stock and price are separate evidence. No segment means mask the previous quote."""
    start = offer.fetched_at
    end = min(
        (t for t in (offer.stock_expires_at, offer.expires_at) if t is not None), default=start
    )
    if end <= start or offer.availability == Availability.UNKNOWN:
        return ()
    if offer.stock_level == StockLevel.S3 and (
        offer.count_unit is None or offer.available_count is None
    ):
        return ()
    reasons = set(evaluate_evidence(offer, now=start).reasons)
    # A snapshot TTL can bound historical stock when a distinct stock TTL is absent.
    reasons.difference_update(("price", "price_expired_or_unknown", "stock_expired_or_unknown"))
    if offer.availability == Availability.UNAVAILABLE:
        reasons.difference_update(("availability", "insufficient_stock"))
    if reasons:
        return ()
    price = history_price(offer)
    if price is not None and offer.price_expires_at is not None and offer.price_expires_at < end:
        return (
            PriceInterval(start, offer.price_expires_at, offer.availability, price),
            PriceInterval(offer.price_expires_at, end, offer.availability),
        )
    return (PriceInterval(start, end, offer.availability, price),)


def representative_offers(offers: Iterable[GPUOffer]) -> dict[str, GPUOffer]:
    """Resolve duplicate identities independently of page order, for storage and trend lookup."""

    def rank(
        offer: GPUOffer,
    ) -> tuple[datetime, bool, bool, Decimal, datetime, datetime, bool, str, str, str]:
        segments = quote_intervals(offer)
        price = segments[0].price if segments else None
        return (
            offer.fetched_at,
            bool(segments),
            price is not None,
            price.copy_negate() if price is not None else Decimal(0),
            segments[0].end if segments else offer.fetched_at,
            segments[-1].end if segments else offer.fetched_at,
            evaluate_evidence(offer, now=offer.fetched_at).is_live,
            offer.availability.value,
            price_unit(offer),
            offer.offer_id,
        )

    latest: dict[str, list[GPUOffer]] = {}
    for offer in offers:
        group = latest.setdefault(offer.config_hash, [])
        if group and offer.fetched_at > group[0].fetched_at:
            group.clear()
        if not group or offer.fetched_at == group[0].fetched_at:
            group.append(offer)

    selected: dict[str, GPUOffer] = {}
    for config, group in latest.items():
        if len(group) == 1:
            selected[config] = group[0]
            continue
        best = max(group, key=lambda o: (rank(o), o.model_dump_json()))
        # Lower simultaneous quotes are interchangeable only for the same terms
        # and evidence. Never infer stock by choosing the more optimistic row.
        ignored = {
            "offer_id",
            "raw_price",
            "price_cny_per_gpu_hour",
            "total_cny_per_hour",
            "price_expires_at",
            "stock_expires_at",
            "expires_at",
        }
        terms = best.model_dump(exclude=ignored)
        if any(
            row.model_dump(exclude=ignored) != terms
            or (history_price(row) is None) != (history_price(best) is None)
            or evaluate_evidence(row, now=row.fetched_at).is_live
            != evaluate_evidence(best, now=best.fetched_at).is_live
            for row in group
        ):
            best = best.model_copy(
                update={
                    "availability": Availability.UNKNOWN,
                    "available_count": None,
                    "count_unit": None,
                    "stock_level": StockLevel.S0,
                    "price_level": PriceLevel.P0,
                    "raw_price": None,
                    "package_terms": None,
                    "price_cny_per_gpu_hour": None,
                    "total_cny_per_hour": None,
                }
            )
        selected[config] = best
    return selected


@dataclass(frozen=True, slots=True)
class DealResult:
    is_good_deal: bool
    weighted_mean: Decimal | None
    p20: Decimal | None
    query_coverage: Decimal
    price_coverage: Decimal | None
    priced_duration: timedelta
    reasons: tuple[str, ...]


def normalize_intervals(
    intervals: Iterable[PriceInterval], *, start: datetime, end: datetime
) -> tuple[PriceInterval, ...]:
    """Sweep all boundaries. Later original start wins, then later input for ties.

    Unknown or expired evidence from the winning interval masks older evidence.
    Gaps are omitted. Adjacent equal effective states coalesce.
    """
    start, end = _utc(start), _utc(end)
    if end <= start:
        raise ValueError("Window must have positive duration")
    boundaries = {start, end}
    starts: dict[datetime, list[tuple[timedelta, int, PriceInterval]]] = {}
    for index, row in enumerate(intervals):
        left, right = max(start, row.start), min(end, row.end)
        if left >= right:
            continue
        boundaries.update((left, right))
        for at in (row.stock_expires_at, row.price_expires_at):
            if at is not None and left < at < right:
                boundaries.add(at)
        starts.setdefault(left, []).append((start - row.start, -index, row))

    active: list[tuple[timedelta, int, PriceInterval]] = []
    result: list[PriceInterval] = []
    points = sorted(boundaries)
    for left, right in pairwise(points):
        for entry in starts.get(left, ()):
            heappush(active, entry)
        while active and active[0][2].end <= left:
            heappop(active)
        if not active:
            continue
        row = active[0][2]
        if row.availability == Availability.UNKNOWN or (
            row.stock_expires_at is not None and row.stock_expires_at <= left
        ):
            continue
        price = (
            row.price
            if row.availability == Availability.AVAILABLE
            and (row.price_expires_at is None or row.price_expires_at > left)
            else None
        )
        if (
            result
            and result[-1].end == left
            and result[-1].availability == row.availability
            and result[-1].price == price
        ):
            result[-1] = replace(result[-1], end=right)
        else:
            result.append(PriceInterval(left, right, row.availability, price))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class _Distribution:
    known: timedelta
    available: timedelta
    priced: timedelta
    weights: dict[Decimal, timedelta]

    def mean(self) -> Decimal | None:
        if not self.weights:
            return None
        # Accumulate exactly, then divide once at the caller's Decimal precision.
        with localcontext() as ctx:
            prices = self.weights.keys()
            digits = max(p.adjusted() for p in prices) - min(
                int(p.as_tuple().exponent) for p in prices
            )
            ctx.prec = max(ctx.prec, digits + 24)
            numerator = sum((p * _micros(w) for p, w in self.weights.items()), Decimal(0))
        return numerator / _micros(self.priced)

    def percentile(self, q: object) -> Decimal | None:
        if not isinstance(q, Decimal) or not q.is_finite() or not 0 <= q <= 1:
            raise ValueError("Percentile must be a Decimal in [0,1]")
        if not self.weights:
            return None
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(q.as_tuple().digits) + 22)
            target = q * _micros(self.priced)
            elapsed = Decimal(0)
            for price, weight in sorted(self.weights.items()):
                elapsed += _micros(weight)
                if elapsed >= target:
                    return price
        raise ArithmeticError("Inconsistent price weights")


def _distribution(
    intervals: Iterable[PriceInterval], start: datetime, end: datetime, *, normalized: bool = False
) -> _Distribution:
    known = available = priced = timedelta()
    weights: dict[Decimal, timedelta] = {}
    rows = intervals if normalized else normalize_intervals(intervals, start=start, end=end)
    for row in rows:
        duration = row.end - row.start
        known += duration
        if row.availability != Availability.AVAILABLE:
            continue
        available += duration
        if row.price is not None:
            priced += duration
            weights[row.price] = weights.get(row.price, timedelta()) + duration
    return _Distribution(known, available, priced, weights)


def weighted_mean(
    intervals: Iterable[PriceInterval], *, start: datetime, end: datetime
) -> Decimal | None:
    return _distribution(intervals, start, end).mean()


def weighted_percentile(
    intervals: Iterable[PriceInterval], q: Decimal, *, start: datetime, end: datetime
) -> Decimal | None:
    """Smallest observed price whose cumulative duration reaches q of valid time."""
    return _distribution(intervals, start, end).percentile(q)


def evaluate_deal(
    intervals: Iterable[PriceInterval],
    *,
    current_price: Decimal | None,
    now: datetime,
    window: timedelta = _WEEK,
    normalized: bool = False,
) -> DealResult:
    """Set normalized only for normalize_intervals output over this exact window."""
    _check_price(current_price)
    if window <= timedelta():
        raise ValueError("Window must have positive duration")
    end = _utc(now)
    data = _distribution(intervals, end - window, end, normalized=normalized)
    p20 = data.percentile(_P20)
    known_us = _micros_int(data.known)
    window_us = _micros_int(window)
    available_us = _micros_int(data.available)
    priced_us = _micros_int(data.priced)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, 28)
        query_coverage = Decimal(known_us) / Decimal(window_us)
        price_coverage = Decimal(priced_us) / Decimal(available_us) if available_us > 0 else None
    reasons: list[str] = []
    # Exact integer cross-multiplication avoids caller Decimal context rounding at 80%.
    if known_us * 5 < window_us * 4:
        reasons.append("low_query_coverage")
    if available_us == 0:
        reasons.append("no_available_time")
    elif priced_us * 5 < available_us * 4:
        reasons.append("low_price_coverage")
    if data.priced < _MIN_PRICED:
        reasons.append("insufficient_priced_duration")
    if p20 is None:
        reasons.append("no_valid_price")
    elif len(data.weights) == 1:
        reasons.append("constant_price")
    if current_price is None:
        reasons.append("missing_current_price")
    elif p20 is not None and current_price > p20:
        reasons.append("above_p20")
    return DealResult(
        not reasons, data.mean(), p20, query_coverage, price_coverage, data.priced, tuple(reasons)
    )
