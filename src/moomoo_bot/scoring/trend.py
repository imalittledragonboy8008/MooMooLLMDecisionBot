"""Closed-session trend component: one-session return in units of the name's
own daily sigma.

The ratio itself is a feature (features.IntradayFeatures); this module only
maps it to 0–100 once the caller supplies a cross-sectional scale. The scale
comes from the (basket, regime) peers on the same bar, so a 2-sigma day in a
quiet basket and a 2-sigma day in a volatile one are both "full scale" without
comparing raw returns across baskets.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .normalize import signed_unit, to_100


@dataclass(frozen=True)
class TrendScore:
    score: float | None                     # 0–100
    ratio: float | None = None
    scale: float | None = None
    degraded: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"score": self.score, "ratio": self.ratio, "scale": self.scale,
                "degraded": self.degraded}


def trend_score(features: Mapping[str, Any], scale: float | None) -> TrendScore:
    ratio = features.get("trend_ratio")
    ratio = float(ratio) if isinstance(ratio, (int, float)) else None
    degraded: list[str] = []
    if ratio is None:
        degraded.append("trend_ratio")
    if scale is None or scale <= 0:
        degraded.append("trend_group")
    if degraded:
        return TrendScore(None, ratio, scale, degraded)
    return TrendScore(to_100(signed_unit(ratio, scale)), ratio, scale)
