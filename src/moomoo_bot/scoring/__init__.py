"""Leaderboard component scoring (plan P3): conformity, news velocity, momentum.

Every scorer is deterministic and reads only the evidence store plus the
intraday features of COMPLETED bars. No LLM is called here — sentiment is read
from interpretations the interpretation stage already authored.
"""

from .components import ComponentScores, score_components
from .conformity import ConformityScore, conformity_score, profile_for
from .momentum import MomentumScore, momentum_score
from .news import NewsRiskSink, NewsScore, NewsVelocity, cluster_items, source_quality
from .normalize import (
    clamp,
    fit,
    normalize_group,
    percentile_rank,
    signed_unit,
    to_100,
    weighted_mean,
)

__all__ = [
    "ComponentScores", "score_components",
    "ConformityScore", "conformity_score", "profile_for",
    "MomentumScore", "momentum_score",
    "NewsRiskSink", "NewsScore", "NewsVelocity", "cluster_items", "source_quality",
    "clamp", "fit", "normalize_group", "percentile_rank", "signed_unit", "to_100",
    "weighted_mean",
]