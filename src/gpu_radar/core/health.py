"""Health state is scoped to a product, account, region and endpoint."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from gpu_radar.core.models import Failure as Failure
from gpu_radar.core.models import ProviderHealth
from gpu_radar.db.writer import Statement, Writer, event, invalidate_history, stamp

type Clock = Callable[[], datetime]
TRANSIENT_FAILURES = frozenset({"transport", "partial", "rate_limit"})
MAX_SERVER_DELAY = timedelta(days=30)


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class HealthKey:
    product: str
    account_id: str
    region: str
    endpoint: str

    @property
    def key(self) -> str:
        return json.dumps((self.product, self.account_id, self.region, self.endpoint))

    def initial(self) -> ProviderHealth:
        return ProviderHealth(
            product=self.product,
            account_id=self.account_id,
            region=self.region,
            endpoint=self.endpoint,
        )


class HealthMonitor:
    def __init__(self, db: Writer, clock: Clock = utcnow) -> None:
        self.db = db
        self.clock = clock

    async def can_retry_red(
        self, scope: HealthKey, state: ProviderHealth, retry: datetime | None, *, early: bool
    ) -> bool:
        """Decide only for non-relay red sources. Explicit probes have a separate gate."""
        now = self.clock()
        if (
            state.auth_status == "invalid"
            or state.manual_only
            or retry == datetime.max.replace(tzinfo=UTC)
        ):
            return False
        if state.server_retry_at and state.server_retry_at > now:
            return False
        if state.last_failure is None:
            # Legacy rows lack a reason and a separate server deadline. Check the
            # original delay, even if a long pause has since expired.
            if state.schema_error_count:
                return False
            if retry:
                rows = await self.db.read(
                    "SELECT MAX(observed) FROM health_samples WHERE health_key=?", scope.key
                )
                observed = datetime.fromisoformat(rows[0][0]) if rows[0][0] else now
                if retry - observed > MAX_SERVER_DELAY:
                    return False
                if state.rate_limit_count and retry > now:
                    return False
        elif state.last_failure not in TRANSIENT_FAILURES or state.consecutive_failures < 3:
            return False
        return early or retry is None or retry <= now

    async def _metrics(
        self, key: str, at: datetime, sample: tuple[bool, int] | None = None
    ) -> tuple[Decimal | None, int | None]:
        rows = await self.db.read(
            "SELECT success,latency FROM health_samples WHERE health_key=? AND observed>?",
            key,
            stamp(at - timedelta(days=1)),
        )
        times = [int(r[1]) for r in rows]
        successes = sum(int(r[0]) for r in rows)
        if sample is not None:
            successes += int(sample[0])
            times.append(sample[1])
        if not times:
            return None, None
        times.sort()
        return Decimal(successes) / len(times), times[(95 * len(times) - 1) // 100]

    async def get(self, scope: HealthKey) -> ProviderHealth:
        saved = await self.db.health(scope.key)
        if saved is None:
            return scope.initial()
        state, expires, _ = saved
        now = self.clock()
        rate, p95 = await self._metrics(scope.key, now)
        age = (
            max(0, int((now - state.last_success_at).total_seconds()))
            if state.last_success_at
            else None
        )
        changes: dict[str, object] = {
            "data_age_seconds": age,
            "success_rate_24h": rate,
            "latency_p95": p95,
        }
        if state.status == "green" and expires is not None and expires <= now:
            changes["status"] = "yellow"
        current = state.model_copy(update=changes)
        if current.status != state.status:
            # A newer successful response may have committed while metrics were read.
            await self.db.transaction(
                (
                    "UPDATE provider_health SET payload=? WHERE health_key=? AND payload=? "
                    "RETURNING health_key",
                    (
                        current.model_dump_json(),
                        scope.key,
                        state.model_dump_json(exclude_unset=True),
                    ),
                ),
                event("health", current.public_payload(), now),
                guarded=True,
            )
        return current

    def unconfigured_sql(self, scope: HealthKey) -> tuple[Statement, ...]:
        now = self.clock()
        state = scope.initial().model_copy(update={"auth_status": "unconfigured"})
        # A locked vault at startup must not erase the account's Retry-After.
        return (
            (
                "INSERT INTO provider_health VALUES(?,?,NULL,NULL) ON CONFLICT(health_key) "
                "DO UPDATE SET payload=excluded.payload,expires_at=NULL",
                (scope.key, state.model_dump_json()),
            ),
            ("UPDATE snapshots SET valid=0 WHERE health_key=?", (scope.key,)),
            *invalidate_history(scope.key, now),
            event("health", state.public_payload(), now),
        )

    async def reset_unconfigured(self, scope: HealthKey) -> None:
        await self.db.transaction(*self.unconfigured_sql(scope))

    async def invalidate_account(self, scope: HealthKey) -> tuple[Statement, ...]:
        """Pause a sibling endpoint without inventing a failed request for it."""
        saved = await self.db.health(scope.key)
        state = saved[0] if saved else scope.initial()
        state = state.model_copy(
            update={"status": "red", "auth_status": "invalid", "last_failure": "auth"}
        )
        return (
            (
                "INSERT INTO provider_health VALUES(?,?,NULL,NULL) ON CONFLICT(health_key) "
                "DO UPDATE SET payload=excluded.payload",
                (scope.key, state.model_dump_json()),
            ),
            ("UPDATE snapshots SET valid=0 WHERE health_key=?", (scope.key,)),
            event("health", state.public_payload(), self.clock()),
        )

    async def record(
        self,
        scope: HealthKey,
        *,
        latency: int,
        failure: Failure | None = None,
        expiry: datetime | None = None,
        retry: datetime | None = None,
        server_retry_at: datetime | None = None,
        pause: bool = False,
        invalidate_auth: bool = False,
        relay: bool = False,
    ) -> tuple[Statement, ...]:
        """Return SQL to commit together with the corresponding snapshot or invalidation."""
        now = self.clock()
        saved = await self.db.health(scope.key)
        old = saved[0] if saved else scope.initial()
        success = failure is None
        rate, p95 = await self._metrics(scope.key, now, (success, latency))
        failures = 0 if success else old.consecutive_failures + 1
        if success:
            status = "yellow" if expiry and expiry <= now else "green"
            auth = "public" if scope.account_id == "public" else "valid"
        else:
            invalid = failure in ("auth", "captcha") or invalidate_auth
            red = pause or old.status == "red" or failures >= 3 or invalid or failure == "schema"
            status = "red" if red else "yellow"
            auth = "invalid" if invalid else old.auth_status
        state = ProviderHealth(
            product=scope.product,
            account_id=scope.account_id,
            region=scope.region,
            endpoint=scope.endpoint,
            status=status,
            auth_status=auth,
            consecutive_failures=failures,
            success_rate_24h=rate,
            latency_p95=p95,
            last_success_at=now if success else old.last_success_at,
            rate_limit_count=old.rate_limit_count + int(failure == "rate_limit"),
            schema_error_count=old.schema_error_count + int(failure == "schema"),
            last_failure=failure,
            manual_only=not success and (pause or failure == "schema" or old.manual_only),
            server_retry_at=server_retry_at,
        )
        actions: list[Statement] = [
            (
                "DELETE FROM health_samples WHERE health_key=? AND observed<=?",
                (scope.key, stamp(now - timedelta(days=1))),
            ),
            (
                "INSERT INTO health_samples VALUES(?,?,?,?)",
                (scope.key, stamp(now), success, latency),
            ),
            (
                "INSERT INTO provider_health VALUES(?,?,?,?) ON CONFLICT(health_key) DO UPDATE SET "
                "payload=excluded.payload,expires_at=excluded.expires_at,retry_at=excluded.retry_at",
                (
                    scope.key,
                    state.model_dump_json(),
                    stamp(expiry) if expiry else None,
                    stamp(retry) if retry else None,
                ),
            ),
            event("health", state.public_payload(), now),
        ]
        if relay and failure:
            # A red schema/transport failure pauses a source without starting
            # another authentication alarm cycle. Preserve an existing circuit.
            actions.append(
                (
                    "UPDATE relay_sessions SET probe_pending=0,last_error_reason=?,last_error_at=?,"
                    "status=CASE WHEN status='active' AND ?='red' THEN 'synced_standby' "
                    "ELSE status END WHERE provider=? AND account_alias=?",
                    (failure, stamp(now), status, scope.product, scope.account_id),
                )
            )
        if status == "red" and (old.status != "red" or old.last_failure != failure):
            actions.append(
                event(
                    "alert",
                    {"product": scope.product, "endpoint": scope.endpoint, "reason": failure},
                    now,
                )
            )
        return tuple(actions)
