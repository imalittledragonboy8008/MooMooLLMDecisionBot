"""S7 tests: split adjustment, session-aware windows, degraded path (§5.2)."""

from datetime import datetime, time, timedelta
from types import MappingProxyType

import pytest

from moomoo_bot.broker.types import AccountInfo, Position
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, UTC
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.features import FeatureEngine, open_gap_pct
from moomoo_bot.portfolio import PortfolioSnapshot
from moomoo_bot.store.store import EvidenceStore

TICKER = "NVDA"
# Mon 2026-11-09 .. Fri 2026-11-13 — a normal trading week in the fallback table
WEEK = [datetime(2026, 11, 9 + i, tzinfo=ET) for i in range(5)]


def make_config(**features):
    return ConfigSnapshot({"universe": {"tickers": [TICKER]},
                           "features": {"ma_windows": [5, 20], "volatility_window": 20,
                                        "momentum_window": 10, **features}})


def add_quote(store, day_dt, price, volume=1_000_000.0, hour=15, minute=0):
    ts = day_dt.replace(hour=hour, minute=minute)  # 15:00 ET = regular session
    store.append("quote", {"source": "moomoo_quote", "tickers": [TICKER],
                           "event_type": "quote", "is_official": True,
                           "title": f"{TICKER} quote", "price": price, "volume": volume,
                           "quote_type": "synthetic", "normalized": ""},
                 producer="test", effective_at=ts, subject=TICKER)


def snapshot(now, positions=()):
    return PortfolioSnapshot(as_of=now, state_version=1,
                             account=AccountInfo(cash=5000.0, equity=10000.0,
                                                 buying_power=5000.0, market_val=5000.0),
                             positions=tuple(positions), open_orders=(),
                             quotes=MappingProxyType({}))


@pytest.fixture
def env():
    store = EvidenceStore()
    cal = MarketCalendar()
    yield store, cal
    store.close()


def test_split_fixture_leaves_mas_intact(env):
    store, cal = env
    # 10:1 split effective day 3: raw 1000,1000,100,105,110 -> adjusted 100,100,100,105,110
    for day, price in zip(WEEK, [1000.0, 1000.0, 100.0, 105.0, 110.0]):
        add_quote(store, day, price)
    mon = datetime(2026, 11, 16, tzinfo=ET)
    add_quote(store, mon, 110.0, volume=2_000_000.0)
    splits = {WEEK[2].date(): 10.0}
    engine = FeatureEngine(make_config(), cal, store,
                           adjustment_fetcher=lambda t: splits)
    rid = engine.compute(TICKER, snapshot(mon.replace(hour=16)))
    p = store.get(rid).payload
    assert p["degraded"] == []
    assert p["features"]["moving_averages"]["5"] == pytest.approx(105.0)
    assert p["features"]["returns"]["1d"] == pytest.approx(0.0)
    # pre-split volumes x10: [10M,10M,1M,1M,1M,2M] -> 2M / mean(10M,10M,1M,1M,1M)
    assert p["features"]["volume_change"] == pytest.approx(2.0 / 4.6)


def test_unadjusted_split_without_data_is_degraded_not_raw(env):
    store, cal = env
    for day, price in zip(WEEK, [1000.0, 1000.0, 100.0, 105.0, 110.0]):
        add_quote(store, day, price)
    engine = FeatureEngine(make_config(), cal, store, adjustment_fetcher=lambda t: None)
    rid = engine.compute(TICKER, snapshot(WEEK[4].replace(hour=16)))
    p = store.get(rid).payload
    assert "moving_averages" in p["degraded"]
    assert "moving_averages" not in p["features"]
    # portfolio features still computed from the snapshot
    assert p["features"]["cash"] == 5000.0


def test_fetcher_failure_degrades_and_caches(env):
    store, cal = env
    add_quote(store, WEEK[0], 100.0)
    calls = []

    def broken(t):
        calls.append(t)
        raise RuntimeError("EDGAR down")

    engine = FeatureEngine(make_config(), cal, store, adjustment_fetcher=broken)
    p1 = store.get(engine.compute(TICKER, snapshot(WEEK[0].replace(hour=16)))).payload
    p2 = store.get(engine.compute(TICKER, snapshot(WEEK[0].replace(hour=16)))).payload
    assert p1["degraded"] and p2["degraded"]
    assert len(calls) == 1  # deterministic cache: one fetch per ticker


def test_gap_flagged_and_off_session_ticks_excluded(env):
    store, cal = env
    fri = datetime(2026, 11, 13, tzinfo=ET)
    mon = datetime(2026, 11, 16, tzinfo=ET)
    add_quote(store, fri, 100.0)
    add_quote(store, mon, 102.0)
    # pre-market tick on Monday must not enter the session bar
    store.append("quote", {"source": "moomoo_quote", "tickers": [TICKER],
                           "event_type": "quote", "is_official": True, "title": "q",
                           "price": 999.0, "volume": 1.0, "quote_type": "synthetic",
                           "normalized": ""},
                 producer="test", effective_at=mon.replace(hour=5), subject=TICKER)
    engine = FeatureEngine(make_config(), cal, store, adjustment_fetcher=lambda t: {})
    rid = engine.compute(TICKER, snapshot(mon.replace(hour=16)))
    p = store.get(rid).payload
    assert p["features"]["returns"]["1d"] == pytest.approx(0.02)
    assert p["gap_flags"] == [{"from": "2026-11-13", "to": "2026-11-16"}]
    bars = engine.session_bars(TICKER)
    assert [b["close"] for b in bars] == [100.0, 102.0]


def test_position_features_read_only_from_snapshot(env):
    store, cal = env
    add_quote(store, WEEK[0], 100.0)
    engine = FeatureEngine(make_config(), cal, store, adjustment_fetcher=lambda t: {})
    pos = Position(ticker=TICKER, quantity=10.0, market_val=1000.0,
                   avg_cost=90.0, unrealized_pl=100.0)
    rid = engine.compute(TICKER, snapshot(WEEK[0].replace(hour=16), positions=[pos]))
    f = store.get(rid).payload["features"]
    assert f["position_qty"] == 10.0
    assert f["position_weight"] == pytest.approx(0.10)
    assert f["gross_exposure"] == pytest.approx(0.5)


def test_open_gap_pct(env):
    store, cal = env
    fri = datetime(2026, 11, 13, tzinfo=ET)
    mon = datetime(2026, 11, 16, tzinfo=ET)
    add_quote(store, fri, 100.0, hour=15)
    add_quote(store, fri, 101.0, hour=15, minute=30)  # later tick wins as close
    store.append("quote", {"source": "moomoo_quote", "tickers": [TICKER],
                           "event_type": "quote", "is_official": True, "title": "q",
                           "price": 107.06, "volume": 1.0, "quote_type": "synthetic",
                           "normalized": ""},
                 producer="test", effective_at=mon.replace(hour=9, minute=35),
                 subject=TICKER)
    gap = open_gap_pct(store, cal, TICKER, mon.replace(hour=10))
    assert gap == pytest.approx(0.06)
    assert open_gap_pct(store, cal, "AMD", mon.replace(hour=10)) is None


def test_adjustment_cache_refreshes_next_trading_day(env):
    store, cal = env
    for day in WEEK:
        add_quote(store, day, 1000.0)
    split_table: dict = {}
    calls = []

    def fetcher(t):
        calls.append(t)
        return dict(split_table)

    clock = [WEEK[4].replace(hour=16)]
    engine = FeatureEngine(make_config(), cal, store,
                           adjustment_fetcher=fetcher, now=lambda: clock[0])
    p1 = store.get(engine.compute(TICKER, snapshot(clock[0]))).payload
    assert p1["degraded"] == []
    assert p1["features"]["moving_averages"]["5"] == pytest.approx(1000.0)
    # a 10:1 split becomes effective Monday; the fetcher now reports it
    mon = datetime(2026, 11, 16, tzinfo=ET)
    split_table[mon.date()] = 10.0
    week2 = [mon + timedelta(days=i) for i in range(5)]
    for day in week2:
        add_quote(store, day, 100.0)
    clock[0] = week2[4].replace(hour=16)
    p2 = store.get(engine.compute(TICKER, snapshot(clock[0]))).payload
    assert p2["degraded"] == []
    assert p2["features"]["moving_averages"]["5"] == pytest.approx(100.0)
    assert p2["features"]["returns"]["5d"] == pytest.approx(0.0)
    assert len(calls) == 2  # one fetch per ET day, not per process
    # same-day repeat still uses the cache
    engine.compute(TICKER, snapshot(clock[0]))
    assert len(calls) == 2


def test_open_gap_pct_none_outside_regular_session(env):
    store, cal = env
    fri = datetime(2026, 11, 13, tzinfo=ET)
    mon = datetime(2026, 11, 16, tzinfo=ET)
    add_quote(store, fri, 94.0, hour=9, minute=35)
    add_quote(store, fri, 100.0, hour=15)
    add_quote(store, mon, 100.0, hour=9, minute=35)  # flat open
    add_quote(store, mon, 106.0, hour=15, minute=30)  # intraday rally, not a gap
    assert open_gap_pct(store, cal, TICKER, mon.replace(hour=10)) == pytest.approx(0.0)
    assert open_gap_pct(store, cal, TICKER, mon.replace(hour=16, minute=30)) is None
    assert open_gap_pct(store, cal, TICKER, mon.replace(hour=8)) is None
    # half-day: Black Friday 2026-11-27 closes 13:00 ET
    hf = datetime(2026, 11, 27, tzinfo=ET)
    add_quote(store, hf, 50.0, hour=9, minute=35)
    add_quote(store, hf, 53.0, hour=12, minute=30)
    assert open_gap_pct(store, cal, TICKER, hf.replace(hour=14)) is None