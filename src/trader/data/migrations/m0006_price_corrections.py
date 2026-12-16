"""0006: manual price corrections (issue #46)."""

from trader.data.migrations._base import Migration

SQL = """
-- Manual overrides of vendor data. Append-only: the latest row for a key wins.
-- target 'bar' corrects a field of prices_raw (or deletes the bar); 'split' a
-- split ratio in corporate_actions; 'dividend' a cash amount in dividends (a capital
-- return is recorded as a dividend). With vendor_error, the corrected row keeps
-- its original available_at / published_at (owner decision on #46, option a);
-- otherwise it is stamped at recorded_at.
CREATE TABLE price_corrections (
    correction_id  VARCHAR       NOT NULL PRIMARY KEY,
    ticker         VARCHAR       NOT NULL,
    date           DATE          NOT NULL,
    target         VARCHAR       NOT NULL CHECK (target IN ('bar', 'split', 'dividend')),
    field          VARCHAR,
    value          DECIMAL(18,6),
    is_delete      BOOLEAN       NOT NULL,
    reason         VARCHAR       NOT NULL,
    vendor_error   BOOLEAN       NOT NULL,
    author         VARCHAR       NOT NULL,
    recorded_at    TIMESTAMPTZ   NOT NULL
);
CREATE INDEX price_corrections_ticker ON price_corrections (ticker, date);
"""

MIGRATION = Migration(version=6, name="price_corrections", sql=SQL)
