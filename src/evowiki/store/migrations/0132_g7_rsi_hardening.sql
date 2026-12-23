CREATE TABLE IF NOT EXISTS harness_failed_mutation (
    mutation_id   TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL,
    scope         TEXT NOT NULL,
    summary       TEXT NOT NULL,
    failed_stage  TEXT NOT NULL CHECK (failed_stage IN ('L0_static', 'L1_probe', 'L2_canary', 'user_rejected')),
    why           TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    expires_at    TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_harness_failed_mutation_user_scope
    ON harness_failed_mutation (user_id, scope, created_at DESC);

CREATE INDEX IF NOT EXISTS ix_harness_failed_mutation_expires
    ON harness_failed_mutation (expires_at);

CREATE TABLE IF NOT EXISTS rsi_inbox_pref (
    user_id          TEXT PRIMARY KEY,
    muted_classes    JSONB NOT NULL DEFAULT '[]'::jsonb,
    last_notified_at TIMESTAMPTZ,
    cooldown_days    INTEGER NOT NULL DEFAULT 7 CHECK (cooldown_days >= 1),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rsi_weak_signal (
    signal_id      TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    failure_class  TEXT NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('interrupted_generation', 'skipped_section', 'immediate_rewrite', 'other_implicit')),
    session_id     TEXT NOT NULL,
    local_day      DATE NOT NULL,
    summary        TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_rsi_weak_signal_user_class_day
    ON rsi_weak_signal (user_id, failure_class, local_day DESC);
