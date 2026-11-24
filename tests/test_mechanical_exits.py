"""P1: the entry-anchored mechanical ATR stop.

The stop fires on the ATR the entry was sized against (carried on the thesis,
backfilled for carried holdings), arms on live ATR only after the same bar
count the ranker demands, and never duplicates an in-flight exit.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from helpers import DAY, Clock, fake_session
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine
from moomoo_bot.mechanical_exits import MechanicalExits
from moomoo_bot.orchestrator import ThesisLog
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.store.decision_log import append_transition, create_decision
from moomoo_bot.store.schemas import Thesis
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator


def make_config(**over):
    values = {
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
        "risk": {"max_position_pct": 0.25, "max_factor_pct": 0.40, "factor_groups": {},
                 "min_trade_notional": 50, "daily_loss_stop_pct": 0.03,
                 "max_drawdown_pct": 0.10,
                 "risk_action_cooldown_minutes": 30, "max_auto_actions_per_day": 6,
                 "max_auto_closes_per_day": 3, "hard_event_severity": 0.9,
                 "mechanical_exits": {"enabled": True, "atr_multiple": 2.5},
                 "portfolio_monitor": {"drawdown_bands": [0.02, 0.05, 0.10],
                                       "day_pnl_bands": [0.015, 0.03],
                                       "rearm_margin": 0.005}},
        "leaderboard": {"features": {"min_bars": 3}},
        "state": {"state_stale_seconds": 60},
        "trading": {"fractional_shares": "auto"},
        "market": {"allow_extended_hours": False},
        "competition": {"max_single_stock_pct": 1.0},
        "budgets": {"daily_token_budget": 2000000, "monthly_token_budget": 30000000,
                    "agent_timeout_seconds": 180},
        "execution": {"decision_ttl_seconds": 1800, "overnight_ttl_grace_seconds": 300,
                      "max_adverse_move_pct": 0.015, "order_timeout_seconds": 300,
                      "partial_fill_policy": "cancel_remainder",
                      "partial_fill_grace_seconds": 60},
    }
    for dotted, val in over.items():
        node = values
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    return ConfigSnapshot(values)


class StubFeatures:
    def __init__(self, atr=None):
        self.atr = atr

    def for_ticker(self, ticker, *, now=None, limit=400):
        return {"ticker": ticker, "features": {"atr": self.atr}, "degraded": []}


def make_env(**over):
    st = EvidenceStore()
    clock = Clock(DAY.replace(hour=10, minute=0))
    config = make_config(**over)
    session, fake = fake_session()
    portfolio = PortfolioState(session, st, tickers=config.get("universe.tickers"),
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(st, config, portfolio, MarketCalendar(), now=clock)
    alerts: list[str] = []
    engine = ExecutionEngine(st, session, portfolio, validator, MarketCalendar(),
                             config, now=clock, alert=alerts.append)
    engine.recover()
    features = StubFeatures()
    mechanical = MechanicalExits(st, config, portfolio, engine, features,
                                 calendar=MarketCalendar(), now=clock, alert=alerts.append)
    return SimpleNamespace(store=st, clock=clock, config=config, fake=fake,
                           portfolio=portfolio, engine=engine, alerts=alerts,
                           features=features, mechanical=mechanical)


def buy(env, ticker="NVDA", qty=5):
    did = create_decision(env.store, producer="test", trigger={"kind": "test"},
                          config_snapshot=env.config.as_dict(), evidence_ids=[],
                          ticker=ticker, recorded_at=env.clock())
    for state in ("validated", "risk_checked", "approved"):
        append_transition(env.store, did, state, actor="test", reason="buy",
                          recorded_at=env.clock())
    env.engine.queue_decision(did, priority="entry", side="buy", quantity=qty)
    env.engine.drain()
    env.portfolio.refresh()
    return did


def record_thesis(env, ticker="NVDA", *, entry_atr=None):
    did = create_decision(env.store, producer="test", trigger={"kind": "test"},
                          config_snapshot=env.config.as_dict(), evidence_ids=[],
                          ticker=ticker, recorded_at=env.clock())
    ThesisLog(env.store, env.portfolio, now=env.clock).record(
        {"ticker": ticker, "thesis": "demand holds", "invalidation": "demand falls",
         "thesis_evidence_ids": [], "horizon": "days"},
        did, env.config, entry=True, entry_atr=entry_atr)


def seed_thesis(env, *, review_by, entry_atr=2.0, ticker="NVDA"):
    thesis = Thesis(ticker=ticker, thesis_text="demand holds", assumptions=[],
                    supporting_evidence_ids=[], invalidation_conditions=["demand falls"],
                    horizon="days", review_by=to_utc_iso(review_by), entry_atr=entry_atr)
    return env.store.append("thesis", thesis.to_payload(), producer="test",
                            subject=ticker, recorded_at=env.clock())


def snapshot_row(env, ticker, atr, at):
    env.store.append("leaderboard_snapshot",
                     {"ticker": ticker, "basket": "high_vol", "as_of": at.isoformat(),
                      "detail": {"features": {"atr": atr}}},
                     producer="leaderboard", subject=ticker, recorded_at=at)


def repriced(env, price, *, minutes=1):
    env.fake.set_price("NVDA", price)
    env.clock.advance(minutes=minutes)
    env.portfolio.refresh()


def sells(env):
    return [r for r in env.store.query(type="order", limit=100)
            if r.payload.get("side") == "sell"]


def test_stop_fires_at_entry_atr_not_live_atr():
    env = make_env()
    buy(env)
    record_thesis(env, entry_atr=2.0)  # stop = 100 - 2.5 x 2.0 = 95
    env.features.atr = 0.1             # live ATR would place the stop at 99.75
    repriced(env, 96.0)
    assert env.mechanical.evaluate() == []  # above the entry-ATR stop
    repriced(env, 94.9)
    acted = env.mechanical.evaluate()
    assert [a["reason"] for a in acted] == ["atr_stop"]
    assert acted[0]["quantity"] == 5 and acted[0]["stop"] == pytest.approx(95.0)
    assert env.mechanical.evaluate() == []  # the authored exit is still in flight
    env.engine.drain()
    orders = sells(env)
    assert len(orders) == 1
    assert orders[0].payload["quantity"] == pytest.approx(5.0)
    env.portfolio.refresh()  # the fill landed: next tick sees no position
    assert env.mechanical.evaluate() == []
    env.engine.drain()
    assert len(sells(env)) == 1


def test_stop_is_off_until_enabled():
    env = make_env(**{"risk.mechanical_exits.enabled": False})
    buy(env)
    record_thesis(env, entry_atr=2.0)
    repriced(env, 90.0)
    assert env.mechanical.evaluate() == []
    assert sells(env) == []


def test_carried_holding_backfills_from_the_snapshot_before_the_order():
    env = make_env()
    snapshot_row(env, "NVDA", 3.0, env.clock() - timedelta(minutes=5))  # pre-order
    buy(env)                                                           # order at 10:00
    env.clock.advance(minutes=1)
    snapshot_row(env, "NVDA", 0.1, env.clock())                        # post-order
    record_thesis(env, entry_atr=None)
    repriced(env, 99.0)
    # the row recorded after the order must not anchor the stop: 2.5 x 0.1 would
    # put it at 99.75 and fire here
    assert env.mechanical.evaluate() == []
    repriced(env, 92.4)  # stop from the pre-order row: 100 - 2.5 x 3.0 = 92.5
    assert [a["reason"] for a in env.mechanical.evaluate()] == ["atr_stop"]


def test_no_anchor_stays_unarmed_until_min_bars_then_alerts():
    env = make_env()
    buy(env)                       # fill at 10:00, no thesis and no snapshot
    env.features.atr = 1.0         # live stop = 97.5
    repriced(env, 97.0, minutes=30)  # two session bars: below min_bars 3
    assert env.mechanical.evaluate() == []
    assert env.alerts == []
    repriced(env, 97.0, minutes=15)  # three bars: armed on live ATR
    acted = env.mechanical.evaluate()
    assert [a["reason"] for a in acted] == ["atr_stop"]
    assert any("no entry ATR on record" in a for a in env.alerts)
    env.mechanical.evaluate()
    assert sum("no entry ATR on record" in a for a in env.alerts) == 1


def test_stale_quote_never_triggers_a_mechanical_exit():
    env = make_env()
    buy(env)
    record_thesis(env, entry_atr=2.0)
    env.fake.set_price("NVDA", 90.0)
    env.clock.advance(minutes=5)  # quotes now older than state_stale_seconds
    assert env.mechanical.evaluate() == []
    assert sells(env) == []


def test_time_stop_fires_after_review_by_and_grace():
    env = make_env()
    buy(env)
    seed_thesis(env, review_by=env.clock() - timedelta(minutes=5))
    assert env.mechanical.evaluate() == []  # grace window has not run out
    repriced(env, 100.0, minutes=6)
    acted = env.mechanical.evaluate()
    assert [a["reason"] for a in acted] == ["time_stop"]
    assert sells(env) == []  # authored, not yet submitted
    env.engine.drain()
    assert len(sells(env)) == 1


def test_time_stop_skips_while_a_horizon_review_is_pending():
    env = make_env()
    buy(env)
    seed_thesis(env, review_by=env.clock() - timedelta(minutes=20))
    assert env.mechanical.evaluate(skip_time_stop={"NVDA"}) == []
    assert [a["reason"] for a in env.mechanical.evaluate()] == ["time_stop"]


def test_atr_stop_ignores_the_horizon_review_hold():
    env = make_env()
    buy(env)
    seed_thesis(env, review_by=env.clock() + timedelta(hours=1))
    repriced(env, 94.0)
    acted = env.mechanical.evaluate(skip_time_stop={"NVDA"})
    assert [a["reason"] for a in acted] == ["atr_stop"]


def test_time_stop_residual_is_reauthorised_after_a_terminal_cancel():
    env = make_env()
    buy(env)
    thesis_id = seed_thesis(env, review_by=env.clock() - timedelta(minutes=20))
    acted = env.mechanical.evaluate()
    first = acted[0]["decision_id"]
    assert acted[0]["reason"] == "time_stop"
    append_transition(env.store, first, "abandoned", actor="operator",
                      reason="cancelled with the position still open")
    env.portfolio.refresh()
    again = env.mechanical.evaluate()
    # the one-shot was NOT consumed: the residual is re-authored per R12
    assert [a["reason"] for a in again] == ["time_stop"]
    assert again[0]["decision_id"] != first
    assert any("still held" in a for a in env.alerts)
    env.engine.drain()  # the dead decision places nothing; the retry sells all 5
    env.portfolio.refresh()
    assert len(sells(env)) == 1
    assert sells(env)[0].payload["quantity"] == pytest.approx(5.0)
    env.mechanical.evaluate()  # settles the filled exit against a flat book
    assert thesis_id in env.mechanical._time_stop_done
