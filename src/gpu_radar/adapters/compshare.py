"""Read-only adapter for CompShare (UCloud 优云智算) GPU OpenAPI.

Protocol verified against official ucloud-sdk-python3 and compshare-cli:
- Gateway: POST https://api.compshare.cn (application/x-www-form-urlencoded)
- Signature: UCloud verify_ac (sorted flattened key+value + PrivateKey -> SHA1 hex)
- Read-only actions only: DescribeCompShareSupportZone,
  DescribeAvailableCompShareInstanceTypes, DescribeCompShareImages,
  CheckCompShareResourceCapacity, GetCompShareInstancePrice.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery, ReadOnlyAdapter
from gpu_radar.config import Settings
from gpu_radar.core.models import (
    AccessMode,
    Availability,
    ExtraCosts,
    GPUOffer,
    PriceBasis,
    PriceLevel,
    StockLevel,
)
from gpu_radar.core.scheduler import validate_identifier_alias

COMPSHARE_PROVIDER: Final[str] = "compshare"
COMPSHARE_PRODUCT: Final[str] = "compshare_gpu"
COMPSHARE_ENDPOINT: Final[str] = "/ucompshare"
COMPSHARE_API_URL: Final[str] = "https://api.compshare.cn"
COMPSHARE_CONSOLE_URL: Final[str] = "https://console.compshare.cn/light-gpu/resources/create"
COMPSHARE_DEFAULT_ACCOUNT_ID: Final[str] = "compshare-default"
COMPSHARE_DEFAULT_TTL_SECONDS: Final[int] = 180
COMPSHARE_IMAGE_CACHE_TTL_SECONDS: Final[int] = 1800
COMPSHARE_DEFAULT_DISK_GB: Final[int] = 100
COMPSHARE_DEFAULT_DISK_TYPE: Final[str] = "CLOUD_SSD"
COMPSHARE_DISK_NOTE: Final[str] = "基础价仅计实例和系统盘，未报价扩展项另计"


async def _gather_or_cancel[T](coros: Sequence[Coroutine[object, object, T]]) -> list[T]:
    """Run batch coroutines and cancel remaining in-flight tasks on first failure."""
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


_AUTH_RETCODES: Final[frozenset[int]] = frozenset({160, 161, 162, 163, 170, 171, 172})
_RATE_LIMIT_RETCODES: Final[frozenset[int]] = frozenset({230, 429})
_BASE_EXTRAS: Final[ExtraCosts] = ExtraCosts(
    included_items=frozenset({"disk_cost"}),
    excluded_items=frozenset({"network_cost", "one_off_cost", "image_cost"}),
)
_RTX_NUM_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:RTX\s*)?([2345]0\d{2})(D|(?:\s*Ti)|(?:\s*Super))?$",
    re.IGNORECASE,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def default_compshare_query(
    region: str = "all",
    *,
    zone: str | None = None,
    account_id: str = COMPSHARE_DEFAULT_ACCOUNT_ID,
) -> OfferQuery:
    """Build canonical authenticated OfferQuery for CompShare."""
    cleaned = account_id.strip()
    if cleaned == "public":
        raise ValueError("CompShare requires a non-public account scope identifier")
    cleaned = validate_identifier_alias(cleaned, field_name="account_id")
    params: tuple[tuple[str, str], ...] = (("zone", zone),) if zone else ()
    return OfferQuery(
        product=COMPSHARE_PRODUCT,
        credential_scope=cleaned,
        region=region,
        endpoint=COMPSHARE_ENDPOINT,
        canonical_params=params,
    )


class CompShareConfig(BaseModel):
    """Redacted OpenAPI credential pair for CompShare."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    public_key: SecretStr = Field(repr=False)
    private_key: SecretStr = Field(repr=False)
    account_id: str = COMPSHARE_DEFAULT_ACCOUNT_ID

    @field_validator("account_id", mode="before")
    @classmethod
    def _strip_account_id(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _validate_account_id(self) -> Self:
        if self.account_id == "public":
            raise ValueError("CompShare requires a non-public account scope identifier")
        forbidden = frozenset(
            val
            for val in (
                self.public_key.get_secret_value().strip(),
                self.private_key.get_secret_value().strip(),
            )
            if val
        )
        validate_identifier_alias(
            self.account_id, field_name="account_id", forbidden_secrets=forbidden
        )
        return self

    @classmethod
    def from_settings(
        cls, settings: Settings, *, account_id: str = COMPSHARE_DEFAULT_ACCOUNT_ID
    ) -> Self | None:
        """Load CompShare OpenAPI keys from Settings.credentials; return None if absent."""
        creds = settings.credentials
        pub = creds.get("COMPSHARE_PUBLIC_KEY")
        priv = creds.get("COMPSHARE_PRIVATE_KEY")
        if pub is None or priv is None:
            return None
        pub_val = pub.get_secret_value().strip()
        priv_val = priv.get_secret_value().strip()
        if not pub_val or not priv_val:
            return None
        return cls(
            public_key=SecretStr(pub_val),
            private_key=SecretStr(priv_val),
            account_id=account_id,
        )


def encode_ucloud_value(value: object) -> str:
    """Encode scalar parameter matching ucloud-sdk-python3 encoder.encode_value."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def encode_ucloud_params(params: Mapping[str, object]) -> dict[str, str]:
    """Flatten nested dicts and lists using dot-indexed keys like Disks.0.IsBoot."""
    result: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, Mapping):
            sub_map: dict[str, object] = {}
            for sub_key, sub_val in value.items():  # pyright: ignore[reportUnknownVariableType]
                sub_map[str(sub_key)] = sub_val  # pyright: ignore[reportUnknownArgumentType]
            for ek, ev in encode_ucloud_params(sub_map).items():
                result[f"{key}.{ek}"] = ev
        elif isinstance(value, (list, tuple)):
            seq: list[object] = list(value)  # pyright: ignore[reportUnknownArgumentType]
            for idx, item in enumerate(seq):
                if isinstance(item, Mapping):
                    item_map: dict[str, object] = {}
                    for ik, iv in item.items():  # pyright: ignore[reportUnknownVariableType]
                        item_map[str(ik)] = iv  # pyright: ignore[reportUnknownArgumentType]
                    for ek, ev in encode_ucloud_params(item_map).items():
                        result[f"{key}.{idx}.{ek}"] = ev
                elif item is not None:
                    result[f"{key}.{idx}"] = encode_ucloud_value(item)
        else:
            result[key] = encode_ucloud_value(value)
    return result


def sign_ucloud_params(
    params: Mapping[str, object], *, public_key: str, private_key: str
) -> dict[str, str]:
    """Flatten params, inject PublicKey, and attach UCloud SHA1 Signature."""
    flat = encode_ucloud_params(params)
    flat.pop("Signature", None)
    flat["PublicKey"] = public_key
    canonical = "".join(f"{k}{flat[k]}" for k in sorted(flat)) + private_key
    # UCloud / CompShare OpenAPI verify_ac protocol mandates SHA-1 digest.
    signature = hashlib.sha1(canonical.encode("utf-8")).hexdigest()  # noqa: S324
    flat["Signature"] = signature
    return flat


def normalize_compshare_gpu(raw_name: str) -> str:
    """Normalize CompShare GPU names (e.g. '4090' -> 'RTX 4090') for cross-platform ranking."""
    cleaned = " ".join(raw_name.strip().split())
    cleaned = re.sub(r"^(?:NVIDIA\s+)?(?:GeForce\s+|Tesla\s+)?", "", cleaned, flags=re.IGNORECASE)
    match = _RTX_NUM_RE.match(cleaned)
    if match is not None:
        num = match.group(1)
        suffix = (match.group(2) or "").strip()
        if suffix.lower() == "ti":
            return f"RTX {num} Ti"
        if suffix.lower() == "super":
            return f"RTX {num} Super"
        if suffix.upper() == "D":
            return f"RTX {num}D"
        return f"RTX {num}"
    return cleaned


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, object] = {}
    for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(key, str):
            return None
        result[key] = item  # pyright: ignore[reportUnknownArgumentType]
    return result


def _as_list(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return list(value)  # pyright: ignore[reportUnknownArgumentType]


def _as_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


def _as_int(value: object) -> int | None:
    if type(value) is int:
        return value
    return None


def _as_decimal(value: object) -> Decimal | None:
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = Decimal(stripped)
        except Exception:
            return None
        return parsed if parsed.is_finite() else None
    return None


def _parse_retry_after(header_value: str | None) -> int | None:
    if header_value is None:
        return None
    stripped = header_value.strip()
    return int(stripped) if stripped.isdigit() else None


@dataclass(frozen=True, slots=True)
class _CandidateSpec:
    region: str
    zone: str
    gpu_type: str
    gpu_model_norm: str
    vram_gb: int | None
    gpu_count: int
    cpu: int
    memory_gb: int
    cpu_platform: str


def _extract_candidates(
    region: str,
    zone: str,
    payload: dict[str, object],
    *,
    gpu_counts: frozenset[int],
) -> list[_CandidateSpec]:
    items = _as_list(payload.get("AvailableInstanceTypes"))
    if items is None:
        raise AdapterError(status_code=200)

    selected: dict[tuple[str, int], _CandidateSpec] = {}
    for raw_machine in items:
        machine = _as_dict(raw_machine)
        if machine is None:
            raise AdapterError(status_code=200)
        gpu_type = _as_str(machine.get("Name"))
        if gpu_type is None:
            raise AdapterError(status_code=200)
        if machine.get("Zone", zone) != zone or machine.get("Region", region) != region:
            raise AdapterError(status_code=200)
        machine_zone = zone
        gfx = _as_dict(machine.get("GraphicsMemory"))
        vram_raw = _as_int(gfx.get("Value")) if gfx is not None else None
        vram_gb = vram_raw if vram_raw is not None and vram_raw > 0 else None

        sizes = _as_list(machine.get("MachineSizes"))
        if not sizes:
            raise AdapterError(status_code=200)
        for raw_size in sizes:
            size = _as_dict(raw_size)
            if size is None:
                raise AdapterError(status_code=200)
            gpu_count = _as_int(size.get("Gpu"))
            if gpu_count is None or gpu_count < 0:
                raise AdapterError(status_code=200)
            if gpu_count not in gpu_counts:
                continue
            collections = _as_list(size.get("Collection"))
            if not collections:
                raise AdapterError(status_code=200)
            for raw_coll in collections:
                coll = _as_dict(raw_coll)
                if coll is None:
                    raise AdapterError(status_code=200)
                cpu = _as_int(coll.get("Cpu"))
                memories = _as_list(coll.get("Memory")) or []
                platforms = _as_list(coll.get("MinimalCpuPlatform")) or []
                platform = next(
                    (p for p in (_as_str(x) for x in platforms) if p is not None),
                    "Auto",
                )
                if cpu is None or cpu <= 0 or not memories:
                    raise AdapterError(status_code=200)
                for raw_mem in memories:
                    mem_gb = _as_int(raw_mem)
                    if mem_gb is None or mem_gb <= 0:
                        raise AdapterError(status_code=200)
                    candidate = _CandidateSpec(
                        region=region,
                        zone=machine_zone,
                        gpu_type=gpu_type,
                        gpu_model_norm=normalize_compshare_gpu(gpu_type),
                        vram_gb=vram_gb,
                        gpu_count=gpu_count,
                        cpu=cpu,
                        memory_gb=mem_gb,
                        cpu_platform=platform,
                    )
                    key = (gpu_type, gpu_count)
                    prev = selected.get(key)
                    if prev is None or (candidate.cpu, candidate.memory_gb) < (
                        prev.cpu,
                        prev.memory_gb,
                    ):
                        selected[key] = candidate
    return sorted(selected.values(), key=lambda c: (c.gpu_type, c.gpu_count))


def _hourly_row(payload: dict[str, object]) -> dict[str, object] | None:
    for item in _as_list(payload.get("PriceDetails")) or []:
        row = _as_dict(item)
        if row and (_as_str(row.get("ChargeType")) or "").lower() in ("postpay", "dynamic"):
            if row.get("Currency", payload.get("Currency", "CNY")) not in ("CNY", "RMB"):
                return None
            return row
    return None


def _extract_postpay_hourly(payload: dict[str, object]) -> tuple[Decimal | None, bool]:
    """Base configuration requires explicit prices for both instance and boot disk."""
    row = _hourly_row(payload)
    if row is None:
        return None, False
    total = Decimal(0)
    for field in ("Instance", "SystemDisks", "Disks", "CompShareImage"):
        if field not in row and field in ("Disks", "CompShareImage"):
            continue
        amount = _as_decimal(row.get(field))
        if amount is None or amount < 0:
            return None, False
        total += amount
    return total, True


def _build_digest(spec: _CandidateSpec, *, boot_disk_gb: int, image_id: str, disk_type: str) -> str:
    canonical = json.dumps(
        {
            "region": spec.region,
            "zone": spec.zone,
            "gpu_type": spec.gpu_type,
            "gpu_count": spec.gpu_count,
            "cpu": spec.cpu,
            "memory_gb": spec.memory_gb,
            "boot_disk_gb": boot_disk_gb,
            "image_id": image_id,
            "disk_type": disk_type,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class CompShareAdapter(ReadOnlyAdapter):
    """Authenticated read-only adapter for UCloud CompShare GPU OpenAPI."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: CompShareConfig,
        *,
        api_url: str = COMPSHARE_API_URL,
        ttl_seconds: int = COMPSHARE_DEFAULT_TTL_SECONDS,
        boot_disk_gb: int = COMPSHARE_DEFAULT_DISK_GB,
        boot_disk_type: str = COMPSHARE_DEFAULT_DISK_TYPE,
        gpu_counts: tuple[int, ...] = (1,),
        image_id: str | None = None,
        image_cache_ttl_seconds: int = COMPSHARE_IMAGE_CACHE_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
        max_concurrency: int = 4,
    ) -> None:
        if (
            ttl_seconds <= 0
            or boot_disk_gb <= 0
            or max_concurrency < 1
            or image_cache_ttl_seconds <= 0
        ):
            raise ValueError("Invalid CompShareAdapter numeric limits")
        if not gpu_counts or any(c <= 0 for c in gpu_counts):
            raise ValueError("gpu_counts must contain positive integers")
        self._client = client
        self._config = config
        self._api_url = api_url
        self._ttl_seconds = ttl_seconds
        self._image_cache_ttl = image_cache_ttl_seconds
        self._boot_disk_gb = boot_disk_gb
        self._boot_disk_type = boot_disk_type
        self._gpu_counts = frozenset(gpu_counts)
        self._fixed_image_id = image_id
        self._zone_image_cache: dict[tuple[str, str], tuple[str, datetime]] = {}
        self._clock = clock
        self._sem = asyncio.Semaphore(max_concurrency)

    def __repr__(self) -> str:
        return f"CompShareAdapter(account_id={self._config.account_id!r})"

    async def _invoke(self, action: str, params: Mapping[str, object]) -> dict[str, object]:
        signed = sign_ucloud_params(
            {"Action": action, **params},
            public_key=self._config.public_key.get_secret_value(),
            private_key=self._config.private_key.get_secret_value(),
        )
        try:
            async with self._sem:
                response = await self._client.post(
                    self._api_url,
                    data=signed,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "User-Agent": "gpu-radar/0.1",
                    },
                )
        except httpx.HTTPError:
            raise AdapterError(status_code=None) from None

        if response.status_code != 200:
            raise AdapterError(
                status_code=response.status_code,
                retry_after_seconds=_parse_retry_after(response.headers.get("Retry-After")),
            )

        try:
            parsed: object = json.loads(response.text, parse_float=Decimal)
        except ValueError:
            raise AdapterError(status_code=200) from None
        data = _as_dict(parsed)
        if data is None:
            raise AdapterError(status_code=200)

        ret_code = _as_int(data.get("RetCode"))
        if ret_code is None:
            raise AdapterError(status_code=200)
        if ret_code != 0:
            msg = (_as_str(data.get("Message")) or "").lower()
            if ret_code in _AUTH_RETCODES or any(
                k in msg for k in ("verifyac", "signature", "publickey", "unauthorized")
            ):
                raise AdapterError(status_code=401)
            if ret_code in _RATE_LIMIT_RETCODES or "rate limit" in msg:
                raise AdapterError(status_code=429)
            raise AdapterError(status_code=502)
        return data

    async def _resolve_zones(self, query: OfferQuery) -> list[tuple[str, str]]:
        param_map = dict(query.canonical_params)
        explicit_zone = param_map.get("zone")
        if explicit_zone and query.region not in {"", "all"}:
            return [(query.region, explicit_zone)]

        req: dict[str, object] = {}
        if query.region not in {"", "all"}:
            req["Region"] = query.region
        data = await self._invoke("DescribeCompShareSupportZone", req)
        raw_zones = _as_list(data.get("ZoneInfo"))
        if not raw_zones:
            raise AdapterError(status_code=200)

        zones: list[tuple[str, str]] = []
        for entry in raw_zones:
            item = _as_dict(entry)
            if item is None:
                continue
            r = _as_str(item.get("Region"))
            z = _as_str(item.get("Zone"))
            if r is None or z is None:
                continue
            if explicit_zone and z != explicit_zone:
                continue
            if (r, z) not in zones:
                zones.append((r, z))
        if not zones:
            raise AdapterError(status_code=200)
        return zones

    async def _resolve_image_id(self, region: str, zone: str) -> str:
        if self._fixed_image_id is not None:
            return self._fixed_image_id
        now = self._clock()
        cached = self._zone_image_cache.get((region, zone))
        if cached is not None and now < cached[1]:
            return cached[0]
        data = await self._invoke(
            "DescribeCompShareImages",
            {"Region": region, "Zone": zone, "Limit": 20, "Offset": 0},
        )
        images = _as_list(data.get("ImageSet")) or []
        chosen: str | None = None
        for entry in images:
            item = _as_dict(entry)
            if item is None:
                continue
            img_id = _as_str(item.get("CompShareImageId")) or _as_str(item.get("ImageId"))
            status = (_as_str(item.get("Status")) or "").lower()
            if img_id is None:
                continue
            if status in {"available", "normal", "active"}:
                chosen = img_id
                break
        if chosen is None:
            self._zone_image_cache.pop((region, zone), None)
            raise AdapterError(status_code=200)
        self._zone_image_cache[(region, zone)] = (
            chosen,
            self._clock() + timedelta(seconds=self._image_cache_ttl),
        )
        return chosen

    async def _fetch_zone_offers(self, region: str, zone: str) -> list[GPUOffer]:
        types_resp = await self._invoke(
            "DescribeAvailableCompShareInstanceTypes",
            {"Region": region, "Zone": zone, "InstanceType": "uhost"},
        )
        candidates = _extract_candidates(region, zone, types_resp, gpu_counts=self._gpu_counts)
        if not candidates:
            return []

        image_id = await self._resolve_image_id(region, zone)
        boot_disks = [
            {
                "IsBoot": True,
                "Type": self._boot_disk_type,
                "Size": self._boot_disk_gb,
            }
        ]

        # These fields must be identical on the capacity matrix and every price request.
        shared: dict[str, object] = {
            "Region": region,
            "Zone": zone,
            "CompShareImageId": image_id,
            "ChargeType": "Postpay",
            "Disks": boot_disks,
        }

        def verify_config(data: dict[str, object], gpu_type: str) -> None:
            for field, value in (
                ("Region", region),
                ("Zone", zone),
                ("GpuType", gpu_type),
                ("CompShareImageId", image_id),
                ("BootDiskType", self._boot_disk_type),
                ("BootDiskSize", self._boot_disk_gb),
            ):
                if field in data and data[field] != value:
                    raise AdapterError(status_code=200)

        gpu_types = sorted({c.gpu_type for c in candidates})
        cap_responses = await _gather_or_cancel(
            [
                self._invoke(
                    "CheckCompShareResourceCapacity",
                    {
                        **shared,
                        "GpuType": gpu_type,
                        "MachineType": "G",
                        "MinimalCpuPlatform": "Auto",
                    },
                )
                for gpu_type in gpu_types
            ]
        )
        # The capacity endpoint returns a matrix within the requested zone, image and disk.
        capacity_map: dict[tuple[str, int, int, int], bool] = {}
        for gpu_type, cap_resp in zip(gpu_types, cap_responses, strict=True):
            verify_config(cap_resp, gpu_type)
            specs = _as_list(cap_resp.get("Specs"))
            if specs is None:
                raise AdapterError(status_code=200)
            for raw_spec in specs:
                spec = _as_dict(raw_spec)
                if spec is None:
                    raise AdapterError(status_code=200)
                verify_config(spec, gpu_type)
                g = _as_int(spec.get("Gpu"))
                c = _as_int(spec.get("Cpu"))
                m = _as_int(spec.get("Mem"))
                enough = spec.get("ResourceEnough")
                if g is None or c is None or m is None or not isinstance(enough, bool):
                    raise AdapterError(status_code=200)
                key = (gpu_type, g, c, m)
                if key in capacity_map and capacity_map[key] != enough:
                    raise AdapterError(status_code=200)
                capacity_map[key] = enough

        price_responses = await _gather_or_cancel(
            [
                self._invoke(
                    "GetCompShareInstancePrice",
                    {
                        **shared,
                        "GpuType": spec.gpu_type,
                        "Gpu": spec.gpu_count,
                        "Cpu": spec.cpu,
                        "Memory": spec.memory_gb * 1024,
                        "Quantity": 1,
                    },
                )
                for spec in candidates
            ]
        )

        fetched_at = self._clock()
        expires_at = fetched_at + timedelta(seconds=self._ttl_seconds)
        offers: list[GPUOffer] = []

        for spec, price_resp in zip(candidates, price_responses, strict=True):
            enough_flag = capacity_map.get(
                (spec.gpu_type, spec.gpu_count, spec.cpu, spec.memory_gb)
            )
            if enough_flag is True:
                availability = Availability.AVAILABLE
            elif enough_flag is False:
                availability = Availability.UNAVAILABLE
            else:
                availability = Availability.UNKNOWN

            hourly_total, extras_known = _extract_postpay_hourly(price_resp)
            row = _hourly_row(price_resp) or {}
            verify_config(price_resp, spec.gpu_type)
            verify_config(row, spec.gpu_type)
            for field, expected in (
                ("Gpu", spec.gpu_count),
                ("Cpu", spec.cpu),
                ("Memory", spec.memory_gb * 1024),
            ):
                if row.get(field, expected) != expected:
                    raise AdapterError(status_code=200)
            if self._fixed_image_id and "CompShareImage" not in row:
                extras_known = False
            per_gpu = hourly_total / Decimal(spec.gpu_count) if hourly_total is not None else None
            digest = _build_digest(
                spec,
                boot_disk_gb=self._boot_disk_gb,
                image_id=image_id,
                disk_type=self._boot_disk_type,
            )
            fees = _BASE_EXTRAS
            if "CompShareImage" in row:
                fees = ExtraCosts(
                    included_items=frozenset({"disk_cost", "image_cost"}),
                    excluded_items=frozenset({"network_cost", "one_off_cost"}),
                )
            extras = [
                label
                for key, label in (("Disks", "数据盘"), ("CompShareImage", "镜像"))
                if key in row
            ]
            note = (
                ("含实例、系统盘及" + "、".join(extras) + "，未报价扩展项另计")
                if extras
                else COMPSHARE_DISK_NOTE
            )

            try:
                offer = GPUOffer(
                    provider=COMPSHARE_PROVIDER,
                    product=COMPSHARE_PRODUCT,
                    account_id=self._config.account_id,
                    region=spec.region,
                    zone=spec.zone,
                    offer_id=f"compshare:{digest}",
                    machine_id=None,
                    config_hash=f"compshare-v1:{digest}",
                    access_mode=AccessMode.AUTH_READONLY,
                    stock_level=StockLevel.S4,
                    price_level=PriceLevel.P3,
                    availability=availability,
                    available_count=None,
                    count_unit=None,
                    same_host=True,
                    gpu_model_norm=spec.gpu_model_norm,
                    vram_gb=spec.vram_gb,
                    gpu_count=spec.gpu_count,
                    cpu=f"{spec.cpu}C",
                    ram_gb=spec.memory_gb,
                    image=image_id,
                    disk_gb=self._boot_disk_gb,
                    currency="CNY",
                    billing_type="on_demand",
                    price_basis=PriceBasis.PER_MACHINE,
                    raw_price=hourly_total,
                    billing_granularity=1,
                    minimum_duration=0,
                    setup_time_estimate=0,
                    price_cny_per_gpu_hour=per_gpu,
                    total_cny_per_hour=hourly_total,
                    extra_costs=fees if extras_known else ExtraCosts(),
                    stock_expires_at=expires_at,
                    price_expires_at=expires_at,
                    fetched_at=fetched_at,
                    expires_at=expires_at,
                    disk_note=note if extras_known else "按量费用不完整，不参与排名",
                    deep_link=COMPSHARE_CONSOLE_URL,
                )
            except Exception as exc:
                raise AdapterError(status_code=200) from exc
            offers.append(offer)

        return offers

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch live S4 capacity + P3 hourly pricing from CompShare OpenAPI."""
        if (
            query.product != COMPSHARE_PRODUCT
            or query.credential_scope != self._config.account_id
            or query.page is not None
        ):
            raise AdapterError(status_code=None)

        zones = await self._resolve_zones(query)
        all_offers: list[GPUOffer] = []
        for region, zone in zones:
            all_offers.extend(await self._fetch_zone_offers(region, zone))
        return OfferPage(offers=tuple(all_offers), next_page=None)
