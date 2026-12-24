"""CNY cost estimation for a single, already matched GPU configuration."""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from gpu_radar.core.models import ExtraCosts, GPUOffer, PriceBasis


@dataclass(frozen=True, slots=True)
class CostEstimate:
    billed_minutes: int
    effective_task_cost: Decimal | None
    missing: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return self.effective_task_cost is not None and not self.missing

    @property
    def status(self) -> str:
        return "估价完整" if self.complete else "估价不完整"

    @property
    def eligible_for_ranking(self) -> bool:
        return self.complete

    @property
    def blocks_auto_purchase(self) -> bool:
        """A complete estimate never grants purchase authority by itself."""
        return not self.complete


def _extras(costs: ExtraCosts, missing: list[str]) -> Decimal:
    total = Decimal(0)
    for name, charge in (
        ("disk_cost", costs.disk_cost),
        ("network_cost", costs.network_cost),
        ("image_cost", costs.image_cost),
        ("one_off_cost", costs.one_off_cost),
    ):
        if name in costs.included_items or (charge is None and name in costs.excluded_items):
            continue
        if charge is None:
            missing.append(name)
        else:
            total += charge
    return total


def _compute_charge(
    offer: GPUOffer, minutes: int, window_verified: bool, missing: list[str]
) -> Decimal | None:
    if offer.price_basis != PriceBasis.PACKAGE:
        if offer.raw_price is None:
            missing.append("raw_price")
            return None
        units = offer.gpu_count if offer.price_basis == PriceBasis.PER_GPU else 1
        return offer.raw_price * units * minutes / 60

    terms = offer.package_terms
    if terms is None:
        missing.append("package_terms")
        return None
    base = terms.package_price
    if base is None:
        missing.append("package_price")
        return None
    if terms.valid_time_window and not window_verified:
        missing.append("valid_time_window")
        return None
    overage = minutes - terms.package_duration
    if overage <= 0 or terms.overage_rule == "included":
        return base
    if terms.overage_rule != "per_hour" or terms.overage_cny_per_hour is None:
        missing.append("overage_rule")
        return None
    return base + terms.overage_cny_per_hour * overage / 60


def calculate_task_cost(
    offer: GPUOffer, runtime_minutes: int, *, window_verified: bool = False
) -> CostEstimate:
    """Bill preparation once. Apply the configuration minimum before task extras.

    The result retains sub-cent precision. No currency conversion or speculative
    discount is applied. A time-limited package needs explicit window confirmation.
    """
    if type(runtime_minutes) is not int or runtime_minutes <= 0:
        raise ValueError("runtime_minutes must be a positive whole number")
    step = offer.billing_granularity
    duration = max(runtime_minutes + offer.setup_time_estimate, offer.minimum_duration)
    minutes = (duration + step - 1) // step * step
    missing: list[str] = []
    if offer.currency != "CNY":
        missing.append("currency")

    with localcontext() as ctx:
        ctx.prec = 40
        charge = _compute_charge(offer, minutes, window_verified, missing)
        extras = _extras(offer.extra_costs, missing)
        if missing or charge is None:
            return CostEstimate(minutes, None, tuple(missing))
        if offer.minimum_charge is not None:
            charge = max(charge, offer.minimum_charge)
        return CostEstimate(minutes, charge + extras, ())
