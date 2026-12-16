# 0004. Data sources for prices, membership, announcements and news

- Status: Accepted (owner decision, 2026-12-13). News (recommendation 5) amended by ADR 0007.
- Date: 2026-12-13
- Deciders: Sak Nagpal

## Context

The owner's constraint for now is **free, with a reliable API**. The system needs these inputs:

| Need | Requirement | Hard to get for free? |
| --- | --- | --- |
| Daily OHLCV, adjusted and raw, 10+ years | FR-DATA-1, 3, 7 | No |
| Dividends and splits | FR-DATA-3 | No (franking is hard) |
| Point-in-time ASX 200 membership | FR-DATA-6 | **Yes** |
| Delisted stocks with final returns | FR-DATA-8 | **Yes** |
| Point-in-time sectors | FR-DATA-9 | Partly |
| ASX announcements with timestamps | FR-DATA-2 | No, but unofficial |
| News | FR-DATA-2 | Free but noisy |
| Benchmark total return | FR-EVAL-7 | Use an ETF proxy |

Facts below were checked on 2026-12-13 where a source is given. Others are from general knowledge and are marked "verify". Re-check prices and terms before deciding.

## Options

### Prices

| Option | Cost | Coverage | Reliability | Licence | Notes |
| --- | --- | --- | --- | --- | --- |
| Yahoo Finance via `yfinance` | Free | ASX tickers (`.AX`), long daily history, dividends, splits | Unofficial and undocumented. Rate-limit errors (HTTP 429) reported through 2026, and the library has broken after site changes | Yahoo terms; personal use only (verify) | No delisted tickers, so backtests carry survivorship bias |
| IBKR historical API via `ib_async` | Needs an ASX market data subscription on the account (cost: verify on IBKR's market data page); the paper user can share the live user's subscriptions | Current listings; daily bars | Official API with strict pacing limits; over-limit requests are rejected | IBKR data terms | Already in the stack for execution. Good as a forward daily source and a cross-check. No delisted stocks or membership history |
| EODHD free tier | Free: 20 API calls a day, 1 year of history | Delisted tickers are listed per exchange on all plans | Official API | Free tier reportedly non-commercial | Free tier is too small to backfill. The paid end-of-day tier is low-cost (verify price) and includes delisted tickers |
| Twelve Data | ASX needs a Pro or higher paid plan | Daily history back to 1982 | Official API | Commercial | Not free for ASX |
| Alpha Vantage free tier | Free, about 25 calls a day (verify) | Limited | Official API | Commercial | Too few calls for 200 tickers |
| Norgate Data | Paid subscription (verify price) | ASX including delisted stocks and historical index constituents | Desktop updater rather than a web API | Commercial | The standard paid answer for ASX survivorship-free research |

### Index membership (point-in-time ASX 200)

No free source was found.

| Option | Cost | Quality |
| --- | --- | --- |
| Current constituents only | Free | Survivorship bias. It inflates backtests, particularly for momentum |
| Rule-based proxy: top 200 by trailing 3-month median traded value, rebuilt quarterly from price data | Free | Reasonable approximation, but only as good as the price source's coverage of delisted stocks. On Yahoo it still misses delisted names |
| Rebuild from S&P quarterly rebalance announcements | Free, high effort | Error-prone; manual scraping |
| Norgate or Siblis Research | Paid | Accurate |

### Delistings

ASX publishes entities removed in the last 6 months, with date and reason. Older removals are on delisted.com.au, a website rather than an API. Final returns are not provided. Free coverage is therefore forward-looking only.

### Announcements

| Option | Cost | Notes |
| --- | --- | --- |
| Markit Digital endpoint behind asx.com.au (`asx.api.markitdigital.com/asx-research/1.0/companies/{code}/announcements`) | Free, no key | Unofficial and undocumented. One request per ticker; third-party tools report about 2 requests a second. Terms of use unclear. 200 tickers a day is light load |
| ASX ComNews or a broker feed | Paid | Official |

LLM signals are only evaluated after the model knowledge cutoff or in forward trading (FR-EVAL-4), so announcement history is less important than **starting daily collection early**.

### News

| Option | Cost | Notes |
| --- | --- | --- |
| None in v1; announcements only | Free | ASX continuous disclosure makes announcements the primary price-sensitive source |
| GDELT | Free | Global and noisy; ticker linking is hard |
| Google News RSS | Free | Unofficial; headlines only |

### Benchmark, sectors, franking

- **Benchmark:** the ASX 200 Accumulation Index is not freely available by API (verify). Proxy: an ASX 200 ETF's adjusted close (for example STW or IOZ), which includes distributions minus a small fee.
- **Sectors:** current GICS sector from Yahoo profiles or the ASX company list (verify the current download). These are current only, so point-in-time history starts from the first snapshot.
- **Franking:** not in free price APIs. It can be extracted later from dividend announcements (Appendix 3A.1). FR-DATA-3 only asks for it "where the source provides it".

## Decision

Accepted on 2026-12-13: the recommendation below.

## Recommendation

A free stack that is honest about its bias:

1. **Prices:** Yahoo via `yfinance` for the historical backfill, with a local Parquet cache, throttling and retries. IBKR as the forward daily source once the account exists, with a daily cross-check between the two. Both sit behind the `PriceSource` protocol so a paid source can replace them later.
2. **Universe:** the rule-based liquidity proxy, top 200 by traded value, documented as approximate.
3. **Delistings:** collect forward from the ASX delisted list. Accept historical survivorship bias and state it in every backtest report.
4. **Announcements:** the Markit Digital endpoint, throttled, behind the `AnnouncementSource` protocol. Start collecting as soon as M1-4 lands.
5. **News:** none in v1.
6. **Benchmark:** ETF proxy.
7. **Upgrade trigger:** if the M2 baseline research looks worth trusting, buy one paid source with delisted stocks and membership history (Norgate, or EODHD paid plus the proxy universe) before M6. *Withdrawn by ADR 0010: survivorship bias is accepted and no purchase is planned.*

## Consequences if the recommendation is accepted

These need matching requirement changes when this ADR is accepted:

- **FR-DATA-6:** satisfied only approximately. The universe is a liquidity proxy, not true ASX 200 membership.
- **FR-DATA-8:** satisfied only from the decision date forward. Historical backtests carry survivorship bias, and reports must say so.
- **FR-DATA-7:** 10+ years of prices is achievable from Yahoo, but only for stocks still listed.
- **Benchmark:** the relative drawdown halt and FR-EVAL-7 use the ETF proxy.
- **Reliability:** two unofficial sources (Yahoo and Markit). The data-quality gate (FR-DATA-5) and source fallbacks are essential, and the ops agent should alert on source failures.
- **`.env.example`:** no new keys for Yahoo or Markit. IBKR variables already exist.

## Sources

- EODHD API limits: https://eodhd.com/financial-apis/api-limits
- EODHD delisted data: https://eodhd.com/financial-academy/financial-faq/historical-stock-prices-for-delisted-companies
- Twelve Data ASX coverage: https://twelvedata.com/exchanges/XASX
- yfinance rate limiting: https://github.com/ranaroussi/yfinance/discussions/2431
- IBKR market data and pacing: https://www.interactivebrokers.com/docs/tws-api/doc/md/market-data-limitations
- ASX delisted entities: https://www.asx.com.au/listings/how-to-list/guides-rules-and-resources/delisted-entities
- ASX announcements (Markit Digital endpoint, third-party description): https://apify.com/nexgendata/asx-company-announcements.md
