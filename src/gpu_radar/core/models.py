"""Immutable contracts shared by platform, pricing and presentation code."""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)


def _exact_input(value: object) -> object:
    if isinstance(value, (float, bool)):
        raise ValueError("Use a decimal string, integer or Decimal")
    return value


Amount = Annotated[
    Decimal,
    Field(ge=0, allow_inf_nan=False),
    BeforeValidator(_exact_input),
]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Minutes = Annotated[int, Field(strict=True, ge=0)]
Duration = Annotated[int, Field(strict=True, gt=0)]
CardCount = Annotated[int, Field(strict=True, gt=0, le=1024)]
CostItem = Literal["disk_cost", "network_cost", "image_cost", "one_off_cost"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class AccessMode(StrEnum):
    PUBLIC = "PUBLIC"
    AUTH_READONLY = "AUTH_READONLY"
    AUTH_GENERAL = "AUTH_GENERAL"
    MANUAL = "MANUAL"


class StockLevel(StrEnum):
    S0 = "S0"
    S1 = "S1"
    S2 = "S2"
    S3 = "S3"
    S4 = "S4"


class PriceLevel(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


class Availability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class PriceBasis(StrEnum):
    PER_GPU = "per_gpu"
    PER_MACHINE = "per_machine"
    PACKAGE = "package"


# Register exact hosts and public destinations. Never persist arbitrary signed paths,
# userinfo, query parameters, fragments or redirect URLs from a provider response.
_HOSTS = frozenset(
    {
        "matpool.com",
        "www.matpool.com",
        "compshare.cn",
        "www.compshare.cn",
        "console.compshare.cn",
        "aliyun.com",
        "www.aliyun.com",
        "ecs.console.aliyun.com",
        "cloud.tencent.com",
        "console.cloud.tencent.com",
        "autodl.com",
        "www.autodl.com",
        "gpuhome.cc",
        "www.gpuhome.cc",
        "ai-galaxy.cn",
        "www.ai-galaxy.cn",
        "gpu.ai-galaxy.com",
        "gpu.ai-galaxy.cn",
        "xiangongyun.com",
        "www.xiangongyun.com",
        "suanjiayun.com",
        "www.suanjiayun.com",
        "gpugeek.com",
        "www.gpugeek.com",
        "gpushare.com",
        "www.gpushare.com",
        "virtaicloud.com",
        "www.virtaicloud.com",
    }
)
_PUBLIC_PATHS = frozenset(
    {
        "",
        "/",
        "/host-market/gpu",
        "/market",
        "/market/list",
        "/store",
        "/deploy",
        "/container/",
        "/light-gpu/resources/create",
        "/cvm",
    }
)


def validate_deep_link(url: str) -> str:
    if not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Invalid link characters")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc.lower() not in _HOSTS
        or parts.path not in _PUBLIC_PATHS
        or "?" in url
        or "#" in url
    ):
        raise ValueError("Expected a registered public HTTPS destination")
    return url


class ExtraCosts(Contract):
    """Each non-included value is a task-wide charge, in the offer currency."""

    disk_cost: Amount | None = None
    network_cost: Amount | None = None
    image_cost: Amount | None = None
    one_off_cost: Amount | None = None
    included_items: frozenset[CostItem] = frozenset()
    # Outside the selected comparison configuration, never a claim of free service.
    excluded_items: frozenset[Literal["network_cost", "one_off_cost", "image_cost"]] = frozenset()


class PackageTerms(Contract):
    """Duration in minutes. Per-hour overage applies to the whole configuration."""

    package_price: Amount | None = None
    valid_time_window: Label | None = None
    package_duration: Duration
    overage_rule: Literal["per_hour", "included", "unavailable"] | None = None
    overage_cny_per_hour: Amount | None = None


class QuoteLock(Contract):
    quote_id: Label | None = Field(default=None, repr=False)
    quote_expires_at: AwareDatetime | None = None
    price_cap: Amount | None = None
    reservation_id: Label | None = Field(default=None, repr=False)


class GPUOffer(Contract):
    """All durations use whole minutes. S4 refers to this exact config_hash and gpu_count."""

    provider: Label
    product: Label
    account_id: Label | None = None
    region: Label
    zone: Label | None = None
    offer_id: Label
    machine_id: Label | None = None
    config_hash: Label

    access_mode: AccessMode
    stock_level: StockLevel
    price_level: PriceLevel
    availability: Availability = Availability.UNKNOWN
    available_count: Annotated[int, Field(strict=True, ge=0)] | None = None
    count_unit: Literal["gpu", "machine", "configuration"] | None = None
    same_host: StrictBool | None = None

    gpu_model_norm: Label
    vram_gb: PositiveInt | None = None
    gpu_count: CardCount
    cpu: Label | None = None
    ram_gb: PositiveInt | None = None
    image: Label | None = None
    driver: Label | None = None
    disk_gb: NonNegativeInt | None = None

    currency: Label = "CNY"
    billing_type: Label
    price_basis: PriceBasis
    raw_price: Amount | None = None
    billing_granularity: Duration = 1
    minimum_duration: Minutes = 0
    minimum_charge: Amount | None = None

    price_cny_per_gpu_hour: Amount | None = None
    total_cny_per_hour: Amount | None = None
    setup_time_estimate: Minutes = 0
    effective_task_cost: Amount | None = None
    cost_upper_bound: Amount | None = None
    extra_costs: ExtraCosts = Field(default_factory=ExtraCosts)
    package_terms: PackageTerms | None = None
    quote_lock: QuoteLock | None = None

    stock_expires_at: AwareDatetime | None = None
    price_expires_at: AwareDatetime | None = None
    fetched_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    is_favorite_env: bool = False
    disk_note: Label | None = None
    deep_link: str | None = Field(default=None, repr=False)

    @field_validator("deep_link")
    @classmethod
    def check_link(cls, value: str | None) -> str | None:
        return None if value is None else validate_deep_link(value)

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        if self.stock_level == StockLevel.S4 and self.available_count is not None:
            raise ValueError("S4 is a boolean check, available_count must be null")
        if self.stock_level == StockLevel.S3 and (
            self.available_count is None or self.count_unit is None
        ):
            raise ValueError("S3 requires a count and unit")
        if self.price_basis != PriceBasis.PACKAGE and self.package_terms is not None:
            raise ValueError("Only package offers may have package terms")
        return self

    @property
    def base_price(self) -> Decimal | None:
        """Never substitute an advertised hourly equivalent for a package price."""
        if self.price_basis == PriceBasis.PACKAGE:
            return self.package_terms.package_price if self.package_terms else None
        return self.raw_price


class Intent(Contract):
    intent_id: Label
    gpu_model_norm: Label
    min_vram_gb: PositiveInt | None = None
    gpu_count: CardCount
    runtime_minutes: Duration
    budget_cny: Amount | None = None
    enabled: bool = True


type Failure = Literal["auth", "rate_limit", "captcha", "schema", "partial", "transport"]


class ProviderHealth(Contract):
    product: Label
    account_id: Label | None = None
    region: Label
    endpoint: Label
    last_success_at: AwareDatetime | None = None
    consecutive_failures: NonNegativeInt = 0
    success_rate_24h: Annotated[Decimal, Field(ge=0, le=1)] | None = None
    latency_p95: NonNegativeInt | None = None  # milliseconds
    rate_limit_count: NonNegativeInt = 0
    schema_error_count: NonNegativeInt = 0
    data_age_seconds: NonNegativeInt | None = None
    auth_status: Literal["unknown", "unconfigured", "public", "valid", "invalid"] = "unknown"
    status: Literal["gray", "red", "yellow", "green"] = "gray"
    # Persist recovery policy in the existing JSON, separate from public health data.
    last_failure: Failure | None = None
    manual_only: bool = False
    server_retry_at: AwareDatetime | None = None

    def public_payload(self) -> dict[str, object]:
        return self.model_dump(
            mode="json", exclude={"last_failure", "manual_only", "server_retry_at"}
        )
