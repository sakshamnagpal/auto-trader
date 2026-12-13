"""0004: trial registry and holdout log (issue #20, design 12.4 and 12.6)."""

from trader.data.migrations._base import Migration

SQL = """
-- One row per research backtest or hypothesis test (FR-EVAL-8). `sharpe` is the
-- per-period Sharpe ratio over `n_obs` periods, used for the deflated Sharpe ratio
-- across trials in the same `family`. `config` and `metrics` are JSON text.
CREATE TABLE research_trials (
    trial_id       VARCHAR     NOT NULL PRIMARY KEY,
    family         VARCHAR     NOT NULL,
    config_hash    VARCHAR     NOT NULL,
    config         VARCHAR     NOT NULL,
    code_commit    VARCHAR     NOT NULL,
    data_start     DATE        NOT NULL,
    data_end       DATE        NOT NULL,
    sharpe         DOUBLE,
    n_obs          BIGINT      CHECK (n_obs >= 0),
    metrics        VARCHAR     NOT NULL,
    holdout_log_id VARCHAR,
    created_at     TIMESTAMPTZ NOT NULL,
    CHECK (data_end >= data_start)
);
CREATE INDEX research_trials_family ON research_trials (family);

-- One row each time the holdout is opened (FR-EVAL-12).
CREATE TABLE holdout_log (
    log_id         VARCHAR     NOT NULL PRIMARY KEY,
    opened_at      TIMESTAMPTZ NOT NULL,
    config_hash    VARCHAR     NOT NULL,
    config         VARCHAR     NOT NULL,
    code_commit    VARCHAR     NOT NULL,
    holdout_start  DATE        NOT NULL,
    holdout_end    DATE        NOT NULL,
    reason         VARCHAR     NOT NULL
);
"""

MIGRATION = Migration(version=4, name="research", sql=SQL)
