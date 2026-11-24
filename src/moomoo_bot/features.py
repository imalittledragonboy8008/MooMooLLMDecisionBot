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
import math
import statistics
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from .bars import BarRecorder, regime_of
from .broker.types import Bar, Quote
from .calendar import MarketCalendar
from .clock import et_date, now_utc, to_et, to_utc_iso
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


# -- intraday features on completed 15-min bars (plan P2) ----------------------
#
# Bars arrive forward-adjusted from the kline feed (leaderboard.bars.autype),
# so no second split adjustment is applied here — adjusting twice would corrupt
# every ratio. Every function below is pure and takes COMPLETED bars, oldest
# first; a forming bar must be filtered out by the caller (BarRecorder does it).


def split_sessions(bars: list[Bar]) -> dict[date, list[Bar]]:
    out: dict[date, list[Bar]] = {}
    for bar in sorted(bars, key=lambda b: b.end):
        out.setdefault(to_et(bar.end).date(), []).append(bar)
    return out


def true_ranges(bars: list[Bar]) -> list[float]:
    """Classic true range; the first bar has no prior close so it uses high-low."""
    out: list[float] = []
    for i, bar in enumerate(bars):
        if i == 0:
            out.append(bar.high - bar.low)
            continue
        prev = bars[i - 1].close
        out.append(max(bar.high - bar.low, abs(bar.high - prev), abs(bar.low - prev)))
    return out


def atr(bars: list[Bar], window: int = 14) -> float | None:
    ranges = true_ranges(bars)
    if not ranges or window <= 0:
        return None
    return statistics.fmean(ranges[-window:])


def atr_pct(bars: list[Bar], window: int = 14) -> float | None:
    value = atr(bars, window)
    if value is None or not bars or bars[-1].close <= 0:
        return None
    return value / bars[-1].close


def running_vwaps(bars: list[Bar]) -> list[float | None]:
    """Session VWAP after each bar: sum(typical price x volume) / sum(volume),
    typical = (high + low + close) / 3. Zero-volume bars carry no weight."""
    out: list[float | None] = []
    pv = 0.0
    vol = 0.0
    for bar in bars:
        typical = (bar.high + bar.low + bar.close) / 3.0
        pv += typical * bar.volume
        vol += bar.volume
        out.append(pv / vol if vol > 0 else None)
    return out


def session_vwap(bars: list[Bar]) -> float | None:
    vwaps = running_vwaps(bars)
    return vwaps[-1] if vwaps else None


def vwap_adherence(bars: list[Bar]) -> float | None:
    """Fraction of the session's completed bars closing at/above the running
    session VWAP: 1.0 = persisted above all day, 0.0 = never above, 0.5 = chop."""
    vwaps = running_vwaps(bars)
    pairs = [(b, v) for b, v in zip(bars, vwaps) if v is not None]
    if not pairs:
        return None
    return sum(1 for b, v in pairs if b.close >= v) / len(pairs)


def vwap_distance_atr(bars: list[Bar], window: int = 14) -> float | None:
    """(last close - session VWAP) expressed in ATR units. Signed: positive
    means extended above VWAP. None when ATR is zero (no scale to measure in)."""
    vwap = session_vwap(bars)
    scale = atr(bars, window)
    if vwap is None or scale is None or scale <= 0 or not bars:
        return None
    return (bars[-1].close - vwap) / scale


def roc(bars: list[Bar], n: int) -> float | None:
    """n-bar rate of change within the session (no overnight gap folded in)."""
    if n <= 0 or len(bars) <= n:
        return None
    base = bars[-1 - n].close
    if base <= 0:
        return None
    return bars[-1].close / base - 1.0


def rvol(bars: list[Bar], *, baseline_sessions: int = 5,
         config: ConfigSnapshot | None = None) -> float | None:
    """Relative volume vs the SAME time-of-day slot in prior sessions. When that
    slot has no history, fall back to the same regime bucket; with neither, the
    feature is degraded rather than compared against an unrelated time of day."""
    if len(bars) < 2:
        return None
    last = bars[-1]
    last_day = to_et(last.end).date()
    slot = to_et(last.end).time()
    prior = [b for b in bars[:-1] if to_et(b.end).date() != last_day]
    if not prior:
        return None
    days = sorted({to_et(b.end).date() for b in prior})
    keep = set(days[-baseline_sessions:]) if baseline_sessions > 0 else set(days)
    prior = [b for b in prior if to_et(b.end).date() in keep]
    same_slot = [b.volume for b in prior if to_et(b.end).time() == slot]
    baseline: float | None = statistics.fmean(same_slot) if same_slot else None
    if baseline is None and config is not None:
        regime = regime_of(last.end, config)
        peers = ([b.volume for b in prior if regime_of(b.end, config) == regime]
                 if regime else [])
        baseline = statistics.fmean(peers) if peers else None
    if baseline is None or baseline <= 0:
        return None
    return last.volume / baseline


def vol_profile(bars: list[Bar], config: ConfigSnapshot) -> dict[str, float | None]:
    """Stdev of 15-min log returns per regime bucket — the intraday volatility
    shape (open auction vs midday vs close), not a single all-day number."""
    by_regime: dict[str, list[float]] = {}
    for prev, cur in zip(bars, bars[1:]):
        if prev.close <= 0 or cur.close <= 0:
            continue
        if to_et(prev.end).date() != to_et(cur.end).date():
            continue  # an overnight gap is not an intraday return
        regime = regime_of(cur.end, config)
        if regime is None or regime_of(prev.end, config) != regime:
            continue  # a return spanning two buckets belongs to neither
        by_regime.setdefault(regime, []).append(math.log(cur.close / prev.close))
    return {name: (statistics.pstdev(values) if len(values) >= 2 else None)
            for name, values in sorted(by_regime.items())}


class IntradayFeatures:
    """Bar-close feature computation for the leaderboard. Pure reads from the
    bar store; the computed values are persisted inside each leaderboard
    snapshot so every score is reproducible from its inputs."""

    def __init__(self, config: ConfigSnapshot, recorder: BarRecorder, *,
                 calendar: MarketCalendar | None = None,
                 now: Callable[[], datetime] = now_utc):
        self._config = config
        self._recorder = recorder
        self._calendar = calendar or MarketCalendar()
        self._now = now

    @property
    def atr_window(self) -> int:
        return int(self._config.get("leaderboard.features.atr_window", 14))

    def _session_trend(self, sessions: dict[date, list[Bar]], now: datetime) -> dict[str, Any]:
        """Closed-session return vs its own daily sigma. A session counts only
        once its close has passed, and every anchor pair must be consecutive
        trading days — a weekend or missing session is a gap, never folded in."""
        cfg = self._config
        sessions_n = int(cfg.get("leaderboard.trend.sessions", 1))
        sigma_n = int(cfg.get("leaderboard.trend.sigma_sessions", 10))
        min_returns = int(cfg.get("leaderboard.trend.min_returns", 5))
        closed: list[tuple[date, list[Bar]]] = []
        for d in sorted(sessions):
            close = self._calendar.scheduled_session(d).close_dt()
            if close is not None and now >= close:
                closed.append((d, sessions[d]))
        dates = [d for d, _ in closed]
        closes = [s[-1].close for _, s in closed]
        keep = sigma_n + 1
        out: dict[str, Any] = {
            "session_return": None, "sigma_daily": None, "ratio": None,
            "inputs": {"session_dates": [d.isoformat() for d in dates[-keep:]],
                       "closes": closes[-keep:]},
            "degraded": [],
        }
        if len(closes) <= sessions_n:
            out["degraded"].append("trend_history")
            return out
        start = len(dates) - 1 - sessions_n
        if not all(self._calendar.next_trading_day(dates[i]) == dates[i + 1]
                   for i in range(start, len(dates) - 1)):
            out["degraded"].append("trend_gap")
            return out
        base = closes[-1 - sessions_n]
        if base > 0:
            out["session_return"] = closes[-1] / base - 1.0
        returns = []
        for i in range(max(1, len(dates) - sigma_n), len(dates)):
            if self._calendar.next_trading_day(dates[i - 1]) != dates[i]:
                continue
            prev = closes[i - 1]
            if prev > 0:
                returns.append(closes[i] / prev - 1.0)
        if len(returns) >= min_returns:
            out["sigma_daily"] = statistics.pstdev(returns)
        else:
            out["degraded"].append("trend_sigma")
        if out["session_return"] is not None and out["sigma_daily"]:
            out["ratio"] = out["session_return"] / out["sigma_daily"]
        return out

    def compute(self, ticker: str, bars: list[Bar], *,
                now: datetime | None = None) -> dict[str, Any]:
        now = now or self._now()
        cfg = self._config
        window = self.atr_window
        completed = [b for b in bars if b.completed and b.end <= now]
        sessions = split_sessions(completed)
        if not sessions:
            return {"ticker": ticker, "as_of": to_utc_iso(now), "bar_end": None,
                    "regime": None, "features": {}, "degraded": ["no_completed_bars"],
                    "inputs": {"bar_count": 0, "session_bar_count": 0}}
        session_date = max(sessions)
        today = sessions[session_date]
        min_bars = int(cfg.get("leaderboard.features.min_bars", 3))
        roc_bars = cfg.get("leaderboard.momentum.roc_bars", [1, 2, 3])
        trend = self._session_trend(sessions, now)
        features: dict[str, Any] = {
            "atr": atr(today, window),
            "atr_pct": atr_pct(today, window),
            "vwap": session_vwap(today),
            "vwap_distance_atr": vwap_distance_atr(today, window),
            "vwap_adherence": vwap_adherence(today),
            "rvol": rvol(completed, baseline_sessions=int(
                cfg.get("leaderboard.features.rvol_baseline_sessions", 5)), config=cfg),
            "roc": {str(n): roc(today, int(n)) for n in roc_bars},
            "vol_profile": vol_profile(completed, cfg),
            "last_close": today[-1].close,
            "bar_volume": today[-1].volume,
            "session_bar_count": len(today),
            "session_return": trend["session_return"],
            "sigma_daily": trend["sigma_daily"],
            "trend_ratio": trend["ratio"],
            "trend_inputs": trend["inputs"],
        }
        degraded = [name for name in ("atr_pct", "vwap", "vwap_adherence", "rvol")
                    if features[name] is None]
        if len(today) < min_bars:
            degraded.append("insufficient_session_bars")
        if any(v is None for v in features["roc"].values()):
            degraded.append("roc_window")
        degraded.extend(trend["degraded"])
        return {
            "ticker": ticker,
            "as_of": to_utc_iso(now),
            "bar_end": to_utc_iso(today[-1].end),
            "session_date": session_date.isoformat(),
            "regime": regime_of(today[-1].end, cfg),
            "features": features,
            "degraded": degraded,
            "inputs": {"bar_count": len(completed), "session_bar_count": len(today),
                       "atr_window": window, "adjusted_source": "kline_autype"},
        }

    def for_ticker(self, ticker: str, *, now: datetime | None = None,
                   limit: int = 400) -> dict[str, Any]:
        now = now or self._now()
        return self.compute(ticker, self._recorder.completed(ticker, limit=limit, now=now),
                            now=now)

    def for_universe(self, tickers, *, now: datetime | None = None) -> dict[str, dict]:
        now = now or self._now()
        return {ticker: self.for_ticker(ticker, now=now) for ticker in tickers}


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