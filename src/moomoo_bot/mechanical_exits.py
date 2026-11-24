"""Mechanical exits for held positions (exit redesign P1/P2c).

Two deterministic exits run on every tick, independent of LLM cycles:

- ATR stop: last price at or below (average cost - atr_multiple x entry ATR)
  closes the full position with reason ``atr_stop``.
- Time stop: once the active thesis ``review_by`` has passed and its grace
  window (during which the pre-queued horizon review can renew it) has run
  out, the full position closes with reason ``time_stop``. A ticker whose
  horizon review is queued or running is skipped: the review must decide
  first. The ATR stop is never skipped.

The ATR is the one the entry was sized against — the ranking row's, carried on
the thesis — not today's live ATR, which is a mean of one or two bars early in
a session and would stop the position out on noise. Carried holdings recorded
before entry_atr existed are backfilled from the last leaderboard snapshot at
or before their first buy ORDER (data the bot saw before it committed). A
position with no anchor at all stays unarmed until `leaderboard.features.min_bars`
session bars (the same count that makes today's features trustworthy) have
elapsed since its first fill; then the live ATR anchors it and the operator is
told, once.

Both author a priority-risk exit through ExecutionEngine.author_exit, which
bypasses the agent path and every entry-side cap (§9.4). Guards: one exit per
ticker while an exit order is open, never act on a missing or stale quote.

A time stop counts as spent only when its exit actually left no position: at a
terminal decision state with a live snapshot showing zero held shares. A
terminal with residual (partial fill + cancel_remainder, rejected, expired)
leaves the thesis unspent, alerts, and the next tick re-authors a sell of
exactly the residual — marking at authoring would strand those shares.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from .calendar import MarketCalendar
from .clock import now_utc, parse_utc
from .config import ConfigSnapshot
from .features import IntradayFeatures
from .orchestrator import (ThesisLog, first_buy_fill, first_buy_order_at,
                           positive_atr, session_bars_held)
from .portfolio import PortfolioState
from .store.decision_log import current_state
from .store.schemas import TERMINAL_DECISION_STATES
from .store.store import EvidenceStore

log = logging.getLogger(__name__)


class MechanicalExits:
    def __init__(self, store: EvidenceStore, config: Any, portfolio: PortfolioState,
                 execution: Any, features: IntradayFeatures, *,
                 calendar: MarketCalendar | None = None,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._config = config
        self._portfolio = portfolio
        self._execution = execution
        self._features = features
        self._calendar = calendar
        self._now = now
        self._alert = alert
        self._thesis = ThesisLog(store, portfolio, now=now)
        # an authored exit is an approved decision until drain submits it; that
        # window is invisible to has_pending_exit (no order exists yet), so the
        # ticker is held here until its decision is terminal and settled
        self._authored: dict[str, dict[str, Any]] = {}
        self._time_stop_done: set[str] = set()
        self._fallback_alerted: set[str] = set()

    def _current_config(self) -> ConfigSnapshot:
        return self._config.current() if hasattr(self._config, "current") else self._config

    def _exit_in_flight(self, ticker: str, stale: float) -> bool:
        item = self._authored.get(ticker)
        if item is None:
            return False
        did = item["decision_id"]
        if self._store.get(did) is None:
            self._authored.pop(ticker, None)
            return False
        state = current_state(self._store, did)
        if state not in TERMINAL_DECISION_STATES:
            return True
        snap = self._portfolio.snapshot()
        if snap is None or not snap.is_fresh(self._now(), stale):
            return True  # cannot verify the residual yet: keep the ticker held
        held = next((p.quantity for p in snap.positions if p.ticker == ticker), 0.0)
        self._authored.pop(ticker, None)
        if held > 0:
            # R12: terminal without a flat book — the thesis stays unspent and
            # the next tick sells exactly the residual
            message = (f"{ticker}: {item['reason']} exit ended '{state}' with "
                       f"{held:g} shares still held — re-authoring the residual.")
            log.warning(message)
            if self._alert:
                self._alert(message)
        elif item["reason"] == "time_stop" and item["thesis_id"]:
            self._time_stop_done.add(item["thesis_id"])
        return False

    def evaluate(self, *, skip_time_stop: Iterable[str] = ()) -> list[dict[str, Any]]:
        config = self._current_config()
        settings = config.get("risk.mechanical_exits", {}) or {}
        if not settings.get("enabled", False):
            return []
        multiple = float(settings.get("atr_multiple", 2.5))
        time_stop = bool(settings.get("time_stop", True))
        review_holds = set(skip_time_stop)
        grace = timedelta(minutes=float(settings.get("time_stop_grace_minutes", 10)))
        stale = float(config.get("state.state_stale_seconds", 60))
        now = self._now()
        snap = self._portfolio.snapshot()
        if snap is None or not snap.is_fresh(now, stale):
            return []
        # settle finished exits first: a filled time stop closes a position that
        # no longer appears below, and its one-shot must still be recorded
        for ticker in list(self._authored):
            self._exit_in_flight(ticker, stale)
        acted: list[dict[str, Any]] = []
        for pos in snap.positions:
            if pos.quantity <= 0 or pos.avg_cost <= 0:
                continue
            ticker = pos.ticker
            if self._exit_in_flight(ticker, stale):
                continue
            if self._execution.has_pending_exit(ticker):
                continue
            quote = snap.quotes.get(ticker)
            age = self._portfolio.quote_age_seconds(ticker)
            if quote is None or quote.price <= 0 or age is None or age > stale:
                continue  # missing/stale quote: a mechanical exit must not guess
            atr = self._entry_atr(ticker, now, config)
            if atr is not None:
                stop = pos.avg_cost - multiple * atr
                if quote.price <= stop:
                    did = self._author(ticker, pos.quantity, "atr_stop", None)
                    log.info("mechanical exit: %s ATR stop — last %.2f <= %.2f "
                             "(avg cost %.2f, entry ATR %.2f x %.1f), closing %.0f shares",
                             ticker, quote.price, stop, pos.avg_cost, atr, multiple,
                             pos.quantity)
                    acted.append({"ticker": ticker, "reason": "atr_stop", "decision_id": did,
                                  "quantity": pos.quantity, "atr": atr,
                                  "stop": round(stop, 4)})
                    continue
            if not time_stop or ticker in review_holds:
                continue
            thesis = self._thesis.active(ticker)
            if thesis is None or thesis.id in self._time_stop_done:
                continue
            review_by = thesis.payload.get("review_by")
            if not review_by:
                continue
            try:
                due = parse_utc(review_by)
            except (TypeError, ValueError):
                continue
            if due + grace > now:
                continue  # the horizon review still has its grace window
            did = self._author(ticker, pos.quantity, "time_stop", thesis.id)
            log.info("mechanical exit: %s time stop — thesis review_by %s passed "
                     "(grace %s elapsed), closing %.0f shares",
                     ticker, review_by, grace, pos.quantity)
            acted.append({"ticker": ticker, "reason": "time_stop", "decision_id": did,
                          "quantity": pos.quantity})
        return acted

    def _author(self, ticker: str, quantity: float, reason: str,
                thesis_id: str | None) -> str:
        did = self._execution.author_exit(
            ticker, quantity, priority="risk", reason=reason, full_close=True)
        self._authored[ticker] = {"decision_id": did, "reason": reason,
                                  "thesis_id": thesis_id}
        return did

    def _entry_atr(self, ticker: str, now: datetime,
                   config: ConfigSnapshot) -> float | None:
        thesis = self._thesis.active(ticker)
        value = positive_atr(thesis.payload.get("entry_atr") if thesis else None)
        if value is not None:
            return value
        value = self._backfill_atr(ticker)
        if value is not None:
            return value
        # no anchor anywhere: arm on live ATR only once today's features have
        # the same minimum bar count the ranker demands, and say so
        fill = first_buy_fill(self._store, ticker)
        min_bars = int(config.get("leaderboard.features.min_bars", 3))
        if fill is None or session_bars_held(fill, now, self._calendar) < min_bars:
            return None
        feats = self._features.for_ticker(ticker, now=now)
        live = positive_atr((feats.get("features") or {}).get("atr"))
        if live is None:
            return None
        if ticker not in self._fallback_alerted:
            self._fallback_alerted.add(ticker)
            message = (f"{ticker}: no entry ATR on record — the mechanical stop is "
                       f"armed on live ATR after {min_bars} session bars.")
            log.warning(message)
            if self._alert:
                self._alert(message)
        return live

    def _backfill_atr(self, ticker: str) -> float | None:
        created = first_buy_order_at(self._store, ticker)
        if created is None:
            return None
        rec = self._store.latest("leaderboard_snapshot", ticker, as_of=created)
        value = ((rec.payload.get("detail") or {}).get("features") or {}).get("atr") \
            if rec is not None else None
        return positive_atr(value)
