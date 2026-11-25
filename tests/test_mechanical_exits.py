"""P1: the entry-anchored mechanical ATR stop.

The stop fires on the ATR the entry was sized against (carried on the thesis,
backfilled for carried holdings), arms on live ATR only after the same bar
count the ranker demands, and never duplicates an in-flight exit.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from helpers import DAY, HALF_DAY, Clock, fake_session
from moomoo_bot.broker.types import OrderRequest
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


def make_env(*, store_path=None, **over):
    st = EvidenceStore(store_path) if store_path is not None else EvidenceStore()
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
    mechanical = MechanicalExits(st, config, portfolio, engine,
                                 calendar=MarketCalendar(), now=clock, alert=alerts.append)
    return SimpleNamespace(store=st, clock=clock, config=config, fake=fake,
                           portfolio=portfolio, engine=engine, alerts=alerts,
                           mechanical=mechanical)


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


def carry(env, ticker="NVDA", qty=5.0):
    """A position that existed before this bot: no buy ORDER in the store."""
    env.fake.submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                       order_type="market", client_order_id=f"carry-{ticker}"))
    env.portfolio.refresh()


def record_thesis(env, ticker="NVDA", *, entry_atr=None):
    did = create_decision(env.store, producer="test", trigger={"kind": "test"},
                          config_snapshot=env.config.as_dict(), evidence_ids=[],
                          ticker=ticker, recorded_at=env.clock())
    ThesisLog(env.store, env.portfolio, now=env.clock).record(
        {"ticker": ticker, "thesis": "demand holds", "invalidation": "demand falls",
         "thesis_evidence_ids": [], "horizon": "days"},
        did, env.config, entry=True, entry_atr=entry_atr)


def seed_thesis(env, *, review_by, entry_atr=2.0, ticker="NVDA", status="active",
                at=None):
    thesis = Thesis(ticker=ticker, thesis_text="demand holds", assumptions=[],
                    supporting_evidence_ids=[], invalidation_conditions=["demand falls"],
                    horizon="days", status=status,
                    invalidated_by="demand falls" if status == "invalidated" else None,
                    review_by=to_utc_iso(review_by), entry_atr=entry_atr)
    return env.store.append("thesis", thesis.to_payload(), producer="test",
                            subject=ticker, recorded_at=at or env.clock())


def snapshot_row(env, ticker, atr, at, *, bar_end=None, supersedes=None, bars=None):
    features = {"atr": atr}
    if bars is not None:
        features["session_bar_count"] = bars
    return env.store.append(
        "leaderboard_snapshot",
        {"ticker": ticker, "basket": "high_vol", "as_of": at.isoformat(),
         "bar_end": bar_end.isoformat() if bar_end else None,
         "detail": {"features": features}},
        producer="leaderboard", subject=ticker, recorded_at=at, supersedes=supersedes)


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


def test_backfill_reads_the_latest_buy_epoch():
    env = make_env()
    snapshot_row(env, "NVDA", 3.0, env.clock() - timedelta(minutes=5))
    buy(env)  # first epoch at 10:00
    env.clock.advance(minutes=30)
    env.portfolio.refresh()  # keep the submission snapshot fresh
    snapshot_row(env, "NVDA", 1.0, env.clock() - timedelta(minutes=5))
    buy(env)  # latest epoch at 10:30
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(1.0)


def test_bought_holding_without_an_anchor_stays_unarmed_and_alerts():
    env = make_env()
    buy(env)                          # bought at 10:00 with no snapshot on record
    repriced(env, 90.0, minutes=45)   # live ATR is never used as a fallback
    assert env.mechanical.evaluate() == []
    assert any("no entry ATR at or before the latest buy" in a for a in env.alerts)
    env.mechanical.evaluate()
    assert sum("no entry ATR" in a for a in env.alerts) == 1


def test_bought_holding_ignores_an_older_anchor_and_a_persisted_arm():
    env = make_env()
    seed_thesis(env, review_by=env.clock() + timedelta(days=2), entry_atr=3.0,
                status="invalidated")
    env.clock.advance(minutes=1)
    buy(env)  # latest buy epoch has no snapshot before it
    env.clock.advance(minutes=1)
    seed_thesis(env, review_by=env.clock() + timedelta(days=1), entry_atr=None)
    env.store.append("thesis_update",
                     {"thesis_id": None, "ticker": "NVDA", "flag": "anchor_armed",
                      "entry_atr": 3.0},
                     producer="orchestrator", subject="NVDA", recorded_at=env.clock())
    repriced(env, 92.4)  # an old 3.0 anchor would fire at 92.5
    assert env.mechanical.evaluate() == []
    assert any("latest buy" in a for a in env.alerts)
    assert not sells(env)


def test_carried_holding_recovers_an_older_positive_anchor():
    env = make_env()
    carry(env)
    seed_thesis(env, review_by=env.clock() + timedelta(days=2), entry_atr=3.0,
                status="invalidated")
    env.clock.advance(minutes=1)
    seed_thesis(env, review_by=env.clock() + timedelta(days=1), entry_atr=None)
    repriced(env, 92.4)  # stop 100 - 2.5 x 3.0 = 92.5
    acted = env.mechanical.evaluate()
    assert [a["reason"] for a in acted] == ["atr_stop"]
    assert acted[0]["atr"] == pytest.approx(3.0)


def test_carried_holding_arms_from_the_last_completed_session():
    env = make_env()
    carry(env)
    friday = env.clock() - timedelta(days=3)  # Monday's last completed session
    for atr, minutes in ((1.9, 15), (0.3, 30), (1.5, 45)):
        end = friday + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", atr, end, bar_end=end, bars=14)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(1.5)
    updates = [r for r in env.store.query(type="thesis_update", subject="NVDA")
               if r.payload.get("flag") == "anchor_armed"]
    assert len(updates) == 1
    assert updates[0].payload["entry_atr"] == pytest.approx(1.5)
    assert updates[0].payload["session_date"] == friday.date().isoformat()
    assert any("completed" in a and "armed" in a for a in env.alerts)
    fresh = MechanicalExits(env.store, env.config, env.portfolio, env.engine,
                            calendar=MarketCalendar(), now=env.clock, alert=env.alerts.append)
    assert fresh._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(1.5)
    repriced(env, 95.2)  # stop from the completed session: 100 - 2.5 x 1.5 = 96.25
    assert [a["reason"] for a in env.mechanical.evaluate()] == ["atr_stop"]


def test_armed_completed_session_stop_survives_a_thesis_renewal():
    """WMT 2026-11-25: armed at 0.33645, a renewal wrote 0.94495 and loosened
    the stop from 125.45 to 123.93. The armed anchor must stay authoritative."""
    env = make_env()
    env.fake.set_price("NVDA", 126.291125)  # avg cost; stop 125.45 at 0.33645
    carry(env)
    friday = env.clock() - timedelta(days=3)
    for atr, minutes in ((0.30, 15), (0.33645, 30), (0.40, 45)):
        end = friday + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", atr, end, bar_end=end, bars=14)
    assert env.mechanical.evaluate() == []  # quote 126.29 is above the stop
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == \
        pytest.approx(0.33645)
    updates = [r for r in env.store.query(type="thesis_update", subject="NVDA")
               if r.payload.get("flag") == "anchor_armed"]
    assert len(updates) == 1

    # post-position renewal with a much larger ATR (16:00:56Z live evidence)
    env.clock.advance(minutes=1)
    seed_thesis(env, review_by=env.clock() + timedelta(days=2), entry_atr=0.94495)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == \
        pytest.approx(0.33645)

    repriced(env, 125.44)  # below the armed stop, above the loosened one
    acted = env.mechanical.evaluate()
    assert [a["reason"] for a in acted] == ["atr_stop"]
    assert acted[0]["atr"] == pytest.approx(0.33645)
    assert acted[0]["stop"] == pytest.approx(125.45)


def test_a_new_position_epoch_rearms_from_the_new_completed_session():
    env = make_env()
    env.fake.set_price("NVDA", 126.291125)
    carry(env)
    friday = env.clock() - timedelta(days=3)
    for atr, minutes in ((0.30, 15), (0.33645, 30), (0.40, 45)):
        end = friday + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", atr, end, bar_end=end, bars=14)
    assert env.mechanical.evaluate() == []  # tracks the held position
    env.clock.advance(minutes=1)
    seed_thesis(env, review_by=env.clock() + timedelta(days=2), entry_atr=0.94495)

    # the position closes (external sell); the next evaluate sees a flat book
    env.fake.submit_order(OrderRequest(ticker="NVDA", side="sell", quantity=5,
                                       order_type="market", client_order_id="close-nvda"))
    env.portfolio.refresh()
    assert env.mechanical.evaluate() == []
    closed = [r for r in env.store.query(type="thesis_update", subject="NVDA")
              if r.payload.get("flag") == "anchor_epoch_closed"]
    assert len(closed) == 1

    # reopen as a new carried position after Monday's close: Monday is now the
    # last COMPLETED session, and the old thesis/anchor belong to a dead epoch
    env.clock.now = DAY.replace(hour=16, minute=5)
    env.fake.set_price("NVDA", 120.0)
    env.fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=5,
                                       order_type="market", client_order_id="reopen-nvda"))
    env.portfolio.refresh()
    for atr, minutes in ((1.0, 45), (1.4, 60), (1.8, 75)):
        end = DAY.replace(hour=9, minute=30) + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", atr, end, bar_end=end, bars=14)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(1.4)
    arms = [r for r in env.store.query(type="thesis_update", subject="NVDA")
            if r.payload.get("flag") == "anchor_armed"]
    assert len(arms) == 2
    assert arms[0].payload["session_date"] == DAY.date().isoformat()


def test_effective_stop_changes_are_recorded_once_with_old_new_and_cause():
    env = make_env()
    carry(env)
    seed_thesis(env, review_by=env.clock() + timedelta(days=2), entry_atr=3.0)
    assert env.mechanical.evaluate() == []  # initial level: 100 - 2.5 x 3 = 92.5
    env.clock.advance(minutes=1)
    seed_thesis(env, review_by=env.clock() + timedelta(days=2), entry_atr=2.0)
    assert env.mechanical.evaluate() == []  # renewal: 100 - 2.5 x 2 = 95
    assert env.mechanical.evaluate() == []  # unchanged: no new record
    levels = [r for r in env.store.query(type="thesis_update", subject="NVDA")
              if r.payload.get("flag") == "atr_stop_level"]
    assert len(levels) == 2
    change = levels[0].payload
    assert change["previous_stop"] == pytest.approx(92.5)
    assert change["stop"] == pytest.approx(95.0)
    assert change["cause"] == "active thesis entry_atr"
    assert levels[1].payload["previous_stop"] is None


def test_completed_session_arm_ignores_half_built_atrs():
    env = make_env()
    carry(env)
    friday = env.clock() - timedelta(days=3)
    for bars, atr, minutes in ((1, 27.18, 15), (2, 24.66, 30), (3, 20.22, 45)):
        end = friday + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", atr, end, bar_end=end, bars=bars)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) is None
    assert any("unarmed" in a for a in env.alerts)
    assert env.store.query(type="thesis_update", subject="NVDA") == []


def test_completed_session_arm_ignores_the_open_session():
    env = make_env()
    carry(env)
    env.clock.advance(minutes=45)
    for minutes in (15, 30, 45):
        end = DAY.replace(hour=9, minute=30) + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", 2.0, end, bar_end=end, bars=14)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) is None
    assert any("no entry ATR on record" in a for a in env.alerts)


def test_completed_session_arm_counts_superseded_snapshots():
    env = make_env()
    carry(env)
    friday = env.clock() - timedelta(days=3)
    first = friday + timedelta(minutes=15)
    old = snapshot_row(env, "NVDA", 9.0, first, bar_end=first, bars=14)
    snapshot_row(env, "NVDA", 8.0, first, bar_end=first, bars=14, supersedes=old)
    for atr, minutes in ((1.0, 30), (10.0, 45)):
        end = friday + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", atr, end, bar_end=end, bars=14)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(9.0)


def test_carried_holding_arms_after_the_close_from_today():
    env = make_env()
    carry(env)
    env.clock.advance(hours=6, minutes=5)  # 16:05 ET, today is complete
    for minutes in (45, 60, 75):
        end = DAY.replace(hour=9, minute=30) + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", 2.0, end, bar_end=end, bars=14)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(2.0)


def test_half_day_intraday_uses_the_previous_session_across_the_holiday():
    env = make_env()
    env.clock.now = HALF_DAY.replace(hour=12, minute=0)  # 2026-11-27, 13:00 close
    carry(env)
    wednesday = HALF_DAY - timedelta(days=2)  # 11-26 is Thanksgiving, closed
    for minutes in (15, 30, 45):
        end = wednesday.replace(hour=9, minute=30) + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", 2.0, end, bar_end=end, bars=14)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(2.0)


def test_half_day_after_the_close_uses_the_same_session():
    env = make_env()
    env.clock.now = HALF_DAY.replace(hour=14, minute=0)
    carry(env)
    for minutes in (15, 30, 45):
        end = HALF_DAY.replace(hour=9, minute=30) + timedelta(minutes=minutes)
        snapshot_row(env, "NVDA", 2.0, end, bar_end=end, bars=14)
    assert env.mechanical._entry_atr("NVDA", env.clock(), env.config) == pytest.approx(2.0)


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
