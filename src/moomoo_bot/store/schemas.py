"""Frozen persisted schemas (plan S3 · PRD Configuration: a rename is a data
migration). State names, record types, and provenance_key construction are
persisted values — do not rename without a migration.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

from ..clock import parse_utc

SCHEMA_VERSION = 1

# -- record types (persisted) -------------------------------------------------

RECORD_TYPES = (
    "feed_item",
    "extraction",
    "interpretation",
    "feature_snapshot",
    "risk_observation",
    "risk_resolution",
    "proposal",
    "decision",
    "decision_transition",
    "order_intent",
    "order",
    "order_transition",
    "thesis",
    "thesis_update",
    "quote",
    # additive (leaderboard plan P1/P4/P5): new types only, no rename, no
    # envelope change — existing rows and readers are untouched.
    "bar",
    "leaderboard_snapshot",
    "correlation_snapshot",
    # additive (S17): weekly measurement digest, one record per covered date
    "digest",
    # additive (discovery): one whole-market screen per trading day
    "discovery_snapshot",
    # additive (dreaming): offline report-only review runs and their versions
    "dream_run",
    "dream_proposal",
    "dream_memory",
)

# -- decision state machine (§8.2, persisted names) ---------------------------

DECISION_STATES = (
    "proposed", "criticized", "revised", "validated", "risk_checked",
    "approved", "submitted", "accepted", "partially_filled", "filled",
    "rejected", "expired", "abandoned", "unknown",
)

DECISION_TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"criticized", "validated", "abandoned"}),
    "criticized": frozenset({"revised", "abandoned"}),
    "revised": frozenset({"validated", "abandoned"}),
    "validated": frozenset({"risk_checked", "abandoned", "rejected"}),
    "risk_checked": frozenset({"approved", "abandoned", "rejected"}),
    "approved": frozenset({"submitted", "abandoned", "expired"}),
    "submitted": frozenset({"accepted", "rejected", "unknown", "abandoned", "expired"}),
    "accepted": frozenset({"partially_filled", "filled", "abandoned", "expired", "unknown"}),
    "partially_filled": frozenset({"filled", "abandoned", "expired", "unknown"}),
    "filled": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
    "abandoned": frozenset(),
    "unknown": frozenset({"accepted", "partially_filled", "filled", "rejected", "abandoned", "expired"}),
}

TERMINAL_DECISION_STATES = frozenset({"filled", "rejected", "expired", "abandoned"})

# -- order state machine (§10.2, persisted names) ------------------------------

ORDER_STATES = (
    "created", "submitted", "accepted", "partially_filled",
    "filled", "cancelled", "rejected", "expired", "unknown",
)

ORDER_TRANSITIONS: dict[str, frozenset[str]] = {
    "created": frozenset({"submitted", "cancelled"}),
    "submitted": frozenset({"accepted", "rejected", "unknown", "cancelled", "expired"}),
    "accepted": frozenset({"partially_filled", "filled", "cancelled", "expired", "unknown"}),
    "partially_filled": frozenset({"filled", "cancelled", "expired", "unknown"}),
    "filled": frozenset(),
    "cancelled": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
    "unknown": frozenset({"accepted", "partially_filled", "filled", "cancelled", "rejected", "expired"}),
}

# -- enums ---------------------------------------------------------------------

SENTIMENTS = ("bullish", "bearish", "neutral")
CATEGORIES = ("earnings", "guidance", "product", "macro", "legal", "personnel", "commentary", "other")
THESIS_IMPACTS = ("supports", "contradicts", "no_effect")
ACTIONS = ("buy", "sell", "hold", "no-action", "exit")
THESIS_STATUSES = ("active", "invalidated", "superseded")
RISK_TYPES = (
    "price_drawdown", "volume_anomaly", "news_severity", "thesis_contradiction",
    "concentration", "data_staleness", "execution_deviation", "cost_overrun",
)
TREND_STATES = ("none", "sustained", "escalating", "confirmed_hard_event", "spike_unconfirmed")
SIDES = ("buy", "sell")
ORDER_TYPES = ("market", "marketable_limit")


class SchemaError(ValueError):
    pass


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise SchemaError(msg)


def _unit_interval(value: Any, name: str) -> None:
    _require(isinstance(value, (int, float)) and 0.0 <= float(value) <= 1.0,
             f"{name} must be in [0,1], got {value!r}")


def coerce_relevance(value: Any) -> float:
    """Relevance is continuous in [0,1]. Records written before that change
    stored a bool, so reading old data maps true -> 1.0 and false -> 0.0."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if not isinstance(value, (int, float)):
        raise SchemaError(f"relevance must be a float in [0,1], got {value!r}")
    val = float(value)
    if not math.isfinite(val) or not 0.0 <= val <= 1.0:
        raise SchemaError(f"relevance must be a finite float in [0,1], got {value!r}")
    return val


def provenance_key(scope: str, risk_type: str, origin: str) -> str:
    """FROZEN construction (§9.2): '<scope>:<risk_type>:<origin>'.

    scope is a ticker or 'portfolio'; origin identifies the cause, e.g.
    'cluster:abc123' or 'factor:semis'. Risk dedupe and decay depend on this
    exact format — changing it is a data migration.
    """
    _require(risk_type in RISK_TYPES, f"unknown risk_type {risk_type!r}")
    _require(bool(scope) and bool(origin), "scope and origin must be non-empty")
    _require(":" not in scope, "scope must not contain ':' (reserved separator)")
    return f"{scope}:{risk_type}:{origin}"


@dataclass
class Interpretation:
    """§2 Stage-2 output. Links: interpretation → extraction → source item.

    `relevant` is a continuous float in [0,1], not a bool. `event_time` is the
    event/published time the model read from the item (ISO-8601 UTC or null);
    it is distinct from the store's `recorded_at` (system receipt) and from
    interpretation/decision time, which the bitemporal envelope carries.
    """

    ticker: str
    relevant: float
    sentiment: str
    category: str
    thesis_impact: str
    importance: float
    supporting_evidence: list[str]
    uncertainty: float
    abstain: bool
    reasoning_summary: str
    source_item_id: str
    extraction_id: str | None = None
    chunk_offsets: list[dict] | None = None  # long-item reduce: per-chunk citation offsets
    event_time: str | None = None

    def __post_init__(self) -> None:
        self.relevant = coerce_relevance(self.relevant)

    def validate(self) -> None:
        _require(bool(self.ticker), "ticker required")
        _unit_interval(self.relevant, "relevance")
        _require(self.sentiment in SENTIMENTS, f"bad sentiment {self.sentiment!r}")
        _require(self.category in CATEGORIES, f"bad category {self.category!r}")
        _require(self.thesis_impact in THESIS_IMPACTS, f"bad thesis_impact {self.thesis_impact!r}")
        _unit_interval(self.importance, "importance")
        _unit_interval(self.uncertainty, "uncertainty")
        _require(isinstance(self.abstain, bool), "abstain must be bool")
        _require(isinstance(self.supporting_evidence, list), "supporting_evidence must be list")
        _require(bool(self.source_item_id), "source_item_id required")
        if self.event_time is not None:
            _require(isinstance(self.event_time, str),
                     "event_time must be an ISO-8601 UTC string or null")
            try:
                parse_utc(self.event_time)
            except (ValueError, TypeError) as exc:
                raise SchemaError(f"invalid event_time {self.event_time!r}: {exc}") from exc

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class Proposal:
    """§8.1 — target_weight is a TARGET fraction of equity, never a delta."""

    action: str
    ticker: str
    target_weight: float
    thesis: str
    thesis_evidence_ids: list[str]
    invalidation: str
    horizon: str
    confidence: float
    cited_evidence_ids: list[str] = field(default_factory=list)
    reference_price: float | None = None
    full_close: bool = False            # deterministic exits close the position
    reason: str | None = None           # atr_stop / time_stop for mechanical exits
    quantity: float | None = None

    def validate(self, max_position_pct: float = 1.0) -> None:
        _require(self.action in ACTIONS, f"bad action {self.action!r}")
        _require(bool(self.ticker), "ticker required")
        _require(0.0 <= self.target_weight <= max_position_pct,
                 f"target_weight {self.target_weight} outside [0, {max_position_pct}]")
        _require(bool(self.thesis), "thesis required")
        _require(bool(self.invalidation), "invalidation required")
        _require(bool(self.horizon), "horizon required")
        _unit_interval(self.confidence, "confidence")
        if self.action in ("buy", "sell"):
            _require(bool(self.cited_evidence_ids or self.thesis_evidence_ids),
                     "exposure-changing proposal must cite evidence")
        if self.action == "exit":
            # deterministic (mechanical) close: no agent path, no citations
            _require(self.full_close, "an exit proposal must set full_close")
            _require(self.quantity is None or self.quantity > 0,
                     "exit quantity must be positive")
        if self.reference_price is not None:
            _require(self.reference_price > 0, "reference_price must be positive")

    def to_payload(self, max_position_pct: float = 1.0) -> dict[str, Any]:
        self.validate(max_position_pct)
        return asdict(self)


@dataclass
class RiskObservation:
    """§9.2 — same-provenance repeats update last_seen, never accumulate."""

    ticker: str                     # ticker or 'portfolio'
    scope: str                      # 'ticker' | 'portfolio'
    risk_type: str
    provenance: str                 # the provenance_key (frozen construction)
    severity: float
    evidence_ids: list[str]
    trend_state: str = "none"
    last_seen: str | None = None    # UTC ISO; set by the store on dedupe

    def validate(self) -> None:
        _require(self.scope in ("ticker", "portfolio"), f"bad scope {self.scope!r}")
        _require(bool(self.ticker), "ticker required")
        if self.scope == "portfolio":
            _require(self.ticker == "portfolio", "portfolio scope requires ticker='portfolio'")
        else:
            _require(self.ticker != "portfolio", "ticker scope must not use ticker='portfolio'")
        _require(self.risk_type in RISK_TYPES, f"bad risk_type {self.risk_type!r}")
        prefix = f"{self.ticker}:{self.risk_type}:"
        _require(self.provenance.startswith(prefix) and self.provenance.count(":") >= 2
                 and len(self.provenance) > len(prefix),
                 "provenance does not match frozen '<scope>:<risk_type>:<origin>' construction")
        _unit_interval(self.severity, "severity")
        _require(self.trend_state in TREND_STATES, f"bad trend_state {self.trend_state!r}")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class Thesis:
    """§11 — append-only lifecycle: active / invalidated / superseded."""

    ticker: str
    thesis_text: str
    assumptions: list[str]
    supporting_evidence_ids: list[str]
    invalidation_conditions: list[str]
    status: str = "active"
    invalidated_by: str | None = None   # condition that fired
    invalidation_evidence_ids: list[str] = field(default_factory=list)
    horizon: str = ""                   # the agent's stated holding horizon
    review_by: str | None = None        # UTC ISO: when the horizon review is due
    entry_atr: float | None = None      # ATR the entry was sized against

    def validate(self) -> None:
        _require(bool(self.ticker), "ticker required")
        _require(bool(self.thesis_text), "thesis_text required")
        _require(self.status in THESIS_STATUSES, f"bad status {self.status!r}")
        _require(bool(self.invalidation_conditions), "invalidation_conditions required")
        if self.status == "invalidated":
            _require(bool(self.invalidated_by), "invalidated thesis must record which condition fired")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


@dataclass
class OrderIntent:
    """§10.1 — write-ahead intent, flushed before any broker call."""

    intent_id: str
    decision_id: str
    ticker: str
    side: str
    quantity: float
    order_type: str
    limit_price: float | None
    client_order_id: str
    portfolio_state_version: int
    reference_price: float
    expires_at: str                 # UTC ISO
    attempt: int

    def validate(self) -> None:
        _require(bool(self.intent_id) and bool(self.decision_id), "intent_id/decision_id required")
        _require(bool(self.ticker), "ticker required")
        _require(self.side in SIDES, f"bad side {self.side!r}")
        _require(self.quantity > 0, "quantity must be positive")
        _require(self.order_type in ORDER_TYPES, f"bad order_type {self.order_type!r}")
        if self.order_type == "marketable_limit":
            _require(self.limit_price is not None and self.limit_price > 0,
                     "marketable_limit requires positive limit_price")
        _require(self.attempt >= 1, "attempt starts at 1")
        _require(self.client_order_id == derive_client_order_id(self.decision_id, self.attempt),
                 "client_order_id must equal derive_client_order_id(decision_id, attempt) (§10.1)")
        _require(self.portfolio_state_version >= 0, "portfolio_state_version must be >= 0")
        _require(self.reference_price > 0, "reference_price must be positive")
        _require(bool(self.expires_at), "expires_at required")
        try:
            parse_utc(self.expires_at)
        except (ValueError, TypeError) as exc:
            raise SchemaError(f"expires_at must be a tz-aware ISO timestamp: {self.expires_at!r}") from exc

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        return asdict(self)


def derive_client_order_id(decision_id: str, attempt: int) -> str:
    """Deterministic, never random (§10.1): same (decision, attempt) ⇒ same id,
    so a retry after a crash is recognisably the same order."""
    import hashlib

    _require(attempt >= 1, "attempt starts at 1")
    digest = hashlib.sha256(f"{decision_id}:{attempt}".encode()).hexdigest()
    return f"moo-{digest[:24]}"


def validate_state_transition(current: str, new: str, table: dict[str, frozenset[str]],
                              kind: str) -> None:
    _require(current in table, f"unknown {kind} state {current!r}")
    _require(new in table, f"unknown {kind} state {new!r}")
    _require(new in table[current],
             f"illegal {kind} transition {current!r} -> {new!r}")