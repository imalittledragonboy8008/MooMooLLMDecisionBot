"""Eligibility gates (plan P1/P3).

A failed gate means NO score, not a low score: an ineligible name is reported
with its reason and never enters the composite, the percentile, or the top-5.
The competition wall is checked first and is never relaxed here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .broker.types import Bar, InstrumentInfo
from .competition import CompetitionRules, instrument_eligibility


@dataclass(frozen=True)
class Eligibility:
    ticker: str
    eligible: bool
    reason: str = ""
    addv_usd: float | None = None
    spread_bps: float | None = None
    cost_bps: float | None = None
    bar_age_seconds: float | None = None

    def as_dict(self) -> dict:
        return {
            "ticker": self.ticker, "eligible": self.eligible, "reason": self.reason,
            "addv_usd": self.addv_usd, "spread_bps": self.spread_bps,
            "cost_bps": self.cost_bps, "bar_age_seconds": self.bar_age_seconds,
        }


def execution_cost_bps(spread_bps: float | None, slippage_bps: float) -> float:
    """Round-trip reserve: the quoted spread plus slippage on both legs. An
    unknown spread contributes nothing here and is reported as unknown, never
    as a free trade."""
    return (spread_bps or 0.0) + 2.0 * slippage_bps


def evaluate_eligibility(
    ticker: str,
    *,
    info: InstrumentInfo | None,
    price: float | None,
    rules: CompetitionRules,
    now: datetime,
    bar: Bar | None,
    max_bar_age_seconds: float,
    addv_usd: float | None,
    min_addv_usd: float,
    spread_bps: float | None,
    max_spread_bps: float,
    slippage_bps: float,
    max_cost_bps: float,
    basket_ceiling: float,
    require_instrument_eligible: bool = True,
) -> Eligibility:
    """Pure gate chain. The first failure is the reported reason."""
    cost = execution_cost_bps(spread_bps, slippage_bps)
    age = (now - bar.end).total_seconds() if bar is not None else None
    common = {"addv_usd": addv_usd, "spread_bps": spread_bps,
              "cost_bps": cost, "bar_age_seconds": age}

    def fail(reason: str) -> Eligibility:
        return Eligibility(ticker, False, reason, **common)

    if basket_ceiling <= 0:
        return fail("basket disabled (ceiling 0)")
    if price is None or price <= 0:
        return fail("no usable price")
    if require_instrument_eligible:
        ok, reason = instrument_eligibility(info, price, rules, now)
        if not ok:
            return fail(reason)
    if bar is None or not bar.completed or bar.end > now:
        return fail("no completed bar")
    if age is not None and age > max_bar_age_seconds:
        return fail(f"bar stale ({age:.0f}s > {max_bar_age_seconds:.0f}s)")
    if addv_usd is None:
        return fail("average daily dollar volume unknown")
    if addv_usd < min_addv_usd:
        return fail(f"ADDV {addv_usd:,.0f} below {min_addv_usd:,.0f}")
    # An unknown spread cannot fail the gate (LV1 permission may not expose it),
    # but it is surfaced in the view and the cost reserve still applies.
    if spread_bps is not None and spread_bps > max_spread_bps:
        return fail(f"spread {spread_bps:.1f}bps above {max_spread_bps:.1f}bps")
    if cost > max_cost_bps:
        return fail(f"execution cost {cost:.1f}bps above {max_cost_bps:.1f}bps")
    return Eligibility(ticker, True, "", **common)