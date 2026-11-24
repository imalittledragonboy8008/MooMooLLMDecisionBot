"""P2 tests: intraday features on completed bars, with known-value fixtures.

Every expected number below is hand-computed from the fixture bars, so a change
in a definition (typical price, ATR window, adherence, RVOL baseline) fails here
rather than silently shifting every score.
"""

import statistics
from datetime import datetime, time, timedelta

import pytest

from moomoo_bot.bars import BarRecorder, regime_of
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, parse_utc
from moomoo_bot.features import (
    IntradayFeatures,
    atr,
    atr_pct,
    roc,
    running_vwaps,
    rvol,
    session_vwap,
    split_sessions,
    true_ranges,
    vol_profile,
    vwap_adherence,
    vwap_distance_atr,
)
from helpers import DAY, bar, config_with, fake_session, session_bars, store

T = "NVDA"


def fixture_bars():
    """Three completed bars with hand-computable TR / VWAP / adherence."""
    return [
        bar(T, DAY.replace(hour=9, minute=45), open_=100.0, high=102.0, low=99.0,
            close=101.0, volume=100.0),
        bar(T, DAY.replace(hour=10, minute=0), open_=101.0, high=104.0, low=100.0,
            close=103.0, volume=100.0),
        bar(T, DAY.replace(hour=10, minute=15), open_=103.0, high=103.5, low=98.0,
            close=99.0, volume=100.0),
    ]


NOW = DAY.replace(hour=10, minute=15)


# -- ATR ------------------------------------------------------------------------

def test_true_range_known_values():
    # bar1 has no prior close: 102-99 = 3
    # bar2: max(104-100, |104-101|, |100-101|) = 4
    # bar3: max(103.5-98, |103.5-103|, |98-103|) = 5.5
    assert true_ranges(fixture_bars()) == [3.0, 4.0, 5.5]


def test_atr_is_the_mean_of_the_window():
    bars = fixture_bars()
    assert atr(bars, 14) == pytest.approx((3.0 + 4.0 + 5.5) / 3)
    assert atr(bars, 2) == pytest.approx((4.0 + 5.5) / 2)
    assert atr([], 14) is None


def test_atr_pct_is_atr_over_last_close():
    bars = fixture_bars()
    assert atr_pct(bars, 14) == pytest.approx(((3 + 4 + 5.5) / 3) / 99.0)
    assert atr_pct(bars, 14) == atr(bars, 14) / bars[-1].close


def test_atr_pct_survives_a_zero_close():
    bars = [bar(T, NOW, close=0.0, high=0.0, low=0.0)]
    assert atr_pct(bars) is None


# -- VWAP -----------------------------------------------------------------------

def test_session_vwap_known_value():
    # typical prices 302/3, 307/3, 300.5/3 at equal volume 100
    expected = (100 * (302 / 3 + 307 / 3 + 300.5 / 3)) / 300
    assert session_vwap(fixture_bars()) == pytest.approx(expected)
    assert expected == pytest.approx(101.0555555556)


def test_running_vwaps_are_cumulative():
    vwaps = running_vwaps(fixture_bars())
    assert vwaps[0] == pytest.approx(302 / 3)
    assert vwaps[1] == pytest.approx((302 / 3 + 307 / 3) / 2)
    assert vwaps[2] == pytest.approx(session_vwap(fixture_bars()))


def test_zero_volume_bars_do_not_move_vwap():
    bars = [bar(T, DAY.replace(hour=9, minute=45), close=100.0, high=100.0,
                low=100.0, volume=0.0),
            bar(T, DAY.replace(hour=10, minute=0), close=110.0, high=110.0,
                low=110.0, volume=10.0)]
    vwaps = running_vwaps(bars)
    assert vwaps[0] is None
    assert vwaps[1] == pytest.approx(110.0)
    assert session_vwap(bars) == pytest.approx(110.0)
    assert vwap_adherence(bars) == pytest.approx(1.0)


def test_vwap_adherence_counts_bars_at_or_above_running_vwap():
    # 101 >= 100.667 yes; 103 >= 101.5 yes; 99 >= 101.056 no
    assert vwap_adherence(fixture_bars()) == pytest.approx(2 / 3)


def test_vwap_adherence_extremes():
    opening = DAY.replace(hour=9, minute=45)
    up = [bar(T, opening + timedelta(minutes=15 * i), close=100.0 + i,
              high=100.5 + i, low=99.5 + i, volume=10.0) for i in range(4)]
    assert vwap_adherence(up) == pytest.approx(1.0)
    assert vwap_adherence([]) is None


def test_vwap_distance_is_signed_and_in_atr_units():
    bars = fixture_bars()
    expected = (99.0 - session_vwap(bars)) / atr(bars, 14)
    assert vwap_distance_atr(bars, 14) == pytest.approx(expected)
    assert expected < 0  # closed below VWAP
    assert expected == pytest.approx(-0.4933333333)


def test_vwap_distance_needs_a_nonzero_atr():
    opening = DAY.replace(hour=9, minute=45)
    flat = [bar(T, opening + timedelta(minutes=15 * i), close=100.0,
                high=100.0, low=100.0, volume=10.0) for i in range(3)]
    assert atr(flat) == 0.0
    assert vwap_distance_atr(flat) is None


# -- ROC ------------------------------------------------------------------------

def test_roc_known_values_and_window_limit():
    bars = fixture_bars()
    assert roc(bars, 1) == pytest.approx(99 / 103 - 1)
    assert roc(bars, 2) == pytest.approx(99 / 101 - 1)
    assert roc(bars, 3) is None
    assert roc(bars, 0) is None


def test_roc_does_not_cross_the_overnight_gap():
    yesterday = session_bars(T, DAY - timedelta(days=3))
    today = fixture_bars()
    sessions = split_sessions(yesterday + today)
    assert len(sessions) == 2
    assert roc(sessions[max(sessions)], 1) == pytest.approx(99 / 103 - 1)


# -- RVOL -----------------------------------------------------------------------

def test_rvol_uses_the_same_time_of_day_slot():
    prior_day = DAY - timedelta(days=3)
    prior = [bar(T, prior_day.replace(hour=10, minute=15), close=100.0, volume=500.0),
             bar(T, prior_day.replace(hour=15, minute=0), close=100.0, volume=5000.0)]
    today = [bar(T, DAY.replace(hour=9, minute=45), close=100.0, volume=100.0),
             bar(T, DAY.replace(hour=10, minute=15), close=100.0, volume=1000.0)]
    # the 15:00 slot's 5000 shares must NOT dilute the 10:15 baseline of 500
    assert rvol(prior + today, baseline_sessions=5) == pytest.approx(2.0)


def test_rvol_averages_the_slot_across_prior_sessions():
    bars = []
    for offset, volume in ((3, 400.0), (4, 600.0)):
        d = DAY - timedelta(days=offset)
        bars.append(bar(T, d.replace(hour=10, minute=15), close=100.0, volume=volume))
    bars.append(bar(T, DAY.replace(hour=10, minute=15), close=100.0, volume=1000.0))
    assert rvol(bars, baseline_sessions=5) == pytest.approx(1000.0 / 500.0)


def test_rvol_baseline_is_limited_to_recent_sessions():
    bars = [bar(T, (DAY - timedelta(days=20)).replace(hour=10, minute=15),
                close=100.0, volume=100000.0)]
    for offset in (3, 4):
        d = DAY - timedelta(days=offset)
        bars.append(bar(T, d.replace(hour=10, minute=15), close=100.0, volume=500.0))
    bars.append(bar(T, DAY.replace(hour=10, minute=15), close=100.0, volume=1000.0))
    assert rvol(bars, baseline_sessions=2) == pytest.approx(2.0)


def test_rvol_falls_back_to_the_regime_bucket():
    cfg = config_with()
    prior_day = DAY - timedelta(days=3)
    # no 10:15 history, but plenty of midday history
    prior = [bar(T, prior_day.replace(hour=11, minute=0), close=100.0, volume=400.0),
             bar(T, prior_day.replace(hour=12, minute=0), close=100.0, volume=600.0)]
    today = [bar(T, DAY.replace(hour=11, minute=15), close=100.0, volume=1000.0)]
    assert rvol(prior + today, config=cfg) == pytest.approx(2.0)
    assert rvol(prior + today) is None  # no config ⇒ no fallback, degraded


def test_rvol_without_history_is_degraded_not_fabricated():
    assert rvol(fixture_bars()) is None
    assert rvol([]) is None
    zero = [bar(T, (DAY - timedelta(days=3)).replace(hour=10, minute=15),
                close=100.0, volume=0.0),
            bar(T, DAY.replace(hour=10, minute=15), close=100.0, volume=10.0)]
    assert rvol(zero) is None


# -- volatility profile -----------------------------------------------------------

def test_vol_profile_is_per_regime_and_skips_overnight():
    cfg = config_with()
    bars = [bar(T, DAY.replace(hour=9, minute=45), close=100.0),
            bar(T, DAY.replace(hour=10, minute=0), close=101.0),
            bar(T, DAY.replace(hour=10, minute=15), close=100.0),
            bar(T, DAY.replace(hour=15, minute=15), close=110.0),
            bar(T, DAY.replace(hour=15, minute=30), close=111.0),
            bar(T, DAY.replace(hour=15, minute=45), close=112.0)]
    profile = vol_profile(bars, cfg)
    assert set(profile) == {"open", "close"}
    import math
    import statistics
    open_returns = [math.log(101 / 100), math.log(100 / 101)]
    assert profile["open"] == pytest.approx(statistics.pstdev(open_returns))
    # the 10:15 -> 15:15 return spans two buckets and belongs to neither
    close_returns = [math.log(111 / 110), math.log(112 / 111)]
    assert profile["close"] == pytest.approx(statistics.pstdev(close_returns))
    assert "midday" not in profile


def test_regime_boundaries():
    cfg = config_with()
    assert regime_of(DAY.replace(hour=9, minute=45), cfg) == "open"
    assert regime_of(DAY.replace(hour=10, minute=29), cfg) == "open"
    assert regime_of(DAY.replace(hour=10, minute=30), cfg) == "midday"
    assert regime_of(DAY.replace(hour=15, minute=0), cfg) == "close"
    assert regime_of(DAY.replace(hour=16, minute=0), cfg) == "close"
    assert regime_of(DAY.replace(hour=9, minute=0), cfg) is None
    assert regime_of(DAY.replace(hour=16, minute=30), cfg) is None


# -- engine integration -------------------------------------------------------------

def engine(now=NOW, cfg=None):
    st = store()
    session, fake = fake_session()
    rec = BarRecorder(st, session, cfg or config_with(), MarketCalendar(),
                      now=lambda: now)
    return IntradayFeatures(cfg or config_with(), rec, now=lambda: now), rec, st


def test_compute_known_values_end_to_end():
    eng, rec, st = engine()
    rec.record(T, fixture_bars(), now=NOW)
    out = eng.for_ticker(T, now=NOW)
    f = out["features"]
    assert parse_utc(out["bar_end"]) == NOW
    assert out["regime"] == "open"
    assert out["session_date"] == "2026-11-16"
    assert f["atr_pct"] == pytest.approx(((3 + 4 + 5.5) / 3) / 99.0)
    assert f["vwap"] == pytest.approx(101.0555555556)
    assert f["vwap_adherence"] == pytest.approx(2 / 3)
    assert f["vwap_distance_atr"] == pytest.approx(-0.4933333333)
    assert f["roc"]["1"] == pytest.approx(99 / 103 - 1)
    assert f["roc"]["3"] is None
    assert f["session_bar_count"] == 3
    assert "rvol" in out["degraded"] and "roc_window" in out["degraded"]
    assert out["inputs"]["adjusted_source"] == "kline_autype"
    st.close()


def test_forming_bar_never_reaches_a_feature():
    eng, rec, st = engine()
    bars = fixture_bars()
    forming = bar(T, NOW + timedelta(minutes=15), close=200.0, high=200.0, low=200.0)
    rec.record(T, bars + [forming], now=NOW)
    out = eng.for_ticker(T, now=NOW)
    assert out["features"]["last_close"] == 99.0
    assert out["features"]["session_bar_count"] == 3
    # even if a forming bar is handed straight to compute(), it is dropped
    direct = eng.compute(T, bars + [forming], now=NOW)
    assert direct["features"]["last_close"] == 99.0
    st.close()


def test_no_bars_is_degraded_not_zero():
    eng, rec, st = engine()
    out = eng.for_ticker(T, now=NOW)
    assert out["features"] == {}
    assert out["degraded"] == ["no_completed_bars"]
    assert out["bar_end"] is None
    st.close()


def test_insufficient_session_bars_is_flagged():
    eng, rec, st = engine()
    rec.record(T, fixture_bars()[:1], now=NOW)
    out = eng.for_ticker(T, now=NOW)
    assert "insufficient_session_bars" in out["degraded"]
    assert out["features"]["atr_pct"] is not None  # one TR is still a valid ATR
    st.close()


def test_trend_uses_closed_sessions_only_and_stays_off_a_gap():
    eng, rec, st = engine()
    cal = MarketCalendar()
    days, d = [], DAY.date()
    for _ in range(7):
        d = cal.previous_trading_day(d)
        days.append(d)
    days.reverse()
    closes = [100.0 + i for i in range(7)]
    history = [bar(T, datetime.combine(day, time(10, 0), tzinfo=ET), close=close)
               for day, close in zip(days, closes)]
    today = bar(T, DAY.replace(hour=9, minute=45), close=200.0)   # an intraday jump
    out = eng.compute(T, history + [today], now=NOW)
    f = out["features"]
    returns = [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes))]
    sigma = statistics.pstdev(returns)
    assert f["session_return"] == pytest.approx(closes[-1] / closes[-2] - 1.0)
    assert f["sigma_daily"] == pytest.approx(sigma)
    assert f["trend_ratio"] == pytest.approx((closes[-1] / closes[-2] - 1.0) / sigma)
    assert f["trend_inputs"]["session_dates"][-1] == days[-1].isoformat()
    assert f["trend_inputs"]["closes"][-1] == closes[-1]     # today is not folded in
    assert "trend_history" not in out["degraded"]
    # a hole in the closed-session sequence is a gap, never a silent span
    holed = [b for b in history if b.end.date() != days[-2]]
    gap = eng.compute(T, holed + [today], now=NOW)
    assert gap["features"]["trend_ratio"] is None
    assert "trend_gap" in gap["degraded"]
    st.close()


def test_universe_compute_is_per_ticker():
    eng, rec, st = engine()
    rec.record("NVDA", fixture_bars(), now=NOW)
    rec.record("AMD", session_bars("AMD", DAY)[:3], now=NOW)
    out = eng.for_universe(["NVDA", "AMD", "MU"], now=NOW)
    assert set(out) == {"NVDA", "AMD", "MU"}
    assert out["MU"]["degraded"] == ["no_completed_bars"]
    assert out["NVDA"]["features"]["vwap"] != out["AMD"]["features"]["vwap"]
    st.close()


def test_features_use_the_latest_session_only():
    eng, rec, st = engine(now=DAY.replace(hour=16, minute=0))
    old = session_bars(T, DAY - timedelta(days=3))
    rec.record(T, old + fixture_bars(), now=DAY.replace(hour=16, minute=0))
    out = eng.for_ticker(T, now=DAY.replace(hour=16, minute=0))
    assert out["session_date"] == "2026-11-16"
    assert out["features"]["session_bar_count"] == 3
    assert out["features"]["last_close"] == 99.0
    st.close()