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
a session and would stop the position out on noise. Bought names backfill from
the last leaderboard snapshot at or before their LATEST buy order, so a
re-entry reads its own epoch and never an older anchor. A bought position with
no such snapshot stays unarmed and says so once; the time stop, risk engine and
agent reviews still protect it.

Carried holdings (bought outside this bot) recover the latest positive anchor
on any thesis; when none exists they arm once from the median ATR of the last
COMPLETED session's full-window snapshots (`leaderboard.features.atr_window`
completed bars each), persisted as an `anchor_armed` thesis update so a
restart reuses the same level. Half-built ATRs are ignored; until a full
window exists the position stays unarmed and the operator is told once.

An armed completed-session anchor is authoritative for its position epoch:
later thesis renewals may still carry an `entry_atr`, but they never re-price
or loosen that stop. A new buy after the arm or an observed flat book
(`anchor_epoch_closed`) starts a new epoch; the next completed session may arm
afresh. Effective stop changes are recorded once per change (`atr_stop_level`
thesis update with old/new/cause), never per tick.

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
import statistics
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from .calendar import MarketCalendar
from .clock import now_utc, parse_utc
from .config import ConfigSnapshot
from .orchestrator import ThesisLog, latest_buy_order_at, positive_atr
from .portfolio import PortfolioState
from .store.decision_log import current_state
from .store.schemas import TERMINAL_DECISION_STATES, Proposal
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

_ARM_FLAG = "anchor_armed"
_ARM_SOURCE = "completed_session"
_EPOCH_CLOSED_FLAG = "anchor_epoch_closed"
_STOP_LEVEL_FLAG = "atr_stop_level"


class MechanicalExits:
    def __init__(self, store: EvidenceStore, config: Any, portfolio: PortfolioState,
                 execution: Any, *,
                 calendar: MarketCalendar | None = None,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._config = config
        self._portfolio = portfolio
        self._execution = execution
        self._calendar = calendar
        self._now = now
        self._alert = alert
        self._thesis = ThesisLog(store, portfolio, now=now)
        # an authored exit is an approved decision until drain submits it; that
        # window is invisible to has_pending_exit (no order exists yet), so the
        # ticker is held here until its decision is terminal and settled
        self._authored: dict[str, dict[str, Any]] = {}
        self._time_stop_done: set[str] = set()
        self._unarmed_alerted: set[str] = set()
        self._armed_alerted: set[str] = set()
        # position epochs: a ticker tracks while held; going flat writes one
        # durable close marker so the next epoch cannot inherit old anchors
        self._tracked: set[str] = set()
        self._epoch_floor_cache: dict[str, datetime | None] = {}
        self._stop_levels: dict[str, tuple[float, float, float]] = {}
        self._stop_levels_loaded: set[str] = set()
        self._atr_cause: dict[str, str] = {}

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
        held = {p.ticker for p in snap.positions if p.quantity > 0}
        self._settle_closed_epochs(held)
        # settle finished exits first: a filled time stop closes a position that
        # no longer appears below, and its one-shot must still be recorded
        for ticker in list(self._authored):
            self._exit_in_flight(ticker, stale)
        acted: list[dict[str, Any]] = []
        for pos in snap.positions:
            if pos.quantity <= 0 or pos.avg_cost <= 0:
                continue
            ticker = pos.ticker
            self._tracked.add(ticker)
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
                self._note_stop_level(ticker, pos.avg_cost, atr, stop, multiple,
                                      self._atr_cause.get(ticker, "unknown"))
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
        # A deterministic exit has no agent proposal, but the trace audit walks
        # order -> decision -> proposal. Record the decision's intent explicitly
        # so audit stays strict rather than carving out an exemption for
        # mechanical exits, and validate it against the persisted proposal
        # schema so any consumer can re-validate the store record.
        payload = Proposal(
            action="exit", ticker=ticker, target_weight=0.0,
            thesis=f"mechanical {reason}: the exit rule fired",
            thesis_evidence_ids=[], cited_evidence_ids=[],
            invalidation=f"{reason} no longer applies", horizon="intraday",
            confidence=1.0, full_close=True, reason=reason, quantity=quantity,
        ).to_payload()
        self._store.append(
            "proposal", payload,
            producer="mechanical_exits", subject=did, recorded_at=self._now(),
            links=[{"rel": "decision", "id": did}])
        self._authored[ticker] = {"decision_id": did, "reason": reason,
                                  "thesis_id": thesis_id}
        return did

    def _entry_atr(self, ticker: str, now: datetime,
                   config: ConfigSnapshot) -> float | None:
        value, cause = self._resolve_entry_atr(ticker, now, config)
        self._atr_cause[ticker] = cause or "unarmed"
        return value

    def _resolve_entry_atr(self, ticker: str, now: datetime,
                           config: ConfigSnapshot) -> tuple[float | None, str | None]:
        # An armed completed-session anchor owns this position epoch. It is
        # checked BEFORE the active thesis: a renewal written after the arm
        # carries a fresh entry_atr, and must not re-price the stop (WMT
        # 2026-11-25: 0.33645 armed, renewal wrote 0.94495).
        value = self._armed_completed_anchor(ticker)
        if value is not None:
            return value, "armed completed-session anchor"
        thesis = self._thesis.active(ticker)
        value = positive_atr(thesis.payload.get("entry_atr") if thesis else None)
        if value is not None and self._in_current_epoch(thesis, ticker):
            return value, "active thesis entry_atr"
        bought = latest_buy_order_at(self._store, ticker)
        if bought is not None:
            value = self._backfill_atr(ticker, as_of=bought)
            if value is not None:
                return value, "latest-buy leaderboard backfill"
            self._notify_unarmed(ticker, "no entry ATR at or before the latest buy")
            return None, None
        # carried: no bot buy order, so any positive anchor is from before the
        # position and safe; a bought name must never read an older epoch
        for rec in self._store.query(type="thesis", subject=ticker,
                                     include_superseded=True, limit=1000):
            value = positive_atr(rec.payload.get("entry_atr"))
            if value is not None and self._in_current_epoch(rec, ticker):
                return value, "carried thesis anchor"
        value = self._persisted_anchor(ticker)
        if value is not None:
            return value, "persisted anchor_armed"
        value = self._completed_session_atr(ticker, now, config)
        if value is not None:
            return value, "completed-session median"
        self._notify_unarmed(ticker, "no entry ATR on record")
        return None, None

    def _persisted_anchor(self, ticker: str) -> float | None:
        for rec in self._store.query(type="thesis_update", subject=ticker, limit=1000):
            if rec.payload.get("flag") == _ARM_FLAG \
                    and self._arm_is_current(ticker, rec):
                value = positive_atr(rec.payload.get("entry_atr"))
                if value is not None:
                    return value
        return None

    def _armed_completed_anchor(self, ticker: str) -> float | None:
        """The newest completed-session arm that still belongs to the current
        position epoch. Older arms and arms that a buy or a flat book has
        already closed are ignored, so a re-entry re-arms from its own data."""
        for rec in self._store.query(type="thesis_update", subject=ticker, limit=1000):
            if rec.payload.get("flag") != _ARM_FLAG \
                    or rec.payload.get("source") != _ARM_SOURCE:
                continue
            if not self._arm_is_current(ticker, rec):
                return None
            return positive_atr(rec.payload.get("entry_atr"))
        return None

    def _arm_is_current(self, ticker: str, arm: Any) -> bool:
        floor = self._epoch_floor(ticker)
        if floor is not None and arm.recorded_at <= floor:
            return False  # the epoch it was armed for has closed
        bought = latest_buy_order_at(self._store, ticker)
        return bought is None or bought <= arm.recorded_at

    def _epoch_floor(self, ticker: str) -> datetime | None:
        """Recorded_at of the latest observed position close for the ticker;
        anchors and thesis values from at/before it belong to an older epoch."""
        if ticker in self._epoch_floor_cache:
            return self._epoch_floor_cache[ticker]
        floor = None
        for rec in self._store.query(type="thesis_update", subject=ticker, limit=1000):
            if rec.payload.get("flag") == _EPOCH_CLOSED_FLAG:
                floor = rec.recorded_at
                break
        self._epoch_floor_cache[ticker] = floor
        return floor

    def _in_current_epoch(self, rec: Any, ticker: str) -> bool:
        if rec is None:
            return False
        floor = self._epoch_floor(ticker)
        return floor is None or rec.recorded_at > floor

    def _settle_closed_epochs(self, held: set[str]) -> None:
        """One durable marker when a tracked position goes flat, so a later
        position cannot inherit the closed epoch's anchor or thesis ATRs."""
        for ticker in list(self._tracked):
            if ticker in held:
                continue
            self._tracked.discard(ticker)
            self._stop_levels.pop(ticker, None)
            self._stop_levels_loaded.discard(ticker)
            self._close_epoch(ticker)

    def _close_epoch(self, ticker: str) -> None:
        now = self._now()
        self._store.append(
            "thesis_update",
            {"thesis_id": None, "ticker": ticker, "flag": _EPOCH_CLOSED_FLAG,
             "source": "mechanical_exits"},
            producer="mechanical_exits", subject=ticker, recorded_at=now)
        self._epoch_floor_cache[ticker] = now
        log.info("mechanical exit: %s position closed — the next position starts "
                 "a new anchor epoch", ticker)

    def _note_stop_level(self, ticker: str, avg_cost: float, atr: float,
                         stop: float, multiple: float, cause: str) -> None:
        """Persist an effective-stop change once (old/new/cause), never per tick.
        The prior level is read from the log once per position epoch, so a
        restart does not re-record an unchanged stop."""
        if ticker not in self._stop_levels_loaded:
            prior = self._stored_stop_level(ticker)
            if prior is not None:
                self._stop_levels[ticker] = prior
            self._stop_levels_loaded.add(ticker)
        prior = self._stop_levels.get(ticker)
        if prior is not None:
            old_stop, old_atr, old_cost = prior
            if (abs(old_stop - stop) < 1e-9 and abs(old_atr - atr) < 1e-9
                    and abs(old_cost - avg_cost) < 1e-9):
                return
            if abs(old_atr - atr) >= 1e-9:
                why = cause or "entry ATR changed"
            elif abs(old_cost - avg_cost) >= 1e-9:
                why = "average cost changed"
            else:
                why = cause or "stop level changed"
            previous_stop, previous_atr, previous_cost = prior
            log.warning("effective ATR stop changed for %s: %.4f -> %.4f "
                        "(cause: %s; entry ATR %.5f -> %.5f, avg cost %.4f -> %.4f)",
                        ticker, old_stop, stop, why, old_atr, atr, old_cost, avg_cost)
        else:
            why = "initial"
            previous_stop = previous_atr = previous_cost = None
            log.info("effective ATR stop recorded for %s: %.4f "
                     "(avg cost %.4f, entry ATR %.5f x %.1f, source: %s)",
                     ticker, stop, avg_cost, atr, multiple, cause)
        self._stop_levels[ticker] = (stop, atr, avg_cost)
        self._store.append(
            "thesis_update",
            {"thesis_id": None, "ticker": ticker, "flag": _STOP_LEVEL_FLAG,
             "source": "mechanical_exits", "stop": round(stop, 6),
             "entry_atr": atr, "avg_cost": avg_cost, "atr_multiple": multiple,
             "previous_stop": previous_stop, "previous_entry_atr": previous_atr,
             "previous_avg_cost": previous_cost, "cause": why},
            producer="mechanical_exits", subject=ticker, recorded_at=self._now())

    def _stored_stop_level(self, ticker: str) -> tuple[float, float, float] | None:
        floor = self._epoch_floor(ticker)
        for rec in self._store.query(type="thesis_update", subject=ticker, limit=200):
            if rec.payload.get("flag") != _STOP_LEVEL_FLAG:
                continue
            if floor is not None and rec.recorded_at <= floor:
                return None  # prior epoch's level is not a baseline for this one
            stop = rec.payload.get("stop")
            atr = positive_atr(rec.payload.get("entry_atr"))
            cost = rec.payload.get("avg_cost")
            if isinstance(stop, (int, float)) and not isinstance(stop, bool) \
                    and atr is not None \
                    and isinstance(cost, (int, float)) and not isinstance(cost, bool):
                return float(stop), atr, float(cost)
            return None
        return None

    def _completed_session_atr(self, ticker: str, now: datetime,
                               config: ConfigSnapshot) -> float | None:
        if self._calendar is None:
            return None
        session_date = self._calendar.trading_session_date(now)
        session = self._calendar.scheduled_session(session_date)
        start, close = session.open_dt(), session.close_dt()
        if start is None or close is None:
            return None
        if now < close:
            session_date = self._calendar.previous_trading_day(session_date)
            session = self._calendar.scheduled_session(session_date)
            start, close = session.open_dt(), session.close_dt()
        if start is None or close is None:
            return None
        window = int(config.get("leaderboard.features.atr_window", 14))
        by_bar: dict[Any, float] = {}
        for rec in self._store.query(type="leaderboard_snapshot", subject=ticker,
                                     include_superseded=True, limit=10000):
            if not (start <= rec.recorded_at <= close):
                continue
            features = (rec.payload.get("detail") or {}).get("features") or {}
            if int(features.get("session_bar_count") or 0) < window:
                continue
            atr = positive_atr(features.get("atr"))
            if atr is None:
                continue
            bar_end = rec.payload.get("bar_end")
            by_bar[bar_end] = max(atr, by_bar.get(bar_end, 0.0))
        if not by_bar:
            return None
        value = statistics.median(by_bar.values())
        thesis = self._thesis.active(ticker)
        self._store.append(
            "thesis_update",
            {"thesis_id": thesis.id if thesis else None, "ticker": ticker,
             "flag": _ARM_FLAG, "entry_atr": value,
             "source": _ARM_SOURCE, "session_date": session_date.isoformat()},
            producer="orchestrator", subject=ticker, recorded_at=now)
        if ticker not in self._armed_alerted:
            self._armed_alerted.add(ticker)
            self._notify(
                ticker, f"no entry ATR on record — the mechanical stop is armed on "
                        f"the completed {session_date} session's median full-window "
                        f"ATR ({value:.4g}, {window} bars)")
        return value

    def _notify_unarmed(self, ticker: str, why: str) -> None:
        if ticker in self._unarmed_alerted:
            return
        self._unarmed_alerted.add(ticker)
        self._notify(ticker, f"{why} — the mechanical ATR stop stays unarmed; "
                             "reviews and the time stop still protect the position")

    def _notify(self, ticker: str, detail: str) -> None:
        message = f"{ticker}: {detail}."
        log.warning(message)
        if self._alert:
            self._alert(message)

    def _backfill_atr(self, ticker: str, *, as_of: datetime) -> float | None:
        rec = self._store.latest("leaderboard_snapshot", ticker, as_of=as_of)
        value = ((rec.payload.get("detail") or {}).get("features") or {}).get("atr") \
            if rec is not None else None
        return positive_atr(value)
