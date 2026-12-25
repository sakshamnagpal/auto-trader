"""0010: data fingerprint on research trials (issue #56, FR-EVAL-8)."""

from trader.data.migrations._base import Migration

SQL = """
-- Identifies the data a trial could read (trader.research.fingerprint). Empty on
-- trials logged before this migration, which cannot be reproduced.
ALTER TABLE research_trials ADD COLUMN data_fingerprint VARCHAR;
"""

MIGRATION = Migration(version=10, name="trial_fingerprint", sql=SQL)
