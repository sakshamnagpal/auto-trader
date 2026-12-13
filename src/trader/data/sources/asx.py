"""ASX reference data: the delisted-entities list and the listed-companies file.

Both are free downloads from asx.com.au (ADR 0004):
- ASX_DELISTED_URL: JSON behind the "Delisted entities" page. It covers roughly the
  last six months, so delistings are collected forward from the first run.
- ASX_COMPANY_LIST_URL: CSV of every listed company with its GICS industry group.
  It is current only, so sector history starts from the first snapshot.
"""

from __future__ import annotations

import csv
import io
import json
import time
import urllib.request
from collections.abc import Callable
from datetime import date

from pydantic import Field

from config.settings import get_settings
from trader.data.sources.base import SourceError
from trader.observability.logging import get_logger
from trader.schemas.core import CalendarDate, Contract

log = get_logger(__name__)

Fetcher = Callable[[str], str]

USER_AGENT = "auto-trader/0.1 (research; daily reference data)"

# GICS industry group -> GICS sector, including names from before the 2023 revision.
GICS_SECTOR_BY_INDUSTRY_GROUP: dict[str, str] = {
    "Energy": "Energy",
    "Materials": "Materials",
    "Capital Goods": "Industrials",
    "Commercial & Professional Services": "Industrials",
    "Transportation": "Industrials",
    "Automobiles & Components": "Consumer Discretionary",
    "Consumer Durables & Apparel": "Consumer Discretionary",
    "Consumer Services": "Consumer Discretionary",
    "Consumer Discretionary Distribution & Retail": "Consumer Discretionary",
    "Retailing": "Consumer Discretionary",
    "Consumer Staples Distribution & Retail": "Consumer Staples",
    "Food & Staples Retailing": "Consumer Staples",
    "Food, Beverage & Tobacco": "Consumer Staples",
    "Household & Personal Products": "Consumer Staples",
    "Health Care Equipment & Services": "Health Care",
    "Pharmaceuticals, Biotechnology & Life Sciences": "Health Care",
    "Banks": "Financials",
    "Financial Services": "Financials",
    "Diversified Financials": "Financials",
    "Insurance": "Financials",
    "Software & Services": "Information Technology",
    "Technology Hardware & Equipment": "Information Technology",
    "Semiconductors & Semiconductor Equipment": "Information Technology",
    "Telecommunication Services": "Communication Services",
    "Media & Entertainment": "Communication Services",
    "Utilities": "Utilities",
    "Equity Real Estate Investment Trusts (REITs)": "Real Estate",
    "Real Estate Management & Development": "Real Estate",
    "Real Estate": "Real Estate",
}


class DelistingNotice(Contract):
    code: str = Field(min_length=1)
    name: str
    delisted_on: CalendarDate
    reason: str | None = None


class ListedCompany(Contract):
    code: str = Field(min_length=1)
    name: str
    industry_group: str


def http_get(url: str, *, timeout: float = 30.0, retries: int = 2) -> str:
    """GET `url` as text, retrying with a short backoff. Raises SourceError."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body: bytes = response.read()
                return body.decode("utf-8-sig")
        except OSError as exc:
            if attempt == retries:
                raise SourceError(f"GET {url} failed after {retries + 1} attempts") from exc
            log.warning("http_retry", url=url, attempt=attempt + 1, error=str(exc))
            time.sleep(2.0 * 2**attempt)
    raise AssertionError("unreachable")  # pragma: no cover


def parse_delisted(text: str) -> list[DelistingNotice]:
    """Parse the delisted-companies JSON (a list of objects with `code`, `name_full`,
    `reason_delisted`, `delisting_date` as YYYY-MM-DD)."""
    try:
        items = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SourceError("delisted list is not valid JSON") from exc
    if not isinstance(items, list):
        raise SourceError("delisted list is not a JSON array")
    notices: list[DelistingNotice] = []
    for item in items:
        try:
            notices.append(
                DelistingNotice(
                    code=str(item["code"]).strip().upper(),
                    name=str(item.get("name_full") or "").strip(),
                    delisted_on=date.fromisoformat(str(item["delisting_date"])[:10]),
                    reason=(str(item.get("reason_delisted") or "").strip() or None),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceError(f"unexpected delisted entry: {item!r}") from exc
    return notices


def parse_company_list(text: str) -> list[ListedCompany]:
    """Parse ASXListedCompanies.csv. The file starts with a title line and a blank
    line before the header `Company name,ASX code,GICS industry group`."""
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.startswith("Company name,"))
    except StopIteration as exc:
        raise SourceError("company list has no 'Company name' header") from exc
    reader = csv.DictReader(io.StringIO("\n".join(lines[start:])))
    companies: list[ListedCompany] = []
    for row in reader:
        code = (row.get("ASX code") or "").strip().upper()
        if not code:
            continue
        companies.append(
            ListedCompany(
                code=code,
                name=(row.get("Company name") or "").strip(),
                industry_group=(row.get("GICS industry group") or "").strip(),
            )
        )
    if not companies:
        raise SourceError("company list has no rows")
    return companies


class AsxReferenceSource:
    """Fetches the two ASX files. `fetch_text` is injectable for tests."""

    name = "asx"

    def __init__(self, fetch_text: Fetcher | None = None) -> None:
        self._fetch = fetch_text or http_get

    def delistings(self) -> list[DelistingNotice]:
        return parse_delisted(self._fetch(get_settings().asx_delisted_url))

    def listed_companies(self) -> list[ListedCompany]:
        return parse_company_list(self._fetch(get_settings().asx_company_list_url))
