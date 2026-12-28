"""Local, opt-in, read-only session handoff. No browser or network access here."""

import asyncio
import hmac
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock
from types import MappingProxyType
from typing import Annotated, Protocol, Self

import keyring
from pydantic import (
    AfterValidator,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from gpu_radar.adapters.base import OfferQuery
from gpu_radar.core.models import Contract
from gpu_radar.core.scheduler import Scheduler, scope_of, validate_identifier_alias
from gpu_radar.db.writer import stamp

DEFAULT_ALIAS = "relay-default"
_PAIRING_KEY = "relay:pairing_token"
_AUTH_HEADERS = frozenset({"authorization", "x-token", "x-auth-token", "token"})


@dataclass(frozen=True, slots=True)
class RelayProvider:
    display_name: str
    allowed_hosts: tuple[str, ...]
    console_url: str
    min_interval_seconds: int = 60
    jitter_seconds: int = 15


RELAY_PROVIDERS = MappingProxyType(
    {
        "autodl": RelayProvider(
            "AutoDL", ("autodl.com", "www.autodl.com"), "https://www.autodl.com/market/list"
        ),
        "gpushare": RelayProvider(
            "恒源云", ("gpushare.com", "www.gpushare.com"), "https://gpushare.com/"
        ),
        "suanjiayun": RelayProvider(
            "算家云",
            ("suanjiayun.com", "www.suanjiayun.com", "gpugeek.com", "www.gpugeek.com"),
            "https://suanjiayun.com/",
        ),
        "virtaicloud": RelayProvider(
            "趋动云", ("virtaicloud.com", "www.virtaicloud.com"), "https://virtaicloud.com/"
        ),
    }
)


class SecretStoreUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Secret store unavailable")


class RelaySecretStore(Protocol):
    def is_available(self) -> bool: ...
    def get_secret(self, key: str) -> str | None: ...
    def set_secret(self, key: str, value: str) -> None: ...
    def delete_secret(self, key: str) -> None: ...


class MemorySecretStore:
    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def is_available(self) -> bool:
        return True

    def get_secret(self, key: str) -> str | None:
        return self._values.get(key)

    def set_secret(self, key: str, value: str) -> None:
        self._values[key] = value

    def delete_secret(self, key: str) -> None:
        self._values.pop(key, None)


class KeyringSecretStore:
    """Fail closed on unavailable or plaintext backends, including native OS errors."""

    def __init__(self, service_name: str = "gpu-radar") -> None:
        self.service_name = service_name

    def is_available(self) -> bool:
        try:
            backend = keyring.get_keyring()
            return backend.priority > 0 and type(backend).__module__ in {
                "keyring.backends.Windows",
                "keyring.backends.macOS",
                "keyring.backends.SecretService",
                "keyring.backends.kwallet",
            }
        except Exception:
            return False

    def get_secret(self, key: str) -> str | None:
        if not self.is_available():
            raise SecretStoreUnavailable
        try:
            return keyring.get_password(self.service_name, key)
        except Exception:
            raise SecretStoreUnavailable from None

    def set_secret(self, key: str, value: str) -> None:
        if not self.is_available():
            raise SecretStoreUnavailable
        try:
            keyring.set_password(self.service_name, key, value)
        except Exception:
            raise SecretStoreUnavailable from None

    def delete_secret(self, key: str) -> None:
        if self.get_secret(key) is not None:
            try:
                keyring.delete_password(self.service_name, key)
            except Exception:
                raise SecretStoreUnavailable from None


def validate_relay_alias(value: str) -> str:
    if value == "public":
        raise ValueError("Private account alias required")
    return validate_identifier_alias(value, field_name="account_alias")


def _printable(value: SecretStr) -> SecretStr:
    raw = value.get_secret_value()
    if not 1 <= len(raw) <= 4096 or not raw.isascii() or not raw.isprintable():
        raise ValueError("Invalid authentication value")
    return value


type AuthValue = Annotated[SecretStr, AfterValidator(_printable)]


class RelayCookie(Contract):
    name: str = Field(pattern=r"^[\x20-\x3a\x3c\x3e-\x7e]{1,128}$", repr=False)
    value: AuthValue = Field(repr=False)
    domain: str
    path: str = Field(default="/", pattern=r"^[^\r\n]*$", repr=False)


class RelayCredentials(Contract):
    provider: str
    account_alias: str = DEFAULT_ALIAS
    source_origin: str
    cookies: tuple[RelayCookie, ...] = Field(default=(), max_length=32, repr=False)
    headers: dict[str, AuthValue] = Field(default_factory=dict, max_length=8, repr=False)

    @field_validator("account_alias")
    @classmethod
    def private_scope(cls, value: str) -> str:
        return validate_relay_alias(value)

    @field_validator("headers")
    @classmethod
    def normalize_headers(cls, headers: dict[str, SecretStr]) -> dict[str, SecretStr]:
        lowered = {name.lower(): value for name, value in headers.items()}
        if (
            any(not name.isascii() for name in headers)
            or len(lowered) != len(headers)
            or not lowered.keys() <= _AUTH_HEADERS
        ):
            raise ValueError("Invalid authentication headers")
        return lowered

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        platform = RELAY_PROVIDERS.get(self.provider)
        if platform is None or self.source_origin not in {
            "https://" + host for host in platform.allowed_hosts
        }:
            raise ValueError("Invalid relay origin")
        if not self.cookies and not self.headers:
            raise ValueError("Missing credentials")
        for cookie in self.cookies:
            if cookie.domain.removeprefix(".").lower() not in platform.allowed_hosts:
                raise ValueError("Invalid cookie domain")
        values = (*self.headers.values(), *(cookie.value for cookie in self.cookies))
        if any(self.account_alias == v.get_secret_value() for v in values):
            raise ValueError("Account alias must not contain credentials")
        return self


class RelaySyncRequest(RelayCredentials):
    """The same constraints apply on ingress and when restoring from the vault."""


class RelayManager:
    def __init__(self, store: RelaySecretStore) -> None:
        self.store = store
        self._lock = RLock()

    def is_available(self) -> bool:
        try:
            return self.store.is_available()
        except Exception:
            return False

    def _call[T](self, operation: Callable[..., T], *args: str) -> T:
        # Native backends and injected stores can raise different errors. Never propagate
        # one of their messages (or a chained exception) to ASGI or the application logs.
        with self._lock:
            if not self.is_available():
                raise SecretStoreUnavailable
            try:
                return operation(*args)
            except Exception:
                raise SecretStoreUnavailable from None

    def get_or_create_pairing_token(self) -> str:
        with self._lock:
            return self._call(self.store.get_secret, _PAIRING_KEY) or self.rotate_pairing_token()

    def rotate_pairing_token(self) -> str:
        with self._lock:
            token = secrets.token_urlsafe(32)
            self._call(self.store.set_secret, _PAIRING_KEY, token)
            return token

    def verify_pairing_token(self, candidate: str) -> bool:
        if not candidate or not candidate.isascii():
            return False
        with self._lock:
            current = self._call(self.store.get_secret, _PAIRING_KEY)
            return (
                current is not None
                and current.isascii()
                and hmac.compare_digest(current, candidate)
            )

    @staticmethod
    def _session_key(provider: str, alias: str) -> str:
        if provider not in RELAY_PROVIDERS:
            raise ValueError("Invalid relay provider")
        return f"relay:session:{provider}:{validate_relay_alias(alias)}"

    def save_credentials(self, credentials: RelayCredentials) -> None:
        key = self._session_key(credentials.provider, credentials.account_alias)
        # This is the only serialization that unwraps SecretStr. Normal dumps stay masked.
        data = credentials.model_dump(exclude={"cookies", "headers"})
        data["cookies"] = [
            cookie.model_dump() | {"value": cookie.value.get_secret_value()}
            for cookie in credentials.cookies
        ]
        data["headers"] = {k: v.get_secret_value() for k, v in credentials.headers.items()}
        self._call(self.store.set_secret, key, json.dumps(data, separators=(",", ":")))

    def get_credentials(
        self, provider: str, account_alias: str = DEFAULT_ALIAS
    ) -> RelayCredentials | None:
        raw = self._call(self.store.get_secret, self._session_key(provider, account_alias))
        if raw is None:
            return None
        try:
            value = RelayCredentials.model_validate_json(raw)
        except ValidationError:
            raise SecretStoreUnavailable from None
        if (value.provider, value.account_alias) != (provider, account_alias):
            raise SecretStoreUnavailable
        return value

    def delete_credentials(self, provider: str, account_alias: str = DEFAULT_ALIAS) -> None:
        self._call(self.store.delete_secret, self._session_key(provider, account_alias))


type Account = tuple[str, str]


class RelayService:
    """Query product identifies the catalog entry, credential_scope its local alias."""

    def __init__(
        self, manager: RelayManager, scheduler: Scheduler, forbidden_secrets: frozenset[str]
    ) -> None:
        self.manager = manager
        self.scheduler = scheduler
        self.db = scheduler.db
        self.forbidden_secrets = forbidden_secrets
        self.mounted: dict[Account, set[OfferQuery]] = {}
        for query in scheduler.relay_policies:
            if query.product not in RELAY_PROVIDERS:
                raise ValueError("Unknown relay platform")
            self.mounted.setdefault((query.product, query.credential_scope), set()).add(query)
        self._locks = {name: asyncio.Lock() for name in RELAY_PROVIDERS}
        self._configured: set[Account] = set()

    async def restore(self) -> None:
        for row in await self.db.relay_sessions():
            account = row["provider"], row["account_alias"]
            if account[0] not in RELAY_PROVIDERS or row["status"] == "unconfigured":
                continue
            try:
                credentials = await asyncio.to_thread(self.manager.get_credentials, *account)
            except (SecretStoreUnavailable, ValueError):
                continue
            if credentials is not None:
                self._configured.add(account)
                queries = self.mounted.get(account, set())
                self.scheduler.relay_unconfigured.difference_update(queries)
                if row["status"] == "circuit_open":
                    self.scheduler.relay_open.update(queries)
        for scope in {scope_of(q) for q in self.scheduler.relay_unconfigured}:
            await self.scheduler.health.reset_unconfigured(scope)

    async def status(self) -> dict[str, object]:
        available = await asyncio.to_thread(self.manager.is_available)
        sessions = {(r["provider"], r["account_alias"]): r for r in await self.db.relay_sessions()}
        providers: list[dict[str, object]] = []
        accounts = self.mounted.keys() | sessions.keys()
        for name, platform in RELAY_PROVIDERS.items():
            aliases = sorted(alias for provider, alias in accounts if provider == name)
            for alias in aliases or [DEFAULT_ALIAS]:
                account = name, alias
                row = sessions.get(account)
                queries = self.mounted.get(account, set())
                configured = available and account in self._configured and row is not None
                status = row["status"] if configured and row else "unconfigured"
                health = "gray"
                if queries and configured:
                    states = [
                        (await self.scheduler.health.get(scope_of(q))).status for q in queries
                    ]
                    health = min(states, key=("red", "yellow", "green", "gray").index)
                elif status == "active":
                    status = "synced_standby"
                providers.append(
                    {
                        "provider": name,
                        "display_name": platform.display_name,
                        "account_alias": alias,
                        "console_url": platform.console_url,
                        "allowed_hosts": platform.allowed_hosts,
                        "adapter_mounted": bool(queries),
                        "configured": configured,
                        "status": status,
                        "health_status": health,
                        "synced_at": row["synced_at"] if row else None,
                        "cookie_count": row["cookie_count"] if row else 0,
                        "header_names": json.loads(row["header_names"]) if row else [],
                        "min_interval_seconds": min(
                            (
                                self.scheduler.relay_policies[q].min_interval_seconds
                                for q in queries
                            ),
                            default=platform.min_interval_seconds,
                        ),
                        "last_error_reason": row["last_error_reason"] if row else None,
                        "last_error_at": row["last_error_at"] if row else None,
                    }
                )
        return {"enabled": True, "keyring_available": available, "providers": providers}

    async def sync(self, data: RelaySyncRequest) -> dict[str, object]:
        account = data.provider, data.account_alias
        queries = self.mounted.get(account, set())
        async with self._locks[data.provider]:
            await self.scheduler.suspend_relay(queries)
            try:
                previous = await asyncio.to_thread(self.manager.get_credentials, *account)
                await asyncio.to_thread(self.manager.save_credentials, data)
                now = self.scheduler.clock()
                try:
                    await self.db.save_relay_session(
                        *account, data.source_origin, len(data.cookies), tuple(data.headers), now
                    )
                except Exception:
                    if previous is None:
                        await asyncio.to_thread(self.manager.delete_credentials, *account)
                    else:
                        await asyncio.to_thread(self.manager.save_credentials, previous)
                    raise
                self._configured.add(account)
            finally:
                if account in self._configured:
                    self.scheduler.relay_unconfigured.difference_update(queries)
            probe_status = "standby"
            for query in queries:
                result = await self.scheduler.probe(query)
                probe_status = result.status
                if probe_status == "circuit_open":
                    break
            rows = await self.db.read(
                "SELECT status FROM relay_sessions WHERE provider=? AND account_alias=?", *account
            )
            return {
                "synced": True,
                "provider": data.provider,
                "display_name": RELAY_PROVIDERS[data.provider].display_name,
                "account_alias": data.account_alias,
                "adapter_mounted": bool(queries),
                "status": rows[0][0],
                "probe_status": probe_status,
                "synced_at": stamp(now),
            }

    async def revoke(self, provider: str, alias: str) -> None:
        account = provider, alias
        queries = self.mounted.get(account, set())
        async with self._locks[provider]:
            await self.scheduler.suspend_relay(queries)
            changes = tuple(
                statement
                for scope in {scope_of(q) for q in queries}
                for statement in self.scheduler.health.unconfigured_sql(scope)
            )
            self._configured.discard(account)
            self.scheduler.relay_open.difference_update(queries)
            # Disable access even when the vault is locked. Preserve a row for retrying
            # deletion and prevent a restart from reactivating the old credentials.
            try:
                await asyncio.to_thread(self.manager.delete_credentials, *account)
            except SecretStoreUnavailable:
                await self.db.transaction(
                    (
                        "UPDATE relay_sessions SET status='unconfigured',last_error_reason=NULL,"
                        "last_error_at=NULL WHERE provider=? AND account_alias=?",
                        account,
                    ),
                    *changes,
                )
                raise
            await self.db.delete_relay_session(*account, extra=changes)
