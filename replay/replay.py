"""Standalone replay / paper-testing harness (Phase 5 prep).

Deletable by construction: nothing in src/moomoo_bot imports this file, it owns
no production state, and it writes only under replay/data + replay/reports.
Remove with:  rm -rf replay tests/test_replay_harness.py

Four modes, all reusing the production components unmodified (feeds -> Laya ->
interpretation -> triggers -> orchestrator -> validation -> execution ->
reconciliation):

  offline   default. FakeBroker, injected clock, isolated evidence DB, scenario
            prices/portfolio, scripted agents, deterministic failure injection.
            No network of any kind.
  bars      offline bar replay through the FULL Phase 5 runtime (runtime.Runtime
            via moomoo_bot.replay.BarReplay): bars -> eligibility -> scoring ->
            ranking -> entry pipeline -> sizing -> validation -> fills, plus the
            competition wall, cash floor, correlation caps and risk exits.
            Scenario-defined synthetic bars; in-memory store; never a broker.
  preflight read-only MCP check of the pinned paper account. Never orders.
  paper     real MCP paper book, real clock/quotes/cash/positions/fills. Needs
            an explicit --max-orders bound. Only the HARNESS_ACCOUNT book.

Limitations: scripted agents demonstrate mechanics, not model judgment; running
historical articles against today's paper market is a runtime test, not a
historical performance backtest; bar replays are one synthetic path, an upper
bound on edge, not an estimate.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.mcp import MCPClient
from moomoo_bot.broker.moomoo_mcp import MoomooMCPClient
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import Bar, BrokerError, NotConnectedError, OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, now_utc, parse_utc, to_et, to_utc_iso
from moomoo_bot.config import DEFAULT_CONFIG_PATH, ConfigManager, ConfigSnapshot, Secrets
from moomoo_bot.execution import TERMINAL_ORDER_STATES, ExecutionEngine
from moomoo_bot.feeds import FeedItem, FeedRunner
from moomoo_bot.interpret import (
    AgentError,
    BudgetLedger,
    InterpretationWorker,
    QcaClient,
)
from moomoo_bot.laya import Laya
from moomoo_bot.orchestrator import Orchestrator
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.replay import BarReplay
from moomoo_bot.store.decision_log import current_state
from moomoo_bot.store.schemas import RiskObservation, provenance_key
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.triggers import TriggerEngine
from moomoo_bot.validation import ProposalValidator

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(__file__).resolve().parent / "data"
REPORT_DIR = Path(__file__).resolve().parent / "reports"
SCENARIOS_PATH = Path(__file__).resolve().parent / "scenarios.yaml"

# The only book this harness may touch. It follows the current OAuth login's
# US paper test book (verified read-only 2026-11-18, flat). To move back to the
# other login's test book, set this to "5828025" and rerun the harness tests;
# both are US margin paper accounts (type 1, market 100).
HARNESS_ACCOUNT = "5827152"
HARNESS_MARKET = 100
COMPETITION_ACCOUNTS = frozenset({"5830191", "5829978"})

OFFICIAL_SOURCES = frozenset({"sec_filing", "earnings_release", "macro_official"})
# scenario keys that would fake price/cash/time — meaningless in paper mode
PAPER_FORBIDDEN_KEYS = ("clock", "faults")
MAX_CYCLES_PER_RUN = 50


class HarnessError(Exception):
    pass


class HarnessAccountError(HarnessError):
    """The requested account is not the one pinned harness-only paper book."""


# -- config ---------------------------------------------------------------------


def harness_config(overrides: dict[str, Any] | None = None) -> ConfigSnapshot:
    """Production config.yaml read-only + harness-local overrides. The account
    pin is replaced in the snapshot so no harness code path can even read the
    competition id; production config on disk is never written."""
    values = ConfigManager(DEFAULT_CONFIG_PATH).current().values
    values.setdefault("broker", {})["paper_acc_id"] = HARNESS_ACCOUNT
    for dotted, val in (overrides or {}).items():
        node = values
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = val
    return ConfigSnapshot(values)


# -- clock ----------------------------------------------------------------------


class ScriptClock:
    """Offline replay clock. Paper mode never uses one (real time only)."""

    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


# -- scripted agents ------------------------------------------------------------

DEFAULT_INTERPRETATION = {
    "relevant": True, "sentiment": "neutral", "category": "other",
    "thesis_impact": "no_effect", "importance": 0.3, "uncertainty": 0.4,
    "abstain": False, "supporting_evidence": [], "reasoning_summary": "scripted",
}


def _default_proposal(ticker: str) -> dict[str, Any]:
    return {"action": "hold", "ticker": ticker, "target_weight": 0.0,
            "thesis": "scripted thesis", "thesis_evidence_ids": ["@evidence"],
            "invalidation": "scripted invalidation", "horizon": "weeks",
            "confidence": 0.5, "cited_evidence_ids": ["@evidence"]}


class ScriptedTransport:
    """AgentTransport over per-step scenario scripts. "@evidence" resolves to the
    ids the orchestrator actually put in context, so citations stay valid."""

    def __init__(self, tokens: int = 120):
        self.script: dict[str, Any] = {}
        self.fail: set[str] = set()
        self.tokens = tokens
        self.calls: list[tuple[str, str]] = []

    def set_step(self, step: dict[str, Any]) -> None:
        self.script = dict(step.get("agent") or {})
        self.fail = set(step.get("agent_fail") or [])
        self.tokens = int(self.script.get("tokens", self.tokens))

    def dispatch(self, role: str, task: str, context: dict[str, Any],
                 timeout: float) -> tuple[dict[str, Any], int]:
        self.calls.append((role, task))
        if role in self.fail or task in self.fail:
            raise AgentError(f"harness fault: {role}/{task} unavailable")
        # a scheduled review fires for every held ticker, so a step script must
        # be able to answer per ticker instead of proposing one ticker's trade
        # in another ticker's cycle
        script = {**self.script,
                  **(self.script.get("by_ticker", {}) or {}).get(
                      str(context.get("ticker", "")), {})}
        out = script.get(task)
        if task == "interpret":
            out = {**DEFAULT_INTERPRETATION, **(out or {})}
        elif task == "propose":
            out = {**_default_proposal(str(context.get("ticker", ""))), **(out or {})}
        elif task == "analyze":
            if out is None:
                # contract-valid defaults (qoder-agents/contracts/*.schema.json)
                ticker = str(context.get("ticker", ""))
                if role == "fundamental_analyst":
                    out = {"ticker": ticker, "summary": "scripted",
                           "financial_health": {"assessment": "ok", "evidence_ids": []},
                           "positive_factors": [], "negative_factors": [],
                           "confidence": 0.5}
                else:
                    out = {"ticker": ticker, "summary": "scripted",
                           "material_events": [], "macro_backdrop": "",
                           "confidence": 0.5}
        elif task == "critique":
            out = out if out is not None else {
                "summary": "scripted critic", "failure_modes": [],
                "contradictory_evidence": [], "missing_assumptions": [],
                "evidence_gaps": [], "missing_evidence_queries": [],
                "severity": 0.0, "recommend_revision": False, "evidence_ids": []}
        elif task in ("revise", "repair"):
            out = out if out is not None else (context.get("proposal")
                                               or context.get("invalid_output"))
        elif out is None:
            out = {}
        return _resolve_evidence(out, context), self.tokens


def _context_evidence_ids(context: dict[str, Any]) -> list[str]:
    # only the cycle's own interpretations: retrieved quotes can be stamped at
    # the same instant the decision starts, which the citation validator rejects
    return list(dict.fromkeys(
        e["id"] for e in context.get("interpretations") or []
        if isinstance(e, dict) and "id" in e))


def _resolve_evidence(node: Any, context: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        return {k: _resolve_evidence(v, context) for k, v in node.items()}
    if isinstance(node, list):
        if "@evidence" in node:
            return [x for v in node for x in
                    (_context_evidence_ids(context) if v == "@evidence" else [v])]
        return [_resolve_evidence(v, context) for v in node]
    return node


# -- offline failure injection --------------------------------------------------


class FaultyTransport:
    """Scenario faults in front of FakeBroker. One-shot unless repeat: true.
    Quote timestamps are re-stamped onto the scenario clock so staleness is
    reproducible instead of depending on wall time."""

    def __init__(self, inner: Any, *, now: Callable[[], datetime]):
        self._inner = inner
        self._now = now
        self._faults: list[dict[str, Any]] = []
        self.fired: list[dict[str, Any]] = []

    def add(self, faults: list[dict[str, Any]] | None) -> None:
        self._faults.extend(dict(f) for f in faults or [])

    def _take(self, kind: str, **match: Any) -> dict[str, Any] | None:
        for i, fault in enumerate(self._faults):
            if fault.get("kind") != kind:
                continue
            if any(fault.get(k) != v for k, v in match.items()):
                continue
            if not fault.get("repeat"):
                self._faults.pop(i)
            self.fired.append(fault)
            return fault
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_quote(self, ticker: str):
        quote = self._inner.get_quote(ticker)
        fault = self._take("stale_quote", ticker=ticker)
        age = float(fault["age_seconds"]) if fault else 0.0
        return replace(quote, timestamp=self._now() - timedelta(seconds=age))

    def get_quotes(self, tickers: list[str]):
        return [self.get_quote(t) for t in tickers]

    def submit_order(self, req: OrderRequest):
        status = self._inner.submit_order(req)  # the broker really accepted it
        if self._take("lost_response") is not None:
            raise NotConnectedError("harness fault: response lost after broker accept")
        return status


# -- paper account guard --------------------------------------------------------


class PaperGuard:
    """Bounds live paper execution: the account pin is re-checked on every
    account-scoped call (reads, submits, cancels, modifies, reconnects) and the
    order count is capped, so a config/scenario/agent override attempt fails
    closed instead of trading another book."""

    def __init__(self, client: MoomooMCPClient, *, max_orders: int):
        self.client = client
        self.max_orders = max_orders
        self.submitted = 0

    def pinned(self) -> None:
        acc = str(getattr(self.client, "acc_id", None))
        market = int(getattr(self.client, "market_id", -1))
        if acc != HARNESS_ACCOUNT or market != HARNESS_MARKET:
            raise HarnessAccountError(
                f"account pin lost: {acc}/{market} != {HARNESS_ACCOUNT}/{HARNESS_MARKET}"
                " — refusing to call the broker")

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.client, name)
        if not callable(attr):
            return attr

        def guarded(*args, **kwargs):
            self.pinned()
            return attr(*args, **kwargs)

        return guarded

    def submit_order(self, req: OrderRequest):
        self.pinned()
        if self.submitted >= self.max_orders:
            raise BrokerError(
                f"harness order cap reached ({self.max_orders}) — refusing further "
                "paper orders; raise --max-orders only for a bounded smoke run")
        status = self.client.submit_order(req)
        self.submitted += 1
        return status


def check_account(account: str | None) -> str:
    """Reject every account except the pinned paper book, by id, before any
    connection is attempted."""
    acc = str(account) if account not in (None, "") else HARNESS_ACCOUNT
    if acc in COMPETITION_ACCOUNTS:
        raise HarnessAccountError(
            f"account {acc} is the Moomoo x Qoder competition book — production only, "
            "never this harness (see config/config.yaml broker.paper_acc_id)")
    if acc != HARNESS_ACCOUNT:
        raise HarnessAccountError(
            f"account {acc} is not authorized here: this harness trades only "
            f"{HARNESS_ACCOUNT} (US paper, market {HARNESS_MARKET})")
    return acc


def build_paper_client(*, account: str | None = None, max_orders: int = 0,
                       config: ConfigSnapshot | None = None,
                       secrets: Secrets | None = None) -> PaperGuard:
    """Harness-local transport. Credentials are read through the existing Secrets
    loader and are never printed, stored, or placed in agent context."""
    acc = check_account(account)
    config = config or harness_config()
    secrets = secrets or Secrets()
    url = config.get("broker.mcp_url")
    token = secrets.get("qoder_cloud.api_key")
    if not url:
        raise HarnessError("broker.mcp_url is unset — cannot reach the moomoo MCP proxy")
    if not token:
        raise HarnessError("qoder_cloud.api_key is unset in config/secrets.yaml")
    client = MoomooMCPClient(MCPClient(url, token), acc_id=acc, market_id=HARNESS_MARKET)
    return PaperGuard(client, max_orders=max_orders)


def verify_paper_account(guard: PaperGuard) -> dict[str, Any]:
    """Re-verify the exact book through sim_trade_account_list before execution
    is enabled. Missing, mismatched, competition, or unrecognized => fail closed."""
    guard.pinned()
    # harness-only read of the same tool connect() verifies against, so the
    # competition account_type is rejected explicitly rather than by id alone
    data = guard.client._call("sim_trade_account_list")
    rows = data.get("accounts") or []
    row = next((r for r in rows if str(r.get("account_id")) == HARNESS_ACCOUNT), None)
    if row is None:
        raise HarnessAccountError(
            f"account {HARNESS_ACCOUNT} not in this login's paper accounts "
            f"{[str(r.get('account_id')) for r in rows]} — refusing to trade")
    market = int(row.get("market_id", -1))
    acc_type = int(row.get("account_type", -1))
    if market != HARNESS_MARKET:
        raise HarnessAccountError(
            f"account {HARNESS_ACCOUNT} is market {market}, harness pins {HARNESS_MARKET}")
    if acc_type == 2:
        raise HarnessAccountError(
            f"account {HARNESS_ACCOUNT} reports competition account_type {acc_type} "
            "— refusing to trade the competition book")
    if acc_type != 1:
        raise HarnessAccountError(
            f"account {HARNESS_ACCOUNT} reports unrecognized account_type {acc_type} "
            "(expected 1 = paper margin) — failing closed")
    return {"account_id": str(row.get("account_id")),
            "account_title": row.get("account_title"),
            "account_type": acc_type, "market_id": market}


# -- bars mode: the full Phase 5 runtime over scenario bars ----------------------
#
# Reuses moomoo_bot.replay.BarReplay, which drives runtime.Runtime.tick() — the
# SAME integration the live loop runs (bars -> eligibility -> scoring -> ranking
# -> entry pipeline -> sizing -> validation -> execution -> risk exits). Nothing
# here re-implements scoring or risk; scenarios only supply data and assertions.


def _scenario_bar(ticker: str, end: datetime, *, open_: float, close: float,
                  volume: float) -> Bar:
    return Bar(ticker=ticker, start=end - timedelta(minutes=15), end=end,
               open=open_, high=round(max(open_, close) * 1.001, 4),
               low=round(min(open_, close) * 0.999, 4), close=close,
               volume=volume, turnover=volume * close, completed=True,
               period_minutes=15)


def scenario_bars(spec: dict[str, Any]) -> dict[str, list[Bar]]:
    """Deterministic 15-min session bars from plain scenario data.

    spec.days: ISO dates (default one normal session). Per ticker either
      independent: {start, step, wiggle, volume, seed}   — own random path
      shared:      {start, amp}                          — one common return
                   path scaled per name (rho = 1, momentum differs)
    spec.returns_seed / spec.returns_count shape the shared path;
    spec.thin_days: first N days trade tiny volume (ADDV gate fails closed).
    """
    import random

    cal = MarketCalendar()
    days = [parse_utc(d) if "T" in str(d) else
            datetime.fromisoformat(str(d)).replace(tzinfo=ET)
            for d in (spec.get("days") or ["2026-11-16"])]
    tickers = spec.get("tickers") or {}
    thin_days = int(spec.get("thin_days", 0))
    out: dict[str, list[Bar]] = {t: [] for t in tickers}
    shared_rng = random.Random(f"shared:{spec.get('returns_seed', 11)}")
    count = int(spec.get("returns_count", 26))
    for i, day in enumerate(days):
        info = cal.local_session(to_et(day).date())
        open_dt, close_dt = info.open_dt(), info.close_dt()
        if open_dt is None or close_dt is None:
            raise HarnessError(f"bars scenario: {day} is not a trading day")
        volume = 1_000.0 if i < thin_days else 2_000_000.0
        returns = [shared_rng.uniform(-0.004, 0.008) for _ in range(count)]
        for ticker, tspec in tickers.items():
            price = out[ticker][-1].close if out[ticker] else float(tspec.get("start", 100.0))
            rng = random.Random(f"{ticker}:{to_et(day).date().isoformat()}:{tspec.get('seed', 7)}")
            end = open_dt + timedelta(minutes=15)
            for r in returns:
                if end > close_dt:
                    break
                open_ = price
                if "amp" in tspec:
                    price = round(price * (1.0 + float(tspec["amp"]) * r), 4)
                else:
                    wiggle = float(tspec.get("wiggle", 0.01))
                    price = round(price + float(tspec.get("step", 0.05))
                                  + rng.uniform(-wiggle, wiggle) * price, 4)
                vol = volume if "amp" in tspec else round(
                    float(tspec.get("volume", volume)) * rng.uniform(0.7, 1.4), 0)
                out[ticker].append(_scenario_bar(ticker, end, open_=open_,
                                                 close=price, volume=vol))
                end += timedelta(minutes=15)
    return out


class BarsTransport:
    """Scripted agents for bar replays. The proposal asks for `target` (default
    50% — far above every cap) so any fill proves the deterministic sizing
    anchored the agent down; `hold: true` scripts patience instead. `fail`
    lists roles/tasks that raise AgentError (exits must survive without them)."""

    def __init__(self, target: float = 0.5, hold: bool = False,
                 fail: list[str] | None = None):
        self.target = float(target)
        self.hold = hold
        self.fail = set(fail or [])
        self.calls: list[tuple[str, str]] = []

    def _proposal(self, context: dict[str, Any], ids: list[str]) -> dict[str, Any]:
        quote = context.get("quote") or {}
        return {"action": "hold" if self.hold else "buy",
                "ticker": context.get("ticker", ""),
                "target_weight": 0.0 if self.hold else self.target,
                "thesis": "scripted bar-replay thesis",
                "thesis_evidence_ids": list(ids),
                "invalidation": "scripted invalidation", "horizon": "days",
                "confidence": 0.7, "cited_evidence_ids": list(ids),
                "reference_price": float(quote.get("price") or 100.0)}

    def dispatch(self, role: str, task: str, context: dict[str, Any],
                 timeout: float) -> tuple[dict[str, Any], int]:
        self.calls.append((role, task))
        if role in self.fail or task in self.fail:
            raise AgentError(f"harness fault: {role}/{task} unavailable")
        ticker = str(context.get("ticker", ""))
        if task in ("propose", "revise"):
            ids = [e["id"] for e in (context.get("evidence") or []) if "id" in e][:3]
            return self._proposal(context, ids), 100
        if task == "repair":
            return self._proposal(context, context.get("available_evidence_ids") or []), 100
        if task == "critique":
            return {"summary": "scripted critic", "failure_modes": [],
                    "contradictory_evidence": [], "missing_assumptions": [],
                    "evidence_gaps": [], "missing_evidence_queries": [],
                    "severity": 0.0, "recommend_revision": False, "evidence_ids": []}, 50
        if task == "assess_threshold":
            return {"ticker": "portfolio", "investigate": False, "risk_level": 0.0,
                    "reason": "scripted assessment", "trigger_type": "drawdown",
                    "evidence_ids": [], "abstain": False, "abstain_reason": None}, 50
        if role == "news_macro_analyst":
            return {"ticker": ticker, "summary": "ok", "material_events": [],
                    "macro_backdrop": "", "confidence": 0.5}, 10
        if role == "fundamental_analyst":
            return {"ticker": ticker, "summary": "ok",
                    "financial_health": {"assessment": "ok", "evidence_ids": []},
                    "positive_factors": [], "negative_factors": [], "confidence": 0.5}, 10
        return {"ticker": ticker, "trend": "sideways", "vwap_read": "",
                "momentum_read": "", "evidence_ids": [], "confidence": 0.5}, 10


def _bar_news(spec: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Scenario news with RECORDED interpretations (deterministic, no LLM):
    {at, tickers, title?, sentiment, importance, uncertainty, source}."""
    out = []
    for n in spec:
        at = parse_utc(str(n["at"]))
        for ticker in n.get("tickers") or []:
            title = str(n.get("title") or f"{ticker} catalyst")
            text = str(n.get("text") or title)
            out.append({"at": at,
                        "item": {"source": str(n.get("source", "news")),
                                 "tickers": [ticker], "title": title, "text": text,
                                 "normalized": text, "event_type": "news",
                                 "is_official": False, "url": ""},
                        "interpretation": {
                            "ticker": ticker, "relevant": True,
                            "sentiment": str(n.get("sentiment", "bullish")),
                            "category": "earnings", "thesis_impact": "supports",
                            "importance": float(n.get("importance", 0.8)),
                            "supporting_evidence": [title],
                            "uncertainty": float(n.get("uncertainty", 0.1)),
                            "abstain": False,
                            "reasoning_summary": "recorded scenario interpretation",
                            "source": str(n.get("source", "news"))}})
    return out


class BarRun:
    """One bars-mode scenario: synthetic path -> real Runtime -> report + audits."""

    def __init__(self, scenario: dict[str, Any]):
        self.scenario = scenario
        self.id = str(scenario.get("id", "bars"))
        spec = scenario.get("bars") or {}
        if not spec.get("tickers"):
            raise HarnessError(f"scenario {self.id}: bars mode needs bars.tickers")
        self.bars = scenario_bars(spec)
        self.config = harness_config(scenario.get("config") or {})
        agent = scenario.get("agent") or {}
        self.transport = BarsTransport(target=float(agent.get("target", 0.5)),
                                       hold=bool(agent.get("hold", False)),
                                       fail=list(agent.get("fail") or []))
        self.replay = BarReplay(self.bars, config=self.config,
                                news=_bar_news(scenario.get("news") or []),
                                transport=self.transport,
                                instruments=scenario.get("instruments"),
                                baskets=scenario.get("baskets"))
        self._seed(scenario.get("seed") or {})

    def _seed(self, seed: dict[str, Any]) -> None:
        """Pre-run state: holdings bought at the first bar, and risk observations
        stamped at the first boundary so the risk engine sees them on tick 1."""
        first = self.replay.boundaries[0]
        self.replay.broker.connect()  # seeding fills happen before runtime.start()
        for pos in seed.get("positions") or []:
            self.replay.broker.submit_order(OrderRequest(
                ticker=str(pos["ticker"]), side="buy", quantity=float(pos["quantity"]),
                order_type="market", client_order_id=f"harness-seed-{self.id}-{pos['ticker']}"))
        for obs in seed.get("risk_observations") or []:
            ticker = str(obs["ticker"])
            risk_type = str(obs.get("risk_type", "news_severity"))
            record = RiskObservation(
                ticker=ticker, scope="ticker", risk_type=risk_type,
                provenance=provenance_key(ticker, risk_type, str(obs.get("origin", "harness"))),
                severity=float(obs["severity"]), evidence_ids=[])
            self.replay.store.append("risk_observation", record.to_payload(),
                                     producer="harness", subject=ticker,
                                     effective_at=first, recorded_at=first)

    def run(self) -> dict[str, Any]:
        report = self.replay.run()
        report["agent_calls"] = len(self.transport.calls)
        # exits legitimately sell, so order-cap scenarios count buys, not fills
        report["buy_fills"] = sum(1 for f in report.get("fill_detail") or []
                                  if f.get("side") == "buy")
        report["audits"] = self.audits(report)
        report["reasons"] = self._reasons()
        return report

    def _reasons(self) -> list[str]:
        store = self.replay.store
        reasons = [t.payload.get("reason", "")
                   for t in store.query(type="decision_transition", limit=100000)]
        reasons += [t.payload.get("reason", "")
                    for t in store.query(type="order_transition", limit=100000)]
        # risk/pipeline notifications land in the notifier's log, not the decision log
        return reasons + list(self.replay.runtime.notifier.sent)

    def entry_triggers(self) -> list[dict[str, Any]]:
        out = []
        for rec in self.replay.store.query(type="decision", limit=100000):
            for trigger in (rec.payload.get("trigger") or {}).get("triggers") or []:
                if trigger.get("kind") == "leaderboard_entry":
                    out.append(trigger)
        return out

    def audits(self, report: dict[str, Any]) -> dict[str, bool]:
        """Leaderboard/risk invariants read back from the evidence store — the
        scenario declares which ones must hold via expect.audits."""
        store = self.replay.store
        triggers = self.entry_triggers()
        cap = float(self.config.get("leaderboard.sizing.max_target_weight", 0.08))
        max_new = int(self.config.get("leaderboard.entry.max_new_per_bar", 2))
        needed = int(self.config.get("leaderboard.entry.consecutive_bars", 2))
        per_bar: dict[str, int] = {}
        for t in triggers:
            per_bar[t["as_of"]] = per_bar.get(t["as_of"], 0) + 1
        anchored = [r.payload for r in store.query(type="extraction", limit=100000)
                    if r.payload.get("kind") == "entry_anchor"]
        fills = report.get("fill_detail") or []
        buys = [f for f in fills if f.get("side") == "buy"]
        out = {
            # every entry (buy) fill came from a ranked, sized leaderboard entry;
            # sell fills are deterministic exits and carry no entry triggers
            "all_fills_ranked": all(
                [t["kind"] for t in
                 (store.get(f["decision_id"]).payload.get("trigger") or {}).get("triggers", [])]
                == ["leaderboard_entry"] for f in buys) if buys else True,
            "entry_weights_capped": all(t["target_weight"] <= cap + 1e-9 for t in triggers),
            "agent_targets_anchored": bool(anchored) and all(
                a["sized_target_weight"] < a["agent_target_weight"] for a in anchored),
            "max_entries_per_bar": all(n <= max_new for n in per_bar.values()),
            "cash_floor_held": report.get("min_cash_pct", 1.0) >= float(
                self.config.get("leaderboard.cash.hard_floor_pct", 0.15)) - 1e-9,
        }
        # persistence is proven by the ranking record, not the trigger alone
        snaps = [r.payload for r in store.query(type="leaderboard_snapshot", limit=100000)]
        ready = [s for s in snaps if s.get("entry_ready")]
        out["rank_persistence"] = (not triggers) or (
            bool(ready) and all(s.get("persistence", 0) >= needed for s in ready))
        out["no_buy_fills"] = all(f["side"] == "sell" for f in fills) if fills else True
        out["news_block_recorded"] = any(
            r.payload.get("provenance", "").endswith(":leaderboard_news")
            for r in store.query(type="risk_observation", limit=100000))
        return out

    def close(self) -> None:
        self.replay.close()


# -- scenario feed --------------------------------------------------------------


class ScenarioStore(EvidenceStore):
    """EvidenceStore whose default `recorded_at` is the run's clock. Producers
    that stamp wall time themselves (laya) stay bitemporally consistent with a
    replayed clock, so their records can still be cited by a later decision.
    In paper mode `now` is `now_utc`, i.e. identical to the plain default."""

    def __init__(self, path: str | Path, now: Callable[[], datetime]):
        super().__init__(path)
        self._now = now

    def append(self, type: str, payload: dict[str, Any], *,
               recorded_at: datetime | None = None, **kwargs):
        return super().append(type, payload, recorded_at=recorded_at or self._now(),
                              **kwargs)


class ScenarioConnector:
    """Scenario articles as an ordinary feed connector, so ingestion goes through
    the production FeedRunner: effective_at stays the article's own publication
    time while recorded_at is the harness clock (real now in paper mode)."""

    def __init__(self, now: Callable[[], datetime]):
        self.name = "scenario"
        self._now = now
        self._pending: list[FeedItem] = []

    def push(self, articles: list[dict[str, Any]]) -> None:
        for a in articles:
            source = str(a.get("source", "news"))
            published = a.get("published")
            self._pending.append(FeedItem(
                source=source, tickers=list(a.get("tickers") or []),
                title=str(a.get("title", "")), raw=str(a.get("text", a.get("title", ""))),
                event_type=str(a.get("event_type", "news")),
                is_official=bool(a.get("is_official", source in OFFICIAL_SOURCES)),
                effective_at=parse_utc(published) if published else self._now(),
                url=str(a.get("url", ""))))

    def fetch(self) -> list[FeedItem]:
        out, self._pending = self._pending, []
        return out


# -- the run --------------------------------------------------------------------


class ReplayRun:
    def __init__(self, scenario: dict[str, Any], *, mode: str = "offline",
                 max_orders: int = 0, account: str | None = None,
                 store_path: str | Path | None = None):
        self.scenario = scenario
        self.id = str(scenario.get("id", "scenario"))
        self.mode = mode
        self.paper = mode == "paper"
        self.timeline: list[tuple[str, str]] = []
        self.cycles: list[dict[str, Any]] = []
        self.recoveries: list[dict[str, list[str]]] = []
        self.reviews: list[dict[str, Any]] = []
        self.alerts: list[str] = []
        self.account_info: dict[str, Any] | None = None
        self.foreign: dict[str, Any] = {}
        self.account_after: dict[str, Any] = {}
        self._crash = False
        self._seen_items: set[str] = set()
        self._build(max_orders=max_orders, account=account, store_path=store_path)

    # -- wiring -----------------------------------------------------------------

    def _build(self, *, max_orders: int, account: str | None,
               store_path: str | Path | None) -> None:
        scenario = self.scenario
        if self.paper:
            self._reject_offline_only(scenario)
            self.now: Callable[[], datetime] = now_utc
            overrides = {"triggers.news_settle_seconds": 2,
                         "triggers.news_settle_max_seconds": 4}
            overrides.update(scenario.get("config") or {})
            self.config = harness_config(overrides)
            self.guard = build_paper_client(account=account, max_orders=max_orders,
                                            config=self.config)
            self.store_path = store_path or (DATA_DIR / f"paper-{self.id}.sqlite3")
            transport: Any = self.guard
            limits = {"order": (self.config.get("broker.rate_limits.order_calls_per_30s", 10), 30.0),
                      "quote": (self.config.get("broker.rate_limits.quote_calls_per_30s", 30), 30.0)}
            session_kwargs: dict[str, Any] = {
                "rate_limiter": RateLimiter(limits),
                "backoff_seconds": self.config.get("broker.reconnect_backoff_seconds",
                                                   [1, 2, 5, 10, 30, 60])}
        else:
            start = scenario.get("clock")
            if not start:
                raise HarnessError(f"scenario {self.id}: offline mode needs a clock")
            clock = ScriptClock(parse_utc(start))
            self.now = clock
            self.clock = clock
            self.config = harness_config(scenario.get("config") or {})
            broker_spec = scenario.get("broker") or {}
            self.broker = FakeBroker(
                cash=float(broker_spec.get("cash", 100_000.0)),
                prices=dict(broker_spec.get("prices") or {}),
                **{k: v for k, v in (broker_spec.get("options") or {}).items()})
            self.faults = FaultyTransport(self.broker, now=clock)
            transport = self.faults
            self.store_path = store_path or (
                DATA_DIR / f"offline-{self.id}-{datetime.now().strftime('%Y%m%d%H%M%S%f')}.sqlite3")
            session_kwargs = {"rate_limiter": RateLimiter({"order": (1000, 30.0),
                                                           "quote": (1000, 30.0)}),
                              "backoff_seconds": [0], "sleep": lambda s: None}

        Path(self.store_path).parent.mkdir(parents=True, exist_ok=True)
        self.store = ScenarioStore(self.store_path, self.now)
        self.session = BrokerSession(transport, **session_kwargs)
        self.session.connect()
        self.calendar = MarketCalendar()
        if self.paper:
            self.account_info = verify_paper_account(self.guard)
            self._event(f"paper account verified: {self.account_info}")
            self.foreign = self._record_foreign()

        tickers = self.config.get("universe.tickers", [])
        self.portfolio = PortfolioState(
            self.session, self.store, tickers=tickers,
            stale_seconds=float(self.config.get("state.state_stale_seconds", 60)),
            calendar=self.calendar, now=self.now, alert=self.alerts.append)
        self.portfolio.refresh()
        self.laya = Laya(self.config)
        self.connector = ScenarioConnector(self.now)
        self.feeds = FeedRunner(self.store, {"scenario": self.connector}, now=self.now)
        self.ledger = BudgetLedger(self.config, now=self.now)
        self.transport = ScriptedTransport()
        self.client = QcaClient(self.transport, self.ledger)
        self.worker = InterpretationWorker(self.config, self.client, self.store,
                                           now=self.now, laya=self.laya)
        self.triggers = TriggerEngine(self.store, self.config, self.calendar, now=self.now)
        self._seed_positions()
        self._build_trading()
        self.submits_baseline = self._submit_count()

    def _reject_offline_only(self, scenario: dict[str, Any]) -> None:
        """Paper mode trades the real book at the real time: fictional clocks,
        cash, prices, seeded positions, and injected faults are all refused."""
        for key in PAPER_FORBIDDEN_KEYS:
            if scenario.get(key):
                raise HarnessError(f"scenario {self.id}: {key!r} is offline-only")
        broker_spec = scenario.get("broker") or {}
        for key in ("cash", "prices", "positions", "options"):
            if broker_spec.get(key):
                raise HarnessError(f"scenario {self.id}: broker.{key} is offline-only — "
                                   "paper mode uses real broker holdings and quotes")
        for step in scenario.get("steps") or []:
            for key in ("quotes", "faults"):
                if step.get(key):
                    raise HarnessError(
                        f"scenario {self.id}: step {key!r} is offline-only — the real "
                        "broker connection is never deliberately disrupted")

    def _seed_positions(self) -> None:
        for seed in (self.scenario.get("broker") or {}).get("positions") or []:
            ticker, qty = str(seed["ticker"]), float(seed["quantity"])
            self.session.submit_order(OrderRequest(
                ticker=ticker, side="buy", quantity=qty, order_type="market",
                client_order_id=f"harness-seed-{self.id}-{ticker}"))
            self._event(f"seeded {qty:g} {ticker}")
        if (self.scenario.get("broker") or {}).get("positions"):
            self.portfolio.refresh()

    def _build_trading(self) -> None:
        """(Re)build validator/execution/orchestrator. Called again on a scenario
        `restart` step so startup reconciliation runs against the same store."""
        self.validator = ProposalValidator(self.store, self.config, self.portfolio,
                                           self.calendar, now=self.now)
        self.engine = ExecutionEngine(self.store, self.session, self.portfolio,
                                      self.validator, self.calendar, self.config,
                                      now=self.now, alert=self.alerts.append)
        self.recoveries.append(self.engine.recover())
        self.orch = Orchestrator(self.store, self.config, self.client, self.portfolio,
                                 self.validator, self.engine, self.calendar,
                                 trigger_engine=self.triggers, now=self.now,
                                 alert=self.alerts.append)

    def _record_foreign(self) -> dict[str, Any]:
        """Account state the harness does not own. Reported, never cancelled,
        liquidated, or cleaned up: the harness only owns orders whose client id
        is in its own evidence store."""
        known = {r.payload.get("client_order_id")
                 for r in self.store.query(type="order", limit=10000)}
        open_orders = self.session.get_open_orders()
        return {
            "open_orders": [{"client_order_id": o.client_order_id,
                             "broker_order_id": o.broker_order_id, "state": o.state,
                             "remaining_qty": o.remaining_qty}
                            for o in open_orders if o.client_order_id not in known],
            "positions": [{"ticker": p.ticker, "quantity": p.quantity,
                           "avg_cost": p.avg_cost}
                          for p in self.session.get_positions()],
            "cash": self.session.get_account().cash,
            "trading_day": self.calendar.is_trading_day(to_et(self.now()).date()),
            "regular_session": self.calendar.is_regular_session(self.now()),
        }

    # -- steps ------------------------------------------------------------------

    def run(self) -> None:
        for i, step in enumerate(self.scenario.get("steps") or []):
            self._run_step(i, step)
            self._event(f"step {i} done: cash={self.summary()['cash']:.2f} "
                        f"positions={self.summary()['positions']}")
        if self.paper:
            self._settle()
            self.account_after = self._record_foreign()

    def _settle(self, attempts: int = 8, wait: float = 2.0) -> None:
        """Live paper fills land asynchronously (observed ~7s after the submit),
        so poll until every harness order is terminal. Otherwise the report shows
        a still-working order and cash frozen at the protection price."""
        for _ in range(attempts):
            self.engine.poll_orders()
            self.portfolio.refresh()
            working = [o for o in self._records("order")
                       if self.engine._order_state(o.id) not in TERMINAL_ORDER_STATES]
            if not working:
                return
            self._event(f"settling: {len(working)} order(s) still working")
            time.sleep(wait)

    def _run_step(self, index: int, step: dict[str, Any]) -> None:
        self.transport.set_step(step)
        self._crash = bool(step.get("crash"))
        if not self.paper:
            self.faults.add(step.get("faults"))
            for ticker, price in (step.get("quotes") or {}).items():
                self.broker.set_price(str(ticker), float(price))
        if step.get("articles"):
            self._ingest(step["articles"])
        self._wait(step)
        if step.get("restart"):
            self._event("restart: rebuilding execution engine (startup reconciliation)")
            self._build_trading()
        if step.get("run_cycles", True):
            self._run_cycles()

    def _wait(self, step: dict[str, Any]) -> None:
        """Offline: move the scenario clock. Paper: sleep the real settle window
        (shortened by harness config) — the clock is never accelerated."""
        advance = float(step.get("advance", 900))
        if self.paper:
            time.sleep(min(max(advance, 1.0), 5.0))
        else:
            # >= 1s so interpretations are recorded before the decision starts
            self.clock.advance(max(advance, 1.0))
        self.triggers.poll()
        for review in self.orch.scheduled_reviews_due():
            self.reviews.append({"at": to_utc_iso(self.now()), **review})
            self._event(f"scheduled review fired: {review['schedule_et']}")

    def _ingest(self, articles: list[dict[str, Any]]) -> None:
        self.connector.push(articles)
        added = self.feeds.poll_once()
        new = [r for r in self.store.query(type="feed_item", limit=10000)
               if r.id not in self._seen_items]
        self._seen_items.update(r.id for r in new)
        self._event(f"ingested {added} article(s), {len(new)} new feed_item(s), "
                    f"{self.feeds.health['scenario']['duplicates']} duplicate(s) skipped")
        for rec in new:
            self.laya.process(self.store, rec)
            self.triggers.on_feed_item(rec)
        for rec in new:
            extraction = self.store.latest("extraction", subject=rec.id)
            admitted = bool(extraction and extraction.payload.get("admitted"))
            iid = self.worker.interpret_item(rec) if admitted else None
            if iid:
                self.triggers.on_interpretation(self.store.get(iid))
            self._event(f"{rec.id[:8]} {rec.payload.get('source')} "
                        f"{rec.payload.get('tickers')} admitted={admitted} "
                        f"interpretation={(iid or 'none')[:8]}")

    def _run_cycles(self) -> None:
        while len(self.cycles) < MAX_CYCLES_PER_RUN:
            cycle = self.triggers.dequeue()
            if cycle is None:
                break
            self.portfolio.refresh()
            self.cycles.append({
                "cycle_id": cycle.cycle_id, "ticker": cycle.ticker, "lane": cycle.lane,
                "at": to_utc_iso(self.now()),
                "interpretation_ids": list(cycle.interpretation_ids),
                "source_item_ids": list(cycle.source_item_ids),
                "triggers": cycle.triggers,
            })
            self._event(f"cycle {cycle.ticker} lane={cycle.lane} "
                        f"triggers={[t.get('kind') for t in cycle.triggers]}")
            self.orch.run(cycle)
            self.engine.drain()
            if self._crash:
                # the process dies after the submit, before polling or the next
                # refresh: only a restart reconciliation can resolve the order
                self._event("crash: killed after drain, before poll_orders")
                return
            self.engine.poll_orders()
            self.portfolio.refresh()

    # -- observability ----------------------------------------------------------

    def _submit_count(self) -> int:
        if self.paper:
            return self.guard.submitted
        return int(self.broker.submit_count)

    def _records(self, type: str) -> list[Any]:
        return self.store.query(type=type, limit=10000)

    def summary(self) -> dict[str, Any]:
        snap = self.portfolio.snapshot()
        orders = self._records("order")
        # the engine's own state reader: the report must match what it believes
        order_states = [self.engine._order_state(o.id) for o in orders]
        decisions = self._records("decision")
        reasons = [t.payload.get("reason", "") for t in self._records("decision_transition")]
        reasons += [t.payload.get("reason", "") for t in self._records("order_transition")]
        reasons += list(self.alerts)
        filled = {}
        for o in orders:
            transitions = self.store.query(type="order_transition", subject=o.id, limit=100)
            last = transitions[0].payload if transitions else {}
            if last.get("filled_qty"):
                qty = filled.get(o.payload["ticker"], 0.0)
                filled[o.payload["ticker"]] = qty + float(last["filled_qty"])
        return {
            "articles": len(self._records("feed_item")),
            "duplicates": int(self.feeds.health["scenario"]["duplicates"]),
            "admitted": sum(1 for e in self._records("extraction")
                            if e.payload.get("admitted")),
            "interpretations": len(self._records("interpretation")),
            "cycles": len(self.cycles),
            "lanes": sorted(c["lane"] for c in self.cycles),
            "trigger_kinds": sorted({str(t.get("kind")) for c in self.cycles
                                     for t in c["triggers"]}),
            "reviews_fired": len(self.reviews),
            "decisions": len(decisions),
            "decision_states": sorted(current_state(self.store, d.id) for d in decisions),
            "intents": len(self._records("order_intent")),
            "orders": len(orders),
            "order_states": sorted(order_states),
            "fills": sum(1 for s in order_states if s == "filled"),
            "filled_qty": filled,
            "broker_submits": self._submit_count() - self.submits_baseline,
            "positions": {p.ticker: p.quantity for p in (snap.positions if snap else ())},
            "cash": float(snap.account.cash) if snap else 0.0,
            "blocked_tickers": sorted(self.engine.blocked_tickers),
            "reasons": reasons,
            "agent_calls": list(self.transport.calls),
            "recovery": self.recoveries,
            "recovery_matched": sum(len(r.get("matched") or []) for r in self.recoveries),
        }

    def trace(self) -> dict[str, Any]:
        """Everything the run recorded, read back out of the evidence store."""
        def rows(type: str, fields: tuple[str, ...]) -> list[dict[str, Any]]:
            out = []
            for r in self._records(type):
                row = {"id": r.id, "recorded_at": to_utc_iso(r.recorded_at),
                       "effective_at": to_utc_iso(r.effective_at),
                       "subject": r.subject, "producer": r.producer,
                       "links": r.links}
                row.update({f: r.payload.get(f) for f in fields})
                out.append(row)
            return out

        snap = self.portfolio.snapshot()
        return {
            "scenario": self.id, "mode": self.mode,
            "store": str(self.store_path),
            "config_hash": self.config.hash,
            "clock": {"start": self.scenario.get("clock"),
                      "now": to_utc_iso(self.now())},
            "account": self.account_info,
            "pre_existing": self.foreign,
            "account_after": self.account_after,
            "timeline": [{"at": at, "event": text} for at, text in self.timeline],
            "cycles": self.cycles,
            "reviews": self.reviews,
            "recoveries": self.recoveries,
            "alerts": self.alerts,
            "faults_fired": self.faults.fired if not self.paper else [],
            "feed_items": rows("feed_item", ("source", "tickers", "title", "event_type",
                                             "is_official", "url")),
            "extractions": rows("extraction", ("admitted", "reason", "entities",
                                               "keywords", "topics")),
            "interpretations": rows("interpretation", ("ticker", "relevant", "sentiment",
                                                       "category", "thesis_impact",
                                                       "importance", "uncertainty",
                                                       "abstain", "token_usage",
                                                       "reasoning_summary")),
            "agent_outputs": [r.payload for r in self._records("extraction")
                              if r.payload.get("kind") in ("agent_output", "agent_usage",
                                                           "targeted_retrieval")],
            "proposals": rows("proposal", ("action", "ticker", "target_weight",
                                           "confidence", "reference_price", "thesis",
                                           "cited_evidence_ids", "order_type")),
            "decisions": rows("decision", ("ticker", "trigger", "evidence_ids")),
            "decision_transitions": rows("decision_transition", ("from_state", "to_state",
                                                                 "actor", "reason")),
            "order_intents": rows("order_intent", ("decision_id", "ticker", "side",
                                                   "quantity", "order_type", "limit_price",
                                                   "client_order_id", "attempt",
                                                   "reference_price", "expires_at")),
            "orders": rows("order", ("client_order_id", "decision_id", "ticker", "side",
                                     "quantity", "order_type", "limit_price", "attempt",
                                     "queued_moo", "priority")),
            "order_transitions": rows("order_transition", ("from_state", "to_state",
                                                           "actor", "reason", "filled_qty",
                                                           "avg_fill_price", "fees",
                                                           "broker_order_id")),
            "theses": rows("thesis", ("ticker", "thesis_text", "status", "invalidated_by")),
            "risk_observations": rows("risk_observation", ("ticker", "risk_type",
                                                           "severity", "provenance")),
            "quotes": rows("quote", ("tickers", "price", "quote_type")),
            "final": {"cash": snap.account.cash if snap else None,
                      "equity": snap.account.equity if snap else None,
                      "positions": [{ "ticker": p.ticker, "quantity": p.quantity,
                                      "avg_cost": p.avg_cost, "market_val": p.market_val}
                                    for p in (snap.positions if snap else ())]},
        }

    def _event(self, text: str) -> None:
        self.timeline.append((to_utc_iso(self.now()), text))

    def close(self) -> None:
        self.store.close()


# -- expectations ---------------------------------------------------------------


def check_expectations(expect: dict[str, Any], summary: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for key, wanted in expect.items():
        if key == "reasons_contain":
            joined = "\n".join(summary.get("reasons") or [])
            for needle in wanted:
                out.append({"key": f"reasons_contain {needle!r}", "expected": True,
                            "observed": needle in joined,
                            "pass": needle in joined})
            continue
        if key == "audits":
            observed = summary.get("audits") or {}
            for name, flag in wanted.items():
                ok = bool(observed.get(name)) == bool(flag)
                out.append({"key": f"audit {name}", "expected": flag,
                            "observed": observed.get(name), "pass": ok})
            continue
        if key == "no_fills_for":
            observed = sorted({f["ticker"] for f in summary.get("fill_detail") or []}
                              & set(wanted))
            out.append({"key": key, "expected": [], "observed": observed,
                        "pass": not observed})
            continue
        if key == "decision_kinds":
            observed = summary.get("decision_kinds") or {}
            ok = all(observed.get(k, 0) >= v for k, v in wanted.items())
            out.append({"key": key, "expected": wanted, "observed": observed, "pass": ok})
            continue
        # numeric bounds: "min_cash_pct>=" / "fills<=" style keys
        op = next((s for s in (">=", "<=") if key.endswith(s)), None)
        if op:
            base = key[:-2]
            observed = summary.get(base)
            ok = observed is not None and (observed >= wanted if op == ">="
                                           else observed <= wanted)
            out.append({"key": key, "expected": wanted, "observed": observed, "pass": bool(ok)})
            continue
        if key not in summary:
            out.append({"key": key, "expected": wanted, "observed": None,
                        "pass": False, "note": "unknown expectation key"})
            continue
        observed = summary[key]
        if key == "cash":
            ok = abs(float(observed) - float(wanted)) < 0.01
        elif key in ("positions", "filled_qty"):
            ok = {str(k): float(v) for k, v in observed.items()} == \
                 {str(k): float(v) for k, v in wanted.items()}
        elif key in ("decision_states", "order_states", "blocked_tickers"):
            ok = sorted(observed) == sorted(wanted)
        else:
            ok = observed == wanted
        out.append({"key": key, "expected": wanted, "observed": observed, "pass": bool(ok)})
    return out


def render_report(results: list[dict[str, Any]], *, mode: str) -> str:
    lines = [f"moomoo-bot replay harness — mode={mode}",
             f"run at {to_utc_iso(now_utc())}", ""]
    for result in results:
        verdict = "PASS" if result["failed"] == 0 else "FAIL"
        s = result["summary"]
        lines.append(f"=== {result['scenario']} [{verdict}] "
                     f"({result['failed']} failed / {result['checked']} checked) ===")
        lines.append(f"store: {result['store']}")
        lines.append(f"articles={s['articles']} (+{s['duplicates']} duplicates) "
                     f"admitted={s['admitted']} interpretations={s['interpretations']} "
                     f"cycles={s['cycles']} reviews={s['reviews_fired']}")
        lines.append(f"decisions={s['decisions']} {s['decision_states']} "
                     f"intents={s['intents']} orders={s['orders']} {s['order_states']} "
                     f"fills={s['fills']} broker_submits={s['broker_submits']}")
        lines.append(f"cash={s['cash']:.2f} positions={s['positions']} "
                     f"blocked={s['blocked_tickers']}")
        if result.get("account"):
            lines.append(f"account: {result['account']}")
        if result.get("pre_existing"):
            lines.append(f"pre-existing account state (left untouched): "
                         f"{json.dumps(result['pre_existing'], default=str)}")
        if result.get("account_after"):
            lines.append(f"account state after run: "
                         f"{json.dumps(result['account_after'], default=str)}")
        lines.append("expected vs observed:")
        for check in result["checks"]:
            mark = "PASS" if check["pass"] else "FAIL"
            note = f" ({check['note']})" if check.get("note") else ""
            lines.append(f"  {mark} {check['key']:<28} "
                         f"expected={check['expected']!r} observed={check['observed']!r}{note}")
        if not result["checks"]:
            lines.append("  (scenario declares no expectations)")
        lines.append("timeline:")
        lines.extend(f"  [{e['at']}] {e['event']}" for e in result["trace"]["timeline"])
        lines.append("")
    failed = sum(r["failed"] for r in results)
    lines.append(f"{len(results)} scenario(s), {failed} failed expectation(s)")
    lines.append("Scripted agents demonstrate mechanics, not model judgment. Historical "
                 "articles against today's paper market are a runtime test, not a "
                 "historical performance backtest.")
    lines.append(f"Reports: {REPORT_DIR}   Evidence/intents: {DATA_DIR}")
    lines.append("Remove this harness with: rm -rf replay tests/test_replay_harness.py")
    return "\n".join(lines)


# -- scenarios + CLI ------------------------------------------------------------


def load_scenarios(*paths: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for path in paths:
        if not path.exists():
            continue
        with path.open("r", encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        for scenario in doc.get("scenarios") or []:
            out[str(scenario["id"])] = scenario
    return out


def _select(names: str | None, scenarios: dict[str, dict[str, Any]],
            mode: str) -> list[dict[str, Any]]:
    if not names:
        # an unlisted run never picks up a live-book scenario by accident
        return [s for s in scenarios.values() if (s.get("mode") or "offline") == mode]
    out = []
    for name in [n.strip() for n in names.split(",") if n.strip()]:
        if name not in scenarios:
            raise HarnessError(f"unknown scenario {name!r}; available: "
                               f"{', '.join(scenarios)}")
        scenario = scenarios[name]
        declared = scenario.get("mode") or "offline"
        if declared != mode:
            raise HarnessError(
                f"scenario {name} is mode: {declared} but this command runs {mode}")
        out.append(scenario)  # repeats and reordering are allowed on purpose
    return out


def _run_scenarios(selected: list[dict[str, Any]], *, mode: str, max_orders: int,
                   account: str | None, report_name: str) -> int:
    results = []
    for scenario in selected:
        run = ReplayRun(scenario, mode=mode, max_orders=max_orders, account=account)
        try:
            run.run()
            summary = run.summary()
            trace = run.trace()
        finally:
            run.close()
        checks = check_expectations(scenario.get("expect") or {}, summary)
        results.append({
            "scenario": scenario["id"], "summary": summary, "trace": trace,
            "checks": checks, "failed": sum(1 for c in checks if not c["pass"]),
            "checked": len(checks), "store": str(run.store_path),
            "account": trace.get("account"), "pre_existing": trace.get("pre_existing"),
            "account_after": trace.get("account_after"),
        })
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = REPORT_DIR / f"{report_name}-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    for result in results:
        name = result["scenario"]
        (out_dir / f"{name}.trace.json").write_text(
            json.dumps(result["trace"], indent=2, default=str), encoding="utf-8")
    report = render_report(results, mode=mode)
    (out_dir / "report.txt").write_text(report, encoding="utf-8")
    print(report)
    print(f"\nreport: {out_dir / 'report.txt'}")
    return 1 if any(r["failed"] for r in results) else 0


def render_bars_report(results: list[dict[str, Any]]) -> str:
    lines = ["moomoo-bot replay harness — mode=bars (full Phase 5 runtime, synthetic bars)",
             f"run at {to_utc_iso(now_utc())}", ""]
    for result in results:
        verdict = "PASS" if result["failed"] == 0 else "FAIL"
        s = result["summary"]
        lines.append(f"=== {result['scenario']} [{verdict}] "
                     f"({result['failed']} failed / {result['checked']} checked) ===")
        lines.append(f"bars={s['bars']} days={s['days']} tickers={s['tickers']} "
                     f"capital={s['capital']:.0f} final_equity={s['final_equity']:.2f}")
        lines.append(f"orders={s['orders']} fills={s['fills']} decisions={s['decisions']} "
                     f"kinds={s['decision_kinds']} agent_calls={s['agent_calls']}")
        lines.append(f"cash avg={s['avg_cash_pct']:.3f} min={s['min_cash_pct']:.3f} "
                     f"max_single={s['max_single_pct']:.3f}")
        lines.append("expected vs observed:")
        for check in result["checks"]:
            mark = "PASS" if check["pass"] else "FAIL"
            lines.append(f"  {mark} {check['key']:<28} "
                         f"expected={check['expected']!r} observed={check['observed']!r}")
        if not result["checks"]:
            lines.append("  (scenario declares no expectations)")
        lines.append("")
    failed = sum(r["failed"] for r in results)
    lines.append(f"{len(results)} scenario(s), {failed} failed expectation(s)")
    lines.append("Scripted agents demonstrate mechanics, not model judgment. One synthetic "
                 "path through the live code — an upper bound on edge, not an estimate.")
    lines.append(f"Reports: {REPORT_DIR}")
    lines.append("Remove this harness with: rm -rf replay tests/test_replay_harness.py")
    return "\n".join(lines)


def _run_bar_scenarios(selected: list[dict[str, Any]], *, report_name: str) -> int:
    results = []
    for scenario in selected:
        run = BarRun(scenario)
        try:
            summary = run.run()
            trace = {"scenario": run.id, "config_hash": run.config.hash,
                     "boundaries": [to_utc_iso(b) for b in run.replay.boundaries],
                     "entry_triggers": run.entry_triggers(),
                     "fill_detail": summary.get("fill_detail"),
                     "audits": summary.get("audits"),
                     "equity_curve": summary.get("equity_curve"),
                     "vs_control": summary.get("vs_control")}
        finally:
            run.close()
        checks = check_expectations(scenario.get("expect") or {}, summary)
        results.append({"scenario": run.id, "summary": summary, "trace": trace,
                        "checks": checks, "failed": sum(1 for c in checks if not c["pass"]),
                        "checked": len(checks)})
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = REPORT_DIR / f"{report_name}-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    for result in results:
        (out_dir / f"{result['scenario']}.trace.json").write_text(
            json.dumps(result["trace"], indent=2, default=str), encoding="utf-8")
    report = render_bars_report(results)
    (out_dir / "report.txt").write_text(report, encoding="utf-8")
    print(report)
    print(f"\nreport: {out_dir / 'report.txt'}")
    return 1 if any(r["failed"] for r in results) else 0


def _preflight(account: str | None) -> int:
    """Read-only: verify the pinned account and read broker state. No orders."""
    guard = build_paper_client(account=account, max_orders=0)
    try:
        guard.client.connect()
        info = verify_paper_account(guard)
        cash = guard.client.get_account()
        positions = guard.client.get_positions()
        open_orders = guard.client.get_open_orders()
        state = guard.client.get_market_state(to_et(now_utc()).date())
        quote = guard.client.get_quote("NVDA")
    finally:
        guard.client.close()
    print("read-only MCP preflight — no orders submitted (order cap 0)")
    print(f"account: {info}")
    print(f"cash={cash.cash:.2f} equity={cash.equity:.2f} buying_power={cash.buying_power:.2f}")
    print("positions (left untouched):")
    for p in positions:
        print(f"  {p.ticker} qty={p.quantity:g} avg_cost={p.avg_cost:.4f} "
              f"market_val={p.market_val:.2f}")
    print(f"open orders (left untouched): {len(open_orders)}")
    for o in open_orders:
        print(f"  {o.client_order_id or '(none)'} broker={o.broker_order_id} "
              f"state={o.state} remaining={o.remaining_qty:g}")
    print(f"market state today: {state}")
    print(f"regular session now: {MarketCalendar().is_regular_session(now_utc())}")
    print(f"NVDA quote: {quote.price} at {to_utc_iso(quote.timestamp)} ({quote.quote_type})")
    print("\npaper execution stays disabled until: replay.py paper --max-orders N")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="replay.py", description=__doc__.split("\n")[0],
        epilog="Remove this harness with: rm -rf replay tests/test_replay_harness.py")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("list", "list scenario ids"),
                            ("run", "offline replay (default; no network, no orders)"),
                            ("bars", "offline bar replay through the full Phase 5 runtime"),
                            ("preflight", "read-only MCP account/quote check; never orders"),
                            ("paper", "live MCP paper execution on HARNESS_ACCOUNT (explicit)")):
        p = sub.add_parser(name, help=help_text)
        if name != "preflight":
            p.add_argument("--scenario", help="comma-separated ids; repeats/reorder allowed")
        p.add_argument("--scenarios", type=Path, help="extra scenario YAML to merge")
        if name in ("preflight", "paper"):
            p.add_argument("--account", help=f"must be {HARNESS_ACCOUNT}; anything else is refused")
        if name == "paper":
            p.add_argument("--max-orders", type=int, required=True,
                           help="hard cap on paper orders for this run")
    args = parser.parse_args(argv)

    paths = [SCENARIOS_PATH] + ([args.scenarios] if getattr(args, "scenarios", None) else [])
    scenarios = load_scenarios(*paths)
    if args.command == "list":
        for sid, s in scenarios.items():
            print(f"{sid:<24} [{s.get('mode') or 'offline'}] {s.get('description', '')}")
        return 0
    if args.command == "preflight":
        return _preflight(args.account)
    if args.command == "bars":
        selected = _select(getattr(args, "scenario", None), scenarios, "bars")
        return _run_bar_scenarios(selected, report_name="bars")
    selected = _select(getattr(args, "scenario", None), scenarios,
                       "paper" if args.command == "paper" else "offline")
    if args.command == "paper":
        if args.max_orders < 1:
            raise HarnessError("--max-orders must be >= 1 for paper execution")
        print(f"paper execution ENABLED on account {check_account(args.account)}, "
              f"market {HARNESS_MARKET}, capped at {args.max_orders} order(s)")
        return _run_scenarios(selected, mode="paper", max_orders=args.max_orders,
                              account=args.account, report_name="paper")
    return _run_scenarios(selected, mode="offline", max_orders=0,
                          account=None, report_name="offline")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (HarnessError, BrokerError) as exc:
        print(f"harness refused to run: {exc}", file=sys.stderr)
        sys.exit(2)
