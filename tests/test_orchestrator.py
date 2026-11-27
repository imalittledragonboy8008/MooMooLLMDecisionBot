"""S12 tests: full cycle with stub agents, critic-revision-once, budget
transitions, decision reconstruction from config snapshot, thesis lifecycle (§7/§8/§11/§12)."""

import json
import threading
import time
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import NotConnectedError, OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, parse_utc
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine, PRIORITY_RANK
from moomoo_bot.interpret import AgentError, BudgetLedger, QcaClient
from moomoo_bot.orchestrator import (Orchestrator, entry_review_deadline,
                                     horizon_review_deadline)
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.store.decision_log import append_transition, create_decision, current_state
from moomoo_bot.store.schemas import TERMINAL_DECISION_STATES, SchemaError, Thesis
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.triggers import CycleInput, TriggerEngine
from moomoo_bot.validation import ProposalValidator


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config(**over):
    values = {
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
        "risk": {"max_position_pct": 0.25, "max_factor_pct": 0.40, "factor_groups": {},
                 "min_trade_notional": 50, "daily_loss_stop_pct": 0.03, "max_drawdown_pct": 0.10,
                 "half_life_hours": {"news": 6, "structural": 24}, "risk_single_cap": 0.6},
        "state": {"state_stale_seconds": 60},
        "trading": {"fractional_shares": "auto"},
        "market": {"allow_extended_hours": False},
        "budgets": {"daily_token_budget": 2000000, "monthly_token_budget": 30000000,
                    "per_cycle_token_budget": 150000, "governor_demote_fraction": 0.8,
                    "agent_retries": 2, "schema_repairs": 1, "critic_revisions": 1,
                    "agent_timeout_seconds": 180},
        "agents": {"technical_view": {"enabled": False},
                   "critic": {"scope": "exposure_changing", "revise_min_severity": 0.6}},
        "reviews": {"schedule_et": ["08:00", "12:30", "15:30"]},
        "execution": {"decision_ttl_seconds": 1800, "overnight_ttl_grace_seconds": 300,
                      "max_adverse_move_pct": 0.015, "order_timeout_seconds": 300,
                      "partial_fill_policy": "cancel_remainder", "partial_fill_grace_seconds": 60},
    }
    for dotted, val in over.items():
        node = values
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    return ConfigSnapshot(values)


def proposal(iid, action="buy", target=0.10, **over):
    return {"action": action, "ticker": "NVDA", "target_weight": target,
            "thesis": "datacenter demand strong", "thesis_evidence_ids": [iid],
            "invalidation": "demand collapses", "horizon": "weeks", "confidence": 0.7,
            "cited_evidence_ids": [iid], "reference_price": 100.0, **over}


class CycleTransport:
    def __init__(self, prop, revised=None, critic=None, fail_role=None, fail_task=None,
                 repair=None):
        self.calls = []
        self.contexts = []
        self.prop = prop
        self.revised = revised
        self.critic = critic if critic is not None else {
            "summary": "check demand", "failure_modes": [], "contradictory_evidence": [],
            "missing_assumptions": [], "evidence_gaps": [], "missing_evidence_queries": [],
            "severity": 0.7, "recommend_revision": True, "evidence_ids": []}
        self.fail_role = fail_role
        self.fail_task = fail_task
        self.repair = repair

    def dispatch(self, role, task, context, timeout):
        self.calls.append((role, task))
        self.contexts.append((role, task, deepcopy(context)))
        if self.fail_role == role or self.fail_task == task:
            raise AgentError(f"{task} unavailable")
        if task == "analyze":
            examples = json.loads((Path(__file__).parent / "fixtures" / "agent-role-examples.json")
                                  .read_text(encoding="utf-8"))
            report = examples[role]
            report["ticker"] = context["ticker"]
            supplied_id = context["evidence"][0]["id"]
            for source_id in ("e1", "f1"):
                report = json.loads(json.dumps(report).replace(f'"{source_id}"', f'"{supplied_id}"'))
            return report, 50
        if task == "propose":
            return self.prop, 100
        if task == "critique":
            return self.critic, 80
        if task == "revise":
            return (self.revised if self.revised is not None else self.prop), 100
        if task == "repair":
            return (self.repair if self.repair is not None else self.prop), 100
        return {}, 10


class DeadlineTransport(CycleTransport):
    """Records the per-call bounds a same-tick deadline hands to QcaClient."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeouts: list[float] = []

    def dispatch(self, role, task, context, timeout, *, attempts=None):
        self.timeouts.append(timeout)
        return super().dispatch(role, task, context, timeout)


def seed_evidence(store, clock):
    sid = store.append("feed_item", {"source": "news", "tickers": ["NVDA"],
                                     "title": "NVDA earnings", "text": "NVDA beat revenue estimates.",
                                     "normalized": "NVDA beat revenue estimates.",
                                     "event_type": "earnings", "is_official": False},
                       producer="test", subject="k1", recorded_at=clock() - timedelta(seconds=60))
    iid = store.append("interpretation", {"ticker": "NVDA", "relevant": True, "sentiment": "bullish",
                                          "category": "earnings", "thesis_impact": "supports",
                                          "importance": 0.8, "supporting_evidence": [], "uncertainty": 0.2,
                                          "abstain": False, "reasoning_summary": "strong",
                                          "source_item_id": sid, "source": "news", "token_usage": 100},
                       producer="test", subject=sid, recorded_at=clock() - timedelta(seconds=30))
    return sid, iid


PRICES = {"NVDA": 100.0, "AMD": 120.0, "GOOGL": 170.0, "MU": 90.0, "TSLA": 240.0}


def seed_position(e, ticker="NVDA", qty=5.0):
    e["fake"].submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                        order_type="market", client_order_id=f"seed-{ticker}"))
    e["portfolio"].refresh()


@pytest.fixture
def env():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    config = make_config()
    fake = FakeBroker(cash=100000.0)
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (1000, 30.0),
                                                           "quote": (1000, 30.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    portfolio = PortfolioState(session, store, tickers=config.get("universe.tickers"),
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    alerts = []
    engine = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                             config, now=clock, alert=alerts.append)
    engine.recover()
    triggers = TriggerEngine(store, config, MarketCalendar(), now=clock)
    sid, iid = seed_evidence(store, clock)
    ledger = BudgetLedger(config, now=clock)
    transport = CycleTransport(proposal(iid))
    client = QcaClient(transport, ledger)
    orch = Orchestrator(store, config, client, portfolio, validator, engine, MarketCalendar(),
                        trigger_engine=triggers, now=clock, alert=alerts.append)
    cycle = CycleInput(cycle_id="c1", ticker="NVDA", lane="fast",
                       interpretation_ids=[iid], source_item_ids=[sid],
                       triggers=[{"kind": "interpretation", "priority": 0.8}])
    yield dict(store=store, clock=clock, config=config, fake=fake, portfolio=portfolio,
               engine=engine, triggers=triggers, orch=orch, client=client, transport=transport,
               ledger=ledger, cycle=cycle, sid=sid, iid=iid, alerts=alerts, validator=validator)
    store.close()


def test_full_cycle_to_approved_and_filled(env):
    e = env
    e["orch"].run(e["cycle"])
    e["engine"].drain()
    decisions = e["store"].query(type="decision", limit=100)
    assert len(decisions) == 1
    did = decisions[0].id
    assert current_state(e["store"], did) == "filled"
    assert e["store"].latest("proposal", subject=did) is not None
    assert e["fake"].submit_count == 1
    # critic ran (exposure-changing) → criticized + revised transitions present
    states = [t.payload["to_state"] for t in e["store"].query(type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states and "revised" in states and "approved" in states
    # thesis recorded
    assert e["store"].latest("thesis", subject="NVDA") is not None


def test_a_tick_deadline_clamps_agent_calls_to_the_remaining_time(env):
    e = env
    transport = DeadlineTransport(proposal(e["iid"]))
    e["orch"]._client = QcaClient(transport, e["ledger"])
    deadline = time.monotonic() + 30
    e["orch"].run(e["cycle"], deadline=deadline)
    # each call sees only the time the tick has left, never the full timeout
    assert transport.timeouts and all(0 < timeout <= 30.5
                                      for timeout in transport.timeouts)
    e["engine"].drain()
    assert e["fake"].submit_count == 1


def test_a_tick_deadline_disables_retries(env):
    e = env
    transport = DeadlineTransport(proposal(e["iid"]), fail_task="propose")
    e["orch"]._client = QcaClient(transport, e["ledger"])  # retries=2 normally
    e["orch"].run(e["cycle"], deadline=time.monotonic() + 30)
    proposes = [c for c in transport.calls if c == ("research_decision", "propose")]
    assert len(proposes) == 1  # no retry can overrun the tick
    decision = e["store"].query(type="decision", limit=1)[0]
    assert current_state(e["store"], decision.id) == "abandoned"


def test_an_expired_tick_deadline_abandons_without_any_agent_call(env):
    e = env
    transport = DeadlineTransport(proposal(e["iid"]))
    e["orch"]._client = QcaClient(transport, e["ledger"])
    e["orch"].run(e["cycle"], deadline=time.monotonic() + 1)
    assert transport.calls == []
    decision = e["store"].query(type="decision", limit=1)[0]
    assert current_state(e["store"], decision.id) == "abandoned"
    transition = e["store"].query(type="decision_transition", subject=decision.id,
                                  limit=10)[0]
    assert "deadline" in transition.payload["reason"]


def test_config_snapshot_embedded(env):
    e = env
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    snap = e["store"].get(did).payload["config_snapshot"]
    assert snap["hash"] == e["config"].hash
    assert snap["values"]["risk"]["max_position_pct"] == 0.25


def test_decision_records_context_evidence_ids(env):
    e = env
    cycle = CycleInput(cycle_id="c-context", ticker="NVDA", lane="slow",
                       interpretation_ids=[], source_item_ids=[],
                       triggers=[{"kind": "interpretation", "priority": 0.8}])
    e["orch"].run(cycle)
    did = e["store"].query(type="decision", limit=1)[0].id
    recorded = e["store"].get(did).payload["evidence_ids"]
    # the cycle carried no ids, but the agents were shown context evidence:
    # the decision record must preserve what was actually supplied to them.
    assert set(recorded) == {e["iid"], e["sid"]}


def test_critic_revision_once_enforced(env):
    e = env
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    # a second critic pass is an illegal transition (budget enforced by the store)
    with pytest.raises(SchemaError):
        append_transition(e["store"], did, "criticized", actor="critic", reason="again")


def test_hold_terminates_abandoned(env):
    e = env
    e["transport"].prop = proposal(e["iid"], action="hold", target=0.0)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0


def test_research_agent_failure_abstains(env):
    e = env
    e["transport"].fail_role = "research_decision"
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0


def test_invalid_proposal_one_repair_then_abstain(env):
    e = env
    bad = proposal(e["iid"], target=0.99)  # exceeds max_position_pct → schema invalid
    e["transport"].prop = bad
    e["transport"].repair = bad  # repair still invalid → abstain
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "repair") in e["transport"].calls
    assert e["fake"].submit_count == 0


def test_budget_exhausted_no_new_cycle(env):
    e = env
    e["ledger"].debit(2000000)  # 100% of daily budget
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0
    assert ("research_decision", "propose") not in e["transport"].calls


def test_budget_exhausted_still_handles_safety_critical_cycle(env):
    e = env
    e["ledger"].debit(2000000)  # 100% of daily budget
    cycle = CycleInput(cycle_id="c-safety", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "hard_event", "event_type": "halt",
                                  "safety_critical": True}])
    e["orch"].run(cycle)
    did = e["store"].query(type="decision", limit=1)[0].id
    reasons = [t.payload.get("reason", "") for t in
               e["store"].query(type="decision_transition", subject=did, limit=100)]
    # the governor's blanket drop must not swallow a halt: the cycle is attempted
    assert not any("no new cycles" in r for r in reasons)
    assert e["triggers"].demote_fast_lane is True  # demotion still armed for news


def test_governor_demotes_at_80_percent(env):
    e = env
    e["ledger"].debit(int(2000000 * 0.8))
    gov = e["orch"].governor()
    assert gov["demote"] and gov["critic_large_only"] and gov["fanout_cap"] == 1
    assert gov["allow_new"]  # 80% still allows cycles
    # small proposal (target 0.10 < half max 0.125) skips critic under demotion
    e["orch"].run(e["cycle"])
    assert e["triggers"].demote_fast_lane is True
    assert ("critic", "critique") not in e["transport"].calls


def test_contradicting_interpretation_invalidates_thesis(env):
    e = env
    # establish an active thesis first
    e["orch"].run(e["cycle"])
    assert e["store"].latest("thesis", subject="NVDA").payload["status"] == "active"
    # a new contradicting interpretation arrives in a later cycle
    cid = e["store"].append("interpretation", {"ticker": "NVDA", "relevant": True,
                                               "sentiment": "bearish", "category": "earnings",
                                               "thesis_impact": "contradicts", "importance": 0.9,
                                               "supporting_evidence": [], "uncertainty": 0.1,
                                               "abstain": False, "reasoning_summary": "demand fading",
                                               "source_item_id": e["sid"], "source": "news"},
                            producer="test", subject=e["sid"], recorded_at=e["clock"]())
    cycle2 = CycleInput(cycle_id="c2", ticker="NVDA", lane="fast",
                        interpretation_ids=[cid], source_item_ids=[e["sid"]], triggers=[])
    e["transport"].prop = proposal(cid, action="hold", target=0.0)
    e["orch"].run(cycle2)
    assert e["store"].latest("thesis", subject="NVDA").payload["status"] == "invalidated"


def test_scheduled_reviews_enqueue_cycles(env):
    e = env
    seed_position(e)  # reviews re-check open positions (§11)
    e["clock"].t = datetime(2026, 11, 16, 12, 30, tzinfo=ET)  # midday review due
    due = e["orch"].scheduled_reviews_due()
    assert any(d["schedule_et"].startswith("2026-11-16T12:30") for d in due)
    queued = e["triggers"].dequeue()
    assert queued is not None
    assert queued.ticker == "NVDA"
    assert queued.triggers[0]["kind"] == "scheduled_review"
    assert "resolved_utc" in queued.triggers[0]
    # same schedule does not fire twice the same day
    assert e["orch"].scheduled_reviews_due() == [] or all(
        not d["schedule_et"].startswith("2026-11-16T12:30") for d in e["orch"].scheduled_reviews_due())


def test_scheduled_reviews_skip_non_trading_days(env):
    e = env
    seed_position(e)
    e["clock"].t = datetime(2026, 11, 14, 12, 30, tzinfo=ET)  # Saturday
    assert e["orch"].scheduled_reviews_due() == []
    e["clock"].t = datetime(2026, 11, 26, 12, 30, tzinfo=ET)  # Thanksgiving
    assert e["orch"].scheduled_reviews_due() == []
    assert e["triggers"].dequeue() is None


def test_scheduled_reviews_no_positions_no_cycles(env):
    e = env
    e["clock"].t = datetime(2026, 11, 16, 12, 30, tzinfo=ET)
    assert e["orch"].scheduled_reviews_due() == []
    assert e["triggers"].dequeue() is None


def test_scheduled_review_dedup_survives_restart(env):
    e = env
    seed_position(e)
    e["clock"].t = datetime(2026, 11, 16, 12, 31, tzinfo=ET)
    assert e["orch"].scheduled_reviews_due()  # 08:00 + 12:30 both due
    cycle = e["triggers"].dequeue()
    assert cycle is not None
    e["orch"].run(cycle)  # decision records the scheduled_review trigger
    restarted = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], MarketCalendar(),
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    # fired-at state comes from the decision log, not just process memory
    assert restarted.scheduled_reviews_due() == []
    assert e["triggers"].dequeue() is None


def test_horizon_review_deadline_buckets(env):
    e = env
    config = make_config()
    now = e["clock"]()
    assert horizon_review_deadline("a few hours", now, config) == now + timedelta(hours=4)
    assert horizon_review_deadline("2-5 trading days", now, config) == now + timedelta(days=3)
    # weeks are weeks now, then clamped to the short-contest max_days
    assert horizon_review_deadline("weeks", now, config) == now + timedelta(days=4)
    assert horizon_review_deadline("sometime", now, config) == now + timedelta(days=3)
    assert horizon_review_deadline("", now, config) is None


def test_horizon_deadline_clamped_by_max_days_and_contest_end(env):
    now = env["clock"]()
    capped = make_config(**{"reviews.horizon_review": {
        "hours": 4, "days": 9, "weeks": 6, "max_days": 2}})
    assert horizon_review_deadline("weeks", now, capped) == now + timedelta(days=2)
    assert horizon_review_deadline("9 days", now, capped) == now + timedelta(days=2)
    ended = make_config(**{"contest.end_et": "2026-11-17T16:00"})
    assert horizon_review_deadline("2-5 trading days", now, ended) == \
        datetime(2026, 11, 17, 16, 0, tzinfo=ET)
    assert horizon_review_deadline("a few hours", now, ended) == \
        now + timedelta(hours=4)  # earlier than contest end: untouched


def test_entry_review_deadline_takes_the_shorter_of_horizon_and_cap(env):
    now = env["clock"]()
    config = make_config()
    assert entry_review_deadline("weeks", now, config) == now + timedelta(hours=4)
    assert entry_review_deadline("a few hours", now, config) == now + timedelta(hours=4)
    assert entry_review_deadline("", now, config) == now + timedelta(hours=4)
    daily = make_config(**{"reviews.horizon_review": {"entry_max": "days"}})
    assert entry_review_deadline("a few hours", now, daily) == now + timedelta(hours=4)
    assert entry_review_deadline("sometime", now, daily) == now + timedelta(days=3)


def test_entry_thesis_review_deadline_is_clamped_to_entry_max(env):
    e = env
    now = e["clock"]()
    cycle = CycleInput(cycle_id="c-entry", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "leaderboard_entry", "rank": 1}])
    e["orch"].run(cycle)
    thesis = e["store"].latest("thesis", subject="NVDA")
    assert thesis.payload["horizon"] == "weeks"  # the agent's own words are kept
    # ... but an entry is re-checked on the short bucket, not days out
    assert parse_utc(thesis.payload["review_by"]) == now + timedelta(hours=4)


def test_entry_thesis_records_the_sizing_atr(env):
    e = env
    cycle = CycleInput(cycle_id="c-atr", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "leaderboard_entry", "rank": 1, "atr": 2.4}])
    e["orch"].run(cycle)
    thesis = e["store"].latest("thesis", subject="NVDA")
    assert thesis.payload["entry_atr"] == pytest.approx(2.4)


def test_renewal_keeps_the_first_entry_atr(env):
    e = env
    first = CycleInput(cycle_id="c-atr-1", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "leaderboard_entry", "rank": 1, "atr": 2.4}])
    e["orch"].run(first)
    seed_position(e)
    e["transport"].prop = proposal(e["iid"], action="hold", target=0.10, horizon="days")
    renew = CycleInput(cycle_id="c-atr-2", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "leaderboard_entry", "rank": 1, "atr": 5.0}])
    e["orch"].run(renew)
    thesis = e["store"].latest("thesis", subject="NVDA")
    # the anchor survives a renewal with a new row: the volatility the entry was
    # sized against does not drift with each bar
    assert thesis.payload["entry_atr"] == pytest.approx(2.4)


def seed_old_thesis(store, clock, *, status="invalidated", entry_atr=3.0):
    thesis = Thesis(ticker="NVDA", thesis_text="older thesis", assumptions=[],
                    supporting_evidence_ids=[], invalidation_conditions=["demand falls"],
                    horizon="days", status=status,
                    invalidated_by="demand falls" if status == "invalidated" else None,
                    review_by=(clock() + timedelta(days=2)).isoformat(),
                    entry_atr=entry_atr)
    return store.append("thesis", thesis.to_payload(), producer="test",
                        subject="NVDA", recorded_at=clock())


def test_fresh_entry_uses_its_own_atr_not_an_older_anchor(env):
    e = env
    seed_old_thesis(e["store"], e["clock"])
    cycle = CycleInput(cycle_id="c-entry", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "leaderboard_entry", "rank": 1, "atr": 2.4}])
    e["orch"].run(cycle)
    assert e["store"].latest("thesis", subject="NVDA").payload["entry_atr"] == \
        pytest.approx(2.4)


def test_renewal_of_a_bought_name_does_not_scan_an_older_anchor(env):
    e = env
    seed_old_thesis(e["store"], e["clock"])
    e["orch"].run(e["cycle"])  # buys with no ATR trigger → null anchor
    # the buy's order is written after its thesis: the old 3.0 must not leak in
    assert e["store"].latest("thesis", subject="NVDA").payload["entry_atr"] is None
    e["engine"].drain()
    e["portfolio"].refresh()
    e["transport"].prop = proposal(e["iid"], action="hold", target=0.10, horizon="days")
    renew = CycleInput(cycle_id="c-renew", ticker="NVDA", lane="slow",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "horizon_review"}])
    e["orch"].run(renew)
    # the latest buy epoch owns the backfill; an older 3.0 must not leak in
    assert e["store"].latest("thesis", subject="NVDA").payload["entry_atr"] is None


def test_renewal_of_a_carried_position_recovers_its_anchor(env):
    e = env
    seed_position(e)  # position exists without a bot buy order
    seed_old_thesis(e["store"], e["clock"])
    e["clock"].advance(60)
    e["store"].append(
        "thesis",
        Thesis(ticker="NVDA", thesis_text="carried", assumptions=[],
               supporting_evidence_ids=[], invalidation_conditions=["demand falls"],
               horizon="days", status="active",
               review_by=(e["clock"]() + timedelta(days=1)).isoformat(),
               entry_atr=None).to_payload(),
        producer="test", subject="NVDA", recorded_at=e["clock"]())
    e["transport"].prop = proposal(e["iid"], action="hold", target=0.10, horizon="days")
    renew = CycleInput(cycle_id="c-carried", ticker="NVDA", lane="slow",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "horizon_review"}])
    e["orch"].run(renew)
    assert e["store"].latest("thesis", subject="NVDA").payload["entry_atr"] == \
        pytest.approx(3.0)


def test_thesis_stores_horizon_review_deadline(env):
    e = env
    e["orch"].run(e["cycle"])
    thesis = e["store"].latest("thesis", subject="NVDA")
    assert thesis.payload["horizon"] == "weeks"
    assert parse_utc(thesis.payload["review_by"]) == e["clock"]() + timedelta(days=4)


def test_reentry_after_a_full_exit_uses_the_new_entry_atr(env):
    e = env
    entry = CycleInput(cycle_id="c-entry-1", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "leaderboard_entry", "rank": 1, "atr": 2.4}])
    e["orch"].run(entry)
    e["engine"].drain()
    e["portfolio"].refresh()
    assert e["store"].latest("thesis", subject="NVDA").payload["entry_atr"] == \
        pytest.approx(2.4)

    e["transport"].prop = proposal(e["iid"], action="sell", target=0.0)
    e["transport"].revised = proposal(e["iid"], action="sell", target=0.0)
    e["orch"].run(CycleInput(cycle_id="c-exit", ticker="NVDA", lane="slow",
                             interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                             triggers=[{"kind": "scheduled_review"}]))
    e["engine"].drain()
    e["portfolio"].refresh()
    assert all(p.quantity == 0 for p in e["portfolio"].snapshot().positions
               if p.ticker == "NVDA")

    e["transport"].prop = proposal(e["iid"], action="buy", target=0.10)
    e["transport"].revised = None
    reentry = CycleInput(cycle_id="c-entry-2", ticker="NVDA", lane="fast",
                         interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                         triggers=[{"kind": "leaderboard_entry", "rank": 1, "atr": 1.0}])
    e["orch"].run(reentry)
    # the thesis left active by the completed round-trip must not anchor this epoch
    assert e["store"].latest("thesis", subject="NVDA").payload["entry_atr"] == \
        pytest.approx(1.0)


def test_horizon_review_fires_once_and_hold_renews(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    due = e["orch"].horizon_reviews_due()
    assert [d["ticker"] for d in due] == ["NVDA"]
    assert e["orch"].horizon_reviews_due() == []  # one review per thesis
    cycle = e["triggers"].dequeue()
    assert cycle is not None and cycle.triggers[0]["kind"] == "horizon_review"
    assert cycle.triggers[0]["safety_critical"] is True  # governor may not skip it
    e["transport"].prop = proposal(e["iid"], action="hold", target=0.10, horizon="days")
    e["orch"].run(cycle)  # an explicit hold renews the thesis deadline
    renewed = e["store"].latest("thesis", subject="NVDA")
    assert renewed.payload["status"] == "active"
    assert renewed.payload["horizon"] == "days"
    assert parse_utc(renewed.payload["review_by"]) == e["clock"]() + timedelta(days=3)


def test_horizon_review_fires_lead_minutes_early(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by - timedelta(minutes=31)
    assert e["orch"].horizon_reviews_due() == []
    e["clock"].t = review_by - timedelta(minutes=30)
    # the review must be able to renew before the mechanical time stop's grace
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]


def test_horizon_review_bypasses_research_cooldown(env):
    e = env
    now = e["clock"]()
    e["orch"]._research_seen["NVDA"] = (now, frozenset())
    cycle = CycleInput(cycle_id="c-hz", ticker="NVDA", lane="slow",
                       interpretation_ids=[], source_item_ids=[],
                       triggers=[{"kind": "horizon_review"}])
    assert e["orch"]._cooldown_reason(cycle, now, 900.0, False) is None


def _abandon_horizon_cycle(e, ticker="NVDA", proposal_record=False,
                           budget_killed=False):
    """Simulate the governor's abandon of the review cycle (no proposal), or a
    completed hold (proposal present)."""
    thesis = e["store"].latest("thesis", subject=ticker)
    did = create_decision(e["store"], producer="orchestrator",
                          trigger={"lane": "slow", "cycle_id": "c-hz",
                                   "triggers": [{"kind": "horizon_review",
                                                 "thesis_id": thesis.id}]},
                          config_snapshot=e["config"].as_dict(),
                          evidence_ids=[], ticker=ticker, recorded_at=e["clock"]())
    if proposal_record:
        e["store"].append("proposal", {"action": "hold", "ticker": ticker,
                                       "target_weight": 0.10, "thesis": "t",
                                       "thesis_evidence_ids": [], "invalidation": "i",
                                       "horizon": "days", "confidence": 0.7,
                                       "cited_evidence_ids": [], "reference_price": 100.0},
                          producer="orchestrator", subject=did)
    append_transition(e["store"], did, "abandoned", actor="orchestrator",
                      reason="governor or agent no-action",
                      extra={"budget_exhausted": True} if budget_killed else None,
                      recorded_at=e["clock"]())
    return did


def test_abandoned_horizon_review_is_retried(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
    first = e["triggers"].dequeue()
    e["triggers"].cycle_done(first.cycle_id)
    _abandon_horizon_cycle(e)  # governor abandon: no proposal record
    e["clock"].advance(301)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
    cycle = e["triggers"].dequeue()
    assert cycle is not None and cycle.triggers[0]["safety_critical"] is True


def test_horizon_retry_waits_for_the_last_cycle(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
    first = e["triggers"].dequeue()
    e["triggers"].cycle_done(first.cycle_id)
    _abandon_horizon_cycle(e)
    e["clock"].advance(60)
    assert e["orch"].horizon_reviews_due() == []
    e["clock"].advance(241)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]


def test_horizon_request_never_picked_up_is_retried_after_spacing(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
    e["triggers"].dequeue()  # the cycle vanished: no decision was ever created
    e["clock"].advance(301)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]


def test_budget_killed_horizon_reviews_do_not_burn_the_cap(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    for _ in range(3):
        assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
        cyc = e["triggers"].dequeue()
        e["triggers"].cycle_done(cyc.cycle_id)
        _abandon_horizon_cycle(e, budget_killed=True)
        e["ledger"].debit(2000000)
        e["clock"].advance(301)
        assert e["orch"].horizon_reviews_due() == []  # no retry while spent
        e["ledger"].day_spent = 0                     # budget day rolls over
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]


def test_legacy_budget_reason_is_not_counted(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    for _ in range(3):
        assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
        cyc = e["triggers"].dequeue()
        e["triggers"].cycle_done(cyc.cycle_id)
        thesis = e["store"].latest("thesis", subject="NVDA")
        did = create_decision(
            e["store"], producer="orchestrator",
            trigger={"lane": "slow", "cycle_id": "c-hz",
                     "triggers": [{"kind": "horizon_review", "thesis_id": thesis.id}]},
            config_snapshot=e["config"].as_dict(), evidence_ids=[], ticker="NVDA",
            recorded_at=e["clock"]())
        append_transition(e["store"], did, "abandoned", actor="orchestrator",
                          reason="research agent failed: token budget exhausted",
                          recorded_at=e["clock"]())
        e["clock"].advance(301)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]


def test_answered_horizon_review_is_not_retried(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
    first = e["triggers"].dequeue()
    e["triggers"].cycle_done(first.cycle_id)
    _abandon_horizon_cycle(e, proposal_record=True)  # hold/no-action was answered
    e["clock"].advance(301)
    assert e["orch"].horizon_reviews_due() == []


def test_horizon_retry_is_bounded(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    for _ in range(3):  # max_retries defaults to 3 requests per thesis
        assert [d["ticker"] for d in e["orch"].horizon_reviews_due()] == ["NVDA"]
        cyc = e["triggers"].dequeue()
        e["triggers"].cycle_done(cyc.cycle_id)
        _abandon_horizon_cycle(e)
        e["clock"].advance(301)
    assert e["orch"].horizon_reviews_due() == []
    assert e["triggers"].dequeue() is None


def test_revision_failure_abandons_from_criticized(env):
    e = env
    e["transport"].fail_task = "revise"
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states and "validated" not in states
    assert any("revision failed" in a for a in e["alerts"])
    assert e["fake"].submit_count == 0


@pytest.mark.parametrize("bad", [None, ["not", "an", "object"], "just text"])
def test_non_dict_proposal_never_crashes(env, bad):
    e = env
    e["transport"].prop = bad
    e["transport"].repair = bad
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "repair") in e["transport"].calls
    assert e["fake"].submit_count == 0


def test_non_dict_proposal_repaired_to_good(env):
    e = env
    e["transport"].prop = None
    e["transport"].repair = proposal(e["iid"])
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    assert e["store"].latest("proposal", subject=did).payload["ticker"] == "NVDA"


def test_critic_non_dict_skipped(env):
    e = env
    e["transport"].critic = ["findings", "as", "a", "list"]
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" not in states


def critic_findings(*, severity=0.0, recommend_revision=False, contradictory_evidence=None,
                    summary="ok"):
    return {"summary": summary, "failure_modes": [],
            "contradictory_evidence": contradictory_evidence or [],
            "missing_assumptions": [], "evidence_gaps": [], "missing_evidence_queries": [],
            "severity": severity, "recommend_revision": recommend_revision, "evidence_ids": []}


def test_critic_below_threshold_skips_revision(env):
    e = env
    e["transport"].critic = critic_findings(severity=0.3, summary="minor wording")
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"  # proposal validated as written
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" not in states and "revised" not in states
    assert ("critic", "critique") in e["transport"].calls
    assert ("research_decision", "revise") not in e["transport"].calls
    records = [r.payload for r in e["store"].query(type="extraction", limit=200)]
    # the critique is still auditable even though no revision ran (§12)
    assert any(p.get("task") == "critique" for p in records)
    gate = [p for p in records if p.get("kind") == "critic_gate"]
    assert gate and gate[0]["output"]["revision_warranted"] is False


@pytest.mark.parametrize("min_severity,warranted", [(0.6, True), (0.8, False)])
def test_revision_threshold_comes_from_config(env, min_severity, warranted):
    e = env
    e["orch"] = Orchestrator(
        e["store"], make_config(**{"agents.critic.revise_min_severity": min_severity}),
        e["client"], e["portfolio"], e["validator"], e["engine"], MarketCalendar(),
        trigger_engine=e["triggers"], now=e["clock"], alert=e["alerts"].append)
    e["transport"].critic = critic_findings(severity=0.7)  # flagged by neither boolean path
    e["orch"].run(e["cycle"])
    revised = ("research_decision", "revise") in e["transport"].calls
    assert revised is warranted


@pytest.mark.parametrize("critic", [
    {"recommend_revision": True},  # critic's own contract flag
    {"contradictory_evidence": [{"description": "guidance lowered", "evidence_ids": []}]},
])
def test_revision_forced_by_critic_contract(env, critic):
    e = env
    e["transport"].critic = critic_findings(**critic)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states and "revised" in states
    assert ("research_decision", "revise") in e["transport"].calls


def test_run_clears_running_cycle(env):
    e = env
    e["triggers"].request_cycle("NVDA", {"kind": "interpretation", "priority": 0.8})
    cycle = e["triggers"].dequeue()
    assert cycle is not None
    e["transport"].fail_role = "research_decision"  # failure must clear too
    e["orch"].run(cycle)
    assert e["triggers"]._running == {}
    e["triggers"].request_cycle("NVDA", {"kind": "interpretation"})
    assert e["triggers"].dequeue() is not None


def test_ticker_mismatch_repairable_then_abandon(env):
    e = env
    wrong = proposal(e["iid"], ticker="AMD")  # NVDA cycle, AMD proposal
    e["transport"].prop = wrong
    e["transport"].repair = wrong  # repair keeps the wrong ticker
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "repair") in e["transport"].calls
    assert e["fake"].submit_count == 0


def test_ticker_mismatch_repaired_to_cycle_ticker(env):
    e = env
    e["transport"].prop = proposal(e["iid"], ticker="AMD")
    e["transport"].repair = proposal(e["iid"])  # repaired to the cycle ticker
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    assert e["store"].latest("proposal", subject=did).payload["ticker"] == "NVDA"


def test_citation_failure_gets_one_repair(env):
    e = env
    bad = proposal(e["iid"])
    bad["cited_evidence_ids"] = ["no-such-id"]
    bad["thesis_evidence_ids"] = ["also-missing"]
    e["transport"].prop = bad
    e["transport"].repair = proposal(e["iid"])  # re-cite from the given evidence
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    repairs = [c for c in e["transport"].calls if c == ("research_decision", "repair")]
    assert len(repairs) == 1  # still exactly one repair attempt


def test_critic_scope_large_counts_big_sell(env):
    e = env
    e["orch"] = Orchestrator(e["store"], make_config(**{"agents.critic.scope": "large"}),
                             e["client"], e["portfolio"], e["validator"], e["engine"],
                             MarketCalendar(), trigger_engine=e["triggers"],
                             now=e["clock"], alert=e["alerts"].append)
    seed_position(e, "NVDA", 200.0)  # 20% position; max position 25% -> half is 12.5%
    e["transport"].prop = proposal(e["iid"], action="sell", target=0.0)
    e["transport"].revised = proposal(e["iid"], action="sell", target=0.0)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states  # 20% de-risking change is large
    # a small change stays below "large" and skips the critic
    e["transport"].calls.clear()
    e["transport"].prop = proposal(e["iid"], target=0.22)
    e["transport"].revised = None
    e["orch"].run(e["cycle"])
    assert ("critic", "critique") not in e["transport"].calls


def test_inflight_config_pinned(env):
    e = env
    config_a = make_config(**{"agents.technical_view.enabled": True})
    config_b = make_config()  # technical_view disabled

    class FlippingConfig:
        def __init__(self):
            self.calls = 0

        def current(self):
            self.calls += 1
            return config_a if self.calls == 1 else config_b

    flipping = FlippingConfig()
    orch = Orchestrator(e["store"], flipping, e["client"], e["portfolio"], e["validator"],
                        e["engine"], MarketCalendar(), trigger_engine=e["triggers"],
                        now=e["clock"], alert=e["alerts"].append)
    orch.run(e["cycle"])
    assert flipping.calls == 1  # one snapshot pins the whole cycle (§12)
    assert ("technical_view", "analyze") in e["transport"].calls
    did = e["store"].query(type="decision", limit=1)[0].id
    assert e["store"].get(did).payload["config_snapshot"]["hash"] == config_a.hash


def test_agent_outputs_and_rejected_proposal_persisted(env):
    e = env
    e["orch"].run(e["cycle"])
    outputs = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "agent_output"]
    roles = {p["agent_role"] for p in outputs}
    assert {"news_macro_analyst", "fundamental_analyst", "critic", "research_decision"} <= roles
    critique = [p for p in outputs if p["task"] == "critique"]
    assert critique and critique[0]["output"]["summary"] == "check demand"
    assert all(p["latency_ms"] is not None for p in outputs)
    # rejected proposal is still auditable
    e["transport"].prop = proposal(e["iid"], target=0.99)
    e["transport"].repair = None
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=100)[0].id  # newest first
    assert current_state(e["store"], did) == "abandoned"
    assert e["store"].latest("proposal", subject=did) is not None


def test_cycle_token_usage_recorded(env):
    e = env
    e["orch"].run(e["cycle"])
    usage = [r.payload for r in e["store"].query(type="extraction", limit=200)
             if r.payload.get("kind") == "agent_usage"]
    assert len(usage) == 1
    # analysts 50+50, propose 100, critic 80, revise 100
    assert usage[0]["token_usage"] == 380
    assert usage[0]["per_role"]["critic"] == 80
    assert usage[0]["token_usage"] == e["ledger"].total_spent


def test_analysts_run_concurrently(env):
    e = env
    original = e["transport"].dispatch
    lock = threading.Lock()
    spans = []

    def dispatch(role, task, context, timeout):
        if task != "analyze":
            return original(role, task, context, timeout)
        start = time.monotonic()
        time.sleep(0.2)  # stand-in for a slow cloud call
        result = original(role, task, context, timeout)
        with lock:
            spans.append((start, time.monotonic()))
        return result

    keepalive_threads = []
    e["client"].keepalive = lambda: keepalive_threads.append(threading.get_ident())

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    assert len(spans) == 2
    (start1, end1), (start2, _) = sorted(spans)
    assert start2 < end1  # the second call began before the first finished
    # the quote keepalive touches the thread-bound store, so it never runs in a worker
    assert keepalive_threads and all(t == threading.get_ident() for t in keepalive_threads)
    assert e["client"].keepalive is not None  # restored after the parallel window
    probes = [c for _, task, c in e["transport"].contexts if task == "propose"]
    assert set(probes[0]["analyst_outputs"]) == {"news_macro_analyst", "fundamental_analyst"}


def test_per_cycle_budget_abandons(env):
    e = env

    class BigUsage(CycleTransport):
        def dispatch(self, role, task, context, timeout):
            result, _ = super().dispatch(role, task, context, timeout)
            return result, 1_000_000  # one call blows the 150k cycle budget

    big = BigUsage(proposal(e["iid"]))
    e["client"] = QcaClient(big, e["ledger"])
    e["transport"] = big
    e["orch"] = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], MarketCalendar(),
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "propose") not in e["transport"].calls
    assert any("per-cycle token budget" in a for a in e["alerts"])


def test_critic_and_revision_receive_validated_analysts(env):
    e = env
    e["orch"].run(e["cycle"])
    contexts = {task: context for _, task, context in e["transport"].contexts
                if task in ("propose", "critique", "revise")}
    assert set(contexts) == {"propose", "critique", "revise"}
    assert set(contexts["propose"]["analyst_outputs"]) == {"news_macro_analyst", "fundamental_analyst"}
    assert contexts["propose"]["analyst_outputs"] == contexts["critique"]["analyst_outputs"]
    assert contexts["critique"]["analyst_outputs"] == contexts["revise"]["analyst_outputs"]


@pytest.mark.parametrize("fault", ["shape", "ticker", "extra_field"])
def test_invalid_analyst_is_logged_and_not_used(env, fault):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        raw, tokens = original(role, task, context, timeout)
        if role == "news_macro_analyst" and task == "analyze":
            if fault == "shape":
                raw = []
            elif fault == "ticker":
                raw["ticker"] = "MADE_UP"
            else:
                raw["action"] = "buy"
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    assert "news_macro_analyst" not in context["analyst_outputs"]
    assert "fundamental_analyst" in context["analyst_outputs"]
    output = next(r.payload for r in e["store"].query(type="extraction", limit=200)
                  if r.payload.get("agent_role") == "news_macro_analyst")
    assert output["error"]


def test_unknown_analyst_citations_are_stripped_without_a_repair(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        raw, tokens = original(role, task, context, timeout)
        if role == "news_macro_analyst" and task == "analyze":
            raw["material_events"][0]["evidence_ids"] = ["e99"]
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    output = context["analyst_outputs"]["news_macro_analyst"]
    assert output["material_events"][0]["evidence_ids"] == []
    assert ("news_macro_analyst", "repair") not in e["transport"].calls
    dropped = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "evidence_ids_dropped"]
    assert dropped and dropped[0]["output"]["dropped_evidence_ids"] == ["e99"]


def test_string_factor_lists_are_coerced_without_a_repair(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        raw, tokens = original(role, task, context, timeout)
        if role == "fundamental_analyst" and task == "analyze":
            raw["positive_factors"] = ["datacenter demand"]
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    output = context["analyst_outputs"]["fundamental_analyst"]
    assert output["positive_factors"] == [{"factor": "datacenter demand", "evidence_ids": []}]
    assert ("fundamental_analyst", "repair") not in e["transport"].calls


def test_analyst_schema_failure_gets_one_repair(env):
    e = env
    original = e["transport"].dispatch
    seen = []

    def dispatch(role, task, context, timeout):
        seen.append((role, task))
        if role == "fundamental_analyst" and task == "analyze" \
                and seen.count((role, task)) == 1:
            raw, tokens = original(role, task, context, timeout)
            del raw["confidence"]
            return raw, tokens
        if role == "fundamental_analyst" and task == "repair":
            return original(role, "analyze", context, timeout)
        return original(role, task, context, timeout)

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    assert "fundamental_analyst" in context["analyst_outputs"]
    assert ("fundamental_analyst", "repair") in seen
    invalid = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "agent_output_invalid"]
    assert invalid and invalid[0]["agent_role"] == "fundamental_analyst"
    assert "confidence" in invalid[0]["error"]


def test_unrepairable_citations_are_dropped_not_the_analyst(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        if role == "fundamental_analyst" and task == "repair":
            raw, tokens = original(role, "analyze", context, timeout)
        else:
            raw, tokens = original(role, task, context, timeout)
        if role == "fundamental_analyst" and task in ("analyze", "repair"):
            raw["positive_factors"][0]["evidence_ids"] = ["e99"]
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    output = context["analyst_outputs"]["fundamental_analyst"]
    assert output["positive_factors"][0]["evidence_ids"] == []
    dropped = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "evidence_ids_dropped"]
    assert dropped and dropped[0]["output"]["dropped_evidence_ids"] == ["e99"]


@pytest.mark.parametrize("repair", [False, True])
def test_app_stamps_reference_price_including_repair(env, repair):
    e = env
    e["transport"].prop = proposal(e["iid"], target=0.99 if repair else 0.1,
                                   reference_price=1.0)
    e["transport"].repair = proposal(e["iid"], reference_price=99999.0)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert e["store"].latest("proposal", subject=did).payload["reference_price"] == 100.0
    assert e["transport"].prop["reference_price"] == 1.0


def test_reference_price_stays_pinned_when_quote_changes(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        result = original(role, task, context, timeout)
        if task == "critique":
            e["fake"].set_price("NVDA", 110.0)
            e["portfolio"].refresh()
        return result

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert e["store"].latest("proposal", subject=did).payload["reference_price"] == 100.0
    e["engine"].drain()
    assert e["fake"].submit_count == 0


def test_context_supplies_feature_record_id(env):
    e = env
    fid = e["store"].append("feature_snapshot", {"ticker": "NVDA", "momentum": 0.3},
                            producer="test", subject="NVDA")
    context = e["orch"]._builder.build(e["cycle"], e["config"])
    assert context["features_id"] == fid
    assert context["features"]["momentum"] == 0.3


def test_exit_context_reaches_positions_and_the_critic(env):
    e = env
    now = e["clock"]()
    fill_at = datetime(2026, 11, 16, 9, 30, tzinfo=ET)
    seed_position(e)
    oid = e["store"].append("order", {"client_order_id": "seed-NVDA",
                                      "decision_id": "seed", "ticker": "NVDA",
                                      "side": "buy", "quantity": 5.0,
                                      "order_type": "market", "initial_state": "accepted",
                                      "queued_moo": False, "priority": "entry"},
                            producer="execution", subject="seed-NVDA", recorded_at=fill_at)
    e["store"].append("order_transition", {"from_state": "accepted", "to_state": "filled",
                                           "actor": "broker", "reason": "test"},
                      producer="execution", subject=oid, recorded_at=fill_at)
    e["store"].append("leaderboard_snapshot", {"ticker": "NVDA",
                                               "basket": "low_vol",
                                               "as_of": fill_at.isoformat(),
                                               "detail": {"features": {"atr": 2.0}}},
                      producer="ranking", subject="NVDA", recorded_at=now)
    e["fake"].set_price("NVDA", 102.0)
    e["portfolio"].refresh()
    context = e["orch"]._builder.build(e["cycle"], e["config"])
    pos = context["portfolio"]["positions"][0]
    assert pos["pnl_atr"] == pytest.approx(1.0)  # (102 - 100) / 2.0
    assert pos["bars_held"] == 2  # 09:30 -> 10:00 regular-session bars
    assert pos["stop_distance"] == pytest.approx((102.0 - 95.0) / 102.0)
    assert pos["pnl_pct_equity"] == pytest.approx(
        10.0 / context["portfolio"]["equity"])
    # the critic must see the same enriched position facts as the proposer
    e["orch"].run(e["cycle"])
    critic = [c for role, task, c in e["transport"].contexts if task == "critique"]
    assert critic and critic[0]["portfolio"]["positions"][0]["pnl_atr"] == pytest.approx(1.0)


def test_agent_identity_metadata_logged(env):
    e = env
    config = make_config(**{"agents.research_decision.agent_id": "agent_test",
                            "agents.research_decision.agent_version": 3})
    orch = Orchestrator(e["store"], config, e["client"], e["portfolio"], e["validator"],
                        e["engine"], MarketCalendar(), now=e["clock"])
    orch.run(e["cycle"])
    outputs = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("agent_role") == "research_decision"]
    assert outputs and all(p["agent_id"] == "agent_test" and p["agent_version"] == 3
                           for p in outputs)
    assert e["fake"].submit_count == 0


def test_sell_queued_as_risk_priority(env):
    e = env
    seed_position(e, "NVDA", 10.0)
    e["transport"].prop = proposal(e["iid"], action="sell", target=0.0)
    e["transport"].revised = proposal(e["iid"], action="sell", target=0.0)
    e["orch"].run(e["cycle"])
    pending = e["engine"]._gate._pending
    assert pending and pending[0][0] == PRIORITY_RANK["risk"]


def test_terminal_decision_mid_cycle_aborts_cleanly(env):
    e = env

    class KillDuringPropose(CycleTransport):
        def dispatch(self, role, task, context, timeout):
            if task == "propose":
                for rec in e["store"].query(type="decision"):
                    if current_state(e["store"], rec.id) not in TERMINAL_DECISION_STATES:
                        append_transition(e["store"], rec.id, "abandoned",
                                          actor="operator", reason="operator kill")
            return super().dispatch(role, task, context, timeout)

    killer = KillDuringPropose(proposal(e["iid"]))
    e["client"] = QcaClient(killer, e["ledger"])
    e["transport"] = killer
    e["orch"] = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], MarketCalendar(),
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    e["triggers"].request_cycle("NVDA", {"kind": "interpretation"})
    cycle = e["triggers"].dequeue()
    e["orch"].run(cycle)  # must not raise SchemaError out of run()
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0
    assert e["triggers"]._running == {}


def test_dst_gap_schedule_logged_and_alerted(env):
    e = env
    seed_position(e)
    e["orch"]._calendar.is_trading_day = lambda d: True  # force the DST-gap path
    e["config"] = make_config(**{"reviews.schedule_et": ["02:30"]})
    e["orch"] = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], e["orch"]._calendar,
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    e["clock"].t = datetime(2027, 3, 14, 10, 0, tzinfo=ET)  # 02:30 does not exist
    assert e["orch"].scheduled_reviews_due() == []
    assert any("02:30" in a and "2027-03-14" in a for a in e["alerts"])


def _orch_with_budget(e, **over):
    return Orchestrator(e["store"], make_config(**over), e["client"], e["portfolio"],
                        e["validator"], e["engine"], MarketCalendar(),
                        trigger_engine=e["triggers"], now=e["clock"],
                        alert=e["alerts"].append)


def _halt_cycle(e):
    return CycleInput(cycle_id="c-halt", ticker="NVDA", lane="fast",
                      interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                      triggers=[{"kind": "hard_event", "event_type": "halt",
                                 "safety_critical": True}])


def test_ordinary_cycle_abandons_when_per_cycle_budget_spent(env):
    e = env
    # analyze(50) + analyze(50) reaches the 100 cap before propose is dispatched
    orch = _orch_with_budget(e, **{"budgets.per_cycle_token_budget": 100,
                                   "budgets.safety_cycle_token_reserve": 1000})
    orch.run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "propose") not in e["transport"].calls


def test_safety_cycle_finishes_on_the_reserved_budget(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.per_cycle_token_budget": 100,
                                   "budgets.safety_cycle_token_reserve": 1000})
    orch.run(_halt_cycle(e))
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) != "abandoned"
    assert ("research_decision", "propose") in e["transport"].calls
    assert not any("per-cycle token budget" in a for a in e["alerts"])


def test_safety_reserve_is_bounded_not_an_exemption(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.per_cycle_token_budget": 100,
                                   "budgets.safety_cycle_token_reserve": 0})
    orch.run(_halt_cycle(e))
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert any("per-cycle token budget" in a for a in e["alerts"])


# -- repeat-research cooldown --------------------------------------------------


def _cycle_with(e, cycle_id, interp_ids=None):
    return CycleInput(cycle_id=cycle_id, ticker="NVDA", lane="fast",
                      interpretation_ids=interp_ids or [e["iid"]],
                      source_item_ids=[e["sid"]],
                      triggers=[{"kind": "interpretation", "priority": 0.8}])


def test_repeat_cycle_without_new_evidence_skips_research(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    assert ("research_decision", "propose") in e["transport"].calls

    e["transport"].calls.clear()
    orch.run(_cycle_with(e, "c-repeat"))
    assert e["transport"].calls == []
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    reasons = [t.payload.get("reason", "") for t in
               e["store"].query(type="decision_transition", subject=did, limit=100)]
    assert any("research cooldown" in r for r in reasons)

    # new evidence in the cycle bypasses the cooldown
    cid = e["store"].append(
        "interpretation", {"ticker": "NVDA", "relevant": True, "sentiment": "bullish",
                           "category": "earnings", "thesis_impact": "supports",
                           "importance": 0.8, "supporting_evidence": [], "uncertainty": 0.2,
                           "abstain": False, "reasoning_summary": "more detail",
                           "source_item_id": e["sid"], "source": "news"},
        producer="test", subject=e["sid"], recorded_at=e["clock"]())
    orch.run(_cycle_with(e, "c-new-evidence", [e["iid"], cid]))
    assert ("research_decision", "propose") in e["transport"].calls

    # the window expires even with no new evidence
    e["transport"].calls.clear()
    e["clock"].advance(901)
    orch.run(_cycle_with(e, "c-expired"))
    assert ("research_decision", "propose") in e["transport"].calls


def test_risk_reducing_cycle_bypasses_research_cooldown(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    e["transport"].calls.clear()
    reduce_cycle = CycleInput(
        cycle_id="c-reduce", ticker="NVDA", lane="slow",
        interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
        triggers=[{"kind": "leaderboard_reduce", "priority": 0.8}])
    orch.run(reduce_cycle)
    assert ("research_decision", "propose") in e["transport"].calls


def test_entry_cycle_bypasses_research_cooldown(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    e["transport"].calls.clear()
    entry_cycle = CycleInput(
        cycle_id="c-entry", ticker="NVDA", lane="slow",
        interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
        triggers=[{"kind": "leaderboard_entry", "priority": 0.8}])
    orch.run(entry_cycle)
    assert ("research_decision", "propose") in e["transport"].calls


def test_safety_critical_cycle_bypasses_research_cooldown(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    e["transport"].calls.clear()
    orch.run(_halt_cycle(e))
    assert ("research_decision", "propose") in e["transport"].calls


# -- critic skipped when a buy cannot execute ----------------------------------


def test_critic_skipped_outside_regular_session(env):
    e = env
    e["clock"].t = datetime(2026, 11, 16, 17, 0, tzinfo=ET)
    e["portfolio"].refresh()
    e["orch"].run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") not in e["transport"].calls


def test_critic_still_runs_outside_session_when_extended_hours_enabled(env):
    e = env
    e["clock"].t = datetime(2026, 11, 16, 17, 0, tzinfo=ET)
    e["portfolio"].refresh()
    orch = _orch_with_budget(e, **{"market.allow_extended_hours": True})
    orch.run(e["cycle"])
    assert ("critic", "critique") in e["transport"].calls


def test_critic_skipped_when_entry_gate_blocks(env):
    e = env
    orch = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                        e["validator"], e["engine"], MarketCalendar(),
                        trigger_engine=e["triggers"], now=e["clock"],
                        alert=e["alerts"].append,
                        entry_gate=lambda ticker: "rank 9 is outside the tradeable top 5")
    orch.run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") not in e["transport"].calls


def test_critic_never_skipped_for_sell_even_when_entry_gate_blocks(env):
    e = env
    seed_position(e, "NVDA", 10.0)
    e["transport"].prop = proposal(e["iid"], action="sell", target=0.0)
    e["transport"].revised = proposal(e["iid"], action="sell", target=0.0)
    orch = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                        e["validator"], e["engine"], MarketCalendar(),
                        trigger_engine=e["triggers"], now=e["clock"],
                        alert=e["alerts"].append,
                        entry_gate=lambda ticker: "rank 9 is outside the tradeable top 5")
    orch.run(e["cycle"])
    assert ("critic", "critique") in e["transport"].calls


def test_stale_snapshot_is_refreshed_so_the_critic_runs(env):
    e = env
    e["clock"].advance(120)  # fixture refreshed at 10:00, stale window is 60s
    e["orch"].run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") in e["transport"].calls  # agent latency, not a gateway outage


def test_critic_skipped_when_gateway_is_down(env):
    e = env
    e["clock"].advance(120)

    def refuse():
        raise NotConnectedError("gateway down")

    e["fake"].connect = refuse
    e["fake"].drop_connection()
    e["orch"].run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") not in e["transport"].calls
