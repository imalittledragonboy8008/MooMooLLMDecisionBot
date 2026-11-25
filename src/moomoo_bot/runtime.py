"""Asyncio runtime (plan P8) — the integration story.

Every module wired here already existed; this file only connects them and keeps
time. The loop body is a synchronous `tick()` so the whole integration is
testable without asyncio, and the bar-replay harness drives the SAME steps over
recorded bars: there is no second scoring/risk path that could drift.

Order inside a tick is deliberate: state → bar close (rank → propose) → news →
scheduled checks → risk exits → cycles → execution → liveness. Bar writes run
before feed polling: feed interpretation spends minutes waiting on LLM agents,
and a bar close stuck behind it overwrote the tick's fresh clock with a stale
one and burst the broker quota. Risk exits are evaluated before any cycle runs
and are never gated by the entry pipeline, the event budget or operator pause (§9.4).

Bar closes are DETECTED, not timed: `bar_boundary` floors the clock onto the
session's bar grid and a boundary is processed once. A slow tick, a restart or a
gateway outage therefore delays a bar close but never skips or double-counts it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .bars import BarRecorder
from .baskets import BasketManager, resolve_baskets_path
from .broker import BrokerError, BrokerSession, build_transport
from .broker.rate_limit import rate_limiter_from_config
from .broker.types import ScreenRow
from .calendar import MarketCalendar
from .clock import now_utc, to_et, to_utc_iso
from .config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_SECRETS_PATH,
    ConfigManager,
    ConfigSnapshot,
    Secrets,
)
from .correlation import CorrelationEngine, cluster_factors
from .discovery import REWRITABLE, select_leveraged, write_baskets
from .discovery import select as select_universe
from .dreaming import DreamService
from .dreaming.memory import staged_version
from .dreaming.service import DEFAULT_MIN_AGE_MINUTES
from .execution import ExecutionEngine
from .features import FeatureEngine, IntradayFeatures
from .feeds import FeedRunner, build_connectors, default_http_get
from .interpret import BudgetLedger, InterpretationWorker, QcaClient, UnconfiguredTransport
from .laya import Laya
from .measurement import VirtualBook, generate_digest, render_digest
from .mechanical_exits import MechanicalExits
from .operator import ControlState, OperatorControls, TelegramNotifier, TelegramTransport
from .orchestrator import EntryPipeline, Orchestrator, contest_end
from .portfolio import PortfolioState
from .qca_transport import QcaTransport
from .ranking import Leaderboard
from .risk import RiskEngine
from .scoring.news import NewsVelocity
from .store.store import EvidenceStore
from .triggers import TriggerEngine
from .validation import ProposalValidator

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]

# one dream pass is up to 5 reviewer calls of 240s each; never start it closer
# than this to the open so a slow pass cannot delay the first trading ticks
DREAM_OPEN_MARGIN = timedelta(minutes=30)


class InstanceLockError(RuntimeError):
    pass


@contextlib.contextmanager
def single_instance_lock(store_path: str | Path):
    """§17.1: one order-submitting process per store. The lock is held by the
    OS, so even kill -9 releases it — a crashed run never strands a lock file."""
    lock_path = Path(str(store_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise InstanceLockError(
            f"another moomoo-bot instance holds {lock_path} — only one "
            "order-submitting process may run per store") from exc
    try:
        yield lock_path
    finally:
        handle.close()


def resolve_store_path(config_path: str | Path, store_path: str | Path | None = None) -> Path:
    if store_path:
        return Path(store_path)
    cfg = ConfigManager(config_path).current()
    return REPO_ROOT / cfg.get("store.path", "data/evidence.sqlite3")


class LiveConfig:
    """Forwards reads to the hot-reloaded manager, so per-call readers (bars,
    ranking, correlation, sizing, event budget) see an edit on the next bar.
    Parts that cache values at construction keep their build-time snapshot —
    rebuilding them mid-session would drop the MOO queue and blocked tickers."""

    def __init__(self, manager: ConfigManager):
        self._manager = manager

    def current(self) -> ConfigSnapshot:
        return self._manager.current()

    def get(self, dotted_key: str, default: Any = None) -> Any:
        return self.current().get(dotted_key, default)

    def as_dict(self) -> dict[str, Any]:
        return self.current().as_dict()

    @property
    def hash(self) -> str:
        return self.current().hash

    @property
    def values(self) -> dict[str, Any]:
        return self.current().values


def bar_boundary(now: datetime, calendar: MarketCalendar, minutes: int) -> datetime | None:
    """The latest COMPLETED bar end at or before `now`, or None when no bar of
    this session has closed yet (pre-open, holiday, weekend). After the close it
    stays pinned to the closing bar, so the last bar is processed exactly once."""
    et = to_et(now)
    info = calendar.scheduled_session(et.date())
    open_dt, close_dt = info.open_dt(), info.close_dt()
    if open_dt is None or close_dt is None or et < open_dt:
        return None
    step = timedelta(minutes=max(1, int(minutes)))
    count = int((et - open_dt) // step)
    if count < 1:
        return None  # the open itself is not a bar end
    return min(open_dt + count * step, close_dt)


class Runtime:
    def __init__(self, store: EvidenceStore, config: Any, session: BrokerSession, *,
                 calendar: MarketCalendar | None = None,
                 baskets: BasketManager | None = None,
                 client: QcaClient | None = None,
                 notifier: TelegramNotifier | None = None,
                 telegram: TelegramTransport | None = None,
                 secrets: Secrets | None = None,
                 connectors: dict[str, object] | None = None,
                 laya: Laya | None = None,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None,
                 operator_confirm: Callable[..., str | None] | None = None,
                 screener: Callable[..., list[ScreenRow]] | None = None,
                 leveraged_screener: Callable[..., list[str]] | None = None,
                 http_get: Callable[..., bytes] = default_http_get):
        self._now = now
        self.store = store
        self.session = session
        self.config = LiveConfig(config) if isinstance(config, ConfigManager) else config
        cfg = self.config
        self.calendar = calendar or MarketCalendar()
        self.baskets = baskets or BasketManager(resolve_baskets_path(cfg))
        self.notifier = notifier or TelegramNotifier(cfg, now=now)
        self._telegram = telegram
        self._telegram_primed = telegram is None
        self._cmd_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._poller: threading.Thread | None = None
        self._poller_stop = threading.Event()
        self._alert = alert or (lambda message: self.notifier.notify(message, "alert"))
        # every ranked basket name needs a quote and instrument facts, not just
        # the five-name research universe — otherwise it fails eligibility closed
        self.tickers = sorted(set(cfg.get("universe.tickers", []))
                              | set(self.baskets.current().tickers()))
        self._screener = screener if screener is not None else (
            session.screen_us_stocks
            if getattr(session, "screener_available", False) else None)
        self._leveraged_screener = leveraged_screener if leveraged_screener is not None else (
            session.leveraged_etf_universe
            if getattr(session, "leveraged_universe_available", False) else None)
        self._discovery_day: date | None = None
        self._discovery_retry_at: datetime | None = None
        self._dream_day: date | None = None

        self.portfolio = PortfolioState(
            session, store, tickers=self.tickers,
            stale_seconds=float(cfg.get("state.state_stale_seconds", 60)),
            calendar=self.calendar, now=now, alert=self._alert)
        self.recorder = BarRecorder(store, session, cfg, self.calendar, now=now)
        self.triggers = TriggerEngine(store, cfg, self.calendar, now=now)
        self.pipeline = EntryPipeline(store, cfg, self.baskets, self.portfolio,
                                      self.triggers, self.calendar, now=now,
                                      alert=self._alert)
        self.validator = ProposalValidator(
            store, cfg, self.portfolio, self.calendar, now=now,
            extra_factors=lambda: cluster_factors(store, self.config, self.baskets),
            entry_gate=self.pipeline.entry_block_reason)
        self.execution = ExecutionEngine(
            store, session, self.portfolio, self.validator, self.calendar, cfg,
            now=now, alert=self._alert, operator_confirm=operator_confirm)
        self.execution.on_reconciliation_anomaly = lambda ticker, reason: self.triggers.request_cycle(
            ticker, {"kind": "reconciliation_anomaly", "reason": reason,
                     "safety_critical": True}, lane="fast")
        self.client = client or QcaClient(UnconfiguredTransport(), BudgetLedger(cfg, now=now))
        self.client.keepalive = self._keep_quotes_fresh
        self.dream = DreamService(self.store, cfg, self.client)
        self.risk = RiskEngine(store, cfg, self.portfolio, self.calendar, self.execution,
                               client=self.client, trigger_engine=self.triggers,
                               now=now, alert=self._alert)
        self.laya = laya or Laya(cfg)
        self.laya.set_universe(self.tickers)
        self.news = NewsVelocity(store, cfg, now=now, risk_sink=self.risk)
        self.features = IntradayFeatures(cfg, self.recorder, calendar=self.calendar, now=now)
        self.mechanical = MechanicalExits(store, cfg, self.portfolio, self.execution,
                                          calendar=self.calendar,
                                          now=now, alert=self._alert)
        self.correlation = CorrelationEngine(store, cfg, self.baskets, self.recorder, now=now)
        self.leaderboard = Leaderboard(store, cfg, self.baskets, self.recorder,
                                       self.features, self.news, now=now, alert=self._alert)
        self.orchestrator = Orchestrator(
            store, cfg, self.client, self.portfolio, self.validator, self.execution,
            self.calendar, trigger_engine=self.triggers,
            entry_gate=self.pipeline.entry_block_reason, now=now, alert=self._alert)
        self.controls = OperatorControls(
            store, cfg, self.portfolio, self.execution, self.validator, self.calendar,
            control_state=ControlState(), trigger_engine=self.triggers,
            notifier=self.notifier, now=now)
        self.control_state = self.controls.control_state
        self._secrets = secrets or Secrets()
        self._connectors_injected = connectors is not None
        self.feeds = (FeedRunner(store, connectors, now=now,
                                 max_item_age_seconds=float(
                                     cfg.get("feeds.max_item_age_seconds", 604800)))
                      if connectors is not None else self._build_feeds())
        self.worker = InterpretationWorker(cfg, self.client, store, http_get=http_get,
                                           now=now, laya=self.laya)
        self.daily = FeatureEngine(cfg, self.calendar, store, now=now)

        self.started = False
        self._last_bar: datetime | None = None
        self._last_feed_poll: datetime | None = None
        self._coverage_at: datetime | None = None
        self._gap_day: date | None = None
        self._feature_day: date | None = None
        self._contest_flatten_day: date | None = None
        self._contest_alert_day: date | None = None

    def _build_feeds(self) -> FeedRunner:
        return FeedRunner(
            self.store, build_connectors(self.config, self._secrets,
                                         tickers=self.tickers),
            now=self._now,
            max_item_age_seconds=float(
                self.config.get("feeds.max_item_age_seconds", 604800)))

    # -- lifecycle ---------------------------------------------------------------

    def start(self) -> dict[str, Any]:
        """Connect, reconcile intents, backfill kline history. The order gate
        stays locked until recover() completes (invariant 9)."""
        acc_id = self.config.get("broker.paper_acc_id")
        if not acc_id:
            raise BrokerError("broker.paper_acc_id is unset — refusing to start "
                              "without a pinned paper account")
        self.session.connect()
        self.portfolio.refresh()
        recovery = self.execution.recover()
        backfill = self.recorder.backfill(self.tickers)
        self.started = True
        self.notifier.notify(
            f"Bot started on paper account {acc_id} — "
            f"{len(recovery['matched'])} existing order(s) matched, "
            f"{len(recovery['ambiguous'])} unclear, "
            f"{sum(backfill.values())} price bars of history loaded.", "control")
        return {"paper_acc_id": acc_id, "recovery": recovery, "backfill": backfill}

    def close(self) -> None:
        self.session.close()
        self.store.close()

    # -- universe discovery --------------------------------------------------------

    def _sync_universe(self) -> list[str]:
        """Adopt basket edits without a restart. Held names stay polled after
        they leave every basket, so exits always have live quotes."""
        snapshot = self.portfolio.snapshot()
        held = ({p.ticker for p in snapshot.positions if p.quantity > 0}
                if snapshot is not None else set())
        desired = sorted(set(self.config.get("universe.tickers", []))
                         | set(self.baskets.current().tickers()) | held)
        if desired == self.tickers:
            return []
        added = sorted(set(desired) - set(self.tickers))
        self.tickers = desired
        self.portfolio.set_tickers(desired)
        self.laya.set_universe(desired)
        if not self._connectors_injected:
            self.feeds = self._build_feeds()
        log.info("universe adopted: %s names (+%s)", len(desired), ",".join(added) or "none")
        return added

    def maybe_discover(self, *, now: datetime | None = None,
                       snapshot: Any = None) -> dict[str, Any] | None:
        """One screener call per trading day, before the first bar. Rewrites
        low_vol/high_vol from the stock screen, leveraged from the ETF plate,
        and hot-adopts the result.

        Never raises: discovery is auxiliary and must not abort a tick that
        still has risk exits to run. A failed or too-thin screen keeps the last
        good universe and retries after `discovery.retry_seconds`.
        """
        cfg = self.config
        if self._screener is None or not bool(cfg.get("discovery.enabled", False)):
            return None
        now = now or self._now()
        et = to_et(now)
        day = et.date()
        if day == self._discovery_day or not self.calendar.is_trading_day(day):
            return None
        run_after = str(cfg.get("discovery.run_after_et", "09:00"))
        try:
            hour, minute = (int(part) for part in run_after.split(":", 1))
        except ValueError:
            hour, minute = 9, 0
        if (et.hour, et.minute) < (hour, minute):
            return None
        if self._discovery_retry_at is not None and now < self._discovery_retry_at:
            return None
        retry = timedelta(seconds=float(cfg.get("discovery.retry_seconds", 900)))
        min_price = float(cfg.get("competition.min_price", 1.0))
        min_cap = float(cfg.get("competition.min_market_cap", 500_000_000.0))
        min_turnover = float(cfg.get("leaderboard.eligibility.min_addv_usd", 20_000_000.0))
        try:
            rows = self._screener(
                min_price=min_price, min_market_cap=min_cap,
                min_turnover_usd=min_turnover,
                limit=int(cfg.get("discovery.screen_limit", 300)))
            current = self.baskets.current()
            rewrite = tuple(cfg.get("discovery.baskets", list(REWRITABLE)))
            fixed = {ticker for name in current.basket_names() if name not in rewrite
                     for ticker in current.baskets.get(name, ())}
            membership: dict[str, str] = {}
            for name in rewrite:
                for ticker in current.baskets.get(name, ()):
                    membership.setdefault(ticker, name)
            held = ({p.ticker for p in snapshot.positions if p.quantity > 0}
                    if snapshot is not None else set())
            result = select_universe(
                rows, active_names=int(cfg.get("discovery.active_names", 30)),
                high_vol_share=float(cfg.get("discovery.high_vol_share", 0.5)),
                min_candidates=int(cfg.get("discovery.min_candidates", 15)),
                fixed=fixed, held=held, current=membership)
            if result is None:
                raise BrokerError(f"screener returned {len(rows)} rows, too few "
                                  "usable names — keeping the last universe")
            lev_cfg = cfg.get("discovery.leveraged", {}) or {}
            lev_basket = str(lev_cfg.get("basket", "leveraged"))
            lev_names = int(lev_cfg.get("names", 5))
            leveraged = None
            lev_error = None
            if (self._leveraged_screener is not None
                    and bool(lev_cfg.get("enabled", False)) and lev_names > 0):
                try:
                    universe = self._leveraged_screener(
                        direction=int(lev_cfg.get("direction", 1)),
                        multiple=int(lev_cfg.get("multiple", 3000)),
                        limit=lev_names)
                    leveraged = select_leveraged(
                        universe, names=lev_names,
                        held=held & set(current.baskets.get(lev_basket, ())))
                    if leveraged is None:
                        raise BrokerError(
                            f"leveraged plate returned {len(universe)} names, too "
                            "few — keeping the last leveraged list")
                except Exception as exc:
                    # the stock half is independent: keep last day's leveraged list
                    lev_error = str(exc)
                    self._alert(f"Daily leveraged ETF scan failed ({exc}) — keeping "
                                "the previous leveraged list.")
            result = replace(result, leveraged=leveraged)
            changed = write_baskets(self.baskets.path, current.values, result,
                                    rewrite=rewrite, leveraged_basket=lev_basket)
            if changed:
                self.baskets.reload()
        except Exception as exc:
            self._discovery_retry_at = now + retry
            self._alert(f"Daily stock scan failed ({exc}) — keeping the previous "
                        "stock list.")
            return {"error": str(exc)}
        self._discovery_day = day
        self._discovery_retry_at = None
        added = self._sync_universe()
        payload = {
            "as_of": to_utc_iso(now), "screened": result.screened,
            "active": list(result.active), "low_vol": list(result.low_vol),
            "high_vol": list(result.high_vol), "added": list(result.added),
            "removed": list(result.removed),
            "leveraged": list(result.leveraged) if result.leveraged is not None else None,
            "leveraged_error": lev_error, "rewrote": changed,
            "min_price": min_price, "min_market_cap": min_cap,
            "min_turnover_usd": min_turnover,
        }
        self.store.append("discovery_snapshot", payload, producer="discovery",
                          subject=day.isoformat(), effective_at=now)
        message = result.summary(day.isoformat()) + (
            f"; now tracking {len(added)} new ticker(s)" if added else "")
        log.info(message)
        self.notifier.notify(message, "control")
        return {**payload, "universe_added": added}

    # -- passive dreaming ----------------------------------------------------------

    def maybe_dream(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        """One report-only dream review per ET day, in the pre-open window.

        Starts after `dreaming.auto.run_after_et` and at least 30 minutes before
        the open, so a long reviewer call can never delay trading; any other
        time of day is skipped. While a staged version awaits approval the run
        is skipped (the memory chain allows one pending stage), and it resumes
        in the same window if the approval lands before the open. The next run
        starts `min_age_minutes` before the last run that reviewed cases,
        covering decisions that were too fresh for it without re-reviewing its
        set. A failed or empty day is not retried until the next window; notes
        stay staged and inert either way.
        """
        cfg = self.config
        if not (bool(cfg.get("dreaming.auto.enabled", False))
                and bool(cfg.get("agents.dream_reviewer.enabled", False))):
            return None
        now = now or self._now()
        et = to_et(now)
        run_after = str(cfg.get("dreaming.auto.run_after_et", "08:00"))
        try:
            hour, minute = (int(part) for part in run_after.split(":", 1))
        except ValueError:
            hour, minute = 8, 0
        if (et.hour, et.minute) < (hour, minute):
            return None
        open_dt = self.calendar.scheduled_session(et.date()).open_dt()
        if open_dt is not None and open_dt - et < DREAM_OPEN_MARGIN:
            return None
        day = et.date()
        runs = self.store.query(type="dream_run", limit=10)
        if self._dream_day == day or (
                runs and to_et(runs[0].recorded_at).date() == day):
            return None
        if staged_version(self.store) is not None:
            return None
        since = None
        for run in runs:
            reviewed = int((run.payload.get("counts") or {}).get("batches_ok") or 0)
            if reviewed > 0:
                # shortcut: a case in a partially failed batch is not retried;
                # switch to seen-case filtering if that ever matters
                min_age = int(cfg.get("dreaming.review.min_age_minutes",
                                      DEFAULT_MIN_AGE_MINUTES))
                since = run.recorded_at - timedelta(minutes=min_age)
                break
        self._dream_day = day
        try:
            result = self.dream.run(since=since, cutoff=now)
        except Exception as exc:  # auxiliary: a failed dream must not end a tick
            log.error("dream review failed", exc_info=True)
            self._alert(f"Dream review failed: {exc}")
            return {"error": str(exc)[:400]}
        status = str(result.get("status"))
        summary = {
            "status": status,
            "cases": len(result.get("case_ids") or []),
            "report_path": result.get("report_path"),
            "staged_version": result.get("staged_version"),
        }
        if status == "failed":
            self._alert(f"Dream review failed: {result.get('errors')}")
        elif status != "empty":
            message = f"Dream review: {status} · {summary['cases']} case(s)"
            if summary["staged_version"]:
                message += (f" · staged memory v{summary['staged_version']} "
                            f"(approve: python scripts/dream.py approve "
                            f"{summary['staged_version']})")
            if summary["report_path"]:
                message += f" · report {summary['report_path']}"
            self.notifier.notify(message, "control")
        return summary

    # -- steps -------------------------------------------------------------------

    def poll_feeds(self, *, now: datetime | None = None) -> dict[str, int]:
        """Poll connectors, then run each unprocessed item through the SAME
        laya → interpretation → trigger path the live loop uses. An item that
        already has an extraction record is never re-processed, so a restart
        neither duplicates evidence nor re-fires its trigger."""
        now = now or self._now()
        appended = self.feeds.poll_once()
        self._last_feed_poll = now
        limit = int(self.config.get("runtime.feed_scan_limit", 200))
        # Newest by event time first: a first poll can ingest an RSS backlog of
        # months-old wire items, and ingestion order alone would let them
        # consume the whole per-tick LLM budget while fresh news waits. The
        # window is applied AFTER sorting — a recorded_at window drops the
        # freshest items whenever one poll ingests more than the limit.
        pending = [rec for rec in self.store.query(type="feed_item", limit=10000)
                   if self.store.latest("extraction", subject=rec.id) is None]
        pending.sort(key=lambda rec: rec.effective_at, reverse=True)
        candidates = pending[:limit]
        # A backlog of old news can otherwise hold one synced tick for many
        # minutes (LLM calls), delaying risk exits and every later broker write.
        budget = float(self.config.get("runtime.feed_interpret_seconds", 120))
        deadline = time.monotonic() + budget
        interpreted = 0
        processed = 0
        for rec in candidates:
            if time.monotonic() >= deadline:
                break
            processed += 1
            self.triggers.on_feed_item(rec)
            self.laya.process(self.store, rec)
            iid = self.worker.interpret_item(rec)
            if iid is None:
                continue
            interp = self.store.get(iid)
            if interp is not None:
                self.triggers.on_interpretation(interp)
                interpreted += 1
        deferred = len(pending) - processed
        if deferred:
            log.info("feed interpretation deferred %d item(s) to the next tick", deferred)
        return {"appended": appended, "processed": processed,
                "interpreted": interpreted, "deferred": deferred}

    def spreads(self) -> dict[str, float | None]:
        """Top-of-book spread per name. An unavailable book is None (unknown),
        never 0 — the eligibility gate must not read a missing quote as free."""
        out: dict[str, float | None] = {}
        for ticker in self.tickers:
            try:
                out[ticker] = self.session.get_order_book(ticker).spread_bps
            except BrokerError as exc:
                log.warning("order book unavailable for %s: %s", ticker, exc)
                out[ticker] = None
        return out

    def bar_close(self, *, now: datetime | None = None) -> dict[str, Any]:
        """One completed bar: record klines → recompute clusters → rank → propose.
        Ranking reads only completed bars; the pipeline refuses a forming one."""
        now = now or self._now()
        snapshot = self.portfolio.snapshot()
        written = self.recorder.sweep(self.tickers, now=now)
        backfill = self.recorder.retry_backfill(now=now)
        correlation = self.correlation.refresh(self.tickers, now=now)
        rows = self.leaderboard.refresh(now=now, snapshot=snapshot, spreads=self.spreads(),
                                        clusters=correlation.clusters)
        fired = self.pipeline.on_bar_close(now=now)
        boundary = bar_boundary(now, self.calendar, self.recorder.period_minutes)
        out: dict[str, Any] = {
            "bar_end": to_utc_iso(boundary) if boundary else None,
            "new_bars": {t: len(b) for t, b in written.items()},
            "backfill": backfill,
            "rows": len(rows),
            "eligible": sum(1 for r in rows if r.eligible),
            "entry_ready": [r.ticker for r in rows if r.entry_ready],
            "clusters": dict(correlation.clusters),
            "degraded": list(correlation.degraded),
            "proposals": fired,
        }
        info = self.calendar.scheduled_session(to_et(now).date())
        close_dt = info.close_dt()
        if close_dt is not None and boundary == close_dt:
            out["daily_features"] = self.snapshot_daily_features(snapshot)
        return out

    def snapshot_daily_features(self, snapshot: Any) -> list[str]:
        """Daily feature snapshots at the session close: the equity curve and
        exposure accounting that measurement/digest read are written here."""
        if snapshot is None:
            return []
        day = to_et(self._now()).date()
        if self._feature_day == day:
            return []
        self._feature_day = day
        return [self.daily.compute(ticker, snapshot) for ticker in self.tickers]

    def _keep_quotes_fresh(self) -> None:
        """Called by QcaClient before every agent attempt: LLM waits run for
        minutes and blocked every other tick phase (312s quote gap, soak
        2026-11-19). Skipped while disconnected — ensure_fresh would otherwise
        pay the gateway's reconnect backoff once per attempt."""
        if self.portfolio.connected:
            self.portfolio.ensure_fresh()

    def run_cycles(self) -> list[str]:
        """Bound the LLM work inside one tick: cycles run synchronously for
        minutes each, and unbounded back-to-back cycles starved the tick loop —
        no quote refresh or bar close for 19 minutes during a live soak.
        The budget is wall time; at least one cycle always starts. Each cycle
        gets the remaining budget as a hard agent deadline, so one slow cycle
        cannot itself hold entries/exits for the whole tick. A cycle with less
        than `cycle_start_reserve_seconds` left would only buy deadline
        failures, so it stays queued for the next tick instead of starting."""
        cap = int(self.config.get("runtime.max_cycles_per_tick", 8))
        budget = float(self.config.get("runtime.cycles_budget_seconds", 240))
        reserve = float(self.config.get("runtime.cycle_start_reserve_seconds", 150))
        started = time.monotonic()
        deadline = started + budget
        ran: list[str] = []
        for _ in range(max(1, cap)):
            remaining = deadline - time.monotonic()
            if ran and remaining < reserve:
                log.info("cycle budget down to %.0fs (< %.0fs reserve) — "
                         "remaining cycles wait for the next tick", remaining, reserve)
                break
            cycle = self.triggers.dequeue()
            if cycle is None:
                break
            self.orchestrator.run(cycle, deadline=deadline)
            ran.append(cycle.cycle_id)
            # an entry approved mid-cycle reaches the broker now, not after the
            # rest of the tick's feed/cycle work
            self.execution.drain()
            self.portfolio.refresh()  # quotes/state must not age out while cycles hold the tick
        return ran

    def maybe_contest_flatten(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        """Contest-end flatten (P5): inside the last `flatten_lead_minutes` of the
        scored window, sell everything and pause entries so a late cycle cannot
        re-open a position. Gated by contest.auto_flatten; outside the regular
        session (or with the gate off) it only alerts — nothing can fill before
        scoring."""
        end = contest_end(self.config)
        if end is None:
            return None
        now = now or self._now()
        lead = timedelta(minutes=float(
            self.config.get("contest.flatten_lead_minutes", 15)))
        if now < end - lead:
            return None
        day = to_et(now).date()
        if self._contest_flatten_day == day:
            return None
        if not bool(self.config.get("contest.auto_flatten", False)):
            if self._contest_alert_day != day:
                self._contest_alert_day = day
                self._alert(f"Contest ends {end.isoformat()} and contest.auto_flatten "
                            "is off — flatten now, or enable it.")
            return {"action": "alert", "reason": "auto_flatten off"}
        if not self.calendar.is_regular_session(now):
            if self._contest_alert_day != day:
                self._contest_alert_day = day
                self._alert(f"Contest ends {end.isoformat()} while the market is "
                            "closed — nothing can fill before scoring, so the "
                            "flatten is skipped.")
            return {"action": "alert", "reason": "outside session"}
        self._contest_flatten_day = day
        result = self.controls.pause(variant="flatten", operator="contest_end")
        return {"action": "flattened", **result}

    def maybe_emit_digest(self, *, now: datetime | None = None) -> str | None:
        """Weekly digest (§16.5): after the close on the configured weekday,
        written to a repo file and Telegram. The stored digest record makes it
        exactly-once per date, even across restarts."""
        now = now or self._now()
        et = to_et(now)
        if et.isoweekday() != int(self.config.get("measurement.digest_weekday", 5)):
            return None
        if not self.calendar.is_trading_day(et.date()):
            return None
        close_dt = self.calendar.scheduled_session(et.date()).close_dt()
        if close_dt is None or et < close_dt:
            return None
        day_iso = et.date().isoformat()
        if self.store.latest("digest", subject=day_iso) is not None:
            return None
        cfg = self.config.current() if hasattr(self.config, "current") else self.config
        start = et.date() - timedelta(days=et.isoweekday() - 1)  # Monday of this week
        control = VirtualBook(self.store, cfg, self.calendar, now=self._now)
        spy = (VirtualBook(self.store, cfg, self.calendar, tickers=["SPY"], now=self._now)
               if cfg.get("measurement.control_spy_arm", True) else None)
        digest = generate_digest(self.store, cfg, self.calendar, control=control, spy=spy,
                                 start=start, end=et.date(), now=self._now)
        text = render_digest(digest)
        directory = Path(cfg.get("measurement.digest_dir", "data/digests"))
        if not directory.is_absolute():
            directory = REPO_ROOT / directory
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"digest-{day_iso}.txt"
        path.write_text(text, encoding="utf-8")
        self.store.append("digest", digest, producer="measurement", subject=day_iso,
                          effective_at=now)
        self.notifier.notify(text, "digest")
        return str(path)

    def poll_operator_commands(self) -> list[str]:
        """Telegram operator commands (§13). Runs even when the gateway is
        down — kill/flatten must never depend on broker reachability.

        Commands normally arrive from the background poller (the tick can take
        minutes); without one — tests, direct ticks — they are read here.
        Mutating commands execute on the tick thread so broker/store access
        stays single-threaded; /status answers on the poller from the cache."""
        if self._telegram is None:
            return []
        if not self._telegram_primed:
            self._telegram.drain()  # stale offline commands never fire on restart
            self._telegram_primed = True
            return []
        if self._poller is None:  # no background poller: read here as before
            for item in self._telegram.poll_commands():
                self._cmd_queue.put(item)
        handled: list[str] = []
        while True:
            try:
                command, arg = self._cmd_queue.get_nowait()
            except queue.Empty:
                break
            if self._dispatch_command(command, arg):
                handled.append(command)
        return handled

    def _dispatch_command(self, command: str, arg: str) -> bool:
        if command == "pause":
            variant = arg or "stop_entries"
            if variant not in ("stop_entries", "cancel_orders", "flatten"):
                self.notifier.notify(
                    "Usage: /pause stops new buys; /pause cancel_orders also "
                    "cancels open buy orders; /pause flatten also sells "
                    "everything.", "control")
                return False
            self.controls.pause(variant)
        elif command == "resume":
            self.controls.resume()
        elif command == "status":
            self.controls.status()
        elif command == "flatten":
            self.controls.flatten()
        elif command == "kill":
            self.controls.kill()
        else:
            self.notifier.notify(
                f"Unknown command /{command} — available: /pause, /resume, "
                "/status, /flatten, /kill.", "control")
            return False
        return True

    def _start_telegram_poller(self, interval: float = 5.0) -> None:
        """Read Telegram from a daemon thread so commands answer within seconds
        even while a tick is blocked on agents. Mutating commands are queued for
        the tick; /status replies immediately from the cached snapshot."""
        if self._telegram is None or self._poller is not None:
            return
        if not self._telegram_primed:
            self._telegram.drain()
            self._telegram_primed = True
        self._poller = threading.Thread(target=self._poll_telegram, args=(interval,),
                                        name="telegram-poller", daemon=True)
        self._poller.start()

    def _poll_telegram(self, interval: float) -> None:
        while not self._poller_stop.wait(interval):
            try:
                for command, arg in self._telegram.poll_commands():
                    if command == "status":
                        # no broker call here: the session stays tick-owned
                        self.controls.status(refresh=False)
                    else:
                        self._cmd_queue.put((command, arg))
            except Exception:  # a Telegram outage must not end the poller
                log.warning("telegram poll failed", exc_info=True)

    def tick(self, *, now: datetime | None = None) -> dict[str, Any]:
        now = now or self._now()
        report: dict[str, Any] = {"as_of": to_utc_iso(now)}
        report["operator_commands"] = self.poll_operator_commands()
        snapshot = self.portfolio.refresh()
        report["state_fresh"] = self.portfolio.is_fresh()
        if snapshot is None:
            report["skipped"] = "no portfolio snapshot — gateway down"
            return report
        added = self._sync_universe()
        if added:
            report["universe_added"] = added
        discovery = self.maybe_discover(now=now, snapshot=snapshot)
        if discovery is not None:
            report["discovery"] = discovery
        day = self.calendar.trading_session_date(now)
        if self._gap_day != day and self.calendar.is_regular_session(now):
            self._gap_day = day
            self.triggers.check_gaps(self.tickers)
        # Bar writes first: feed interpretation blocks on LLM agents for minutes,
        # and a bar close behind it used to stamp bars with the tick-start clock.
        boundary = bar_boundary(now, self.calendar, self.recorder.period_minutes)
        if boundary is not None and (self._last_bar is None or boundary > self._last_bar):
            report["bar_close"] = self.bar_close(now=now)
            self._last_bar = boundary
        if self._feed_due(now):
            report["feeds"] = self.poll_feeds(now=now)
        if (self._coverage_at is None
                or (now - self._coverage_at).total_seconds() >= 3600):
            self._coverage_at = now
            coverage = self.laya.coverage_warnings(
                self.store, self.tickers, self.feeds.health, now=now)
            if coverage:
                report["coverage_warnings"] = coverage
        self.triggers.poll()
        report["reviews"] = self.orchestrator.scheduled_reviews_due()
        report["horizon_reviews"] = self.orchestrator.horizon_reviews_due()
        report["mechanical_exits"] = self.mechanical.evaluate(
            skip_time_stop=self.triggers.pending_tickers({"horizon_review"}))
        report["risk"] = self.risk.evaluate()
        # Exits authored above submit now, not after the slow-lane cycles: a
        # queued cycle can hold the tick for minutes (live 2026-11-25: a stop
        # decision at 15:44:33Z only reached the broker after a 240s cycle).
        self.execution.drain()
        report["cycles"] = self.run_cycles()
        report["contest_end"] = self.maybe_contest_flatten(now=now)
        report["orders"] = self.execution.drain()
        self.execution.poll_orders()
        report["moo_exits"] = self.execution.submit_moo_exits()
        report["digest"] = self.maybe_emit_digest(now=now)
        report["liveness_alert"] = self.controls.check_liveness()
        report["dream"] = self.maybe_dream(now=now)
        return report

    def _feed_due(self, now: datetime) -> bool:
        interval = float(self.config.get("feeds.poll_interval_seconds", 60))
        return (self._last_feed_poll is None
                or (now - self._last_feed_poll).total_seconds() >= interval)

    # -- supervised loop -----------------------------------------------------------

    async def run(self, *, stop: asyncio.Event | None = None,
                  tick_seconds: float | None = None) -> None:
        interval = float(tick_seconds if tick_seconds is not None
                         else self.config.get("runtime.tick_seconds", 15))
        stop = stop if stop is not None else asyncio.Event()
        self.start()
        self._start_telegram_poller()
        try:
            while not stop.is_set():
                try:
                    self.tick()
                except Exception as exc:  # one bad tick must not end the supervised run
                    log.exception("runtime tick failed")
                    self._alert(f"The bot loop hit an error and will keep running: {exc}")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._poller_stop.set()


def build_live(*, config_path: str | Path = DEFAULT_CONFIG_PATH,
               secrets_path: str | Path = DEFAULT_SECRETS_PATH,
               store_path: str | Path | None = None) -> Runtime:
    """Live wiring: moomoo MCP proxy transport scoped to the pinned paper account."""
    manager = ConfigManager(config_path)
    cfg = manager.current()
    secrets = Secrets(secrets_path)
    session = BrokerSession(
        build_transport(cfg, secrets),
        rate_limiter=rate_limiter_from_config(cfg),
        backoff_seconds=cfg.get("broker.reconnect_backoff_seconds"))
    notifier = None
    telegram = None
    if cfg.get("notifications.telegram_enabled", False):
        token = secrets.get("telegram.bot_token")
        chat_id = secrets.get("telegram.chat_id")
        if token and chat_id:
            telegram = TelegramTransport(token, chat_id)
            notifier = TelegramNotifier(cfg, send=telegram.send)
        else:
            log.warning("notifications.telegram_enabled but telegram.bot_token/"
                        "chat_id missing from secrets — notifications log only")
    client = None
    api_key = secrets.get("qoder_cloud.api_key")
    if api_key:
        client = QcaClient(QcaTransport(cfg, api_key), BudgetLedger(cfg))
    else:
        log.warning("qoder_cloud.api_key missing — QCA agents disabled (abstain)")
    path = resolve_store_path(config_path, store_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return Runtime(EvidenceStore(path), manager, session, client=client,
                   notifier=notifier, telegram=telegram, secrets=secrets)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="moomoo-bot supervised paper runtime")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--secrets", default=str(DEFAULT_SECRETS_PATH))
    parser.add_argument("--store", default=None)
    parser.add_argument("--once", action="store_true", help="start, run one tick, print the report")
    parser.add_argument("--tick-seconds", type=float, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    runtime = None
    try:
        with single_instance_lock(resolve_store_path(args.config, args.store)):
            runtime = build_live(config_path=args.config, secrets_path=args.secrets,
                                 store_path=args.store)
            if args.once:
                started = runtime.start()
                report = runtime.tick()
                print(json.dumps({"start": started, "tick": report}, indent=2, default=str))
                return 0
            asyncio.run(runtime.run(tick_seconds=args.tick_seconds))
    except InstanceLockError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("interrupted — shutting down")
    finally:
        if runtime is not None:
            runtime.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())