"""Core contracts shared across the system.

Every object that crosses a module boundary is defined here. Agents emit these,
the risk engine consumes them, and RunState carries them through the graph.
Change this file first, then the nodes that use it (ADR 0002).
"""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def _require_tz(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return value


AwareDatetime = Annotated[datetime, AfterValidator(_require_tz)]
Ticker = Annotated[str, Field(min_length=1, max_length=12, pattern=r"^[A-Z0-9.]+$")]
# Alias so a field can be named `date` without shadowing the type.
CalendarDate = date


class Contract(BaseModel):
    """Base for all contracts: immutable, strict about unknown fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------- market data


class PriceBar(Contract):
    """One daily bar, raw or adjusted. `available_at` is when the bar became known."""

    ticker: Ticker
    date: CalendarDate
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    volume: int = Field(ge=0)
    available_at: AwareDatetime


class Announcement(Contract):
    """A company announcement. `body_text` is untrusted text (CLAUDE.md rule 8)."""

    source_id: str = Field(min_length=1)
    ticker: Ticker
    published_at: AwareDatetime
    title: str
    url: str | None = None
    document_type: str | None = None
    market_sensitive: bool
    body_text: str | None = None


class NewsItem(Contract):
    """A news article linked to one or more ASX tickers. Title and summary are
    untrusted text (CLAUDE.md rule 8). The article body is not stored (ADR 0007)."""

    source_id: str = Field(min_length=1)
    published_at: AwareDatetime
    title: str
    summary: str | None = None
    url: str | None = None
    publisher: str | None = None
    tickers: tuple[Ticker, ...] = Field(min_length=1)


class Universe(Contract):
    """The tradable universe in force at `as_of`, ranked by median traded value.

    `effective_from` is the rebalance date the membership was formed for.
    `method` is 'proxy' for the liquidity proxy (ADR 0004).
    """

    as_of: AwareDatetime
    effective_from: date
    method: Literal["proxy", "official"]
    tickers: tuple[Ticker, ...]


class Dividend(Contract):
    """A cash dividend. `franking_pct` is None until franking is known at `as_of`."""

    ticker: Ticker
    ex_date: CalendarDate
    pay_date: CalendarDate | None = None
    amount: Decimal = Field(ge=0)
    currency: str
    franking_pct: Decimal | None = Field(default=None, ge=0, le=1)
    published_at: AwareDatetime


class SplitEvent(Contract):
    """A share split or consolidation effective on `ex_date`. `ratio` is new shares
    per old share (4 for a 4-for-1 split, 0.5 for a 1-for-2 consolidation)."""

    ticker: Ticker
    ex_date: CalendarDate
    ratio: Decimal = Field(gt=0)
    published_at: AwareDatetime


class CorrectionTarget(StrEnum):
    BAR = "bar"
    SPLIT = "split"
    DIVIDEND = "dividend"


_CORRECTION_FIELDS: dict[str, frozenset[str]] = {
    "bar": frozenset({"open", "high", "low", "close", "volume"}),
    "split": frozenset({"ratio"}),
    "dividend": frozenset({"amount"}),
}


class PriceCorrection(Contract):
    """A manual override of vendor price data (issue #46). Either `is_delete`, or a
    `field` of the target with its corrected `value`. With `vendor_error`, the
    corrected row keeps its original availability; otherwise it becomes known at
    `recorded_at`."""

    correction_id: str
    ticker: Ticker
    date: CalendarDate
    target: CorrectionTarget
    field: str | None = None
    value: Decimal | None = Field(default=None, ge=0)
    is_delete: bool = False
    reason: str = Field(min_length=10)
    vendor_error: bool = True
    author: str = Field(min_length=1)
    recorded_at: AwareDatetime

    @model_validator(mode="after")
    def _shape(self) -> PriceCorrection:
        if self.is_delete:
            if self.field is not None or self.value is not None:
                raise ValueError("a delete takes no field or value")
            return self
        if self.field not in _CORRECTION_FIELDS[self.target.value]:
            raise ValueError(f"field must be one of {sorted(_CORRECTION_FIELDS[self.target])}")
        if self.value is None:
            raise ValueError("a correction needs a value")
        if self.field != "volume" and self.value <= 0:
            raise ValueError(f"{self.field} must be positive")
        if self.field == "volume" and self.value != self.value.to_integral_value():
            raise ValueError("volume must be a whole number")
        return self


class Delisting(Contract):
    """A removal from the ASX official list. `final_return` is None unless recorded
    by `as_of`."""

    ticker: Ticker
    delisted_on: CalendarDate
    reason: str | None = None
    final_return: Decimal | None = None
    published_at: AwareDatetime


class SectorClassification(Contract):
    """The sector that applied to a ticker on a date. `sector` is the GICS sector;
    `industry_group` the GICS industry group it came from, where known.
    `backfilled` marks a classification filled from a later snapshot (ADR 0008)."""

    ticker: Ticker
    sector: str
    industry_group: str | None = None
    effective_from: CalendarDate
    source: str
    backfilled: bool = False


class ResearchTrial(Contract):
    """One logged research backtest or hypothesis test (FR-EVAL-8). The deflated
    Sharpe ratio is filled in after logging, measured against the `n_trials` distinct
    configurations of its family at that time."""

    trial_id: str
    family: str = Field(min_length=1)
    config_hash: str
    config: dict[str, Any]
    code_commit: str
    data_start: CalendarDate
    data_end: CalendarDate
    sharpe: float | None = None
    n_obs: int | None = Field(default=None, ge=0)
    metrics: dict[str, Any]
    holdout_log_id: str | None = None
    created_at: AwareDatetime
    deflated_sharpe: float | None = None
    n_trials: int | None = Field(default=None, ge=1)
    data_fingerprint: str | None = None  # None: logged before issue #56


class SignalGate(Contract):
    """One signal gate evaluation (FR-SIG-8, design 10.5, ADR 0011). `passed` needs a
    rank IC t-statistic of at least the threshold at `horizon_days`, a positive mean
    IC in each half of the sample dates, and a positive net return and annualised
    alpha in the signal's standalone backtest. Rows evaluated before ADR 0011 have
    no alpha or half-window ICs and keep their original result."""

    gate_id: str
    signal: str = Field(min_length=1)
    evaluated_at: AwareDatetime
    window_start: CalendarDate
    window_end: CalendarDate
    horizon_days: int = Field(gt=0)
    mean_ic: float | None = None
    ic_tstat: float | None = None
    n_dates: int = Field(ge=0)
    backtest_net_return: float | None = None
    backtest_trial_id: str | None = None
    passed: bool
    config_hash: str
    alpha: float | None = None  # annualised, after costs
    alpha_tstat: float | None = None
    mean_ic_first_half: float | None = None
    mean_ic_second_half: float | None = None


class HoldoutOpening(Contract):
    """One opening of the holdout (FR-EVAL-12)."""

    log_id: str
    opened_at: AwareDatetime
    config_hash: str
    config: dict[str, Any]
    code_commit: str
    holdout_start: CalendarDate
    holdout_end: CalendarDate
    reason: str = Field(min_length=1)


class QualityCheck(Contract):
    """One data-quality check. `tickers` lists the offenders, if the check is per ticker."""

    name: str
    passed: bool
    detail: str = ""
    tickers: tuple[Ticker, ...] = ()


class QualityReport(Contract):
    """Result of the data-quality gate (FR-DATA-5). Any failed check stops the run."""

    as_of: AwareDatetime
    checks: tuple[QualityCheck, ...]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def failures(self) -> tuple[QualityCheck, ...]:
        return tuple(c for c in self.checks if not c.passed)


# ---------------------------------------------------------------- signals


class Materiality(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class QuantSignal(Contract):
    """A deterministic signal value. `source_ids` identify the data version and the
    `as_of` used (FR-SIG-4)."""

    signal_id: str
    ticker: Ticker
    as_of: AwareDatetime
    name: str
    value: float
    source_ids: tuple[str, ...] = Field(min_length=1)


class EventSignal(Contract):
    signal_id: str
    ticker: Ticker
    as_of: AwareDatetime
    source_ids: tuple[str, ...] = Field(min_length=1)
    sentiment: float = Field(ge=-1.0, le=1.0)
    materiality: Materiality
    category: str
    summary: str = Field(max_length=400)
    model_id: str


class FundamentalSignal(Contract):
    """Output of the Fundamentals Analyst. `source_ids` cite the documents used
    (FR-SIG-4)."""

    signal_id: str
    ticker: Ticker
    as_of: AwareDatetime
    stance: Literal["positive", "neutral", "negative"]
    thesis: str = Field(max_length=1200)
    model_id: str
    source_ids: tuple[str, ...] = Field(min_length=1)


class AlphaScore(Contract):
    """One ticker's alpha at `as_of` (design 10.4, FR-SIG-7). `contributions` maps
    each feature to its weighted z-score `w_f * z_i,f`, so they sum to `score`.
    `model_version` is the `alpha_models` fit used."""

    ticker: Ticker
    as_of: AwareDatetime
    score: float
    contributions: dict[str, float]
    signal_ids: tuple[str, ...] = Field(min_length=1)
    model_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _contributions_sum_to_score(self) -> AlphaScore:
        total = math.fsum(self.contributions.values())
        if not math.isclose(total, self.score, rel_tol=1e-9, abs_tol=1e-12):
            raise ValueError(f"contributions sum to {total}, not score {self.score}")
        return self


class AlphaModelFit(Contract):
    """One fit of the alpha model at `as_of` (design 10.4, issue #22).

    `features` are the signals considered. A feature's `mean_ic` is its mean rank IC
    at `horizon_days` over `n_obs` monthly observations whose return windows ended
    before `as_of` (the embargo); it is None with fewer than `min_obs`, and then the
    feature gets weight 0. Weights are IC-weighted, shrunk toward equal by `kappa`,
    and 0 for a non-positive IC, so they sum to 1, or to 0 when no feature has a
    positive IC. `version` identifies the fit and goes on every `AlphaScore`.
    """

    version: str = Field(min_length=1)
    as_of: AwareDatetime
    features: tuple[str, ...] = Field(min_length=1)
    weights: dict[str, float]
    mean_ic: dict[str, float | None]
    n_obs: dict[str, int]
    kappa: float = Field(ge=0, le=1)
    horizon_days: int = Field(gt=0)
    min_obs: int = Field(gt=0)
    first_sample: CalendarDate | None = None
    last_sample: CalendarDate | None = None
    config_hash: str

    @model_validator(mode="after")
    def _consistent(self) -> AlphaModelFit:
        keys = set(self.features)
        if len(keys) != len(self.features):
            raise ValueError("features must be unique")
        if set(self.weights) != keys or set(self.mean_ic) != keys or set(self.n_obs) != keys:
            raise ValueError("weights, mean_ic and n_obs must cover exactly the features")
        if any(w < 0 for w in self.weights.values()) or any(n < 0 for n in self.n_obs.values()):
            raise ValueError("weights and n_obs must be non-negative")
        total = math.fsum(self.weights.values())
        if not (math.isclose(total, 1.0, rel_tol=1e-9) or total == 0):
            raise ValueError(f"weights sum to {total}, not 1 or 0")
        return self

    def active(self) -> tuple[str, ...]:
        """Features with a positive weight."""
        return tuple(f for f in self.features if self.weights[f] > 0)


# ---------------------------------------------------------------- decisions


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderProposal(Contract):
    """A candidate order from the Portfolio Constructor, possibly scaled by the
    PM-decision step. Never executable on its own: it must pass the risk engine.
    `confidence` is optional and never used for sizing (FR-DEC-9). `target_weight`
    is the constructor's target weight for the ticker, as a fraction of equity."""

    proposal_id: str
    ticker: Ticker
    side: Side
    quantity: int = Field(gt=0)
    order_type: Literal["LIMIT"] = "LIMIT"
    limit_price: Decimal = Field(gt=0)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    rationale: str = Field(min_length=20, max_length=2000)
    signal_ids: tuple[str, ...] = Field(min_length=1)
    target_weight: Decimal | None = Field(default=None, ge=0, le=1)


class PMDecision(Contract):
    """The Portfolio Manager's verdict on one candidate buy (FR-DEC-1). It can only
    keep, reduce or drop: the final quantity is `floor(quantity * scale)`, and
    `drop` means scale 0 (design section 6)."""

    proposal_id: str = Field(min_length=1)
    action: Literal["keep", "reduce", "drop"]
    scale: Decimal = Field(ge=0, le=1)
    rationale: str = Field(min_length=1, max_length=2000)
    signal_ids: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _drop_means_zero(self) -> PMDecision:
        if self.action == "drop" and self.scale != 0:
            raise ValueError("drop implies scale 0")
        return self


class TargetWeight(Contract):
    """One ticker's target weight, as a fraction of equity (design section 11)."""

    ticker: Ticker
    weight: Decimal = Field(ge=0, le=1)
    alpha_score: float
    vol_forecast: float = Field(gt=0)


class TargetPortfolio(Contract):
    """The constructor's target at `as_of` (design section 11, FR-DEC-5 and 6).
    `gross_exposure` is the sum of the weights and never exceeds 1. `forecast_vol`
    is the annualised forecast volatility of the scaled weights."""

    as_of: AwareDatetime
    weights: tuple[TargetWeight, ...]
    gross_exposure: Decimal = Field(ge=0, le=1)
    vol_target: float = Field(gt=0)
    forecast_vol: float = Field(ge=0)
    rebalance_kind: Literal["scheduled", "event"]
    constructor_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> TargetPortfolio:
        tickers = [w.ticker for w in self.weights]
        if len(set(tickers)) != len(tickers):
            raise ValueError("weights must have unique tickers")
        total = sum((w.weight for w in self.weights), Decimal(0))
        if total != self.gross_exposure:
            raise ValueError(f"weights sum to {total}, not gross_exposure {self.gross_exposure}")
        return self


class TickerMarket(Contract):
    """Per-ticker market data in a `MarketContext`. `adv_20d` is in shares."""

    last_close: Decimal = Field(gt=0)
    adv_20d: Decimal = Field(ge=0)
    sector: str | None = None


class MarketContext(Contract):
    """Market data at `as_of` for sizing, costs and risk checks (design section 3)."""

    as_of: AwareDatetime
    tickers: dict[Ticker, TickerMarket]

    def get(self, ticker: str) -> TickerMarket:
        try:
            return self.tickers[ticker]
        except KeyError:
            raise KeyError(f"no market context for {ticker}") from None


class CovarianceEstimate(Contract):
    """Annualised return covariance for portfolio construction (design 11.1, issue
    #19). `matrix[i][j]` pairs `tickers[i]` and `tickers[j]`. Tickers in `fallback`
    had too little history for Ledoit-Wolf and use their EWMA volatility with
    `average_correlation`; `excluded` had too little for any estimate."""

    as_of: AwareDatetime
    tickers: tuple[Ticker, ...]
    matrix: tuple[tuple[float, ...], ...]
    vols: tuple[float, ...]
    shrinkage: float | None = Field(default=None, ge=0, le=1)
    average_correlation: float = Field(ge=-1, le=1)
    fallback: tuple[Ticker, ...] = ()
    excluded: tuple[Ticker, ...] = ()
    window_days: int = Field(gt=0)
    repaired: bool = False

    @model_validator(mode="after")
    def _square_and_symmetric(self) -> CovarianceEstimate:
        n = len(self.tickers)
        if len(set(self.tickers)) != n:
            raise ValueError("tickers must be unique")
        if len(self.vols) != n or len(self.matrix) != n or any(len(r) != n for r in self.matrix):
            raise ValueError("matrix and vols must match tickers")
        for i in range(n):
            for j in range(i):
                a, b = self.matrix[i][j], self.matrix[j][i]
                if abs(a - b) > 1e-12 * max(1.0, abs(a), abs(b)):
                    raise ValueError("matrix must be symmetric")
        return self

    def index(self, ticker: str) -> int:
        try:
            return self.tickers.index(ticker)
        except ValueError:
            raise KeyError(f"no covariance for {ticker}") from None

    def cov(self, a: str, b: str) -> float:
        return self.matrix[self.index(a)][self.index(b)]

    def portfolio_vol(self, weights: dict[str, Decimal] | dict[str, float]) -> float:
        """Annualised volatility sqrt(w' Sigma w) of `weights` (fractions of equity).
        Raises KeyError for a ticker with no estimate."""
        items = [(self.index(t), float(w)) for t, w in weights.items() if w != 0]
        var = sum(wi * wj * self.matrix[i][j] for i, wi in items for j, wj in items)
        return float(max(var, 0.0) ** 0.5)


class CostBreakdown(Contract):
    """Estimated trading cost of one order in A$ (design section 5, issue #13)."""

    notional: Decimal
    brokerage: Decimal
    spread: Decimal
    impact: Decimal
    total: Decimal
    half_spread_bps: Decimal
    impact_bps: Decimal
    participation: Decimal


class Review(Contract):
    """Output of the Risk Reviewer. It can veto; it cannot approve or modify."""

    proposal_id: str
    vetoed: bool
    reason: str


class RiskReasonCode(StrEnum):
    APPROVED = "APPROVED"
    KILL_SWITCH = "KILL_SWITCH"
    DRAWDOWN_HALT = "DRAWDOWN_HALT"
    DAILY_LOSS_HALT = "DAILY_LOSS_HALT"
    RESTRICTED = "RESTRICTED"
    NOT_IN_UNIVERSE = "NOT_IN_UNIVERSE"
    MAX_ORDERS = "MAX_ORDERS"
    PRICE_DEVIATION = "PRICE_DEVIATION"
    INSUFFICIENT_CASH = "INSUFFICIENT_CASH"
    MAX_POSITION = "MAX_POSITION"
    MAX_SECTOR = "MAX_SECTOR"
    MAX_POSITIONS = "MAX_POSITIONS"
    LIQUIDITY = "LIQUIDITY"
    SHORT_NOT_ALLOWED = "SHORT_NOT_ALLOWED"


class RiskVerdict(Contract):
    verdict_id: str
    proposal_id: str
    approved: bool
    reason_code: RiskReasonCode
    detail: str = ""


# ---------------------------------------------------------------- execution


class OrderStatus(StrEnum):
    PENDING_APPROVAL = "PENDING_APPROVAL"
    SUBMITTED = "SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class Order(Contract):
    client_order_id: str
    verdict_id: str
    ticker: Ticker
    side: Side
    quantity: int = Field(gt=0)
    limit_price: Decimal = Field(gt=0)
    status: OrderStatus


class Fill(Contract):
    client_order_id: str
    quantity: int = Field(gt=0)
    price: Decimal = Field(gt=0)
    fees: Decimal = Field(ge=0)
    filled_at: AwareDatetime


# ---------------------------------------------------------------- portfolio


class Position(Contract):
    ticker: Ticker
    quantity: int
    avg_cost: Decimal
    sector: str | None = None


class PortfolioSnapshot(Contract):
    as_of: AwareDatetime
    cash: Decimal
    positions: tuple[Position, ...] = ()
    equity: Decimal
    peak_equity: Decimal
    daily_pnl: Decimal


# ---------------------------------------------------------------- run state


class TraceEvent(Contract):
    at: AwareDatetime
    node: str
    event: str
    detail: dict[str, str] = Field(default_factory=dict)


class RunState(BaseModel):
    """The single shared state passed between graph nodes (ADR 0002).

    Not frozen: nodes return updated copies via model_copy(update=...).
    """

    model_config = ConfigDict(extra="forbid")

    run_id: str
    as_of: AwareDatetime
    mode: Literal["paper", "live"] = "paper"
    approval_mode: bool = True
    universe: tuple[Ticker, ...] = ()
    quality_passed: bool | None = None
    quant_signals: tuple[QuantSignal, ...] = ()
    event_signals: tuple[EventSignal, ...] = ()
    fundamental_signals: tuple[FundamentalSignal, ...] = ()
    portfolio: PortfolioSnapshot | None = None
    market_context: MarketContext | None = None
    alpha_scores: tuple[AlphaScore, ...] = ()
    target_portfolio: TargetPortfolio | None = None
    candidates: tuple[OrderProposal, ...] = ()
    pm_decisions: tuple[PMDecision, ...] = ()
    proposals: tuple[OrderProposal, ...] = ()
    reviews: tuple[Review, ...] = ()
    verdicts: tuple[RiskVerdict, ...] = ()
    orders: tuple[Order, ...] = ()
    fills: tuple[Fill, ...] = ()
    traces: tuple[TraceEvent, ...] = ()
    cost_aud: Decimal = Decimal("0")
    aborted_reason: str | None = None
