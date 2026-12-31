-- 0128: trial-based usage gating counters
--
-- One row per (identity, tool): a lifetime count of free trial runs.
-- Identities are "user:<email>" for signed-in users or "anon:<fingerprint>".
-- Entitled plans (trial/pro/lab/enterprise) and admins bypass the counters.

CREATE TABLE IF NOT EXISTS tool_trials (
    identity TEXT NOT NULL,
    tool TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    last_used_at DOUBLE PRECISION,
    created_at DOUBLE PRECISION DEFAULT (EXTRACT(EPOCH FROM now())),
    PRIMARY KEY (identity, tool)
);
