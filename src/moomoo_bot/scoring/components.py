"""The three component scores for one ticker on one completed bar (plan P3).

Pure composition: features come from `features.IntradayFeatures`, news from
`scoring.news`. The basket-weighted composite, smoothing and ranking are P4 —
this module only produces the inputs, with every component's own detail kept so
a leaderboard snapshot can be reproduced from what it cites.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..config import ConfigSnapshot
from .conformity import conformity_score
from .momentum import momentum_score
from .news import NewsScore
from .trend import trend_score


@dataclass(frozen=True)
class ComponentScores:
    ticker: str
    basket: str
    regime: str | None
    bar_end: str | None
    conformity: float | None
    news: float | None
    momentum: float | None
    trend: float | None = None
    news_blocked: bool = False
    basket_disabled: bool = False
    degraded: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"ticker": self.ticker, "basket": self.basket, "regime": self.regime,
                "bar_end": self.bar_end, "conformity": self.conformity, "news": self.news,
                "momentum": self.momentum, "trend": self.trend,
                "news_blocked": self.news_blocked,
                "basket_disabled": self.basket_disabled, "degraded": self.degraded,
                "detail": self.detail}


def score_components(ticker: str, basket: str, intraday: Mapping[str, Any],
                     news: NewsScore | None, config: ConfigSnapshot, *,
                     trend_scale: float | None = None) -> ComponentScores:
    """`intraday` is an IntradayFeatures.compute() payload; `trend_scale` is the
    (basket, regime) cross-sectional scale, absent when the group is too small."""
    features = intraday.get("features") or {}
    conf = conformity_score(features, basket, config)
    mom = momentum_score(features, news.net if news is not None else None, config)
    trend = trend_score(features, trend_scale)
    degraded = [f"features:{d}" for d in intraday.get("degraded") or []]
    degraded += [f"conformity:{d}" for d in conf.degraded]
    degraded += [f"momentum:{d}" for d in mom.degraded]
    degraded += [f"trend:{d}" for d in trend.degraded]
    if news is None:
        degraded.append("news:absent")
        news_score = None
        blocked = False
    else:
        degraded += [f"news:{d}" for d in news.degraded]
        news_score = news.score
        blocked = news.blocked
    return ComponentScores(
        ticker=ticker, basket=basket,
        regime=intraday.get("regime"), bar_end=intraday.get("bar_end"),
        conformity=conf.score, news=news_score, momentum=mom.score, trend=trend.score,
        news_blocked=blocked, basket_disabled=conf.disabled, degraded=degraded,
        detail={"conformity": conf.as_dict(), "momentum": mom.as_dict(),
                "trend": trend.as_dict(),
                "news": news.as_dict() if news is not None else None,
                "features": dict(features)},
    )
