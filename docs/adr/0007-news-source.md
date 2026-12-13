# 0007. News source: Yahoo Finance headlines, collected forward

- Status: Accepted (owner decision, 2026-12-13: PR #35 merged and issue #34 approved for implementation)
- Date: 2026-12-13
- Deciders: Sak Nagpal
- Amends: ADR 0004, recommendation 5 ("News: none in v1")

## Context

FR-DATA-2 asks for announcements and news. ADR 0004 chose announcements only for v1, because ASX continuous disclosure makes announcements the primary price-sensitive source and the free news options looked noisy or hard to link to tickers. Announcement ingestion now exists (issue #10).

News still adds what announcements do not: analyst and press commentary, sector and commodity context, and coverage of events a company has not yet announced. Whether that improves signals is an empirical question. FR-EVAL-4 already requires LLM signals to be evaluated only on data after the model knowledge cutoff, so news must be **collected forward from as early as possible**. No free source below offers usable history.

Constraint unchanged from ADR 0004: free, with a reliable API.

Facts below were checked on 2026-12-13.

## Options considered

| Option | Cost | Ticker links | Depth | Notes |
| --- | --- | --- | --- | --- |
| **Yahoo Finance news via `yfinance`** (`Ticker("BHP.AX").news`) | Free, no key | Yes: each item lists `stockTickers` | Latest ~10 items per ticker, no history or paging | Already a dependency. Items carry a stable UUID, UTC `pubDate`, provider, URL, title and a short summary. Unofficial, same reliability risk as Yahoo prices. Some items are auto-generated (e.g. Simply Wall St) |
| GDELT DOC 2.0 API | Free, no key | No; match company names ourselves | Rolling 3 months | Good for market-wide themes (iron ore, RBA, China). Name matching is error-prone ("CBA", "Wesfarmers"). About 1 request per 5 seconds |
| Marketaux free tier | Free, key | Yes, ASX symbols present | 100 requests a day, 3 articles each | Too small for 200 tickers a day. Usable for spot checks |
| Finnhub free tier | Free, key | Yes | n/a | Free tier reported as US-only; ASX needs a paid plan |
| NewsAPI, Alpha Vantage free tiers | Free, key | Weak | Small daily quotas | Too small or US-focused |
| Google News RSS | Free | No | Recent | Unofficial; headlines only; no ticker links |

### Ticker linking on Yahoo

Yahoo's `stockTickers` mixes exchanges. For a BHP article the tags were `BHP` (the NYSE listing), `HG=F` (copper futures) and `RIO` (NYSE-listed Rio Tinto plc, not ASX `RIO`). Only symbols ending in `.AX` are unambiguous ASX codes.

## Decision

Accepted:

1. **Source:** Yahoo Finance news via `yfinance`, behind a `NewsSource` protocol so it can be replaced or joined by another source later.
2. **Collection:** daily, for every ticker in the universe, alongside announcements. Forward only. Like the announcements endpoint, Yahoo returns only the latest few items, so the job reports possible gaps.
3. **Ticker links:** the queried ticker, plus any other tag ending in `.AX` (suffix stripped) that is a known ASX code. Tags without `.AX` are ignored, even when they look like ASX codes.
4. **Deduplication:** by Yahoo's item UUID (`source_id = "yahoo:<uuid>"`). The same article fetched for several tickers is stored once, with the union of its ticker links.
5. **What is stored:** title, summary, provider, URL and publish time. Not the article body: this stays within publisher terms and keeps storage small. The summary needs one new nullable column on `news`.
6. **Untrusted text:** titles and summaries are untrusted (CLAUDE.md rule 8) and are wrapped as data in prompts, like announcements.
7. **Later, not now:** GDELT for market-wide themes, if the analyst evaluation shows news context helps.

## Consequences

- FR-DATA-2 is met for news, approximately: headlines and summaries, not full articles; forward from adoption only.
- A third unofficial source (with Yahoo prices and Markit announcements). Source failures must be visible to the ops agent, and a news failure should **not** stop the run: news is supplementary, unlike prices (FR-DATA-5 is about price data quality).
- The Announcements and News Analyst (FR-SIG-2) gets a second input. Its golden set and evaluation should report news and announcements separately, so the value of news can be measured and the source dropped if it adds nothing.
- Auto-generated articles will appear. The analyst should be able to see the provider; filtering by provider is a later tuning step, not part of ingestion.
- No new keys in `.env.example`.

## Sources

- yfinance news: checked live on 2026-12-13 for BHP.AX and CBA.AX (10 items each)
- GDELT DOC 2.0 API: https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
- Marketaux pricing: https://marketaux.com/pricing
- Finnhub free tier scope (third party): https://www.roic.ai/blog/finnhub-alternative-roic-ai-vs-finnhub-api
