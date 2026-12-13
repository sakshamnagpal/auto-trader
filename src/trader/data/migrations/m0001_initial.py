"""0001: market data tables and run/audit tables (issue #7, design section 8).

Conventions:
- Prices, cash and P&L are DECIMAL(18,6). Signal maths values are DOUBLE.
- Timestamps are TIMESTAMPTZ, stored in UTC. Dates are ASX trading dates.
- Every market-data table carries the timestamp point-in-time accessors filter on:
  `available_at` for prices, `published_at` for events (FR-DATA-4).
- `index_membership.method` is 'proxy' for the liquidity-proxy universe (ADR 0004)
  or 'official' for a paid membership source.

Tables for the A1/A2 contracts (features, alpha scores, learning loop, drawdown state)
are added by later migrations alongside the issues that define those contracts.
"""

from trader.data.migrations._base import Migration

SQL = """
-- ---------------------------------------------------------------- market data

CREATE TABLE prices_raw (
    ticker        VARCHAR       NOT NULL,
    date          DATE          NOT NULL,
    open          DECIMAL(18,6) NOT NULL CHECK (open > 0),
    high          DECIMAL(18,6) NOT NULL CHECK (high > 0),
    low           DECIMAL(18,6) NOT NULL CHECK (low > 0),
    close         DECIMAL(18,6) NOT NULL CHECK (close > 0),
    volume        BIGINT        NOT NULL CHECK (volume >= 0),
    source        VARCHAR       NOT NULL,
    available_at  TIMESTAMPTZ   NOT NULL,
    ingested_at   TIMESTAMPTZ   NOT NULL,
    PRIMARY KEY (ticker, date),
    CHECK (high >= low)
);

CREATE TABLE prices_adj (
    ticker        VARCHAR       NOT NULL,
    date          DATE          NOT NULL,
    open          DECIMAL(18,6) NOT NULL CHECK (open > 0),
    high          DECIMAL(18,6) NOT NULL CHECK (high > 0),
    low           DECIMAL(18,6) NOT NULL CHECK (low > 0),
    close         DECIMAL(18,6) NOT NULL CHECK (close > 0),
    volume        BIGINT        NOT NULL CHECK (volume >= 0),
    adj_factor    DOUBLE        NOT NULL CHECK (adj_factor > 0),
    available_at  TIMESTAMPTZ   NOT NULL,
    computed_at   TIMESTAMPTZ   NOT NULL,
    PRIMARY KEY (ticker, date),
    CHECK (high >= low)
);

CREATE TABLE corporate_actions (
    ticker        VARCHAR       NOT NULL,
    ex_date       DATE          NOT NULL,
    action_type   VARCHAR       NOT NULL,
    ratio         DECIMAL(18,6) NOT NULL CHECK (ratio > 0),
    source        VARCHAR       NOT NULL,
    published_at  TIMESTAMPTZ   NOT NULL,
    ingested_at   TIMESTAMPTZ   NOT NULL,
    PRIMARY KEY (ticker, ex_date, action_type)
);

CREATE TABLE dividends (
    ticker        VARCHAR       NOT NULL,
    ex_date       DATE          NOT NULL,
    pay_date      DATE,
    amount        DECIMAL(18,6) NOT NULL CHECK (amount >= 0),
    currency      VARCHAR       NOT NULL,
    franking_pct  DECIMAL(5,4)  CHECK (franking_pct BETWEEN 0 AND 1),
    source        VARCHAR       NOT NULL,
    published_at  TIMESTAMPTZ   NOT NULL,
    ingested_at   TIMESTAMPTZ   NOT NULL,
    PRIMARY KEY (ticker, ex_date)
);

CREATE TABLE delistings (
    ticker        VARCHAR       NOT NULL,
    delisted_on   DATE          NOT NULL,
    reason        VARCHAR,
    final_return  DECIMAL(18,6),
    source        VARCHAR       NOT NULL,
    published_at  TIMESTAMPTZ   NOT NULL,
    ingested_at   TIMESTAMPTZ   NOT NULL,
    PRIMARY KEY (ticker, delisted_on)
);

CREATE TABLE sectors (
    ticker          VARCHAR     NOT NULL,
    sector          VARCHAR     NOT NULL,
    effective_from  DATE        NOT NULL,
    effective_to    DATE,
    source          VARCHAR     NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (ticker, effective_from),
    CHECK (effective_to IS NULL OR effective_to >= effective_from)
);

CREATE TABLE index_membership (
    index_code      VARCHAR     NOT NULL,
    ticker          VARCHAR     NOT NULL,
    effective_from  DATE        NOT NULL,
    effective_to    DATE,
    method          VARCHAR     NOT NULL CHECK (method IN ('proxy', 'official')),
    computed_at     TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (index_code, ticker, effective_from),
    CHECK (effective_to IS NULL OR effective_to >= effective_from)
);

CREATE TABLE announcements (
    source_id         VARCHAR     NOT NULL PRIMARY KEY,
    ticker            VARCHAR     NOT NULL,
    published_at      TIMESTAMPTZ NOT NULL,
    title             VARCHAR     NOT NULL,
    url               VARCHAR,
    document_type     VARCHAR,
    market_sensitive  BOOLEAN     NOT NULL,
    body_text         VARCHAR,
    ingested_at       TIMESTAMPTZ NOT NULL
);

CREATE TABLE news (
    source_id     VARCHAR     NOT NULL PRIMARY KEY,
    published_at  TIMESTAMPTZ NOT NULL,
    title         VARCHAR     NOT NULL,
    url           VARCHAR,
    publisher     VARCHAR,
    tickers       VARCHAR[]   NOT NULL,
    ingested_at   TIMESTAMPTZ NOT NULL
);

-- ---------------------------------------------------------------- runs and audit trail

CREATE TABLE runs (
    run_id          VARCHAR       NOT NULL PRIMARY KEY,
    as_of           TIMESTAMPTZ   NOT NULL,
    mode            VARCHAR       NOT NULL CHECK (mode IN ('paper', 'live')),
    approval_mode   BOOLEAN       NOT NULL,
    quality_passed  BOOLEAN,
    cost_aud        DECIMAL(18,6) NOT NULL CHECK (cost_aud >= 0),
    aborted_reason  VARCHAR,
    started_at      TIMESTAMPTZ   NOT NULL,
    finished_at     TIMESTAMPTZ
);

CREATE TABLE llm_calls (
    call_id         VARCHAR       NOT NULL PRIMARY KEY,
    run_id          VARCHAR,
    node            VARCHAR       NOT NULL,
    model_id        VARCHAR       NOT NULL,
    prompt_version  VARCHAR       NOT NULL,
    input_hash      VARCHAR       NOT NULL,
    input_tokens    BIGINT        NOT NULL CHECK (input_tokens >= 0),
    output_tokens   BIGINT        NOT NULL CHECK (output_tokens >= 0),
    cost_aud        DECIMAL(18,6) NOT NULL CHECK (cost_aud >= 0),
    cache_hit       BOOLEAN       NOT NULL,
    created_at      TIMESTAMPTZ   NOT NULL
);

-- QuantSignal, EventSignal and FundamentalSignal share one table; kind says which
-- columns apply.
CREATE TABLE signals (
    signal_id    VARCHAR     NOT NULL PRIMARY KEY,
    run_id       VARCHAR,
    kind         VARCHAR     NOT NULL CHECK (kind IN ('quant', 'event', 'fundamental')),
    ticker       VARCHAR     NOT NULL,
    as_of        TIMESTAMPTZ NOT NULL,
    source_ids   VARCHAR[],
    model_id     VARCHAR,
    name         VARCHAR,
    value        DOUBLE,
    sentiment    DOUBLE      CHECK (sentiment BETWEEN -1 AND 1),
    materiality  VARCHAR     CHECK (materiality IN ('low', 'medium', 'high')),
    category     VARCHAR,
    summary      VARCHAR,
    stance       VARCHAR     CHECK (stance IN ('positive', 'neutral', 'negative')),
    thesis       VARCHAR
);

CREATE TABLE proposals (
    run_id       VARCHAR       NOT NULL,
    proposal_id  VARCHAR       NOT NULL,
    ticker       VARCHAR       NOT NULL,
    side         VARCHAR       NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity     BIGINT        NOT NULL CHECK (quantity > 0),
    order_type   VARCHAR       NOT NULL CHECK (order_type = 'LIMIT'),
    limit_price  DECIMAL(18,6) NOT NULL CHECK (limit_price > 0),
    confidence   DOUBLE        CHECK (confidence BETWEEN 0 AND 1),
    rationale    VARCHAR       NOT NULL,
    signal_ids   VARCHAR[]     NOT NULL,
    PRIMARY KEY (run_id, proposal_id)
);

CREATE TABLE reviews (
    run_id       VARCHAR NOT NULL,
    proposal_id  VARCHAR NOT NULL,
    vetoed       BOOLEAN NOT NULL,
    reason       VARCHAR NOT NULL,
    PRIMARY KEY (run_id, proposal_id)
);

-- reason_code is not constrained here: the RiskReasonCode enum lives in
-- trader.schemas and grows (for example RELATIVE_DRAWDOWN_HALT in M3).
CREATE TABLE verdicts (
    verdict_id   VARCHAR NOT NULL PRIMARY KEY,
    run_id       VARCHAR NOT NULL,
    proposal_id  VARCHAR NOT NULL,
    approved     BOOLEAN NOT NULL,
    reason_code  VARCHAR NOT NULL,
    detail       VARCHAR NOT NULL
);

CREATE TABLE orders (
    client_order_id  VARCHAR       NOT NULL PRIMARY KEY,
    verdict_id       VARCHAR       NOT NULL,
    ticker           VARCHAR       NOT NULL,
    side             VARCHAR       NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity         BIGINT        NOT NULL CHECK (quantity > 0),
    limit_price      DECIMAL(18,6) NOT NULL CHECK (limit_price > 0),
    status           VARCHAR       NOT NULL,
    updated_at       TIMESTAMPTZ   NOT NULL
);

-- No natural key: the Fill contract has no broker execution id yet, and two partial
-- fills can share a timestamp. The execution issue should add one.
CREATE TABLE fills (
    client_order_id  VARCHAR       NOT NULL,
    quantity         BIGINT        NOT NULL CHECK (quantity > 0),
    price            DECIMAL(18,6) NOT NULL CHECK (price > 0),
    fees             DECIMAL(18,6) NOT NULL CHECK (fees >= 0),
    filled_at        TIMESTAMPTZ   NOT NULL
);
CREATE INDEX fills_client_order_id ON fills (client_order_id);

CREATE TABLE snapshots (
    as_of        TIMESTAMPTZ   NOT NULL PRIMARY KEY,
    run_id       VARCHAR,
    cash         DECIMAL(18,6) NOT NULL,
    positions    STRUCT(
                     ticker   VARCHAR,
                     quantity BIGINT,
                     avg_cost DECIMAL(18,6),
                     sector   VARCHAR
                 )[]           NOT NULL,
    equity       DECIMAL(18,6) NOT NULL,
    peak_equity  DECIMAL(18,6) NOT NULL,
    daily_pnl    DECIMAL(18,6) NOT NULL
);
"""

MIGRATION = Migration(version=1, name="initial", sql=SQL)
