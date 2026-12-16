"""0005: signal gate results (issue #21, FR-SIG-8, design 10.5)."""

from trader.data.migrations._base import Migration

SQL = """
-- One row per gate evaluation of a signal. Append-only, so the history is kept;
-- the result in force at a date is the latest row evaluated by then.
CREATE TABLE signal_gates (
    gate_id             VARCHAR     NOT NULL PRIMARY KEY,
    signal              VARCHAR     NOT NULL,
    evaluated_at        TIMESTAMPTZ NOT NULL,
    window_start        DATE        NOT NULL,
    window_end          DATE        NOT NULL,
    horizon_days        INTEGER     NOT NULL CHECK (horizon_days > 0),
    mean_ic             DOUBLE,
    ic_tstat            DOUBLE,
    n_dates             INTEGER     NOT NULL CHECK (n_dates >= 0),
    backtest_net_return DOUBLE,
    backtest_trial_id   VARCHAR,
    passed              BOOLEAN     NOT NULL,
    config_hash         VARCHAR     NOT NULL,
    CHECK (window_end >= window_start)
);
CREATE INDEX signal_gates_signal ON signal_gates (signal, evaluated_at);
"""

MIGRATION = Migration(version=5, name="signal_gates", sql=SQL)
