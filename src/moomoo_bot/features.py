"""Deterministic feature engine (PRD §5.2, plan S7).

Non-LLM: reads only PortfolioState snapshots and the stored quote feed.
Prices/volumes are split-adjusted before any feature math; when adjustment
data is unavailable, affected features are marked degraded — never computed
raw (an unadjusted split would corrupt MAs and could trip the kill switch).
Windows use regular-session bars in ET; overnight/weekend gaps are flagged,
never silently folded into wall-clock deltas.
"""

from __future__ import annotations

import logging
import statistics
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from .broker.types import Quote
from .calendar import MarketCalendar
from .clock import et_date, now_utc
from .config import ConfigSnapshot
from .portfolio import PortfolioSnapshot
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

# effective_date -> split ratio (new shares per old share, e.g. 10.0 for 10:1)
AdjustmentFetcher = Callable[[str], dict[date, float] | None]


def _split_factor(splits: dict[date, float], d: date) -> float:
    factor = 1.0
    for eff, ratio in splits.items():
        if eff > d:
            factor *= ratio
    return factor


class FeatureEngine:
    def __init__(
        self,
        config: ConfigSnapshot,
        calendar: MarketCalendar,
        store: EvidenceStore,
        *,
        adjustment_fetcher: AdjustmentFetcher | None = None,
        now: Callable[[], datetime] = now_utc,
    ):
        self._config = config
        self._calendar = calendar
        self._store = store
        self._fetch = adjustment_fetcher
        self._now = now
        self._adj_cache: dict[tuple[str, date], dict[date, float] | None] = {}

    def adjustments(self, ticker: str) -> dict[date, float] | None:
        """Deterministic cache: one fetch per ticker per ET day, so a split
        effective after the first fetch is picked up next day; None = unavailable."""
        key = (ticker, et_date(self._now()))
        if key not in self._adj_cache:
            if self._fetch is None:
                self._adj_cache[key] = None
            else:
                try:
                    self._adj_cache[key] = self._fetch(ticker)
                except Exception as exc:
                    log.warning("adjustment data unavailable for %s: %s — features degraded",
                                ticker, exc)
                    self._adj_cache[key] = None
        return self._adj_cache[key]

    def session_bars(self, ticker: str) -> list[dict[str, Any]]:
        """Daily regular-session bars (open/close/volume) from stored quotes,
        oldest first. Ticks outside the regular session are excluded."""
        by_day: dict[date, list] = {}
        for rec in self._store.query(type="quote", subject=ticker, limit=10000):
            ts = rec.effective_at
            if self._calendar.is_regular_session(ts):
                by_day.setdefault(et_date(ts), []).append(rec)
        bars = []
        for d in sorted(by_day):
            recs = sorted(by_day[d], key=lambda r: (r.effective_at, r.id))
            first, last = recs[0].payload, recs[-1].payload
            bars.append({
                "date": d, "open": float(first["price"]), "close": float(last["price"]),
                "volume": float(last["volume"]),
                "quote_ids": [r.id for r in recs],
            })
        return bars

    def compute(self, ticker: str, snapshot: PortfolioSnapshot) -> str:
        """Compute features for one ticker and append a feature_snapshot record."""
        now = self._now()
        bars = self.session_bars(ticker)
        splits = self.adjustments(ticker)
        degraded: list[str] = []
        features: dict[str, Any] = {}
        gaps: list[dict[str, str]] = []

        if splits is None:
            degraded = ["returns", "moving_averages", "volatility", "momentum", "volume_change"]
        else:
            closes = [b["close"] / _split_factor(splits, b["date"]) for b in bars]
            volumes = [b["volume"] * _split_factor(splits, b["date"]) for b in bars]
            returns = [closes[i] / closes[i - 1] - 1.0
                       for i in range(1, len(closes)) if closes[i - 1] > 0]
            ma_windows = self._config.get("features.ma_windows", [5, 20])
            vol_window = self._config.get("features.volatility_window", 20)
            mom_window = self._config.get("features.momentum_window", 10)
            features["returns"] = {
                "1d": returns[-1] if returns else None,
                "5d": closes[-1] / closes[-6] - 1.0 if len(closes) >= 6 and closes[-6] > 0 else None,
            }
            features["moving_averages"] = {
                str(w): sum(closes[-w:]) / w if len(closes) >= w else None
                for w in ma_windows
            }
            features["volatility"] = (
                statistics.pstdev(returns[-vol_window:]) if len(returns) >= 2 else None)
            features["momentum"] = (
                closes[-1] / closes[-1 - mom_window] - 1.0
                if len(closes) > mom_window and closes[-1 - mom_window] > 0 else None)
            features["volume_change"] = (
                volumes[-1] / (sum(volumes[-6:-1]) / 5)
                if len(volumes) >= 6 and sum(volumes[-6:-1]) > 0 else None)
            # Bars are session-day closes; a span of >1 calendar day between
            # consecutive bars (weekend/holiday/missing bar) is flagged, never
            # silently treated as one ordinary trading day.
            for prev, cur in zip(bars, bars[1:]):
                if (cur["date"] - prev["date"]).days > 1:
                    gaps.append({"from": prev["date"].isoformat(), "to": cur["date"].isoformat()})

        position = next((p for p in snapshot.positions if p.ticker == ticker), None)
        equity = snapshot.account.equity
        features["position_qty"] = position.quantity if position else 0.0
        features["position_weight"] = (position.market_val / equity
                                       if position and equity > 0 else 0.0)
        features["cash"] = snapshot.account.cash
        features["equity"] = equity
        features["gross_exposure"] = (snapshot.account.market_val / equity
                                      if equity > 0 else 0.0)

        payload = {
            "ticker": ticker, "features": features, "degraded": degraded,
            "gap_flags": gaps, "as_of": snapshot.as_of.isoformat(),
            "state_version": snapshot.state_version,
            "inputs": {"bar_count": len(bars),
                       "adjustments_available": splits is not None},
        }
        links = [{"rel": "quote", "id": qid} for b in bars for qid in b["quote_ids"]]
        return self._store.append(
            "feature_snapshot", payload, producer="feature_engine",
            effective_at=snapshot.as_of, recorded_at=now, subject=ticker, links=links,
        )


def open_gap_pct(store: EvidenceStore, calendar: MarketCalendar, ticker: str,
                 now: datetime) -> float | None:
    """Today's first regular-session quote vs the prior session close (§6.2
    hard event input). None outside the regular session or when either side
    is missing — intraday moves are not open gaps."""
    if not calendar.is_regular_session(now):
        return None
    today = et_date(now)
    todays = [r for r in store.query(type="quote", subject=ticker, limit=10000)
              if et_date(r.effective_at) == today and calendar.is_regular_session(r.effective_at)]
    if not todays:
        return None
    prev_close_dt = calendar.previous_session_close(now)
    prev_day = et_date(prev_close_dt)
    prevs = [r for r in store.query(type="quote", subject=ticker, limit=10000)
             if et_date(r.effective_at) == prev_day and calendar.is_regular_session(r.effective_at)]
    if not prevs:
        return None
    first = min(todays, key=lambda r: (r.effective_at, r.id)).payload["price"]
    last = max(prevs, key=lambda r: (r.effective_at, r.id)).payload["price"]
    if last <= 0:
        return None
    return first / last - 1.0