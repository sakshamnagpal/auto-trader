"""Alpha model: IC-weighted feature weights and alpha scores (FR-SIG-7, design 10.4;
issue #22). Pure: no I/O. `trader.signals.alpha_inputs` loads the data.

    alpha_i(t) = sum over features f of  w_f * z_i,f(t)
    w_f        = (1 - kappa) * max(IC_f, 0) / sum_g max(IC_g, 0) + kappa / F_active

`IC_f` is the mean `horizon_days` rank IC of feature `f` over its monthly IC
observations. `F_active` counts features with `IC_f > 0`; the others get weight 0,
and when none is positive every weight is 0. A feature with fewer than `min_obs`
observations has no IC and weight 0; a fit with no such feature is not made.

Embargo: an observation at sample date `s` uses returns up to its exit date
`s + h`. A fit at `t` uses only observations whose exit date is before `t`.

Refits are quarterly: a fit is due on the first decision date on or after the first
of each month in `refit_months`, or when there has been no attempt yet.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from config.settings import Settings, get_settings
from trader.schemas import AlphaModelFit, AlphaScore, QuantSignal
from trader.signals.compute import Z_SUFFIX
from trader.signals.rank import spearman

MARKET_TZ = ZoneInfo("Australia/Sydney")
MODEL_VERSION_PREFIX = "alpha"


@dataclass(frozen=True)
class AlphaParams:
    features: tuple[str, ...] = ("resid_mom_12_1", "low_vol")
    kappa: float = 0.5
    min_obs: int = 36
    horizon_days: int = 21
    refit_months: tuple[int, ...] = (1, 4, 7, 10)
    ic_min_names: int = 20

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> AlphaParams:
        s = settings or get_settings()
        return cls(
            features=s.alpha_features,
            kappa=s.alpha_kappa,
            min_obs=s.alpha_min_ic_obs,
            horizon_days=s.alpha_ic_horizon_days,
            refit_months=s.alpha_refit_months,
            ic_min_names=s.signal_ic_min_names,
        )

    def record(self) -> dict[str, Any]:
        return {
            "features": list(self.features),
            "kappa": self.kappa,
            "min_obs": self.min_obs,
            "horizon_days": self.horizon_days,
            "refit_months": list(self.refit_months),
            "ic_min_names": self.ic_min_names,
        }

    def config_hash(self) -> str:
        return _hash(self.record())


@dataclass(frozen=True)
class IcObservation:
    """One feature's rank IC on sample date `sample`, with forward returns from the
    open after `sample` to the close on `exit`."""

    sample: date
    exit: date
    feature: str
    ic: float


def _hash(value: Mapping[str, Any]) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def local_date(as_of: datetime) -> date:
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    return as_of.astimezone(MARKET_TZ).date()


# ---------------------------------------------------------------- observations


def cross_section_ics(
    sample: date,
    exit_: date,
    z: Mapping[str, Mapping[str, float]],
    forward: Mapping[str, float],
    features: Sequence[str],
    min_names: int,
) -> list[IcObservation]:
    """Rank IC of each feature's z-scores (`z[feature][ticker]`) against `forward`
    returns, for features with at least `min_names` tickers that have both values
    and a defined rank correlation."""
    out: list[IcObservation] = []
    for f in features:
        scores = z.get(f, {})
        common = sorted(t for t in scores if t in forward)
        if len(common) < min_names:
            continue
        ic = spearman([scores[t] for t in common], [forward[t] for t in common])
        if ic is not None and math.isfinite(ic):
            out.append(IcObservation(sample=sample, exit=exit_, feature=f, ic=ic))
    return out


def embargoed(observations: Iterable[IcObservation], as_of: datetime) -> list[IcObservation]:
    """Observations usable by a fit at `as_of`: return window ended before its date."""
    t = local_date(as_of)
    return [o for o in observations if o.exit < t]


# ---------------------------------------------------------------- fitting


def shrunk_weights(mean_ic: Mapping[str, float | None], kappa: float) -> dict[str, float]:
    """IC weights shrunk toward equal over features with a positive IC; 0 otherwise."""
    positive = {f: ic for f, ic in mean_ic.items() if ic is not None and ic > 0}
    if not positive:
        return {f: 0.0 for f in mean_ic}
    total = math.fsum(positive.values())
    n_active = len(positive)
    return {
        f: ((1 - kappa) * positive[f] / total + kappa / n_active) if f in positive else 0.0
        for f in mean_ic
    }


def fit_alpha(
    observations: Iterable[IcObservation], as_of: datetime, params: AlphaParams
) -> AlphaModelFit | None:
    """Fit weights at `as_of` from the embargoed observations of `params.features`.
    None when no feature has `params.min_obs` observations."""
    usable = [o for o in embargoed(observations, as_of) if o.feature in params.features]
    by_feature: dict[str, list[float]] = {f: [] for f in params.features}
    for o in sorted(usable, key=lambda o: (o.sample, o.feature)):
        by_feature[o.feature].append(o.ic)
    n_obs = {f: len(v) for f, v in by_feature.items()}
    mean_ic: dict[str, float | None] = {
        f: (math.fsum(v) / len(v) if len(v) >= params.min_obs else None)
        for f, v in by_feature.items()
    }
    if all(ic is None for ic in mean_ic.values()):
        return None
    weights = shrunk_weights(mean_ic, params.kappa)
    samples = [o.sample for o in usable]
    content: dict[str, Any] = {
        "as_of": as_of.isoformat(),
        "params": params.record(),
        "weights": weights,
        "mean_ic": mean_ic,
        "n_obs": n_obs,
    }
    day = local_date(as_of).isoformat()
    return AlphaModelFit(
        version=f"{MODEL_VERSION_PREFIX}-{day}-{_hash(content)[:12]}",
        as_of=as_of,
        features=params.features,
        weights=weights,
        mean_ic=mean_ic,
        n_obs=n_obs,
        kappa=params.kappa,
        horizon_days=params.horizon_days,
        min_obs=params.min_obs,
        first_sample=min(samples) if samples else None,
        last_sample=max(samples) if samples else None,
        config_hash=params.config_hash(),
    )


# ---------------------------------------------------------------- refit schedule


def refit_boundary(as_of: datetime, refit_months: Sequence[int]) -> date:
    """The latest first-of-month in `refit_months` on or before `as_of`'s date."""
    d = local_date(as_of)
    months = sorted(refit_months)
    if not months:
        raise ValueError("refit_months is empty")
    earlier = [m for m in months if m <= d.month]
    if earlier:
        return date(d.year, earlier[-1], 1)
    return date(d.year - 1, months[-1], 1)


def refit_due(last_attempt: datetime | None, as_of: datetime, refit_months: Sequence[int]) -> bool:
    """True if there has been no attempt, or a refit boundary has passed since."""
    if last_attempt is None:
        return True
    return local_date(last_attempt) < refit_boundary(as_of, refit_months)


# ---------------------------------------------------------------- scoring


def score_alpha(
    fit: AlphaModelFit, signals: Iterable[QuantSignal], as_of: datetime
) -> list[AlphaScore]:
    """Alpha scores at `as_of` from the features' z-score signals (`<feature>.z`).

    Every ticker with at least one feature z-score is scored. A missing z-score
    counts as 0, as in standardisation (design 10.2). `contributions` holds
    `w_f * z` for every feature of the fit, so they sum to the score."""
    local_date(as_of)
    names = {f + Z_SUFFIX: f for f in fit.features}
    z: dict[str, dict[str, float]] = {}
    ids: dict[str, list[str]] = {}
    for sig in signals:
        feature = names.get(sig.name)
        if feature is None:
            continue
        z.setdefault(sig.ticker, {})[feature] = sig.value
        ids.setdefault(sig.ticker, []).append(sig.signal_id)
    out: list[AlphaScore] = []
    for ticker in sorted(z):
        contributions = {f: fit.weights[f] * z[ticker].get(f, 0.0) for f in fit.features}
        out.append(
            AlphaScore(
                ticker=ticker,
                as_of=as_of,
                score=math.fsum(contributions.values()),
                contributions=contributions,
                signal_ids=tuple(sorted(ids[ticker])),
                model_version=fit.version,
            )
        )
    return out
