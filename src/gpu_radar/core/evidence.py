"""Pure, time-injected live inventory checks, independent of task cost ranking."""

from dataclasses import dataclass
from datetime import UTC, datetime

from gpu_radar.core.models import AccessMode, Availability, GPUOffer, PriceLevel, StockLevel


@dataclass(frozen=True, slots=True)
class EvidenceDecision:
    reasons: tuple[str, ...]

    @property
    def is_live(self) -> bool:
        return not self.reasons

    @property
    def section(self) -> str:
        return "实时有货榜" if self.is_live else "参考区"


def evaluate_evidence(
    offer: GPUOffer,
    *,
    now: datetime | None = None,
    target_gpu_count: int | None = None,
    target_config_hash: str | None = None,
) -> EvidenceDecision:
    """S4 is bound to the offer configuration, never reusable for a larger request."""
    at = now if now is not None else datetime.now(UTC)
    if at.utcoffset() is None:
        raise ValueError("now must have a timezone")

    reasons: list[str] = []
    if offer.access_mode not in (AccessMode.PUBLIC, AccessMode.AUTH_READONLY):
        reasons.append("access_mode")
    if offer.availability != Availability.AVAILABLE:
        reasons.append("availability")
    if offer.stock_level not in (StockLevel.S2, StockLevel.S3, StockLevel.S4):
        reasons.append("stock_level")
    if offer.price_level not in (PriceLevel.P2, PriceLevel.P3) or offer.base_price is None:
        reasons.append("price")
    if offer.fetched_at > at:
        reasons.append("future_snapshot")
    if offer.expires_at is not None and offer.expires_at <= at:
        reasons.append("snapshot_expired")
    if offer.stock_expires_at is None or offer.stock_expires_at <= at:
        reasons.append("stock_expired_or_unknown")
    if offer.price_expires_at is None or offer.price_expires_at <= at:
        reasons.append("price_expired_or_unknown")

    if target_gpu_count is not None and target_gpu_count != offer.gpu_count:
        reasons.append("gpu_count")
    if target_config_hash is not None and target_config_hash != offer.config_hash:
        reasons.append("config_hash")
    if offer.stock_level == StockLevel.S4 and offer.available_count is not None:
        reasons.append("invalid_s4_count")
    if offer.available_count is not None:
        if offer.count_unit is None:
            reasons.append("missing_count_unit")
        else:
            required = offer.gpu_count if offer.count_unit == "gpu" else 1
            if offer.available_count < required:
                reasons.append("insufficient_stock")
    # S4 can resolve missing placement evidence, never a known split placement.
    placement_verified = offer.same_host is True or (
        offer.same_host is None and offer.stock_level == StockLevel.S4
    )
    if offer.gpu_count > 1 and not placement_verified:
        reasons.append("same_host")
    return EvidenceDecision(tuple(reasons))
