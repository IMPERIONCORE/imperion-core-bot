-- imperion-core-bot schema v1 (PostgreSQL 14+)

CREATE TABLE IF NOT EXISTS signals (
    id              BIGSERIAL PRIMARY KEY,
    idem_key        TEXT        NOT NULL UNIQUE,
    received_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload         JSONB       NOT NULL,
    version         TEXT        NOT NULL,
    sym             TEXT        NOT NULL,
    side            TEXT        NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    tf              TEXT        NOT NULL,
    score           INTEGER     NOT NULL,
    entry           DOUBLE PRECISION NOT NULL,
    sl              DOUBLE PRECISION NOT NULL,
    tp1             DOUBLE PRECISION NOT NULL,
    tp2             DOUBLE PRECISION NOT NULL,
    tp3             DOUBLE PRECISION NOT NULL,
    data_class      TEXT        NOT NULL,
    session_tv      TEXT        NOT NULL,
    session_bot     TEXT        NOT NULL,
    status          TEXT        NOT NULL DEFAULT 'received'
                    CHECK (status IN ('received', 'rejected', 'approved', 'error')),
    reasons         TEXT[]      NOT NULL DEFAULT '{}',
    processed_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS signals_sym_received ON signals (sym, received_at DESC);
CREATE INDEX IF NOT EXISTS signals_status ON signals (status);

CREATE TABLE IF NOT EXISTS gate_decisions (
    id          BIGSERIAL PRIMARY KEY,
    signal_id   BIGINT      NOT NULL REFERENCES signals (id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    model       TEXT        NOT NULL,
    decision    TEXT        NOT NULL CHECK (decision IN ('approve', 'reject')),
    reasons     JSONB       NOT NULL,
    confidence  DOUBLE PRECISION,
    note        TEXT,
    latency_ms  INTEGER,
    stop_reason TEXT,
    fallback    BOOLEAN     NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS gate_decisions_signal ON gate_decisions (signal_id);

CREATE TABLE IF NOT EXISTS plans (
    id            BIGSERIAL PRIMARY KEY,
    signal_id     BIGINT      NOT NULL UNIQUE REFERENCES signals (id) ON DELETE CASCADE,
    sym           TEXT        NOT NULL,
    tf            TEXT        NOT NULL,
    side          SMALLINT    NOT NULL CHECK (side IN (1, -1)),
    entry         DOUBLE PRECISION NOT NULL,
    sl_initial    DOUBLE PRECISION NOT NULL,
    sl_current    DOUBLE PRECISION NOT NULL,
    risk          DOUBLE PRECISION NOT NULL CHECK (risk > 0),
    tp1           DOUBLE PRECISION NOT NULL,
    tp2           DOUBLE PRECISION NOT NULL,
    tp3           DOUBLE PRECISION NOT NULL,
    exit_model    TEXT        NOT NULL CHECK (exit_model IN ('A', 'B', 'C', 'D')),
    plan_bars     INTEGER     NOT NULL,
    opened_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_bar_t    BIGINT,
    bars_seen     INTEGER     NOT NULL DEFAULT 0,
    tp1_hit       BOOLEAN     NOT NULL DEFAULT false,
    tp2_hit       BOOLEAN     NOT NULL DEFAULT false,
    rem_qty       DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    realized_r    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    status        TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    close_reason  TEXT,
    exit_price    DOUBLE PRECISION,
    exit_r        DOUBLE PRECISION,
    closed_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS plans_open ON plans (sym, tf) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS plans_closed_at ON plans (closed_at) WHERE status = 'closed';

CREATE TABLE IF NOT EXISTS executions (
    id          BIGSERIAL PRIMARY KEY,
    plan_id     BIGINT      NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    mode        TEXT        NOT NULL CHECK (mode IN ('dry_run', 'ctrader_stub')),
    status      TEXT        NOT NULL,
    request     JSONB       NOT NULL,
    response    JSONB
);

CREATE TABLE IF NOT EXISTS feed_bars (
    sym           TEXT    NOT NULL,
    tf            TEXT    NOT NULL,
    t             BIGINT  NOT NULL,
    o             DOUBLE PRECISION NOT NULL,
    h             DOUBLE PRECISION NOT NULL,
    l             DOUBLE PRECISION NOT NULL,
    c             DOUBLE PRECISION NOT NULL,
    v             DOUBLE PRECISION NOT NULL,
    delta         DOUBLE PRECISION,
    delta_source  TEXT,
    oi            DOUBLE PRECISION,
    funding       DOUBLE PRECISION,
    received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (sym, tf, t)
);
