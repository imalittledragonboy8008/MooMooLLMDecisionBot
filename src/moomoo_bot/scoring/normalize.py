"""0–100 scaling for the leaderboard components (plan P3).

Two normalizations live here and they are not interchangeable:

* `fit` scales a raw feature against its BASKET profile. This is the "within
  basket" half of the normalization: the same ATR% is a fit for high_vol and a
  misfit for broad_etf, and a lone name can be scored without knowing its peers.
  The "× regime" half comes from the features themselves — RVOL is measured
  against the same time-of-day slot / regime bucket, never a flat all-day mean.
* `normalize_group` scales peers by percentile inside one (basket, regime)
  group. That is the composite step (P4); applying it to a component would
  erase the absolute direction flip the profile exists to express.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def to_100(raw01: float) -> float:
    return clamp(raw01) * 100.0


def fit(value: float | None, spec: Mapping[str, Any]) -> float | None:
    """Profile fit in [0,1]. None in ⇒ None out: a degraded feature is never
    silently scored as a perfect or a terrible fit."""
    if value is None:
        return None
    low = float(spec.get("low", 0.0))
    high = float(spec.get("high", 1.0))
    prefer = str(spec.get("prefer", "high"))
    if prefer == "band":
        if low <= value <= high:
            return 1.0
        width = (high - low) * float(spec.get("tolerance", 0.5))
        if width <= 0:
            return 1.0 if value == low else 0.0
        distance = low - value if value < low else value - high
        return clamp(1.0 - distance / width)
    if high <= low:
        return 1.0 if (value <= low if prefer == "low" else value >= high) else 0.0
    if prefer == "low":
        return clamp((high - value) / (high - low))
    if prefer == "high":
        return clamp((value - low) / (high - low))
    raise ValueError(f"unknown conformity prefer {prefer!r}")


def signed_unit(value: float, scale: float) -> float:
    """Map a signed raw value onto [0,1] with `scale` as the full-scale move."""
    if scale <= 0:
        return 0.5
    return (clamp(value / scale, -1.0, 1.0) + 1.0) / 2.0


def weighted_mean(parts: Iterable[tuple[float, float]]) -> float | None:
    """Weight renormalizes over the parts actually present, so one degraded
    feature does not drag the whole component toward zero."""
    total = 0.0
    weight = 0.0
    for value, w in parts:
        if w <= 0:
            continue
        total += value * w
        weight += w
    return total / weight if weight > 0 else None


def percentile_rank(value: float, peers: Iterable[float]) -> float:
    """Fraction of peers below `value`, ties counted half. No peers ⇒ 0.5."""
    others = list(peers)
    if not others:
        return 0.5
    below = sum(1 for p in others if p < value)
    equal = sum(1 for p in others if p == value)
    return (below + 0.5 * equal) / len(others)


def normalize_group(values: Mapping[str, float | None]) -> dict[str, float | None]:
    """Cross-sectional 0–100 within one group. None stays None: an unscored
    name is absent from the ranking, never ranked last with a fake score."""
    present = {k: v for k, v in values.items() if v is not None}
    out: dict[str, float | None] = dict.fromkeys(values)
    for ticker, value in present.items():
        peers = [v for k, v in present.items() if k != ticker]
        out[ticker] = to_100(percentile_rank(value, peers))
    return out