"""0008: alpha and half-window ICs on signal gates (issue #55, ADR 0011)."""

from trader.data.migrations._base import Migration

SQL = """
-- Empty on rows evaluated under the original gate; those keep their stored result.
ALTER TABLE signal_gates ADD COLUMN alpha DOUBLE;
ALTER TABLE signal_gates ADD COLUMN alpha_tstat DOUBLE;
ALTER TABLE signal_gates ADD COLUMN mean_ic_first_half DOUBLE;
ALTER TABLE signal_gates ADD COLUMN mean_ic_second_half DOUBLE;
"""

MIGRATION = Migration(version=8, name="signal_gate_alpha", sql=SQL)
