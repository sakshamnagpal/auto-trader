"""0007: alpha model fits and alpha scores (issue #22, FR-SIG-7, design 10.4)."""

from trader.data.migrations._base import Migration

SQL = """
-- One row per alpha model fit. `version` is derived from the fit's content, so the
-- same fit recorded twice is one row. Dicts are JSON text keyed by feature.
CREATE TABLE alpha_models (
    version       VARCHAR     NOT NULL PRIMARY KEY,
    as_of         TIMESTAMPTZ NOT NULL,
    features      VARCHAR     NOT NULL,
    weights       VARCHAR     NOT NULL,
    mean_ic       VARCHAR     NOT NULL,
    n_obs         VARCHAR     NOT NULL,
    kappa         DOUBLE      NOT NULL CHECK (kappa BETWEEN 0 AND 1),
    horizon_days  INTEGER     NOT NULL CHECK (horizon_days > 0),
    min_obs       INTEGER     NOT NULL CHECK (min_obs > 0),
    first_sample  DATE,
    last_sample   DATE,
    config_hash   VARCHAR     NOT NULL,
    recorded_at   TIMESTAMPTZ NOT NULL
);
CREATE INDEX alpha_models_as_of ON alpha_models (config_hash, as_of);

-- One row per ticker scored by a model at a decision time.
CREATE TABLE alpha_scores (
    ticker         VARCHAR     NOT NULL,
    as_of          TIMESTAMPTZ NOT NULL,
    model_version  VARCHAR     NOT NULL,
    score          DOUBLE      NOT NULL,
    contributions  VARCHAR     NOT NULL,
    signal_ids     VARCHAR     NOT NULL,
    PRIMARY KEY (ticker, as_of, model_version)
);
"""

MIGRATION = Migration(version=7, name="alpha_models", sql=SQL)
