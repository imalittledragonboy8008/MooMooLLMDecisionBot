from datetime import datetime, timezone

import pytest

from moomoo_bot.clock import (
    ET,
    format_dual,
    now_utc,
    parse_utc,
    to_et,
    to_utc,
    to_utc_iso,
)


def test_utc_iso_roundtrip():
    dt = datetime(2026, 11, 17, 14, 30, 0, tzinfo=timezone.utc)
    assert to_utc_iso(dt) == "2026-11-17T14:30:00.000000Z"
    assert parse_utc(to_utc_iso(dt)) == dt


def test_parse_accepts_offsets_and_normalizes():
    dt = parse_utc("2026-11-17T09:30:00-05:00")
    assert dt.utcoffset().total_seconds() == 0
    assert dt.hour == 14


def test_parse_accepts_lowercase_z():
    dt = parse_utc("2026-11-17T14:30:00z")
    assert dt == datetime(2026, 11, 17, 14, 30, tzinfo=timezone.utc)


def test_naive_rejected_everywhere():
    naive = datetime(2026, 11, 17, 9, 30)
    with pytest.raises(ValueError):
        to_utc(naive)
    with pytest.raises(ValueError):
        to_utc_iso(naive)
    with pytest.raises(ValueError):
        to_et(naive)
    with pytest.raises(ValueError):
        parse_utc("2026-11-17T09:30:00")


def test_et_dst_offsets_differ_within_year():
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=ET)
    summer = datetime(2026, 7, 15, 12, 0, tzinfo=ET)
    assert winter.utcoffset().total_seconds() == -5 * 3600
    assert summer.utcoffset().total_seconds() == -4 * 3600


def test_now_utc_is_aware():
    assert now_utc().tzinfo is not None


def test_format_dual_has_et_suffix_and_operator_zone():
    dt = datetime(2026, 11, 17, 14, 30, tzinfo=timezone.utc)
    s = format_dual(dt)
    assert " ET " in s
    assert "Asia/Singapore" in s
    assert "09:30:00 ET" in s