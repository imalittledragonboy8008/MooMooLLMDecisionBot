"""Momentum component (plan P3): ROC + VWAP distance + direction, with a
news-agreement gate.

A positive headline while price sits sharply below VWAP is not a confirmation —
it is a disagreement, and the component refuses to read it as strong momentum.
The gate caps the score at the configured neutral level; it never pushes a
score up, so it can only withhold confirmation, never manufacture it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..config import ConfigSnapshot
from .normalize import signed_unit, to_100, weighted_mean


@dataclass(frozen=True)
class MomentumScore:
    score: float | None                     # 0–100
    components: dict[str, Any] = field(default_factory=dict)
    gated: bool = False
    gate_reason: str = ""
    degraded: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"score": self.score, "components": self.components, "gated": self.gated,
                "gate_reason": self.gate_reason, "degraded": self.degraded}


def momentum_score(features: Mapping[str, Any], news_net: float | None,
                   config: ConfigSnapshot) -> MomentumScore:
    cfg = config.get("leaderboard.momentum", {}) or {}
    roc_scale = float(cfg.get("roc_scale_pct", 0.010))
    vwap_scale = float(cfg.get("vwap_distance_scale_atr", 2.0))
    degraded: list[str] = []
    components: dict[str, Any] = {}
    parts: list[tuple[float, float]] = []

    roc_values = features.get("roc") or {}
    wanted = [str(n) for n in cfg.get("roc_bars", [1, 2, 3])]
    present = [float(roc_values[n]) for n in wanted
               if isinstance(roc_values.get(n), (int, float))]
    if present:
        roc_unit = sum(signed_unit(v, roc_scale) for v in present) / len(present)
        components["roc"] = {"unit": roc_unit, "values": {n: roc_values.get(n) for n in wanted},
                             "scale_pct": roc_scale}
        parts.append((roc_unit, float(cfg.get("roc_weight", 0.45))))
    else:
        degraded.append("roc")

    distance = features.get("vwap_distance_atr")
    distance = float(distance) if isinstance(distance, (int, float)) else None
    if distance is not None:
        vwap_unit = signed_unit(distance, vwap_scale)
        components["vwap_distance"] = {"unit": vwap_unit, "atr": distance,
                                       "scale_atr": vwap_scale}
        parts.append((vwap_unit, float(cfg.get("vwap_distance_weight", 0.35))))
    else:
        degraded.append("vwap_distance_atr")

    adherence = features.get("vwap_adherence")
    if isinstance(adherence, (int, float)):
        components["direction"] = {"unit": float(adherence), "vwap_adherence": float(adherence)}
        parts.append((float(adherence), float(cfg.get("direction_weight", 0.20))))
    else:
        degraded.append("vwap_adherence")

    combined = weighted_mean(parts)
    if combined is None:
        degraded.append("no_momentum_features")
        return MomentumScore(None, components, degraded=degraded)

    score = to_100(combined)
    gate_atr = float(cfg.get("agreement_gate_atr", 1.0))
    reason = ""
    if news_net is not None and distance is not None and news_net != 0.0:
        if news_net > 0 and distance <= -gate_atr:
            reason = "positive_news_price_below_vwap"
        elif news_net < 0 and distance >= gate_atr:
            reason = "negative_news_price_above_vwap"
    if reason:
        neutral = float(cfg.get("agreement_neutral_score", 50))
        components["pre_gate_score"] = score
        score = min(score, neutral)
    return MomentumScore(score, components, gated=bool(reason), gate_reason=reason,
                         degraded=degraded)