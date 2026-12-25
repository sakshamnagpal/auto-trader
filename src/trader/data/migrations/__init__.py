"""Ordered schema migrations for the DuckDB store.

To change the schema, add a new module `mNNNN_<name>.py` exposing `MIGRATION`, and
append it to MIGRATIONS. Versions must be contiguous from 1. Never edit an applied
migration; its checksum is recorded and edits are rejected.
"""

from trader.data.migrations import (
    m0001_initial,
    m0002_reference_data,
    m0003_news_summary,
    m0004_research,
    m0005_signal_gates,
    m0006_price_corrections,
    m0007_alpha_models,
    m0008_signal_gate_alpha,
    m0009_trial_deflated_sharpe,
    m0010_trial_fingerprint,
)
from trader.data.migrations._base import Migration

MIGRATIONS: tuple[Migration, ...] = (
    m0001_initial.MIGRATION,
    m0002_reference_data.MIGRATION,
    m0003_news_summary.MIGRATION,
    m0004_research.MIGRATION,
    m0005_signal_gates.MIGRATION,
    m0006_price_corrections.MIGRATION,
    m0007_alpha_models.MIGRATION,
    m0008_signal_gate_alpha.MIGRATION,
    m0009_trial_deflated_sharpe.MIGRATION,
    m0010_trial_fingerprint.MIGRATION,
)

__all__ = ["MIGRATIONS", "Migration"]
