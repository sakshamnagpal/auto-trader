"""0009: deflated Sharpe on trials, and one family for gate trials (issue #57)."""

from trader.data.migrations._base import Migration

SQL = """
-- The deflated Sharpe ratio needs every trial of the family, so it is filled in
-- after the trial is logged, with the number of trials it was measured against.
ALTER TABLE research_trials ADD COLUMN deflated_sharpe DOUBLE;
ALTER TABLE research_trials ADD COLUMN n_trials BIGINT;
-- Gate backtests used one family per signal, which hid them from each other. The
-- signal stays in the trial config.
UPDATE research_trials SET family = 'signal_gate' WHERE starts_with(family, 'gate:');
"""

MIGRATION = Migration(version=9, name="trial_deflated_sharpe", sql=SQL)
