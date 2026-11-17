"""Orchestrator, decision agents, critic loop, decision lifecycle, thesis log,
cost governor (PRD §7/§8/§11/§12/§14, plan S12).

Implements S9's CycleRunner protocol. Agents only ever receive an application-
built context dict and return structured results — they are never handed the
execution engine or config write access, so they cannot place orders or edit
config (§7). Budgets are independent allowances enforced as legal state
transitions (§14): one critic pass, one revision, one schema repair, transport
retries — none consumes another. A failed cycle never auto-requeues.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .calendar import MarketCalendar, resolve_et_schedule
from .clock import now_utc, parse_utc, to_et
from .config import ConfigSnapshot
from .interpret import AgentError, QcaClient
from .portfolio import PortfolioState
from .risk import aggregate_risk
from .store import retrieval
from .store.decision_log import append_transition, create_decision, current_state
from .store.schemas import TERMINAL_DECISION_STATES, SchemaError, Thesis
from .store.store import EvidenceStore
from .triggers import CycleInput
from .validation import ProposalValidator

log = logging.getLogger(__name__)


class _CycleBudgetExceeded(Exception):
    """The cycle's own token allowance (§12) is spent — abandon, don't dispatch."""


_STOP = object()  # critic loop says: do not validate this cycle


@dataclass
class _Cycle:
    """Per-cycle state: pinned config, allowance, and per-role usage (§12)."""

    decision_id: str
    ticker: str
    cycle_id: str
    config: ConfigSnapshot
    timeout: float
    budget: int | None
    available_evidence_ids: list[str]
    reference_price: float | None = None
    tokens: int = 0
    per_role: dict[str, int] = field(default_factory=dict)


class ContextBuilder:
    """§7/§12: evidence + interpretations + features + portfolio + prior thesis
    + current risk level, with the effective-config hash + values embedded.
    No credential or account identifier ever enters the context (§17.3)."""

    def __init__(self, store: EvidenceStore, portfolio: PortfolioState, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._portfolio = portfolio
        self._now = now

    def build(self, cycle: CycleInput, config: ConfigSnapshot) -> dict[str, Any]:
        ticker = cycle.ticker
        snap = self._portfolio.snapshot()
        features = self._store.latest("feature_snapshot", subject=ticker)
        thesis = self._store.latest("thesis", subject=ticker)
        R, scores = aggregate_risk(self._store, ticker, self._now(), config)
        portfolio_facts = None
        if snap is not None:
            portfolio_facts = {
                "as_of": snap.as_of.isoformat(), "state_version": snap.state_version,
                "cash": snap.account.cash, "equity": snap.account.equity,
                "market_val": snap.account.market_val,
                "positions": [{"ticker": p.ticker, "quantity": p.quantity,
                               "market_val": p.market_val, "avg_cost": p.avg_cost}
                              for p in snap.positions],
                "fresh": snap.is_fresh(self._now(), config.get("state.state_stale_seconds", 60)),
            }
        return {
            "cycle_id": cycle.cycle_id, "ticker": ticker, "lane": cycle.lane,
            "config": config.as_dict(),
            "evidence": retrieval.search_evidence(self._store, ticker=ticker, limit=50),
            "interpretations": retrieval.get_evidence(self._store, cycle.interpretation_ids),
            "features": features.payload if features else None,
            "portfolio": portfolio_facts,
            "prior_thesis": thesis.payload if thesis else None,
            "risk_level": R,
            "risk_observations": {k: {"score": v["score"], "risk_type": v["risk_type"]}
                                  for k, v in scores.items()},
        }


class ThesisLog:
    """§11: append-only active/invalidated/superseded lifecycle. Invalidation
    records which condition fired + against which evidence; an invalidated
    thesis whose position is still open is flagged, not silently inconsistent."""

    def __init__(self, store: EvidenceStore, portfolio: PortfolioState, *,
                 now: Callable[[], datetime] = now_utc):
        self._store = store
        self._portfolio = portfolio
        self._now = now

    def active(self, ticker: str):
        rec = self._store.latest("thesis", subject=ticker)
        if rec is not None and rec.payload.get("status") == "active":
            return rec
        return None

    def record(self, payload: dict[str, Any], decision_id: str) -> str:
        ticker = payload["ticker"]
        prior = self.active(ticker)
        thesis = Thesis(
            ticker=ticker, thesis_text=payload["thesis"], assumptions=[],
            supporting_evidence_ids=list(payload.get("thesis_evidence_ids", [])),
            invalidation_conditions=[payload["invalidation"]], status="active",
        )
        return self._store.append(
            "thesis", thesis.to_payload(), producer="orchestrator", subject=ticker,
            supersedes=prior.id if prior else None, recorded_at=self._now(),
            links=[{"rel": "decision", "id": decision_id}],
        )

    def invalidate(self, ticker: str, condition: str, evidence_ids: list[str]) -> str | None:
        prior = self.active(ticker)
        if prior is None:
            return None
        thesis = Thesis(
            ticker=ticker, thesis_text=prior.payload["thesis_text"],
            assumptions=list(prior.payload.get("assumptions", [])),
            supporting_evidence_ids=list(prior.payload.get("supporting_evidence_ids", [])),
            invalidation_conditions=list(prior.payload.get("invalidation_conditions", [])),
            status="invalidated", invalidated_by=condition,
            invalidation_evidence_ids=evidence_ids,
        )
        tid = self._store.append(
            "thesis", thesis.to_payload(), producer="orchestrator", subject=ticker,
            supersedes=prior.id, recorded_at=self._now(),
        )
        snap = self._portfolio.snapshot()
        open_qty = next((p.quantity for p in snap.positions if p.ticker == ticker), 0.0) if snap else 0.0
        if open_qty > 0:
            log.warning("invalidated-but-open thesis flag: %s position qty=%s still open", ticker, open_qty)
            self._store.append("thesis_update",
                               {"thesis_id": tid, "ticker": ticker, "flag": "invalidated_but_open",
                                "open_quantity": open_qty, "condition": condition},
                               producer="orchestrator", subject=ticker, recorded_at=self._now())
        return tid


class Orchestrator:
    """S9 CycleRunner implementation. Sequences analysts → research-and-decision
    → critic (one revision) → validation → approval → S11 hand-off."""

    def __init__(self, store: EvidenceStore, config: Any, client: QcaClient,
                 portfolio: PortfolioState, validator: ProposalValidator,
                 execution: Any, calendar: MarketCalendar, *,
                 trigger_engine: Any = None,
                 now: Callable[[], datetime] = now_utc,
                 alert: Callable[[str], None] | None = None):
        self._store = store
        self._config = config
        self._client = client
        self._portfolio = portfolio
        self._validator = validator
        self._execution = execution
        self._calendar = calendar
        self._triggers = trigger_engine
        self._now = now
        self._alert = alert
        self._builder = ContextBuilder(store, portfolio, now=now)
        self._thesis = ThesisLog(store, portfolio, now=now)
        self._reviews_fired: set[tuple[str, str]] = set()

    def _current_config(self) -> ConfigSnapshot:
        # a cycle grabs the snapshot once at start and validates against it for
        # its whole lifetime (§12); hot reload is effective next cycle
        return self._config.current() if hasattr(self._config, "current") else self._config

    # -- cost governor (§12) ---------------------------------------------------------

    def governor(self) -> dict[str, Any]:
        return self._governor(self._current_config())

    def _governor(self, config: ConfigSnapshot) -> dict[str, Any]:
        fraction = self._client.ledger.fraction_used()
        demote_at = float(config.get("budgets.governor_demote_fraction", 0.8))
        demote = fraction >= demote_at
        return {"fraction": fraction, "demote": demote, "critic_large_only": demote,
                "fanout_cap": 1 if demote else None, "allow_new": fraction < 1.0}

    def fanout_cap(self) -> int | None:
        return self.governor()["fanout_cap"]

    # -- CycleRunner ------------------------------------------------------------------

    def run(self, cycle: CycleInput) -> None:
        try:
            self._run(cycle)
        finally:
            if self._triggers is not None:
                try:
                    self._triggers.cycle_done(cycle.cycle_id)
                except ValueError:
                    # run directly (not dequeued through this engine): nothing to clear
                    log.debug("cycle %s was not in flight — no cycle_done needed", cycle.cycle_id)

    def _run(self, cycle: CycleInput) -> None:
        config = self._current_config()
        started_at = self._now()
        gov = self._governor(config)
        if self._triggers is not None:
            self._triggers.demote_fast_lane = gov["demote"]
        evidence_ids = list(dict.fromkeys(cycle.interpretation_ids + cycle.source_item_ids))
        trigger = {"lane": cycle.lane, "cycle_id": cycle.cycle_id, "triggers": cycle.triggers}
        reference_price = None
        snap = self._portfolio.snapshot()
        quote = snap.quotes.get(cycle.ticker) if snap is not None else None
        if quote is not None and quote.price > 0:
            reference_price = quote.price
        cyc = _Cycle(
            decision_id="", ticker=cycle.ticker, cycle_id=cycle.cycle_id, config=config,
            timeout=float(config.get("budgets.agent_timeout_seconds", 180)),
            budget=int(config.get("budgets.per_cycle_token_budget", 150_000)),
            available_evidence_ids=list(evidence_ids), reference_price=reference_price,
        )
        try:
            if not gov["allow_new"]:
                cyc.decision_id = create_decision(
                    self._store, producer="orchestrator", trigger=trigger,
                    config_snapshot=config.as_dict(), evidence_ids=evidence_ids,
                    ticker=cycle.ticker, recorded_at=started_at)
                self._transition(cyc, "abandoned", actor="orchestrator",
                                 reason="cost governor: token budget exhausted — no new cycles (§12)")
                self._notify(f"cycle {cycle.cycle_id} abstained: token budget exhausted")
                return

            self._invalidate_contradicted(cycle)
            context = self._builder.build(cycle, config)
            cyc.available_evidence_ids = list(dict.fromkeys(
                evidence_ids + [e["id"] for e in context.get("evidence", []) if "id" in e]))
            cyc.decision_id = create_decision(
                self._store, producer="orchestrator", trigger=trigger,
                config_snapshot=config.as_dict(), evidence_ids=evidence_ids,
                ticker=cycle.ticker, recorded_at=started_at)
            try:
                analysts = self._run_analysts(cyc, context)
                raw = self._dispatch(cyc, "research_decision", "propose",
                                     {**context, "analyst_outputs": analysts})
            except _CycleBudgetExceeded as exc:
                self._abandon(cyc, f"cost governor: {exc} (§12)")
                return
            except AgentError as exc:
                self._abandon(cyc, f"research agent failed: {exc}")
                return
            if isinstance(raw, dict):
                # §12: the proposal is auditable even when it later fails
                self._append_proposal(cyc, raw)
            try:
                raw = self._critic_loop(cyc, raw, context, gov)
                if raw is not _STOP:
                    self._finish(cyc, raw, started_at)
            except _CycleBudgetExceeded as exc:
                self._abandon(cyc, f"cost governor: {exc} (§12)")
        finally:
            self._persist_usage(cyc)

    def _run_analysts(self, cyc: _Cycle, context: dict) -> dict[str, Any]:
        outputs: dict[str, Any] = {}
        roles = ["news_macro_analyst", "fundamental_analyst"]
        if cyc.config.get("agents.technical_view.enabled", False):
            roles.append("technical_view")
        for role in roles:
            try:
                outputs[role] = self._dispatch(cyc, role, "analyze", context)
            except AgentError as exc:
                # an analyst failure is logged and skipped; the decision agent
                # synthesizes whatever research succeeded (§14 nothing silent)
                log.warning("analyst %s failed: %s — continuing without it", role, exc)
        return outputs

    def _critic_loop(self, cyc: _Cycle, raw: Any, context: dict,
                     gov: dict) -> Any:
        """Exactly one critic pass + one revision (§7). _STOP means the cycle
        must stop here (decision terminal or revision failed) — never promote
        an un-revised proposal out of `criticized`."""
        if not isinstance(raw, dict):
            return raw  # invalid shape: validation/repair owns the one repair (§8.1)
        if not self._critic_applies(raw, cyc.config, gov):
            return raw
        try:
            findings = self._dispatch(cyc, "critic", "critique", {**context, "proposal": raw})
        except AgentError as exc:
            log.warning("critic failed: %s — proceeding without revision", exc)
            return raw
        if not isinstance(findings, dict):
            log.warning("critic returned %s, not an object — skipping critic (§8.1)",
                        type(findings).__name__)
            return raw
        if not self._transition(cyc, "criticized", actor="critic",
                                reason=str(findings.get("summary", "critic findings"))):
            return _STOP  # operator abandoned the decision mid-cycle
        # targeted retrieval fills the gaps the critic identified (§7)
        gaps = findings.get("missing_evidence_queries", []) or []
        filled: list[dict] = []
        for q in gaps[:5]:
            filled.extend(retrieval.search_evidence(
                self._store, ticker=cyc.ticker,
                keyword=q.get("keyword") if isinstance(q, dict) else str(q), limit=10))
        self._record_agent(cyc, "orchestrator", "targeted_retrieval", filled, 0, None, 0,
                           kind="targeted_retrieval")
        try:
            revised = self._dispatch(cyc, "research_decision", "revise",
                                     {**context, "proposal": raw, "critic_findings": findings,
                                      "targeted_evidence": filled})
        except AgentError as exc:
            self._abandon(cyc, f"revision failed after critic: {exc} (§14)")
            return _STOP
        if not isinstance(revised, dict):
            self._abandon(cyc, f"revision returned invalid output ({type(revised).__name__}) (§8.1)")
            return _STOP
        if not self._transition(cyc, "revised", actor="research_decision",
                                reason="one revision after critic (§7)"):
            return _STOP
        return revised

    def _finish(self, cyc: _Cycle, raw: Any, started_at: datetime) -> None:
        if current_state(self._store, cyc.decision_id) in TERMINAL_DECISION_STATES:
            log.warning("decision %s already terminal — cycle aborts before validation",
                        cyc.decision_id)
            return

        def repair_fn(invalid: Any, reasons: list[str]) -> dict | None:
            try:
                repaired = self._dispatch(cyc, "research_decision", "repair",
                                          {"invalid_output": invalid, "validation_error": reasons,
                                           "ticker": cyc.ticker, "cycle_id": cyc.cycle_id,
                                           "available_evidence_ids": cyc.available_evidence_ids})
            except AgentError as exc:
                log.warning("schema repair failed: %s", exc)
                return None
            return repaired if isinstance(repaired, dict) else None

        result, payload = self._validator.validate_with_repair(
            raw, cyc.decision_id, started_at, repair_fn, expected_ticker=cyc.ticker)
        if not result.approved:
            self._abandon(cyc, "; ".join(result.reasons) or "validation failed")
            return
        action = payload.get("action")
        if action in ("hold", "no-action"):
            self._transition(cyc, "abandoned", actor="orchestrator",
                             reason=f"{action}: no exposure change")
            return
        if isinstance(payload, dict) and payload is not raw:
            self._append_proposal(cyc, payload)  # revised/repaired proposal as approved
        if not self._transition(cyc, "validated", actor="validator",
                                reason="schema + citations + sizing valid"):
            return
        if not result.orders:
            self._transition(cyc, "abandoned", actor="orchestrator",
                             reason="already at target weight or below min notional — no trade")
            return
        if not self._transition(cyc, "risk_checked", actor="validator",
                                reason="pre-trade risk checks passed (§9.1)"):
            return
        if not self._transition(cyc, "approved", actor="orchestrator",
                                reason="approved for execution"):
            return
        self._thesis.record(payload, cyc.decision_id)
        # §13: risk-reducing exits must not be blocked by an entries pause
        priority = "entry" if action == "buy" else "risk"
        self._execution.queue_decision(cyc.decision_id, priority=priority)
        self._notify(f"decision {cyc.decision_id} approved: {action} {payload.get('ticker')} "
                     f"target={payload.get('target_weight')}")

    # -- decision-log helpers ---------------------------------------------------------

    def _transition(self, cyc: _Cycle, to_state: str, *, actor: str, reason: str) -> bool:
        """Append a legal transition; a terminal decision (operator kill/flatten
        mid-cycle) or an illegal one stops the cycle instead of escaping run()."""
        current = current_state(self._store, cyc.decision_id)
        if current in TERMINAL_DECISION_STATES:
            log.warning("decision %s already terminal (%s) — skipping %s",
                        cyc.decision_id, current, to_state)
            return False
        try:
            append_transition(self._store, cyc.decision_id, to_state, actor=actor,
                              reason=reason, recorded_at=self._now())
        except SchemaError as exc:
            log.error("decision %s: transition to %s rejected: %s",
                      cyc.decision_id, to_state, exc)
            self._notify(f"decision {cyc.decision_id} halted: {to_state} rejected ({exc})")
            return False
        return True

    def _abandon(self, cyc: _Cycle, reason: str) -> None:
        if self._transition(cyc, "abandoned", actor="orchestrator", reason=reason):
            self._notify(f"decision {cyc.decision_id} abstained: {reason}")

    def _append_proposal(self, cyc: _Cycle, payload: dict) -> None:
        stored = dict(payload)
        if cyc.reference_price is not None:
            stored["reference_price"] = cyc.reference_price
        self._store.append("proposal", stored, producer="orchestrator",
                           subject=cyc.decision_id, recorded_at=self._now(),
                           links=[{"rel": "decision", "id": cyc.decision_id}])

    def _persist_usage(self, cyc: _Cycle) -> None:
        # §12 token usage per decision; decision records are immutable, so the
        # total is a record linked to the decision on every exit path
        if not cyc.decision_id:
            return
        self._store.append(
            "extraction",
            {"kind": "agent_usage", "token_usage": cyc.tokens, "per_role": cyc.per_role},
            producer="orchestrator", subject=cyc.decision_id, recorded_at=self._now(),
            links=[{"rel": "decision", "id": cyc.decision_id}])

    # -- helpers ---------------------------------------------------------------------

    def _dispatch(self, cyc: _Cycle, role: str, task: str, context: dict) -> Any:
        if cyc.budget is not None and cyc.tokens >= cyc.budget:
            raise _CycleBudgetExceeded(f"per-cycle token budget {cyc.budget} exhausted")
        started = time.monotonic()
        before = self._client.ledger.total_spent
        result: Any = None
        error: str | None = None
        try:
            result = self._client.dispatch(role, task, context, timeout=cyc.timeout)
        except AgentError as exc:
            error = str(exc)
            raise
        finally:
            used = self._client.ledger.total_spent - before
            cyc.tokens += used
            cyc.per_role[role] = cyc.per_role.get(role, 0) + used
            self._record_agent(cyc, role, task, result, used, error,
                               int((time.monotonic() - started) * 1000))
        return result

    def _record_agent(self, cyc: _Cycle, role: str, task: str, output: Any, tokens: int,
                      error: str | None, latency_ms: int, *, kind: str = "agent_output") -> None:
        # §12: agent outputs (role, model, prompt version, latency) are logged
        self._store.append(
            "extraction",
            {"kind": kind, "agent_role": role, "task": task,
             "model": cyc.config.get(f"agents.{role}.model"),
             "prompt_version": cyc.config.get(f"agents.{role}.prompt_version"),
             "latency_ms": latency_ms, "token_usage": tokens,
             "output": output, "error": error},
            producer="orchestrator", subject=cyc.decision_id, recorded_at=self._now(),
            links=[{"rel": "decision", "id": cyc.decision_id}])

    @staticmethod
    def _num(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _current_weight(self, ticker: str) -> float:
        snap = self._portfolio.snapshot()
        if snap is None or snap.account.equity <= 0:
            return 0.0
        pos = next((p for p in snap.positions if p.ticker == ticker), None)
        return pos.market_val / snap.account.equity if pos else 0.0

    def _is_large(self, raw: dict, config: ConfigSnapshot) -> bool:
        # "large" is the exposure CHANGE (≥ half the max position), so a full
        # de-risking sell to 0 counts, not only a large destination weight
        target = self._num(raw.get("target_weight"))
        if target is None:
            return False
        max_pos = self._num(config.get("risk.max_position_pct", 0.25)) or 0.25
        ticker = raw.get("ticker") if isinstance(raw.get("ticker"), str) else ""
        return abs(self._current_weight(ticker) - target) >= 0.5 * max_pos

    def _critic_applies(self, raw: dict, config: ConfigSnapshot, gov: dict) -> bool:
        if raw.get("action") not in ("buy", "sell"):
            return False
        scope = config.get("agents.critic.scope", "exposure_changing")
        if scope == "large":
            applies = self._is_large(raw, config)
        else:
            applies = scope in ("all", "exposure_changing")
        if applies and gov["critic_large_only"] and not self._is_large(raw, config):
            applies = False
        return applies

    def _invalidate_contradicted(self, cycle: CycleInput) -> None:
        ticker = cycle.ticker
        if self._thesis.active(ticker) is None:
            return
        for iid in cycle.interpretation_ids:
            rec = self._store.get(iid)
            if rec is not None and rec.payload.get("thesis_impact") == "contradicts":
                self._thesis.invalidate(ticker, "contradicting interpretation",
                                        [iid])
                break  # one invalidation per cycle; review fires via S9

    # -- scheduled reviews (§11/§15) --------------------------------------------------

    def _held_tickers(self) -> list[str]:
        snap = self._portfolio.snapshot()
        if snap is None:
            return []
        return [p.ticker for p in snap.positions if p.quantity > 0]

    def _reviews_fired_today(self, date_iso: str) -> set[str]:
        """Durable 'already fired' (§15): in-memory fast path + decisions logged
        from scheduled_review triggers, so a restart never re-fires a schedule."""
        fired = {hhmm for d, hhmm in self._reviews_fired if d == date_iso}
        for rec in self._store.query(type="decision", limit=10000):
            trigger = rec.payload.get("trigger") or {}
            for t in trigger.get("triggers") or []:
                if not isinstance(t, dict) or t.get("kind") != "scheduled_review":
                    continue
                et_iso = str(t.get("schedule_et", ""))
                if et_iso.startswith(date_iso) and len(et_iso) >= 16:
                    fired.add(et_iso[11:16])
        return fired

    def scheduled_reviews_due(self) -> list[dict[str, Any]]:
        now = self._now()
        et = to_et(now)
        if not self._calendar.is_trading_day(et.date()):
            return []  # §15: no reviews on weekends/holidays
        held = self._held_tickers()
        if not held:
            return []  # §11: reviews re-check open positions only
        config = self._current_config()
        schedule = config.get("reviews.schedule_et", ["08:00", "12:30", "15:30"])
        fired = self._reviews_fired_today(et.date().isoformat())
        due: list[dict[str, Any]] = []
        for hhmm in schedule:
            key = (et.date().isoformat(), hhmm)
            if hhmm in fired:
                continue
            try:
                resolved = resolve_et_schedule(hhmm, et.date())
            except ValueError as exc:
                log.warning("skipping review schedule %s on %s: %s", hhmm, et.date(), exc)
                self._notify(f"scheduled review {hhmm} on {et.date()} skipped: {exc}")
                continue
            instant = parse_utc(resolved["utc"])
            if instant <= now:
                self._reviews_fired.add(key)
                if self._triggers is not None:
                    for ticker in held:
                        self._triggers.request_cycle(
                            ticker, {"kind": "scheduled_review", "schedule_et": resolved["et"],
                                     "resolved_utc": resolved["utc"]})
                due.append({"schedule_et": resolved["et"], "resolved_utc": resolved["utc"]})
        return due

    def _notify(self, message: str) -> None:
        log.info(message)
        if self._alert:
            self._alert(message)
