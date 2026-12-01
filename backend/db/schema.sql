-- Minimal idempotent PostgreSQL 18 schema for Hybrid Storage (Lab 3).
-- Exactly 9 application tables (7 core + 2 OPT-5), no ORM, no extra tables.
--
-- Scope & Ethereum type conventions:
-- - Deployment isolation uses (chain_id, deployment_id, <contract_address>) so
--   both multi-chain deployments and local Hardhat resets that reuse chain_id=31337
--   and deterministic contract addresses remain strictly isolated without destructive resets.
-- - Ethereum uint256 identifiers (chain_id, image_id, audit_id) use NUMERIC(78, 0)
--   with explicit [1, 2^256 - 1] bounds to prevent silent 64-bit overflow.
-- - Ethereum uint64 values (tx_nonce, block_number) use NUMERIC(20, 0) with [0, 2^64 - 1].
-- - SHA-256 hashes use canonical lowercase 64-hex TEXT (32 bytes, unambiguous).
-- - Ethereum addresses use lowercase 0x + 40-hex TEXT; tx hashes use lowercase 0x + 64-hex TEXT.
-- - All timestamps use TIMESTAMPTZ with explicit UTC semantics.
-- - Floating-point finiteness explicitly rejects 'NaN', 'Infinity', and '-Infinity'
--   (note: in PostgreSQL, 'NaN' = 'NaN' is TRUE, so explicit inequality against 'NaN' is required).

-- 1. Auth Nonces (wallet sign-in replay protection)
CREATE TABLE IF NOT EXISTS auth_nonces (
    nonce TEXT PRIMARY KEY
        CHECK (length(nonce) BETWEEN 16 AND 128),
    wallet_address TEXT NOT NULL
        CHECK (wallet_address ~ '^0x[0-9a-f]{40}$'),
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL DEFAULT 'default'
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ NULL,
    CONSTRAINT chk_auth_nonces_expiry CHECK (expires_at > created_at),
    CONSTRAINT chk_auth_nonces_used_after_created CHECK (used_at IS NULL OR used_at >= created_at)
);

CREATE INDEX IF NOT EXISTS idx_auth_nonces_wallet_scope_expires
    ON auth_nonces (wallet_address, chain_id, deployment_id, expires_at DESC);

-- 2. Pending Uploads (non-custodial prepare -> wallet tx -> confirm with crash recovery)
CREATE TABLE IF NOT EXISTS pending_uploads (
    upload_id TEXT PRIMARY KEY
        CHECK (length(btrim(upload_id)) BETWEEN 8 AND 128),
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    registry_address TEXT NOT NULL
        CHECK (registry_address ~ '^0x[0-9a-f]{40}$'),
    owner_address TEXT NOT NULL
        CHECK (owner_address ~ '^0x[0-9a-f]{40}$'),
    title TEXT NOT NULL
        CHECK (length(btrim(title)) BETWEEN 1 AND 256),
    mime_type TEXT NOT NULL
        CHECK (mime_type IN ('image/jpeg', 'image/png', 'image/webp')),
    size_bytes BIGINT NOT NULL
        CHECK (size_bytes > 0),
    encrypted_size_bytes BIGINT NOT NULL
        CHECK (encrypted_size_bytes > 0),
    cid TEXT NOT NULL
        CHECK (length(btrim(cid)) BETWEEN 1 AND 128),
    original_hash TEXT NOT NULL
        CHECK (original_hash ~ '^[0-9a-f]{64}$'),
    cold_path TEXT NOT NULL
        CHECK (length(btrim(cold_path)) BETWEEN 1 AND 512),
    staging_key_path TEXT NOT NULL
        CHECK (length(btrim(staging_key_path)) BETWEEN 1 AND 512),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'confirming', 'confirmed', 'expired', 'cancelled')),
    confirmed_image_id NUMERIC(78, 0) NULL
        CHECK (
            confirmed_image_id IS NULL
            OR (
                confirmed_image_id >= 1
                AND confirmed_image_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
            )
        ),
    confirmed_tx_hash TEXT NULL
        CHECK (confirmed_tx_hash IS NULL OR confirmed_tx_hash ~ '^0x[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    confirmed_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_pending_uploads_expiry CHECK (expires_at > created_at),
    CONSTRAINT chk_pending_uploads_confirm_fields CHECK (
        (
            status IN ('confirming', 'confirmed')
            AND confirmed_image_id IS NOT NULL
            AND confirmed_tx_hash IS NOT NULL
        )
        OR (
            status NOT IN ('confirming', 'confirmed')
            AND confirmed_image_id IS NULL
            AND confirmed_tx_hash IS NULL
        )
    ),
    CONSTRAINT chk_pending_uploads_confirmed_at CHECK (
        (status = 'confirmed' AND confirmed_at IS NOT NULL)
        OR (status <> 'confirmed' AND confirmed_at IS NULL)
    ),
    CONSTRAINT uq_pending_uploads_scope_tx
        UNIQUE (chain_id, deployment_id, registry_address, confirmed_tx_hash),
    CONSTRAINT uq_pending_uploads_scope_image
        UNIQUE (chain_id, deployment_id, registry_address, confirmed_image_id)
);

CREATE INDEX IF NOT EXISTS idx_pending_uploads_scope_status_expires
    ON pending_uploads (chain_id, deployment_id, registry_address, status, expires_at);

CREATE INDEX IF NOT EXISTS idx_pending_uploads_scope_owner
    ON pending_uploads (chain_id, deployment_id, registry_address, owner_address, created_at DESC);

-- 3. Images (off-chain catalog metadata scoped per deployment)
CREATE TABLE IF NOT EXISTS images (
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    registry_address TEXT NOT NULL
        CHECK (registry_address ~ '^0x[0-9a-f]{40}$'),
    image_id NUMERIC(78, 0) NOT NULL
        CHECK (
            image_id >= 1
            AND image_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    owner_address TEXT NOT NULL
        CHECK (owner_address ~ '^0x[0-9a-f]{40}$'),
    title TEXT NOT NULL
        CHECK (length(btrim(title)) BETWEEN 1 AND 256),
    mime_type TEXT NOT NULL
        CHECK (mime_type IN ('image/jpeg', 'image/png', 'image/webp')),
    size_bytes BIGINT NOT NULL
        CHECK (size_bytes > 0),
    encrypted_size_bytes BIGINT NOT NULL
        CHECK (encrypted_size_bytes > 0),
    cid TEXT NOT NULL
        CHECK (length(btrim(cid)) BETWEEN 1 AND 128),
    original_hash TEXT NOT NULL
        CHECK (original_hash ~ '^[0-9a-f]{64}$'),
    cold_path TEXT NOT NULL
        CHECK (length(btrim(cold_path)) BETWEEN 1 AND 512),
    dataset_image_id INTEGER NULL
        CHECK (dataset_image_id IS NULL OR (dataset_image_id BETWEEN 1 AND 1000)),
    registered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (chain_id, deployment_id, registry_address, image_id),
    CONSTRAINT uq_images_scope_dataset
        UNIQUE (chain_id, deployment_id, registry_address, image_id, dataset_image_id)
);

CREATE INDEX IF NOT EXISTS idx_images_scope_owner
    ON images (chain_id, deployment_id, registry_address, owner_address, registered_at DESC);

CREATE INDEX IF NOT EXISTS idx_images_scope_dataset_id
    ON images (chain_id, deployment_id, registry_address, dataset_image_id)
    WHERE dataset_image_id IS NOT NULL;

-- 4. Access Log (runtime download & prefetch telemetry; live ML demand source)
CREATE TABLE IF NOT EXISTS access_log (
    request_id BIGSERIAL PRIMARY KEY,
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    registry_address TEXT NOT NULL
        CHECK (registry_address ~ '^0x[0-9a-f]{40}$'),
    image_id NUMERIC(78, 0) NOT NULL
        CHECK (
            image_id >= 1
            AND image_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    timestamp TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    requester_address TEXT NULL
        CHECK (requester_address IS NULL OR requester_address ~ '^0x[0-9a-f]{40}$'),
    request_type TEXT NOT NULL
        CHECK (request_type IN ('user', 'prefetch')),
    status TEXT NOT NULL
        CHECK (status IN ('success', 'denied', 'error')),
    source TEXT NOT NULL
        CHECK (source IN ('ram_cache', 'ipfs', 'cold_storage', 'none')),
    duration_ms INTEGER NOT NULL
        CHECK (duration_ms >= 0),
    bytes_served BIGINT NOT NULL
        CHECK (bytes_served >= 0),
    CONSTRAINT chk_access_log_status_source CHECK (
        (status = 'success' AND source <> 'none')
        OR (status = 'denied' AND source = 'none' AND bytes_served = 0)
        OR (status = 'error' AND bytes_served = 0)
    ),
    CONSTRAINT fk_access_log_image
        FOREIGN KEY (chain_id, deployment_id, registry_address, image_id)
        REFERENCES images (chain_id, deployment_id, registry_address, image_id)
        ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_access_log_ml_demand
    ON access_log (chain_id, deployment_id, registry_address, image_id, timestamp)
    WHERE request_type = 'user' AND status = 'success';

CREATE INDEX IF NOT EXISTS idx_access_log_scope_time
    ON access_log (chain_id, deployment_id, registry_address, timestamp DESC);

-- 5. ML Forecasts (persisted DemandForecaster outputs + SHAP explanations)
CREATE TABLE IF NOT EXISTS ml_forecasts (
    forecast_id BIGSERIAL PRIMARY KEY,
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    registry_address TEXT NOT NULL
        CHECK (registry_address ~ '^0x[0-9a-f]{40}$'),
    image_id NUMERIC(78, 0) NOT NULL
        CHECK (
            image_id >= 1
            AND image_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    model_sha256 TEXT NOT NULL
        CHECK (model_sha256 ~ '^[0-9a-f]{64}$'),
    forecast_date DATE NOT NULL,
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL,
    mode TEXT NOT NULL
        CHECK (mode IN ('live_runtime', 'synthetic_demo')),
    feature_source TEXT NOT NULL
        CHECK (feature_source IN ('live_runtime', 'live_runtime_cold_start', 'synthetic_demo_dataset')),
    dataset_image_id INTEGER NULL
        CHECK (dataset_image_id IS NULL OR (dataset_image_id BETWEEN 1 AND 1000)),
    features_json JSONB NOT NULL,
    raw_prediction DOUBLE PRECISION NOT NULL,
    predicted_count DOUBLE PRECISION NOT NULL,
    interval_low DOUBLE PRECISION NOT NULL,
    interval_high DOUBLE PRECISION NOT NULL,
    nominal_coverage DOUBLE PRECISION NOT NULL DEFAULT 0.80,
    clipped_to_zero BOOLEAN NOT NULL DEFAULT FALSE,
    shap_values_json JSONB NOT NULL,
    base_value DOUBLE PRECISION NOT NULL,
    should_cache BOOLEAN NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_ml_forecasts_raw_finite CHECK (
        raw_prediction <> 'NaN'::double precision
        AND raw_prediction <> 'Infinity'::double precision
        AND raw_prediction <> '-Infinity'::double precision
    ),
    CONSTRAINT chk_ml_forecasts_pred_finite CHECK (
        predicted_count <> 'NaN'::double precision
        AND predicted_count <> 'Infinity'::double precision
        AND predicted_count <> '-Infinity'::double precision
        AND predicted_count >= 0.0
    ),
    CONSTRAINT chk_ml_forecasts_interval_finite CHECK (
        interval_low <> 'NaN'::double precision
        AND interval_low <> 'Infinity'::double precision
        AND interval_low <> '-Infinity'::double precision
        AND interval_high <> 'NaN'::double precision
        AND interval_high <> 'Infinity'::double precision
        AND interval_high <> '-Infinity'::double precision
        AND interval_low >= 0.0
        AND interval_high >= interval_low
    ),
    CONSTRAINT chk_ml_forecasts_interval_contains_pred CHECK (
        interval_low <= predicted_count AND predicted_count <= interval_high
    ),
    CONSTRAINT chk_ml_forecasts_coverage_finite CHECK (
        nominal_coverage <> 'NaN'::double precision
        AND nominal_coverage > 0.0
        AND nominal_coverage < 1.0
    ),
    CONSTRAINT chk_ml_forecasts_base_finite CHECK (
        base_value <> 'NaN'::double precision
        AND base_value <> 'Infinity'::double precision
        AND base_value <> '-Infinity'::double precision
    ),
    CONSTRAINT chk_ml_forecasts_period CHECK (period_start < period_end),
    CONSTRAINT chk_ml_forecasts_period_utc_day CHECK (
        period_start = (forecast_date::timestamp AT TIME ZONE 'UTC')
        AND period_end = ((forecast_date + 1)::timestamp AT TIME ZONE 'UTC')
    ),
    CONSTRAINT chk_ml_forecasts_features_valid CHECK (
        jsonb_typeof(features_json) = 'object'
        AND features_json ?& ARRAY['lag1', 'lag2', 'lag7', 'mean7', 'weekday']
        AND jsonb_typeof(features_json -> 'lag1') = 'number'
        AND jsonb_typeof(features_json -> 'lag2') = 'number'
        AND jsonb_typeof(features_json -> 'lag7') = 'number'
        AND jsonb_typeof(features_json -> 'mean7') = 'number'
        AND jsonb_typeof(features_json -> 'weekday') = 'number'
        AND (features_json ->> 'lag1')::numeric >= 0
        AND (features_json ->> 'lag2')::numeric >= 0
        AND (features_json ->> 'lag7')::numeric >= 0
        AND (features_json ->> 'mean7')::numeric >= 0
        AND (features_json ->> 'weekday')::numeric >= 0
        AND (features_json ->> 'weekday')::numeric <= 6
    ),
    CONSTRAINT chk_ml_forecasts_shap_array CHECK (
        jsonb_typeof(shap_values_json) = 'array'
        AND jsonb_array_length(shap_values_json) = 5
    ),
    CONSTRAINT chk_ml_forecasts_mode_source CHECK (
        (
            mode = 'synthetic_demo'
            AND feature_source = 'synthetic_demo_dataset'
            AND dataset_image_id IS NOT NULL
        )
        OR (
            mode = 'live_runtime'
            AND feature_source IN ('live_runtime', 'live_runtime_cold_start')
            AND dataset_image_id IS NULL
        )
    ),
    CONSTRAINT chk_ml_forecasts_clipping CHECK (
        (clipped_to_zero = TRUE AND raw_prediction < 0.0 AND predicted_count = 0.0)
        OR (clipped_to_zero = FALSE AND raw_prediction >= 0.0 AND predicted_count = raw_prediction)
    ),
    CONSTRAINT fk_ml_forecasts_image
        FOREIGN KEY (chain_id, deployment_id, registry_address, image_id)
        REFERENCES images (chain_id, deployment_id, registry_address, image_id)
        ON DELETE RESTRICT,
    CONSTRAINT fk_ml_forecasts_dataset_match
        FOREIGN KEY (chain_id, deployment_id, registry_address, image_id, dataset_image_id)
        REFERENCES images (chain_id, deployment_id, registry_address, image_id, dataset_image_id)
        ON DELETE RESTRICT,
    CONSTRAINT uq_ml_forecasts_scope_ref
        UNIQUE (forecast_id, chain_id, deployment_id, image_id, model_sha256)
);

CREATE INDEX IF NOT EXISTS idx_ml_forecasts_scope_image_mode_date
    ON ml_forecasts (chain_id, deployment_id, registry_address, image_id, mode, forecast_date DESC, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_ml_forecasts_scope_mode_date
    ON ml_forecasts (chain_id, deployment_id, registry_address, mode, forecast_date DESC, created_at DESC);

-- 6. Cache Plans (prefetch plan decisions, budgets in bytes, mode isolation, LRU fallback)
CREATE TABLE IF NOT EXISTS cache_plans (
    plan_id BIGSERIAL PRIMARY KEY,
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    registry_address TEXT NOT NULL
        CHECK (registry_address ~ '^0x[0-9a-f]{40}$'),
    mode TEXT NOT NULL DEFAULT 'live_runtime',
    model_sha256 TEXT NULL
        CHECK (model_sha256 IS NULL OR model_sha256 ~ '^[0-9a-f]{64}$'),
    forecast_date DATE NOT NULL,
    capacity_bytes BIGINT NOT NULL
        CHECK (capacity_bytes > 0),
    prefetch_budget_bytes BIGINT NOT NULL
        CHECK (prefetch_budget_bytes >= 0 AND prefetch_budget_bytes <= capacity_bytes),
    status TEXT NOT NULL
        CHECK (status IN ('planned', 'executing', 'completed', 'fallback_lru', 'failed')),
    fallback_mode BOOLEAN NOT NULL DEFAULT FALSE,
    fallback_reason TEXT NULL,
    items_json JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(items_json) = 'array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_cache_plans_mode CHECK (mode IN ('live_runtime', 'synthetic_demo')),
    CONSTRAINT chk_cache_plans_fallback CHECK (
        (fallback_mode = TRUE AND fallback_reason IS NOT NULL AND length(btrim(fallback_reason)) > 0)
        OR (fallback_mode = FALSE AND fallback_reason IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_cache_plans_scope_date
    ON cache_plans (chain_id, deployment_id, registry_address, forecast_date DESC, created_at DESC);

-- 7. Oracle Jobs (request-driven reliable publication queue without external brokers)
CREATE TABLE IF NOT EXISTS oracle_jobs (
    job_id BIGSERIAL PRIMARY KEY,
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    audit_registry_address TEXT NOT NULL
        CHECK (audit_registry_address ~ '^0x[0-9a-f]{40}$'),
    idempotency_key TEXT NOT NULL UNIQUE
        CHECK (idempotency_key ~ '^[0-9a-f]{64}$'),
    forecast_id BIGINT NOT NULL,
    image_id NUMERIC(78, 0) NOT NULL
        CHECK (
            image_id >= 1
            AND image_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    model_sha256 TEXT NOT NULL
        CHECK (model_sha256 ~ '^[0-9a-f]{64}$'),
    input_data_hash TEXT NOT NULL
        CHECK (input_data_hash ~ '^[0-9a-f]{64}$'),
    report_hash TEXT NULL
        CHECK (report_hash IS NULL OR report_hash ~ '^[0-9a-f]{64}$'),
    input_path TEXT NULL
        CHECK (input_path IS NULL OR length(btrim(input_path)) BETWEEN 1 AND 512),
    report_path TEXT NULL
        CHECK (report_path IS NULL OR length(btrim(report_path)) BETWEEN 1 AND 512),
    report_uri TEXT NULL
        CHECK (report_uri IS NULL OR length(btrim(report_uri)) BETWEEN 1 AND 256),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'prepared', 'submitted', 'confirmed', 'failed_permanent', 'blocked_paused')),
    attempts INTEGER NOT NULL DEFAULT 0
        CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5
        CHECK (max_attempts >= 1),
    tx_hash TEXT NULL
        CHECK (tx_hash IS NULL OR tx_hash ~ '^0x[0-9a-f]{64}$'),
    tx_nonce NUMERIC(20, 0) NULL
        CHECK (tx_nonce IS NULL OR (tx_nonce >= 0 AND tx_nonce <= 18446744073709551615)),
    signed_raw_tx_hex TEXT NULL
        CHECK (signed_raw_tx_hex IS NULL OR signed_raw_tx_hex ~ '^0x[0-9a-f]+$'),
    audit_id NUMERIC(78, 0) NULL
        CHECK (
            audit_id IS NULL
            OR (
                audit_id >= 1
                AND audit_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
            )
        ),
    last_error TEXT NULL,
    claimed_by TEXT NULL
        CHECK (claimed_by IS NULL OR length(btrim(claimed_by)) BETWEEN 1 AND 128),
    lease_token TEXT NULL
        CHECK (lease_token IS NULL OR length(btrim(lease_token)) BETWEEN 16 AND 128),
    claimed_at TIMESTAMPTZ NULL,
    next_retry_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_oracle_jobs_attempts CHECK (attempts <= max_attempts),
    CONSTRAINT chk_oracle_jobs_prepared_fields CHECK (
        status NOT IN ('prepared', 'submitted', 'confirmed')
        OR (
            report_hash IS NOT NULL
            AND input_path IS NOT NULL
            AND report_path IS NOT NULL
            AND report_uri IS NOT NULL
        )
    ),
    CONSTRAINT chk_oracle_jobs_submitted_tx CHECK (
        status <> 'submitted' OR tx_hash IS NOT NULL
    ),
    CONSTRAINT chk_oracle_jobs_signed_tx_consistency CHECK (
        signed_raw_tx_hex IS NULL OR (tx_hash IS NOT NULL AND tx_nonce IS NOT NULL)
    ),
    CONSTRAINT chk_oracle_jobs_lease_consistency CHECK (
        (claimed_by IS NULL AND lease_token IS NULL AND claimed_at IS NULL)
        OR (claimed_by IS NOT NULL AND lease_token IS NOT NULL AND claimed_at IS NOT NULL)
    ),
    CONSTRAINT chk_oracle_jobs_confirmed_fields CHECK (
        status <> 'confirmed' OR (audit_id IS NOT NULL AND tx_hash IS NOT NULL)
    ),
    CONSTRAINT fk_oracle_jobs_forecast_scope
        FOREIGN KEY (forecast_id, chain_id, deployment_id, image_id, model_sha256)
        REFERENCES ml_forecasts (forecast_id, chain_id, deployment_id, image_id, model_sha256)
        ON DELETE RESTRICT,
    CONSTRAINT uq_oracle_jobs_scope_report_hash
        UNIQUE (chain_id, deployment_id, audit_registry_address, report_hash)
);

CREATE INDEX IF NOT EXISTS idx_oracle_jobs_claimable
    ON oracle_jobs (chain_id, deployment_id, audit_registry_address, status, created_at, job_id)
    WHERE status IN ('pending', 'prepared', 'submitted');

CREATE INDEX IF NOT EXISTS idx_oracle_jobs_scope_forecast
    ON oracle_jobs (chain_id, deployment_id, audit_registry_address, forecast_id);

-- 8. Notifications (OPT-5 contract event feed deduplicated per scope & recipient)
CREATE TABLE IF NOT EXISTS notifications (
    notification_id BIGSERIAL PRIMARY KEY,
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    contract_address TEXT NOT NULL
        CHECK (contract_address ~ '^0x[0-9a-f]{40}$'),
    recipient_address TEXT NOT NULL
        CHECK (recipient_address ~ '^0x[0-9a-f]{40}$'),
    event_name TEXT NOT NULL
        CHECK (length(btrim(event_name)) BETWEEN 1 AND 64),
    contract_name TEXT NOT NULL
        CHECK (contract_name IN ('ImageRegistry', 'AccessPayment', 'CacheAuditRegistry')),
    image_id NUMERIC(78, 0) NULL
        CHECK (
            image_id IS NULL
            OR (
                image_id >= 1
                AND image_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
            )
        ),
    audit_id NUMERIC(78, 0) NULL
        CHECK (
            audit_id IS NULL
            OR (
                audit_id >= 1
                AND audit_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
            )
        ),
    tx_hash TEXT NOT NULL
        CHECK (tx_hash ~ '^0x[0-9a-f]{64}$'),
    block_number NUMERIC(20, 0) NOT NULL
        CHECK (block_number >= 0 AND block_number <= 18446744073709551615),
    log_index BIGINT NOT NULL
        CHECK (log_index >= 0),
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(payload_json) = 'object'),
    is_read BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_notifications_event_recipient
        UNIQUE (chain_id, deployment_id, contract_address, tx_hash, log_index, recipient_address)
);

CREATE INDEX IF NOT EXISTS idx_notifications_recipient_feed
    ON notifications (chain_id, deployment_id, recipient_address, is_read, created_at DESC, notification_id DESC);

CREATE INDEX IF NOT EXISTS idx_notifications_contract_block
    ON notifications (chain_id, deployment_id, contract_address, block_number DESC);

-- 9. Chain Sync State (OPT-5 Event Indexer block checkpoint per contract & deployment)
CREATE TABLE IF NOT EXISTS chain_sync_state (
    chain_id NUMERIC(78, 0) NOT NULL
        CHECK (
            chain_id >= 1
            AND chain_id <= 115792089237316195423570985008687907853269984665640564039457584007913129639935
        ),
    deployment_id TEXT NOT NULL
        CHECK (length(btrim(deployment_id)) BETWEEN 1 AND 128),
    contract_address TEXT NOT NULL
        CHECK (contract_address ~ '^0x[0-9a-f]{40}$'),
    last_synced_block NUMERIC(20, 0) NOT NULL
        CHECK (last_synced_block >= 0 AND last_synced_block <= 18446744073709551615),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (chain_id, deployment_id, contract_address)
);

-- =============================================================================
-- Idempotent in-place schema reconciliation for existing PostgreSQL 18 databases
-- (applies hardened columns, constraints, and indexes without dropping tables).
-- =============================================================================
DO $$
DECLARE
    con_rec RECORD;
BEGIN
    -- 1) Add new columns introduced during LAB3-06R hardening if missing.
    ALTER TABLE cache_plans
        ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'live_runtime';

    ALTER TABLE oracle_jobs
        ADD COLUMN IF NOT EXISTS lease_token TEXT NULL;

    -- Backfill any active legacy leases without lease_token before adding consistency CHECK.
    UPDATE oracle_jobs
    SET lease_token = md5(job_id::text || ':' || COALESCE(claimed_by, '') || ':' || COALESCE(claimed_at::text, ''))
    WHERE claimed_by IS NOT NULL AND lease_token IS NULL;

    -- 2) Ensure cache_plans mode constraint.
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'cache_plans'::regclass AND conname = 'chk_cache_plans_mode'
    ) THEN
        ALTER TABLE cache_plans
            ADD CONSTRAINT chk_cache_plans_mode CHECK (mode IN ('live_runtime', 'synthetic_demo'));
    END IF;

    -- 3) Ensure images composite unique key for synthetic_demo dataset_image_id FK.
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'images'::regclass AND conname = 'uq_images_scope_dataset'
    ) THEN
        ALTER TABLE images
            ADD CONSTRAINT uq_images_scope_dataset
            UNIQUE (chain_id, deployment_id, registry_address, image_id, dataset_image_id);
    END IF;

    -- 4) Drop legacy weak NaN/clipping/features/shap constraints on ml_forecasts if present.
    FOR con_rec IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'ml_forecasts'::regclass
          AND contype = 'c'
          AND (
              pg_get_constraintdef(oid) LIKE '%raw_prediction = raw_prediction%'
              OR pg_get_constraintdef(oid) LIKE '%predicted_count = predicted_count%'
              OR pg_get_constraintdef(oid) LIKE '%interval_low = interval_low%'
              OR pg_get_constraintdef(oid) LIKE '%interval_high = interval_high%'
              OR pg_get_constraintdef(oid) LIKE '%base_value = base_value%'
              OR conname IN ('ml_forecasts_features_json_check', 'ml_forecasts_shap_values_json_check', 'ml_forecasts_nominal_coverage_check')
          )
    LOOP
        EXECUTE format('ALTER TABLE ml_forecasts DROP CONSTRAINT IF EXISTS %I', con_rec.conname);
    END LOOP;

    -- Reconcile chk_ml_forecasts_clipping if it lacks predicted_count = raw_prediction.
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'ml_forecasts'::regclass
          AND conname = 'chk_ml_forecasts_clipping'
          AND pg_get_constraintdef(oid) NOT LIKE '%predicted_count = raw_prediction%'
    ) THEN
        ALTER TABLE ml_forecasts DROP CONSTRAINT chk_ml_forecasts_clipping;
    END IF;

    -- Add hardened ml_forecasts CHECK constraints if missing.
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_raw_finite'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_raw_finite CHECK (
            raw_prediction <> 'NaN'::double precision
            AND raw_prediction <> 'Infinity'::double precision
            AND raw_prediction <> '-Infinity'::double precision
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_pred_finite'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_pred_finite CHECK (
            predicted_count <> 'NaN'::double precision
            AND predicted_count <> 'Infinity'::double precision
            AND predicted_count <> '-Infinity'::double precision
            AND predicted_count >= 0.0
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_interval_finite'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_interval_finite CHECK (
            interval_low <> 'NaN'::double precision
            AND interval_low <> 'Infinity'::double precision
            AND interval_low <> '-Infinity'::double precision
            AND interval_high <> 'NaN'::double precision
            AND interval_high <> 'Infinity'::double precision
            AND interval_high <> '-Infinity'::double precision
            AND interval_low >= 0.0
            AND interval_high >= interval_low
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_interval_contains_pred'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_interval_contains_pred CHECK (
            interval_low <= predicted_count AND predicted_count <= interval_high
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_coverage_finite'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_coverage_finite CHECK (
            nominal_coverage <> 'NaN'::double precision
            AND nominal_coverage > 0.0
            AND nominal_coverage < 1.0
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_base_finite'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_base_finite CHECK (
            base_value <> 'NaN'::double precision
            AND base_value <> 'Infinity'::double precision
            AND base_value <> '-Infinity'::double precision
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_period_utc_day'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_period_utc_day CHECK (
            period_start = (forecast_date::timestamp AT TIME ZONE 'UTC')
            AND period_end = ((forecast_date + 1)::timestamp AT TIME ZONE 'UTC')
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_features_valid'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_features_valid CHECK (
            jsonb_typeof(features_json) = 'object'
            AND features_json ?& ARRAY['lag1', 'lag2', 'lag7', 'mean7', 'weekday']
            AND jsonb_typeof(features_json -> 'lag1') = 'number'
            AND jsonb_typeof(features_json -> 'lag2') = 'number'
            AND jsonb_typeof(features_json -> 'lag7') = 'number'
            AND jsonb_typeof(features_json -> 'mean7') = 'number'
            AND jsonb_typeof(features_json -> 'weekday') = 'number'
            AND (features_json ->> 'lag1')::numeric >= 0
            AND (features_json ->> 'lag2')::numeric >= 0
            AND (features_json ->> 'lag7')::numeric >= 0
            AND (features_json ->> 'mean7')::numeric >= 0
            AND (features_json ->> 'weekday')::numeric >= 0
            AND (features_json ->> 'weekday')::numeric <= 6
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_shap_array'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_shap_array CHECK (
            jsonb_typeof(shap_values_json) = 'array'
            AND jsonb_array_length(shap_values_json) = 5
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'chk_ml_forecasts_clipping'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT chk_ml_forecasts_clipping CHECK (
            (clipped_to_zero = TRUE AND raw_prediction < 0.0 AND predicted_count = 0.0)
            OR (clipped_to_zero = FALSE AND raw_prediction >= 0.0 AND predicted_count = raw_prediction)
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'ml_forecasts'::regclass AND conname = 'fk_ml_forecasts_dataset_match'
    ) THEN
        ALTER TABLE ml_forecasts ADD CONSTRAINT fk_ml_forecasts_dataset_match
            FOREIGN KEY (chain_id, deployment_id, registry_address, image_id, dataset_image_id)
            REFERENCES images (chain_id, deployment_id, registry_address, image_id, dataset_image_id)
            ON DELETE RESTRICT;
    END IF;

    -- 5) Upgrade uq_ml_forecasts_scope_ref + fk_oracle_jobs_forecast_scope to include model_sha256.
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'ml_forecasts'::regclass
          AND conname = 'uq_ml_forecasts_scope_ref'
          AND pg_get_constraintdef(oid) NOT LIKE '%model_sha256%'
    ) THEN
        ALTER TABLE oracle_jobs DROP CONSTRAINT IF EXISTS fk_oracle_jobs_forecast_scope;
        ALTER TABLE ml_forecasts DROP CONSTRAINT uq_ml_forecasts_scope_ref;
        ALTER TABLE ml_forecasts ADD CONSTRAINT uq_ml_forecasts_scope_ref
            UNIQUE (forecast_id, chain_id, deployment_id, image_id, model_sha256);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'oracle_jobs'::regclass AND conname = 'fk_oracle_jobs_forecast_scope'
    ) THEN
        ALTER TABLE oracle_jobs ADD CONSTRAINT fk_oracle_jobs_forecast_scope
            FOREIGN KEY (forecast_id, chain_id, deployment_id, image_id, model_sha256)
            REFERENCES ml_forecasts (forecast_id, chain_id, deployment_id, image_id, model_sha256)
            ON DELETE RESTRICT;
    END IF;

    -- 6) Ensure hardened oracle_jobs lease and signed-tx consistency constraints.
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'oracle_jobs'::regclass AND conname = 'chk_oracle_jobs_lease_token_len'
    ) THEN
        ALTER TABLE oracle_jobs ADD CONSTRAINT chk_oracle_jobs_lease_token_len
            CHECK (lease_token IS NULL OR length(btrim(lease_token)) BETWEEN 16 AND 128);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'oracle_jobs'::regclass AND conname = 'chk_oracle_jobs_lease_consistency'
    ) THEN
        ALTER TABLE oracle_jobs ADD CONSTRAINT chk_oracle_jobs_lease_consistency CHECK (
            (claimed_by IS NULL AND lease_token IS NULL AND claimed_at IS NULL)
            OR (claimed_by IS NOT NULL AND lease_token IS NOT NULL AND claimed_at IS NOT NULL)
        );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'oracle_jobs'::regclass AND conname = 'chk_oracle_jobs_signed_tx_consistency'
    ) THEN
        ALTER TABLE oracle_jobs ADD CONSTRAINT chk_oracle_jobs_signed_tx_consistency CHECK (
            signed_raw_tx_hex IS NULL OR (tx_hash IS NOT NULL AND tx_nonce IS NOT NULL)
        );
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS idx_cache_plans_scope_mode_date
    ON cache_plans (chain_id, deployment_id, registry_address, mode, forecast_date DESC, created_at DESC);
