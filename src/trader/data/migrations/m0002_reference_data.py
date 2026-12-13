"""0002: point-in-time stamps for values recorded after a row first appears (issue #17).

- `dividends.franking_recorded_at`: franking comes from announcements, usually after
  the price source has reported the dividend. Accessors hide `franking_pct` until
  this time.
- `delistings.final_return_recorded_at`: the ASX list carries no final return; it is
  recorded later when known. Accessors hide `final_return` until this time.
- `sectors.industry_group`: the GICS industry group as published by ASX; `sector` is
  the GICS sector it rolls up to.
"""

from trader.data.migrations._base import Migration

SQL = """
ALTER TABLE dividends ADD COLUMN franking_recorded_at TIMESTAMPTZ;
ALTER TABLE delistings ADD COLUMN final_return_recorded_at TIMESTAMPTZ;
ALTER TABLE sectors ADD COLUMN industry_group VARCHAR;
"""

MIGRATION = Migration(version=2, name="reference_data", sql=SQL)
