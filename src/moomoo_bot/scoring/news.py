"""News velocity (plan P3).

Composes the four existing deterministic stages instead of re-implementing them:
`feeds` already deduped each item at ingestion, `triggers`' shingle/Jaccard
clustering makes ten copies of one headline ONE catalyst, `interpret` supplies
sentiment and confidence (= 1 − uncertainty), and `risk`'s half-life decay ages
the catalyst out.

    contribution = sentiment × novelty × decay × source_quality × confidence
    news_score   = 50 + 50 × clamp(net, −1, +1)

Two nets, deliberately. `net` scores; `risk_net` may block. A source below the
quality floor or a reading below the confidence floor can only SUBTRACT from the
score and can never raise a block — sentiment confidence is not calibrated yet
(plan open item), so untrusted news must not be able to add risk.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from ..clock import now_utc, to_utc_iso
from ..config import ConfigSnapshot
from ..store.retrieval import jaccard, shingles
from ..store.schemas import coerce_relevance, provenance_key
from ..store.store import EvidenceStore, Record
from .normalize import clamp

log = logging.getLogger(__name__)

SENTIMENT_SIGN = {"bullish": 1.0, "bearish": -1.0, "neutral": 0.0}
BLOCK_RISK_TYPE = "news_severity"


class NewsRiskSink(Protocol):
    """RiskEngine satisfies this structurally; scoring never needs the rest of
    the engine (portfolio, execution, calendar) to raise a news block."""

    def observe(self, ticker: str, risk_type: str, origin: str, severity: float,
                evidence_ids: list[str], *, scope: str | None = None) -> str: ...

    def resolve(self, ticker: str, provenance: str, reason: str) -> str: ...


@dataclass(frozen=True)
class NewsScore:
    ticker: str
    score: float                            # 0–100
    net: float                              # clamp(Σ catalyst contributions)
    risk_net: float                         # trusted catalysts only; drives the block
    blocked: bool
    as_of: str
    catalysts: list[dict[str, Any]] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"ticker": self.ticker, "score": self.score, "net": self.net,
                "risk_net": self.risk_net, "blocked": self.blocked, "as_of": self.as_of,
                "catalysts": self.catalysts, "degraded": self.degraded,
                "evidence_ids": self.evidence_ids}


def source_quality(source: str, config: ConfigSnapshot) -> float:
    table = config.get("priority.source_reliability", {}) or {}
    return float(table.get(source, table.get("unknown", 0.4)))


def item_shingles(rec: Record) -> frozenset:
    p = rec.payload
    return shingles(f"{p.get('title', '')} {p.get('normalized') or p.get('text', '')}")


def cluster_items(items: list[Record], similarity: float
                  ) -> list[tuple[str, list[tuple[Record, float]]]]:
    """Same rule as TriggerEngine._assign: join the best-matching cluster, and
    novelty = 1 − max similarity to the members already there. The first copy
    of a story carries novelty 1.0; the ninth carries ~0, so a cluster is worth
    exactly one catalyst. Clustering is text-only here — the items are already
    filtered to one ticker."""
    seen: set[str] = set()
    clusters: list[tuple[str, list[tuple[Record, float]], list[frozenset]]] = []
    for rec in sorted(items, key=lambda r: (r.effective_at, r.id)):
        if rec.id in seen:
            continue
        seen.add(rec.id)
        sh = item_shingles(rec)
        best_index = -1
        best_sim = 0.0
        for i, (_, _, member_shingles) in enumerate(clusters):
            sim = max((jaccard(sh, m) for m in member_shingles), default=0.0)
            if sim >= similarity and sim > best_sim:
                best_index, best_sim = i, sim
        novelty = 1.0 - best_sim
        if best_index < 0:
            clusters.append((rec.id, [(rec, novelty)], [sh]))
        else:
            clusters[best_index][1].append((rec, novelty))
            clusters[best_index][2].append(sh)
    return [(cid, members) for cid, members, _ in clusters]


class NewsVelocity:
    def __init__(self, store: EvidenceStore, config: ConfigSnapshot, *,
                 now: Callable[[], datetime] = now_utc,
                 risk_sink: NewsRiskSink | None = None):
        self._store = store
        self._config = config
        self._now = now
        self._risk = risk_sink
        # 0.0 keeps the legacy truthiness gate: any relevance above zero counts
        self._min_relevance = float(self._cfg("min_relevance", 0.0))

    def _cfg(self, key: str, default: Any) -> Any:
        return self._config.get(f"leaderboard.news.{key}", default)

    def _interpretations(self, ticker: str, since: datetime, now: datetime
                         ) -> dict[str, Record]:
        """Latest usable reading per source item. Interpretations are stored
        under their source item, so the ticker filter is on the payload."""
        out: dict[str, Record] = {}
        for rec in self._store.query(type="interpretation", since=since, until=now,
                                     limit=10000):
            p = rec.payload
            if (p.get("ticker") != ticker or p.get("abstain") or not p.get("relevant")
                    or coerce_relevance(p["relevant"]) <= self._min_relevance):
                continue
            sid = p.get("source_item_id") or ""
            prev = out.get(sid)
            if prev is None or (rec.recorded_at, rec.id) > (prev.recorded_at, prev.id):
                out[sid] = rec
        return out

    def _catalyst(self, item: Record, novelty: float, interp: Record, now: datetime,
                  half_life: float, min_quality: float, min_confidence: float
                  ) -> dict[str, Any]:
        p = interp.payload
        sign = SENTIMENT_SIGN.get(str(p.get("sentiment")), 0.0)
        confidence = clamp(1.0 - float(p.get("uncertainty", 1.0)))
        quality = source_quality(str(item.payload.get("source", "unknown")), self._config)
        age_h = max(0.0, (now - item.effective_at).total_seconds() / 3600.0)
        decay = 0.5 ** (age_h / half_life) if half_life > 0 else 0.0
        raw = sign * novelty * decay * quality * confidence
        trusted = quality >= min_quality and confidence >= min_confidence
        return {
            "item_id": item.id, "interpretation_id": interp.id,
            "title": item.payload.get("title", ""),
            "source": item.payload.get("source", "unknown"),
            "sentiment": p.get("sentiment"), "sign": sign,
            "novelty": novelty, "decay": decay, "age_hours": age_h,
            "source_quality": quality, "confidence": confidence, "trusted": trusted,
            "raw": raw,
            "contribution": raw if trusted else min(raw, 0.0),
            "risk_contribution": raw if trusted else 0.0,
            "effective_at": to_utc_iso(item.effective_at),
        }

    def _active_block(self, ticker: str, provenance: str) -> dict[str, Any] | None:
        obs = [r for r in self._store.query(type="risk_observation", subject=ticker,
                                            limit=10000)
               if r.payload.get("provenance") == provenance]
        if not obs:
            return None
        res = [r.recorded_at for r in
               self._store.query(type="risk_resolution", subject=ticker, limit=10000)
               if r.payload.get("provenance") == provenance]
        newest = max(obs, key=lambda r: (r.recorded_at, r.id))
        if res and newest.recorded_at <= max(res):
            return None
        return {"severity": max(float(r.payload.get("severity", 0.0)) for r in obs),
                "recorded_at": newest.recorded_at}

    def _sync_block(self, ticker: str, blocked: bool, risk_net: float,
                    evidence_ids: list[str]) -> None:
        if self._risk is None:
            return
        origin = str(self._cfg("block_origin", "leaderboard_news"))
        provenance = provenance_key(ticker, BLOCK_RISK_TYPE, origin)
        active = self._active_block(ticker, provenance)
        if blocked:
            severity = min(1.0, abs(risk_net))
            # re-observe only on a material change: repeating the same severity
            # every bar would refresh last_seen and freeze the decay clock
            if active is None or abs(severity - active["severity"]) >= 0.1:
                self._risk.observe(ticker, BLOCK_RISK_TYPE, origin, severity, evidence_ids)
        elif active is not None:
            self._risk.resolve(ticker, provenance,
                               f"news velocity recovered: risk_net={risk_net:.3f}")

    def for_ticker(self, ticker: str, *, now: datetime | None = None) -> NewsScore:
        now = now or self._now()
        half_life = float(self._cfg("half_life_hours", 6))
        window = timedelta(hours=float(self._cfg("window_hours", 12)))
        similarity = float(self._cfg("cluster_similarity", 0.6))
        min_quality = float(self._cfg("min_source_quality", 0.5))
        min_confidence = float(self._cfg("min_confidence", 0.5))
        block_severity = float(self._cfg("block_severity", 0.7))
        since = now - window

        items = [r for r in self._store.query(type="feed_item", since=since, until=now,
                                              limit=10000)
                 if ticker in (r.payload.get("tickers") or [])]
        degraded: list[str] = []
        if not items:
            degraded.append("no_news_items")
        interps = self._interpretations(ticker, since, now)
        if items and not interps:
            degraded.append("no_interpretations")

        catalysts: list[dict[str, Any]] = []
        evidence_ids: list[str] = []
        net = 0.0
        risk_net = 0.0
        uninterpreted = 0
        for cluster_id, members in cluster_items(items, similarity):
            scored = [self._catalyst(item, novelty, interps[item.id], now, half_life,
                                     min_quality, min_confidence)
                      for item, novelty in members if item.id in interps]
            uninterpreted += len(members) - len(scored)
            if not scored:
                continue
            # one catalyst per cluster: its strongest reading, sign preserved
            best = max(scored, key=lambda c: (abs(c["raw"]), c["effective_at"], c["item_id"]))
            best["cluster_id"] = cluster_id
            best["copies"] = len(members)
            catalysts.append(best)
            net += best["contribution"]
            risk_net += best["risk_contribution"]
            evidence_ids.extend([best["item_id"], best["interpretation_id"]])
        if uninterpreted:
            degraded.append("uninterpreted_items")

        net = clamp(net, -1.0, 1.0)
        risk_net = clamp(risk_net, -1.0, 1.0)
        blocked = risk_net <= -block_severity
        self._sync_block(ticker, blocked, risk_net, evidence_ids)
        return NewsScore(
            ticker=ticker, score=50.0 + 50.0 * net, net=net, risk_net=risk_net,
            blocked=blocked, as_of=to_utc_iso(now), catalysts=catalysts,
            degraded=degraded, evidence_ids=evidence_ids,
        )