"""0003: `news.summary` for the short summary Yahoo provides (issue #34, ADR 0007)."""

from trader.data.migrations._base import Migration

SQL = """
ALTER TABLE news ADD COLUMN summary VARCHAR;
"""

MIGRATION = Migration(version=3, name="news_summary", sql=SQL)
