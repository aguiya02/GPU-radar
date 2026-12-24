# GPU Radar

**Local-first multi-cloud GPU price & availability radar and transaction-safe auto-provisioning assistant.**

GPU Radar compares real-time GPU offers across cloud providers by **verified total task cost** (not headline hourly "starting from" prices), grades every offer with an independent **3D evidence model**, tracks **time-weighted price history and 7-day P20 deals**, and dispatches **persistent dual-group wishlist alerts**—with a full architectural roadmap for safe, reconciled auto-provisioning.

> **Status:** **v0.2 (Phase 1 — Read-Only Radar, History & Alerts)** is implemented and verified. Five live provider adapters, exact `Decimal` task-cost ranking, SQLite WAL single-writer persistence, time-weighted deal analytics with native SVG trend charts, wishlist monitoring, and dual-group notifications are working today. Phase 2 automated provisioning (`trader/`) and the optional browser-relay extension (`browser-relay/`) are documented below as roadmap items.

---

## Core Design Principles

- **Price-first, provider-neutral:** Rank eligible offers strictly by estimated total cost for the requested runtime, including setup/minimum billing and known extra fees.
- **Exact money, never `float` or zero-fill:** All currency math uses `Decimal` and persists to SQLite as integer micro-units (`1 CNY = 1,000,000 micro-units`). Unknown costs or unknown stock counts remain `null` and never coerce to `0`.
- **Verifiable evidence before ranking:** Marketing "starting at" prices (`P0`), region-only stock flags (`S1`), stale snapshots, and incomplete fee estimates are isolated from the live lowest-cost leaderboard.
- **Single-process authority:** One asyncio process owns scheduling, single-flight request coalescing, rate-limit backoff, and the single-writer SQLite WAL coroutine.
- **Local-first & zero-build UI:** Runs on `127.0.0.1:8765` with zero Node.js, Vite, npm, ORM, or external CDN dependencies.
- **Safety over blind automation:** No CAPTCHA/anti-bot bypasses, no personal messaging hooks, and no unattended purchases on platforms without official management APIs.

---

## Implementation Status & Roadmap

| Phase / Version | Scope | Status |
| :--- | :--- | :--- |
| **v0.1** | Core contracts (`GPUOffer`, `Intent`, `ProviderHealth`), `Decimal` task-cost pricing engine, 3D evidence gate, SQLite WAL single-writer, single-flight scheduler, 4-color health monitor, persistent notification queue, FastAPI + SSE API, zero-build dashboard, MatPool & CompShare adapters, desktop + messaging alerts | Implemented |
| **v0.2** | `price_intervals` persistence, time-weighted mean & 7-day P20 good-deal engine, `/api/v1/history` endpoint, good-deal badges & native SVG step-chart modal, GpuHome, AI Galaxy, and Xiangongyun adapters (5-provider live ranking with failure isolation) | Implemented |
| **v0.2+** | Additional read-only cloud adapters (e.g. Aliyun ECS, Tencent CVM spot pricing), optional low-frequency browser-relay extension (`browser-relay/`) for auth-gated read-only markets | Planned |
| **v0.3–v0.4 (Phase 2)** | `simulate` shadow ledger and `auto_snipe` transaction-safe provisioning engine (`trader/`): pre-order live re-verification, atomic `BEGIN IMMEDIATE` budget reservation, `UNKNOWN`-state reconciliation, three-ledger accounting, and 10 fault-injection scenarios | Planned |

---

## Architecture Overview

```mermaid
flowchart LR
    UI["Local Zero-Build Dashboard\n(HTML / CSS / JS / Native SVG)"] --> API["FastAPI + SSE\n(127.0.0.1:8765)"]
    API --> Sched["Unified Scheduler\n(Single-Flight Coalescing & Priority)"]
    Sched --> Adapters["Provider Adapters\n(Read-Only)"]
    Adapters --> Gate["3D Evidence Gate\n& Decimal Task-Cost Engine"]
    Gate --> DB["SQLite WAL\n(Single-Writer Coroutine)"]
    DB --> UI
    Gate -->|"watch (default)"| Queue["Persistent Notification Queue\n(Parallel Desktop + Messaging)"]
    Gate -.->|"simulate (roadmap)"| Sim["Shadow Ledger"]
    Gate -.->|"auto_snipe (roadmap)"| Trader["Re-Verify → Atomic Lock\n→ Order / Reconcile"]
    Trader -.-> Queue
```

### Key Subsystems

1. **Unified Scheduler & Request Coalescing (`core/scheduler.py`)**
   - Deduplicates in-flight queries by `product + credential_scope + region + endpoint + canonical_params + page` (private pricing and balances are never shared across credential scopes).
   - Priority order: urgent recovery / re-verification > active wishlist polling (30s) > manual refresh > full scan (120s).
   - Honors `Retry-After` on HTTP `429`; falls back to exponential backoff with jitter. Authentication errors (`401`/`403`) pause the affected scope and alert without treating failures as out-of-stock.
   - Publishes complete snapshots with strictly monotonic versions so late responses cannot overwrite newer data.

2. **4-Color Provider Health Monitor (`core/health.py`)**
   - Tracks `last_success_at`, `consecutive_failures`, `success_rate_24h`, `latency_p95`, `rate_limit_count`, `schema_error_count`, `data_age_seconds`, and `auth_status`.
   - **Gray:** Unconfigured / not yet queried / manual-only.
   - **Red:** Auth invalid, schema parse error, or >= 3 consecutive failures (paused & alerted).
   - **Yellow:** Rate-limit backoff, partial data, 1–2 consecutive failures, or expired snapshot (stale offers moved to reference section).
   - **Green:** Last full query succeeded, credentials valid, and snapshot fresh. (Green does not imply available inventory.)

3. **SQLite WAL Single-Writer (`db/writer.py`, `db/schema.sql`)**
   - Runs one serialized writer coroutine with short `BEGIN IMMEDIATE` transactions (never performs network calls inside transactions).
   - Enforces and reads back 4 `PRAGMA` settings at startup: `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`, `busy_timeout=5000`.
   - Cross-process exclusive lock prevents two instances from writing the same database file.
   - Includes uniqueness guards (`ux_orders_active_intent`, `ux_budget_event`, `ux_delivery`) designed for both current notifications and future Phase 2 order safety.

4. **Task-Cost Pricing Engine (`core/pricing.py`)**
   - Computes total task cost for the target runtime using billing granularity ceiling, minimum duration/charge, per-GPU / per-machine / package basis, and known add-on fees (`disk_cost`, `network_cost`, `image_cost`, `one_off_cost`).
   - Any offer with unknown required extra fees is flagged as incomplete and isolated from the lowest-cost leaderboard (never treated as zero).

5. **Time-Weighted Price History & Good-Deal Engine (`core/history.py`)**
   - Merges overlapping `price_intervals` cleanly and computes:
     - **Time-weighted mean:** `Σ(price × valid_duration) / Σ(valid_duration)`
     - **Query coverage** and **price coverage** across the selected window
     - **7-day P20 good-deal signal:** requires query coverage >= 80%, price coverage >= 80%, priced available duration >= 6h, and non-constant pricing (constant prices are never labeled as deals).
   - Unobserved gaps and confirmed out-of-stock intervals break the trend line cleanly instead of plotting zeros.

6. **Persistent Dual-Group Notification Queue (`notifier/queue.py`)**
   - **Desktop group** (`notifier/desktop.py`): Native Windows Toast via fixed WinRT PowerShell script with XML passed via environment variables (no shell interpolation, zero script injection). Gracefully disables off Windows.
   - **Messaging group** (`notifier/wechat_sandbox.py`): Direct official template-message API with cached access tokens (~7000s TTL clamped), single-flight refresh on expiration, and redacted HTTP logging.
   - Desktop and messaging groups deliver **in parallel without suppressing each other**. Failover happens only inside the messaging group, stopping as soon as one channel succeeds.
   - Re-checks match validity, intent revision, snapshot version, and expiry immediately before sending so stale alerts are voided instead of sent.

7. **Zero-Build Local Dashboard (`web/static/`)**
   - Pure HTML/CSS/JS served from FastAPI with SSE live updates, no `innerHTML`, and no external requests.
   - Displays live ranked leaderboard, incomplete-estimate isolation table, collapsible reference section (`<details>/<summary>`), runtime preset chips & filters, wishlist CRUD, 4-color health cards, good-deal badges, and a native SVG step-chart modal (`24h` / `3d` / `7d` / `30d`).

---

## 3D Evidence Model

Every `GPUOffer` records three independent evidence dimensions (`core/models.py`):

| Dimension | Values | Meaning |
| :--- | :--- | :--- |
| **`access_mode`** | `PUBLIC` / `AUTH_READONLY` / `AUTH_GENERAL` / `MANUAL` | Public unauthenticated / Read-only credential / General credential (off by default) / Manual only |
| **`stock_level`** | `S0` / `S1` / `S2` / `S3` / `S4` | `S0` catalog only · `S1` region-level availability · `S2` SKU available (count unknown) · `S3` exact available count & unit · `S4` capacity check for exact configuration (boolean only; `available_count` must be `null`) |
| **`price_level`** | `P0` / `P1` / `P2` / `P3` | `P0` advertised starting price · `P1` list price · `P2` live quote for exact config · `P3` account-specific payable quote (not a locked settlement price) |

**Live Leaderboard Admission Rule:**
- Single-GPU offers require `availability == "available"`, `stock_level >= S2`, `price_level >= P2`, and unexpired stock & price timestamps.
- Multi-GPU offers additionally require `same_host == True` or an exact configuration `S4` confirmation.
- Everything else is routed to the **Reference** section with explicit rejection reasons.

---

## Supported Providers (v0.2)

| Provider | Module | Access | Evidence | Auth Needed | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **MatPool** | `adapters/matpool.py` | `PUBLIC` | `S2 × P2` | None | Parses public Schema.org JSON-LD market listings |
| **GpuHome** | `adapters/gpuhome.py` | `PUBLIC` | `S3 × P2` | None | Public datacenter & SKU list with node counts |
| **AI Galaxy** | `adapters/aigalaxy.py` | `PUBLIC` | `S3 × P2` | None | Public options, selector & pricing APIs (`ValidCards` count) |
| **Xiangongyun** | `adapters/xiangongyun.py` | `PUBLIC` | `S2 × P2` | None | Public machine list (`price_per_hour / 1e8`, `max > 0` check) |
| **CompShare** | `adapters/compshare.py` | `AUTH_READONLY` | `S4 × P3` | Optional API key pair | Read-only OpenAPI with request signing; `available_count` kept `null` |

In `--live` mode, all 4 unauthenticated providers start automatically. CompShare and messaging alerts activate automatically when their corresponding environment variables are configured.

---

## Operating Modes

| Mode | Behavior |
| :--- | :--- |
| **`watch`** *(default)* | Strictly read-only against providers. Writes local snapshots, computes history/deals, and sends alerts. |
| **`simulate`** *(roadmap)* | Shadow order ledger and rule evaluation with ranking and rejection reasons. Zero provider write calls. |
| **`auto_snipe`** *(roadmap)* | Explicit opt-in per product, account, region, and action. Switching back to `watch` halts new orders while continuing to reconcile existing ones. |

---

## Phase 2 Architecture Blueprint (Roadmap: v0.3–v0.4)

The repository contracts and database schema are designed to support safe automated provisioning once enabled:

- **Action-level capability declarations** per `product + account_id + region + action + billing_type` (`verified` / `unsupported` / `unknown`), covering discovery, paid actions (`CREATE`, `START`, `CLONE`), idempotency, price caps/quote locks, auto-stop/auto-release, interruption events, and billing.
- **Single active slot per intent:** At most one active purchase reservation per `intent_id`.
- **Mandatory live re-verify:** Orders never reuse cached leaderboard snapshots; they re-query live stock and price first.
- **Three-ledger accounting:** Integer micro-unit separation of *settled*, *incurred-unsettled*, and *future reserved* balances via atomic `BEGIN IMMEDIATE` transactions.
- **`UNKNOWN`-state safety:** Missing order receipts enter `UNKNOWN`, retaining slot and budget until reconciled—never blindly retrying across providers.
- **Crash-safe restart:** On startup, block new orders until all pending/`UNKNOWN` orders are reconciled.
- **Optional Browser Relay (`browser-relay/`):** For read-only auth-gated sources without personal APIs, a user-operated low-frequency (>= 45–60s + jitter) local extension posting session tokens to loopback `POST /api/v1/auth/sync` (paired token + OS keyring, immediate red-light circuit breaker on `401`/`429`/CAPTCHA).

---

## Quickstart

### Prerequisites

- **Python 3.12**
- **uv** (recommended) or an existing Python 3.12 virtual environment

### Install

```bash
uv sync
```

### Run Offline Mock Mode (Default)

Starts the dashboard on `http://127.0.0.1:8765` with built-in sample data and seeded 7-day history stored in `data/mock.sqlite3`:

```bash
uv run python -B -m gpu_radar.main --mock
```

### Run Live Read-Only Mode

Queries MatPool, GpuHome, AI Galaxy, and Xiangongyun with zero credentials, plus CompShare and messaging alerts if configured in `.env`. Persists data to `data/radar.sqlite3`:

```bash
uv run python -B -m gpu_radar.main --live
```

Open `http://127.0.0.1:8765/` in your browser.

---

## Configuration

Copy `.env.example` to `.env` (never commit `.env`) and fill in only the optional credentials you want to enable. Process environment variables override values from `.env`.

| Variable | Required | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `GPU_RADAR_MODE` | No | `watch` | Operating mode (`watch`, `simulate`, `auto_snipe`) |
| `GPU_RADAR_DATA_DIR` | No | `data` | Relative directory under project root for SQLite files |
| `COMPSHARE_PUBLIC_KEY` | No | — | Enable CompShare read-only adapter (pair with private key) |
| `COMPSHARE_PRIVATE_KEY` | No | — | CompShare request signing secret |
| `WECHAT_APP_ID` | No | — | Enable messaging alert channel (all 4 vars required) |
| `WECHAT_APP_SECRET` | No | — | Messaging API secret |
| `WECHAT_OPENID` | No | — | Alert recipient ID |
| `WECHAT_TEMPLATE_ID` | No | — | Alert template ID |
| `ALIYUN_ACCESS_KEY_ID` / `ALIYUN_ACCESS_KEY_SECRET` | No | — | Reserved for planned read-only Aliyun ECS adapter |
| `TENCENT_SECRET_ID` / `TENCENT_SECRET_KEY` | No | — | Reserved for planned read-only Tencent CVM adapter |
| `PUSHPLUS_TOKEN` / `QQ_EMAIL_PASSWORD` | No | — | Reserved for planned fallback alert channels |

---

## HTTP & SSE API Reference

All write endpoints enforce loopback `Host` validation, same-origin checks (`Origin` / `Referer` / `Sec-Fetch-Site`), and a 16 KB body limit.

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Local zero-build dashboard |
| `GET` | `/api/v1/offers` | Ranked `live`, `unranked`, and `reference` listings with 7-day deal metadata (`runtime_minutes`, `gpu_model`, `gpu_count`, `max_cost`, `section`) |
| `GET` | `/api/v1/history` | Normalized `price_intervals` and statistics (`source`, `config_hash`, `window_hours` 1–720) |
| `GET` | `/api/v1/intents` | List wishlist intents |
| `POST` | `/api/v1/intents` | Create a wishlist intent |
| `PATCH` | `/api/v1/intents/{intent_id}` | Update a wishlist intent |
| `DELETE` | `/api/v1/intents/{intent_id}` | Delete a wishlist intent |
| `GET` | `/api/v1/health` | Per-provider health lights, background task states, and notification channel degradation status |
| `POST` | `/api/v1/health/probe` | Manually probe a paused (`red`) source (loopback only) |
| `POST` | `/api/v1/refresh` | Trigger coalesced refresh across all active sources |
| `GET` | `/api/v1/events/stream` | Server-Sent Events stream (`snapshot`, `health`, `intent_hit`, `alert`, `heartbeat`, `resync`) |
| `POST` | `/api/v1/auth/sync` | Reserved (`501`) loopback endpoint for optional browser-relay credential sync |

---

## Project Structure

```text
.
├── .env.example                # Optional credential template (no secrets)
├── .gitignore                  # Excludes .env, SQLite DBs, locks, caches
├── .python-version             # Pinned Python 3.12
├── LICENSE                     # Apache License 2.0
├── pyproject.toml              # Dependencies, ruff, pyright (strict), pytest config
├── uv.lock                     # Locked dependency graph
├── src/gpu_radar/
│   ├── config.py               # Settings loader with SecretStr redaction
│   ├── main.py                 # Composition root & CLI (--mock / --live)
│   ├── adapters/               # base.py + MatPool, GpuHome, AI Galaxy, Xiangongyun, CompShare
│   ├── core/                   # models, money, pricing, evidence, health, history, scheduler
│   ├── db/                     # schema.sql + single-writer WAL coroutine
│   ├── notifier/               # base.py, persistent queue, Windows Toast, messaging channel
│   └── web/                    # FastAPI/SSE routes + zero-build static dashboard
└── tests/                      # Offline unit, concurrency, API, wiring & static contract tests
```

---

## Verification & Testing

All tests run completely offline using temporary SQLite databases and mocked HTTP (`respx`):

```bash
uv run ruff format --check --no-cache
uv run ruff check --no-cache
uv run pyright
uv run python -B -m pytest -v -W error
```

Current baseline: **38 files formatted · ruff 0 errors · pyright strict 0 errors · 222 passed**.

---

## Security & Privacy

- Credentials are stored in `SecretStr`, excluded from `repr` and JSON serialization, and rejected if reused as `credential_scope` or `recipient_id` aliases.
- Provider deep links are validated against an exact allowlist of registered HTTPS hosts and public paths (no query strings, fragments, or untrusted redirect URLs persisted).
- Runtime databases (`data/*.sqlite3*`), lock files, and `.env` are excluded from version control via `.gitignore`.
- No CAPTCHA bypass, credential stuffing, or unauthorized automation is implemented or supported.

---

## License

Licensed under the [Apache License, Version 2.0](./LICENSE).
