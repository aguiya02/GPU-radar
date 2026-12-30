-- All monetary integers, including JSON price fields, use millionths of a yuan.
CREATE TABLE IF NOT EXISTS providers (
    provider TEXT PRIMARY KEY, display_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    provider TEXT REFERENCES providers, account_id TEXT NOT NULL,
    PRIMARY KEY(provider, account_id)
);
CREATE TABLE IF NOT EXISTS relay_sessions (
    provider TEXT NOT NULL, account_alias TEXT NOT NULL, source_origin TEXT NOT NULL,
    cookie_count INTEGER NOT NULL CHECK(cookie_count BETWEEN 0 AND 32),
    header_names TEXT NOT NULL CHECK(json_type(header_names)='array'),
    status TEXT NOT NULL CHECK(status IN ('unconfigured','synced_standby','active','circuit_open','revoke_pending')),
    synced_at TEXT, last_error_reason TEXT, last_error_at TEXT,
    probe_pending INTEGER NOT NULL DEFAULT 0 CHECK(probe_pending IN (0,1)),
    PRIMARY KEY(provider,account_alias)
);
CREATE TABLE IF NOT EXISTS capabilities (
    product TEXT NOT NULL, account_id TEXT NOT NULL, region TEXT NOT NULL,
    action TEXT NOT NULL, billing_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('verified','unsupported','unknown')),
    PRIMARY KEY(product,account_id,region,action,billing_type)
);
CREATE TABLE IF NOT EXISTS intents (
    intent_id TEXT PRIMARY KEY, gpu_model_norm TEXT NOT NULL, min_vram_gb INTEGER,
    gpu_count INTEGER NOT NULL, runtime_minutes INTEGER NOT NULL,
    budget_micro INTEGER, enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS intent_revisions (
    intent_id TEXT PRIMARY KEY REFERENCES intents ON DELETE CASCADE, revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO intent_revisions(intent_id,revision) SELECT intent_id,0 FROM intents;
CREATE TABLE IF NOT EXISTS snapshots (
    source TEXT PRIMARY KEY, version INTEGER NOT NULL, health_key TEXT NOT NULL,
    valid INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS source_observations (
    source TEXT PRIMARY KEY REFERENCES snapshots ON DELETE CASCADE,
    observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS offers (
    source TEXT NOT NULL REFERENCES snapshots ON DELETE CASCADE,
    position INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(source,position)
);
CREATE TABLE IF NOT EXISTS price_intervals (
    source TEXT NOT NULL, config_hash TEXT NOT NULL, starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL, price_micro INTEGER, availability TEXT NOT NULL,
    PRIMARY KEY(source,config_hash,starts_at)
);
CREATE INDEX IF NOT EXISTS ix_price_intervals_ends ON price_intervals(ends_at);
CREATE INDEX IF NOT EXISTS ix_price_intervals_source_starts
    ON price_intervals(source,starts_at);
CREATE INDEX IF NOT EXISTS ix_price_intervals_source_ends
    ON price_intervals(source,ends_at);
CREATE INDEX IF NOT EXISTS ix_price_intervals_lookup
    ON price_intervals(source,config_hash,ends_at);
-- Keep the v0.1 six-column table intact. Retain the unit even after a listing disappears.
CREATE TABLE IF NOT EXISTS price_series (
    source TEXT NOT NULL, config_hash TEXT NOT NULL, price_unit TEXT NOT NULL,
    unit_since TEXT, PRIMARY KEY(source,config_hash)
);
CREATE TABLE IF NOT EXISTS provider_health (
    health_key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires_at TEXT, retry_at TEXT
);
CREATE TABLE IF NOT EXISTS health_samples (
    health_key TEXT NOT NULL, observed TEXT NOT NULL, success INTEGER NOT NULL, latency INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_samples ON health_samples(health_key,observed);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY, intent_id TEXT NOT NULL REFERENCES intents,
    holds_slot INTEGER NOT NULL CHECK(holds_slot IN (0,1)), status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS instances (
    instance_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_ledger (
    event_id TEXT NOT NULL, order_id TEXT REFERENCES orders, amount_micro INTEGER NOT NULL,
    bucket TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS matches (
    intent_id TEXT PRIMARY KEY REFERENCES intents ON DELETE CASCADE,
    target TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE REFERENCES events(event_id)
);
CREATE TABLE IF NOT EXISTS notifications (
    event_id TEXT NOT NULL, recipient_id TEXT NOT NULL, channel TEXT NOT NULL,
    group_name TEXT NOT NULL, priority TEXT NOT NULL CHECK(priority IN ('P0','P1','P2','P3')),
    message TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    due TEXT NOT NULL, accepted_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_pending ON notifications(status,priority,due);
CREATE INDEX IF NOT EXISTS ix_delivery_group ON notifications(group_name,status,priority,due);
CREATE INDEX IF NOT EXISTS ix_hit_series ON events(json_extract(payload,'$.series_id'))
    WHERE kind='intent_hit';
-- A reprice replaces matches.event_id, but each group's receipt can be on an older hit.
CREATE VIEW IF NOT EXISTS active_hit_receipts AS
WITH active(series) AS (
    SELECT COALESCE(json_extract(e.payload,'$.series_id'),e.event_id)
    FROM matches m JOIN events e USING(event_id)
)
SELECT DISTINCT n.event_id
FROM notifications n JOIN events e USING(event_id)
WHERE e.kind='intent_hit' AND n.status IN ('sent','unknown','sending','error')
AND COALESCE(json_extract(e.payload,'$.series_id'),e.event_id) IN (SELECT series FROM active);
CREATE TABLE IF NOT EXISTS channel_limits (
    channel TEXT NOT NULL, day TEXT NOT NULL, used INTEGER NOT NULL,
    quota INTEGER, reserved INTEGER NOT NULL, PRIMARY KEY(channel,day)
);
CREATE TABLE IF NOT EXISTS retention_state (
    key TEXT PRIMARY KEY, value INTEGER NOT NULL
);
-- Both retention policies publish only actual deletions, in the deleting transaction.
CREATE TRIGGER IF NOT EXISTS advance_pruned_seq AFTER DELETE ON events
BEGIN
    INSERT INTO retention_state(key,value) VALUES('pruned_seq',OLD.seq)
    ON CONFLICT(key) DO UPDATE SET value=MAX(retention_state.value,excluded.value);
END;
CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_active_intent
    ON orders(intent_id) WHERE holds_slot = 1;
CREATE UNIQUE INDEX IF NOT EXISTS ux_budget_event ON budget_ledger(event_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_delivery ON notifications(event_id,recipient_id,channel);
