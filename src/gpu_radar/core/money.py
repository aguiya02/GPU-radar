"""Exact conversions for SQLite's signed integer millionths of a yuan."""

from decimal import Decimal, localcontext


def micro(amount: Decimal | None) -> int | None:
    if amount is None:
        return None
    if not amount.is_finite() or (amount and not -6 <= amount.adjusted() <= 12):
        raise ValueError("Outside fixed-point range or precision")
    numerator, denominator = amount.as_integer_ratio()
    units, remainder = divmod(numerator * 1_000_000, denominator)
    if remainder or not -(2**63) <= units < 2**63:
        raise ValueError("Outside fixed-point range or precision")
    return units


def yuan(units: int | None) -> Decimal | None:
    if units is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        return Decimal(units).scaleb(-6)
