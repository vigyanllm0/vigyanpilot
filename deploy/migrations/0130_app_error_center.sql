-- 0130: Persistent admin error center + per-user session revocation cutoff
CREATE TABLE IF NOT EXISTS app_errors (
    id BIGSERIAL PRIMARY KEY,
    request_id VARCHAR(128) DEFAULT '',
    severity VARCHAR(20) NOT NULL DEFAULT 'ERROR',
    error_type VARCHAR(160) NOT NULL DEFAULT 'UnknownError',
    message TEXT NOT NULL DEFAULT '',
    traceback TEXT NOT NULL DEFAULT '',
    path VARCHAR(512) NOT NULL DEFAULT '',
    method VARCHAR(16) NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL DEFAULT 500,
    user_id BIGINT,
    user_email VARCHAR(320) DEFAULT '',
    ip VARCHAR(64) DEFAULT '',
    duration_ms INTEGER DEFAULT 0,
    resolved BOOLEAN NOT NULL DEFAULT FALSE,
    resolved_at TIMESTAMPTZ,
    resolved_by VARCHAR(320) DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_app_errors_created ON app_errors(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_app_errors_resolved ON app_errors(resolved);
CREATE INDEX IF NOT EXISTS idx_app_errors_type ON app_errors(error_type);
CREATE INDEX IF NOT EXISTS idx_app_errors_request_id ON app_errors(request_id);

CREATE TABLE IF NOT EXISTS slow_requests (
    id BIGSERIAL PRIMARY KEY,
    request_id VARCHAR(128) DEFAULT '',
    path VARCHAR(512) NOT NULL DEFAULT '',
    method VARCHAR(16) NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    user_email VARCHAR(320) DEFAULT '',
    ip VARCHAR(64) DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_slow_requests_created ON slow_requests(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_slow_requests_duration ON slow_requests(duration_ms DESC);

-- Force-logout cutoff: tokens issued before this epoch are rejected.
ALTER TABLE users ADD COLUMN IF NOT EXISTS tokens_valid_after DOUBLE PRECISION DEFAULT 0;
