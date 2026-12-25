"""Write the invented market used by the nightly baseline check (issue #15).

    uv run python backtest/nightly/make_dataset.py

No real prices, companies or dates of real events are used. The output is committed,
and the nightly check reads the files, not this script, so a new numpy version cannot
change the data. Run it again only to change the dataset on purpose, then update the
expected metrics with `uv run trader-baseline-nightly --update`.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

HERE = Path(__file__).parent
FIRST, LAST = date(2021, 1, 4), date(2023, 12, 29)
SECTORS = ("Materials", "Banks", "Energy", "Software & Services", "Utilities")
SPLIT = {"ticker": "S03", "ex_date": "2022-11-14", "ratio": "4"}
DELISTED = {"ticker": "S07", "delisted_on": "2023-03-15", "final_return": "0.05"}


def main() -> None:
    rng = np.random.default_rng(15)
    days = [FIRST + timedelta(days=i) for i in range((LAST - FIRST).days + 1)]
    days = [d for d in days if d.weekday() < 5]
    market = rng.normal(0.0003, 0.008, len(days))
    rows, dividends = [], []
    tickers = ["STW", *(f"S{i:02d}" for i in range(30))]
    for j, ticker in enumerate(tickers):
        if ticker == "STW":
            returns, start, volume = market, 60.0, 500_000
        else:
            vol = rng.uniform(0.006, 0.022)
            # calmer stocks drift up a little more, so the signals have something to find
            drift = rng.normal(0.0003, 0.0006) + (0.014 - vol) * 0.03
            returns = rng.uniform(0.5, 1.4) * market + rng.normal(drift, vol, len(days))
            start, volume = float(rng.uniform(3, 40)), int(rng.integers(300_000, 3_000_000))
        closes = start * np.cumprod(1 + returns)
        for i, d in enumerate(days):
            if ticker == DELISTED["ticker"] and d.isoformat() >= DELISTED["delisted_on"]:
                break
            scale = (
                float(SPLIT["ratio"])
                if ticker == SPLIT["ticker"] and d.isoformat() >= SPLIT["ex_date"]
                else 1.0
            )
            close = closes[i] / scale
            open_ = (closes[i - 1] if i else closes[i]) / scale * (1 + rng.normal(0, 0.003))
            high = max(open_, close) * (1 + abs(rng.normal(0, 0.004)))
            low = min(open_, close) * (1 - abs(rng.normal(0, 0.004)))
            traded = int(volume * scale * rng.uniform(0.6, 1.5) // 100 * 100)
            rows.append(
                (ticker, d, *(round(float(v), 3) for v in (open_, high, low, close)), traded)
            )
            if j % 3 == 1 and d.month in (3, 9) and days[i - 1].month != d.month:
                amount = round(float(close) * 0.018, 3)
                dividends.append(
                    {"ticker": ticker, "ex_date": d.isoformat(), "amount": str(amount)}
                )
    frame = pd.DataFrame(rows, columns=["ticker", "date", "open", "high", "low", "close", "volume"])
    out = HERE / "prices.parquet"
    conn = duckdb.connect()
    conn.register("frame", frame)
    conn.execute(
        "COPY (SELECT ticker, CAST(date AS DATE) AS date, "
        + ", ".join(f"CAST({c} AS DECIMAL(9,3)) AS {c}" for c in ("open", "high", "low", "close"))
        + f", volume FROM frame ORDER BY ticker, date) TO '{out}' "
        + "(FORMAT parquet, COMPRESSION zstd)"
    )
    events = {
        "splits": [SPLIT],
        "dividends": dividends,
        "delistings": [DELISTED],
        "sectors": {t: SECTORS[i % len(SECTORS)] for i, t in enumerate(tickers[1:])},
    }
    (HERE / "events.json").write_text(json.dumps(events, indent=1) + "\n")
    print(f"{len(rows)} rows, {out.stat().st_size / 1024:.0f} KB")


if __name__ == "__main__":
    main()
