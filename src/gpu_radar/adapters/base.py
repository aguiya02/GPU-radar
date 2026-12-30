"""Read-only integration boundary. One call corresponds to one scheduler request."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from gpu_radar.core.models import GPUOffer


@dataclass(frozen=True, slots=True, kw_only=True)
class OfferQuery:
    """Only stable, non-secret identifiers. Use a distinct scope per private account."""

    product: str
    credential_scope: str
    region: str
    endpoint: str
    canonical_params: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    page: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class OfferPage:
    """Only successful reads return pages. Publish after all pages are complete."""

    offers: tuple[GPUOffer, ...]
    next_page: str | None = field(default=None, repr=False)
    complete: bool = field(default=True, repr=False)


class AdapterError(Exception):
    """Sanitized failure for the scheduler. Never return an empty page on error."""

    def __init__(
        self,
        *,
        status_code: int | None = None,
        retry_after_seconds: int | None = None,
        captcha: bool = False,
    ) -> None:
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.captcha = captcha
        super().__init__(f"Offer read failed (status={status_code})")


class ReadOnlyAdapter(ABC):
    """Inject the client and scoped credentials at construction in each implementation."""

    @abstractmethod
    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch one page. Raise AdapterError on transport, auth or schema failure."""
