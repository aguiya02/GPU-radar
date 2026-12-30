"""Version-one HTTP boundary. Only the injected scheduler callback can refresh a source."""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, StrictBool, ValidationError
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.health import Clock, HealthKey, HealthMonitor
from gpu_radar.core.history import (
    PriceInterval,
    evaluate_deal,
    history_price,
    normalize_intervals,
    price_unit,
)
from gpu_radar.core.models import Amount, Availability, Contract, Duration, GPUOffer, Intent, Label
from gpu_radar.core.pricing import CostEstimate, calculate_task_cost
from gpu_radar.core.relay import (
    DEFAULT_ALIAS,
    RELAY_PROVIDERS,
    RelayService,
    RelaySyncRequest,
    SecretStoreUnavailable,
    validate_relay_alias,
)
from gpu_radar.core.scheduler import Refresh
from gpu_radar.db.writer import Writer, micro, stamp, yuan

type Json = dict[str, Any]
type ModelName = Annotated[Label, Field(max_length=96)]
type Cards = Annotated[int, Field(strict=True, ge=1, le=1024)]
type Budget = Annotated[Amount, Field(le=10**12, max_digits=19, decimal_places=6)]


class LocalRequests:
    """Bound streamed and fixed-size writes before FastAPI parses JSON."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def same_origin(headers: Headers, scheme: str, host: str) -> bool:
        if headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
            return False
        for key in ("origin", "referer"):
            for url in headers.getlist(key):
                if not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url):
                    return False
                if key == "origin" and url.lower() != f"{scheme}://{host}":
                    return False
                try:
                    parts = urlsplit(url)
                except ValueError:
                    return False
                if (
                    parts.scheme != scheme
                    or parts.netloc.lower() != host
                    or (key == "origin" and (parts.path or parts.query or parts.fragment))
                ):
                    return False
        return True

    @staticmethod
    def extension(headers: Headers) -> bool:
        origin = headers.get("origin", "")
        if not re.fullmatch(r"chrome-extension://[a-p]{32}", origin):
            return False
        if headers.get("sec-fetch-site") not in (None, "none", "cross-site", "same-origin"):
            return False
        ref = headers.get("referer")
        return ref is None or (
            ref.isascii() and ref.isprintable() and (ref == origin or ref.startswith(origin + "/"))
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        if len(headers.getlist("host")) != 1 or host not in {
            h + p for h in ("127.0.0.1", "localhost", "[::1]") for p in ("", ":8765")
        }:
            await Response(status_code=400)(scope, receive, send)
            return
        if scope["path"].startswith("/api/v1/auth/") and (
            not scope.get("client") or scope["client"][0] not in ("127.0.0.1", "::1")
        ):
            await Response(status_code=403)(scope, receive, send)
            return
        if scope["method"] not in {"POST", "PATCH", "DELETE", "PUT"}:
            await self.app(scope, receive, send)
            return
        extension_sync = (
            scope["method"] == "POST"
            and scope["path"] == "/api/v1/auth/sync"
            and self.extension(headers)
        )
        if any(len(headers.getlist(k)) > 1 for k in ("origin", "referer", "sec-fetch-site")) or (
            not extension_sync and not self.same_origin(headers, scope["scheme"], host)
        ):
            await Response(status_code=403)(scope, receive, send)
            return
        data = bytearray()
        while True:
            part = await receive()
            if part["type"] == "http.disconnect":
                return
            chunk = part.get("body", b"")
            if len(data) + len(chunk) > 16384:
                await Response(status_code=413)(scope, receive, send)
                return
            data.extend(chunk)
            if not part.get("more_body", False):
                break
        delivered = False

        async def bounded() -> Message:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(data)}

        await self.app(scope, bounded, send)


class PairingRequest(Contract):
    rotate: StrictBool = False


class ProbeRequest(Contract):
    source: str = Field(pattern=r"^[a-f0-9]{64}$")
    credentials_updated: StrictBool = False


class NewIntent(Intent):
    intent_id: Label = Field(default_factory=lambda: uuid4().hex, pattern=r"^[a-zA-Z0-9_-]{1,96}$")
    gpu_model_norm: ModelName
    gpu_count: Cards
    budget_cny: Budget | None = None
    min_vram_gb: Duration | None = None
    enabled: StrictBool = True


class Patch(Contract):
    gpu_model_norm: ModelName | None = None
    min_vram_gb: Duration | None = None
    gpu_count: Cards | None = None
    runtime_minutes: Duration | None = None
    budget_cny: Budget | None = None
    enabled: StrictBool | None = None


class Filters(Contract):
    runtime_minutes: int = Field(default=120, ge=1, le=525600)
    gpu_model: ModelName | None = None
    gpu_count: int | None = Field(default=None, ge=1, le=1024)
    max_cost: Decimal | None = Field(
        default=None, ge=0, le=10**12, max_digits=19, decimal_places=6, allow_inf_nan=False
    )
    section: Literal["all", "live", "reference"] = "all"


_DEAL_HOURS = 168
_MAX_INTERVALS = 2000


def _money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 40
        return format(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), "f")


def _coverage(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if not value:
        return "0"
    with localcontext() as ctx:
        ctx.prec = 28
        return format(value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")


def _deal(
    intervals: Sequence[PriceInterval],
    now: datetime,
    hours: int,
    current: Decimal | None,
    unit: str,
    *,
    normalized: bool = False,
) -> Json:
    result = evaluate_deal(
        intervals,
        current_price=current,
        now=now,
        window=timedelta(hours=hours),
        normalized=normalized,
    )
    return {
        "price_scope": "base_price",
        "is_good_deal": result.is_good_deal,
        "weighted_mean": _money(result.weighted_mean),
        "p20": _money(result.p20),
        "current_price": _money(current),
        "price_unit": unit,
        "query_coverage": _coverage(result.query_coverage),
        "price_coverage": _coverage(result.price_coverage),
        "query_coverage_ok": "low_query_coverage" not in result.reasons,
        "price_coverage_ok": "low_price_coverage" not in result.reasons
        and "no_available_time" not in result.reasons,
        "priced_duration_ok": "insufficient_priced_duration" not in result.reasons,
        "priced_seconds": result.priced_duration // timedelta(seconds=1),
        "window_hours": hours,
        "reasons": result.reasons,
    }


@dataclass(frozen=True)
class Listing:
    source: str
    version: int
    offer: GPUOffer
    reasons: tuple[str, ...]
    cost: CostEstimate
    deal: Json | None = None

    @property
    def cost_micro(self) -> int:
        price = _price(self)
        with localcontext() as ctx:
            ctx.prec = 64
            units = micro(price.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
        if units is None or (price > 0 and units == 0):
            raise ValueError("Cost outside display range")
        return units

    @property
    def target(self) -> str:
        return json.dumps((self.source, self.offer.offer_id, self.offer.config_hash))

    def json(self) -> Json:
        data = self.offer.model_dump(
            mode="json", exclude={"quote_lock", "account_id", "machine_id"}
        )
        total = self.cost.effective_task_cost
        evidence_live = not self.reasons
        ranked = evidence_live and self.cost.eligible_for_ranking
        bucket = "reference" if self.reasons else ("live" if ranked else "unranked")
        data.update(
            source=self.source,
            version=self.version,
            section=bucket,
            bucket=bucket,
            evidence_live=evidence_live,
            reasons=self.reasons,
            billed_minutes=self.cost.billed_minutes,
            effective_task_cost=str(total) if total is not None else None,
            estimate_status=self.cost.status,
            missing=self.cost.missing,
            ranked=ranked,
            deal={**self.deal, "badge_eligible": ranked} if self.deal is not None else None,
        )
        return data


@dataclass
class Board:
    db: Writer
    health: HealthMonitor
    sources: dict[str, HealthKey]
    clock: Clock
    mode: str
    mock: bool
    refresh: Callable[[], Awaitable[list[Refresh]]]
    save: Callable[[Intent, bool], Awaitable[bool]]
    probe: Callable[[ProbeRequest], Awaitable[Refresh]]
    background: Callable[[], dict[str, str]]
    lock: asyncio.Lock
    notifications: Callable[[], dict[str, dict[str, object]]] | None = None
    max_sse_clients: int = 16
    sse_clients: int = 0

    async def listings(self, filters: Filters, *, include_deals: bool = False) -> list[Listing]:
        entries: list[Listing] = []
        # No history work on the wishlist or the last-moment notification guard.
        since = self.clock() - timedelta(hours=_DEAL_HOURS) if include_deals else None
        market = await self.db.market(
            tuple(self.sources),
            since=since,
            gpu_model=filters.gpu_model,
            gpu_count=filters.gpu_count,
        )
        now = self.clock()
        for source, version, valid, offer in market.offers:
            if (
                filters.gpu_model
                and filters.gpu_model.casefold() != offer.gpu_model_norm.casefold()
            ):
                continue
            if filters.gpu_count and offer.gpu_count != filters.gpu_count:
                continue
            reasons = evaluate_evidence(offer, now=now).reasons
            if not valid:
                reasons += ("query_unknown",)
                offer = offer.model_copy(
                    update={"availability": Availability.UNKNOWN, "available_count": None}
                )
            try:
                cost = calculate_task_cost(offer, filters.runtime_minutes)
                if cost.complete:
                    _ = Listing(source, version, offer, reasons, cost).cost_micro
            except (ArithmeticError, ValueError):
                cost = CostEstimate(filters.runtime_minutes, None, ("amount_range",))
            total = cost.effective_task_cost
            if filters.max_cost is not None and (total is None or total > filters.max_cost):
                continue
            deal = None
            if include_deals:
                key = (source, offer.config_hash)
                unit = price_unit(offer)
                history = market.history.get(key, []) if market.units.get(key, unit) == unit else []
                deal = _deal(
                    history, now, _DEAL_HOURS, None if reasons else history_price(offer), unit
                )
            entries.append(Listing(source, version, offer, reasons, cost, deal))
        return entries

    async def trend(self, source: str, config_hash: str, hours: int) -> Json:
        if source not in self.sources:
            raise HTTPException(404, "Unknown source")
        window = timedelta(hours=hours)
        market = await self.db.market(
            (source,), since=self.clock() - window, config_hash=config_hash
        )
        now = self.clock().astimezone(UTC)
        start = now - window
        key = (source, config_hash)
        unit = market.units.get(key, "cny_per_hour")
        current = None
        if market.offers:
            offer = market.offers[0][3]
            unit = price_unit(offer)
            if market.offers[0][2] and evaluate_evidence(offer, now=now).is_live:
                current = history_price(offer)
        rows = market.history.get(key, []) if market.units.get(key, unit) == unit else []
        intervals = normalize_intervals(rows, start=start, end=now)
        # Statistics always use the full window, even when the SVG payload is capped.
        return {
            "source": source,
            "config_hash": config_hash,
            "window_start": stamp(start),
            "window_end": stamp(now),
            "window_hours": hours,
            "price_unit": unit,
            "deal": _deal(intervals, now, hours, current, unit, normalized=True),
            "intervals": [
                {
                    "start": stamp(row.start),
                    "end": stamp(row.end),
                    "availability": row.availability.value,
                    "price": _money(row.price),
                }
                for row in intervals[-_MAX_INTERVALS:]
            ],
            "truncated": len(intervals) > _MAX_INTERVALS,
        }

    async def match(self, item: Intent) -> Listing | None:
        if not item.enabled:
            return None
        entries = await self.listings(
            Filters(
                runtime_minutes=item.runtime_minutes,
                gpu_model=item.gpu_model_norm,
                gpu_count=item.gpu_count,
                max_cost=item.budget_cny,
            )
        )
        options = [
            r
            for r in entries
            if not r.reasons
            and r.cost.complete
            and (
                item.min_vram_gb is None
                or (r.offer.vram_gb is not None and r.offer.vram_gb >= item.min_vram_gb)
            )
        ]
        return min(options, key=_price, default=None)


def _price(row: Listing) -> Decimal:
    total = row.cost.effective_task_cost
    if total is None:
        raise ValueError("Cannot rank an incomplete estimate")
    return total


def _board(request: Request) -> Board:
    return request.app.state.board


def _validate_intent(item: Intent) -> None:
    try:
        micro(item.budget_cny)
        if (
            item.runtime_minutes > 525600
            or item.gpu_count > 1024
            or (item.min_vram_gb or 1) > 1048576
        ):
            raise ValueError("Out of bounds")
    except ValueError:
        raise HTTPException(422, "Invalid intent") from None


async def _stream(
    request: Request, board: Board, after: int, once: bool, high_water: int
) -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    heartbeat = loop.time()
    try:
        while not await request.is_disconnected():
            pruned, rows = await board.db.event_batch(after)
            if 0 < after < pruned:
                after = pruned
                resync = json.dumps({"reason": "cursor_pruned", "min_seq": pruned})
                yield f"event: resync\ndata: {resync}\n\n"
            for row in rows:
                after = row[0]
                payload = row[2]
                if row[1] == "intent_hit":
                    hit = json.loads(payload)
                    hit["replay"] = after <= high_water
                    hit.pop("target", None)
                    hit["effective_task_cost"] = str(yuan(hit.pop("cost_micro")))
                    payload = json.dumps(hit)
                yield f"id: {after}\nevent: {row[1]}\ndata: {payload}\n\n"
            if loop.time() >= heartbeat:
                data = json.dumps({"at": stamp(board.clock())})
                yield f"event: heartbeat\ndata: {data}\n\n"
                heartbeat = loop.time() + 15
            if once:
                return
            if len(rows) < 100:
                await asyncio.sleep(0.5)
    finally:
        board.sse_clients = max(0, board.sse_clients - 1)


def install_routes(app: FastAPI) -> None:
    app.add_middleware(LocalRequests)
    static = Path(__file__).with_name("static")
    if static.is_dir():
        app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    async def index() -> Response:
        page = static / "index.html"
        if page.is_file():
            return FileResponse(page, headers={"Cache-Control": "no-cache"})
        return JSONResponse({"message": "GPU Radar API ready", "docs": "/docs"})

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid request"}, status_code=422)

    @app.exception_handler(Exception)
    async def internal(_request: Request, _error: Exception) -> JSONResponse:
        return JSONResponse({"detail": "Internal error"}, status_code=500)

    @app.get("/api/v1/offers")
    async def offers(request: Request, filters: Annotated[Filters, Query()]) -> Json:
        rows = await _board(request).listings(filters, include_deals=True)
        ranked = sorted((r for r in rows if not r.reasons and r.cost.complete), key=_price)
        return {
            "runtime_minutes": filters.runtime_minutes,
            "live": [r.json() for r in ranked] if filters.section != "reference" else [],
            "unranked": [r.json() for r in rows if not r.reasons and not r.cost.complete]
            if filters.section != "reference"
            else [],
            "reference": [r.json() for r in rows if r.reasons] if filters.section != "live" else [],
        }

    @app.get("/api/v1/history")
    async def history(
        request: Request,
        source: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
        config_hash: Annotated[str, Query(min_length=1, max_length=128, pattern=r"\S")],
        window_hours: Annotated[int, Query(ge=1, le=720)] = _DEAL_HOURS,
    ) -> Json:
        return await _board(request).trend(source, config_hash, window_hours)

    @app.get("/api/v1/intents")
    async def intents(request: Request) -> list[Intent]:
        return await _board(request).db.intents()

    @app.post("/api/v1/intents", status_code=201)
    async def create(request: Request, item: NewIntent) -> Intent:
        board = _board(request)
        _validate_intent(item)
        async with board.lock:
            if not await board.save(item, False):
                raise HTTPException(409, "Duplicate intent")
        return item

    @app.patch("/api/v1/intents/{intent_id}")
    async def edit(request: Request, intent_id: str, patch: Patch) -> Intent:
        board = _board(request)
        async with board.lock:
            item = next((i for i in await board.db.intents() if i.intent_id == intent_id), None)
            if item is None:
                raise HTTPException(404, "Unknown intent")
            if not patch.model_fields_set:
                raise HTTPException(422, "Empty patch")
            try:
                updated = Intent.model_validate(
                    item.model_dump() | patch.model_dump(exclude_unset=True)
                )
            except ValidationError:
                raise HTTPException(422, "Invalid intent") from None
            _validate_intent(updated)
            if not await board.save(updated, True):
                raise HTTPException(404, "Unknown intent")
            return updated

    @app.delete("/api/v1/intents/{intent_id}", status_code=204)
    async def remove(request: Request, intent_id: str) -> Response:
        board = _board(request)
        async with board.lock:
            if not await board.db.delete_intent(intent_id):
                raise HTTPException(404, "Unknown intent")
        return Response(status_code=204)

    @app.get("/api/v1/health")
    async def health(request: Request) -> Json:
        board = _board(request)
        providers: list[Json] = []
        sessions = {(r["provider"], r["account_alias"]): r for r in await board.db.relay_sessions()}
        for source, scope in board.sources.items():
            state = await board.health.get(scope)
            saved = await board.db.health(scope.key)
            retry = saved[2] if saved else None
            item: Json = {**state.model_dump(mode="json"), "source": source, "retry_at": retry}
            if scope.product in RELAY_PROVIDERS:
                session = sessions.get((scope.product, scope.account_id))
                item.update(
                    retry_at=stamp(retry)
                    if retry and retry > board.clock() and state.auth_status != "unconfigured"
                    else None,
                    last_error_reason=session["last_error_reason"] if session else None,
                    last_error_at=session["last_error_at"] if session else None,
                )
            providers.append(item)
        background = board.background()
        notifications: dict[str, dict[str, object]] = (
            board.notifications()
            if board.notifications is not None
            else {
                "desktop": {"enabled": False, "reason": "disabled"},
                "wechat": {"enabled": False, "reason": "disabled"},
            }
        )
        stats = await board.db.notification_stats()
        for name, info in notifications.items():
            row = stats.get(name)
            configured = bool(info["enabled"])
            status = info.get("queue_status", "disabled")
            if configured and row and row["bad_record"] and status != "failed":
                status = "degraded"
            accepted = row["accepted"] if row else None
            unknown = row["uncertain"] if row else 0
            errors = row["errors"] if row else 0
            if status in ("degraded", "failed") or unknown or errors:
                delivery_state = "degraded"
            elif not configured:
                delivery_state = "not_configured"
            else:
                delivery_state = "accepted" if accepted else "idle"
            info.update(
                configured=configured,
                queue_status=status,
                last_accepted_at=accepted,
                pending_count=row["pending"] if row else 0,
                unknown_count=unknown,
                error_count=errors,
                delivery_state=delivery_state,
                banner_visibility="unknown",
            )
        return {
            "mode": board.mode,
            "mock": board.mock,
            "providers": providers,
            "background": background,
            "notifications": notifications,
            "degraded": any(status in ("failed", "degraded") for status in background.values()),
        }

    @app.post("/api/v1/health/probe")
    async def probe(request: Request, item: ProbeRequest) -> Json:
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            raise HTTPException(403, "Loopback only")
        return asdict(await _board(request).probe(item))

    @app.post("/api/v1/refresh")
    async def refresh(request: Request) -> Json:
        return {"results": [asdict(r) for r in await _board(request).refresh()]}

    @app.get("/api/v1/events/stream")
    async def stream(
        request: Request,
        after: Annotated[int, Query(ge=0, le=2**63 - 1)] | None = None,
        once: bool = False,
    ) -> StreamingResponse:
        board = _board(request)
        if board.sse_clients >= board.max_sse_clients:
            raise HTTPException(503, "Too many event streams")
        board.sse_clients += 1
        try:
            high_water = int((await board.db.read("SELECT COALESCE(MAX(seq),0) FROM events"))[0][0])
            if after is None:
                header = request.headers.get("last-event-id")
                if header is not None:
                    if not header.isascii() or not header.isdigit() or len(header) > 18:
                        raise HTTPException(422, "Invalid cursor")
                    after = int(header)
                else:
                    after = high_water
        except BaseException:
            board.sse_clients = max(0, board.sse_clients - 1)
            raise
        return StreamingResponse(
            _stream(request, board, after, once, high_water),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.exception_handler(SecretStoreUnavailable)
    async def unavailable(_request: Request, _error: SecretStoreUnavailable) -> JSONResponse:
        return JSONResponse({"detail": "Secret store unavailable"}, status_code=503)

    @app.get("/api/v1/auth/status")
    async def relay_status(request: Request) -> Json:
        service: RelayService = request.app.state.relay
        return await service.status()

    @app.post("/api/v1/auth/pairing-token")
    async def pairing(
        request: Request, response: Response, item: PairingRequest | None = None
    ) -> Json:
        service: RelayService = request.app.state.relay
        manager = service.manager
        item = item or PairingRequest()
        token = await asyncio.to_thread(
            manager.rotate_pairing_token if item.rotate else manager.get_or_create_pairing_token
        )
        response.headers["Cache-Control"] = "no-store"
        return {"token": token, "rotated": item.rotate}

    @app.post("/api/v1/auth/sync")
    async def sync(request: Request) -> Json:
        service: RelayService = request.app.state.relay
        tokens = request.headers.getlist("x-radar-relay-token")
        if len(tokens) != 1 or not await asyncio.to_thread(
            service.manager.verify_pairing_token, tokens[0]
        ):
            raise HTTPException(401, "Invalid relay pairing token")
        # Authenticate before parsing. Never put the request or validation detail on the wire.
        try:
            data = RelaySyncRequest.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "Invalid relay credentials") from None
        if data.account_alias in service.forbidden_secrets or data.account_alias == tokens[0]:
            raise HTTPException(422, "Invalid account alias")
        result = await service.sync(data)
        if result["adapter_mounted"]:
            await request.app.state.runtime.check_relay_intents()
        return result

    @app.delete("/api/v1/auth/sync/{provider}")
    async def revoke(request: Request, provider: str, account_alias: str = DEFAULT_ALIAS) -> Json:
        if provider not in RELAY_PROVIDERS:
            raise HTTPException(404, "Unknown relay provider")
        service: RelayService = request.app.state.relay
        try:
            validate_relay_alias(account_alias)
        except ValueError:
            raise HTTPException(422, "Invalid account alias") from None
        if account_alias in service.forbidden_secrets:
            raise HTTPException(422, "Invalid account alias")
        await service.revoke(provider, account_alias)
        return {"revoked": True, "provider": provider, "account_alias": account_alias}
