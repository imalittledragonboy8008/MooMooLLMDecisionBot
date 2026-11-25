"""Point-in-time review packets for the offline dreaming pass.

A case reconstructs what the bot could actually see when a decision was made:
the evidence the decision was handed (interpretation summaries plus raw
source-item IDs, admitted strictly before the decision), the proposal it
produced with its cited evidence, and the terminal transition that closed it.
What happened afterwards — order fills and the subsequent price path — lives
in a separate ``retrospective`` section and was never visible to the decision
agents.

If a supplied record is missing or was admitted at/after the decision, or a
cited record does not exist or postdates the decision, the case is skipped:
the review must not claim the model ignored evidence it may never have seen.
Full article text is not shown in the packet; it is included as
reviewer-only provenance so a reviewer can check whether headlines trace back
to one announcement.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..clock import parse_utc, to_utc_iso
from ..store.schemas import TERMINAL_DECISION_STATES
from ..store.store import EvidenceStore, Record

SHOWN_SUMMARY_CHARS = 400          # what the decision builder supplies per item
ITEM_EXCERPT_CHARS = 300
THESIS_CHARS = 2000


class PacketError(Exception):
    """A case cannot be reconstructed from the records; carries a stable reason."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _line(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return value


@dataclass(frozen=True)
class ReviewCase:
    decision_id: str
    ticker: str
    action: str
    decided_at: str
    terminal_state: str
    terminal_at: str
    trigger_kind: str
    thesis: str
    invalidation: str
    horizon: str
    confidence: float | None
    target_weight: float | None
    reference_price: float | None
    cited_ids: list[str]
    supplied_ids: list[str]
    evidence: list[dict[str, Any]]
    retrospective: dict[str, Any]
    packet_notes: list[str] = field(default_factory=list)

    def reviewer_dict(self) -> dict[str, Any]:
        """The compact case handed to the offline reviewer (retrospective kept
        in its own clearly-labelled key)."""
        return {
            "decision_id": self.decision_id,
            "ticker": self.ticker,
            "decision_at": self.decided_at,
            "action": self.action,
            "trigger": self.trigger_kind,
            "proposal": {
                "thesis": self.thesis,
                "invalidation": self.invalidation,
                "horizon": self.horizon,
                "confidence": self.confidence,
                "target_weight": self.target_weight,
                "reference_price": self.reference_price,
            },
            "cited_evidence_ids": list(self.cited_ids),
            "supplied_evidence_ids": list(self.supplied_ids),
            "evidence": [dict(item) for item in self.evidence],
            "retrospective": dict(self.retrospective),
            "packet_notes": list(self.packet_notes),
        }


@dataclass
class Selection:
    cases: list[ReviewCase]
    report: dict[str, Any]


def _terminal_transition(store: EvidenceStore, decision_id: str,
                         cutoff: datetime) -> Record | None:
    """Newest transition as of the cutoff, when it is a terminal one."""
    rows = store.query(type="decision_transition", subject=decision_id,
                       as_of=cutoff, limit=10000)
    if not rows:
        return None
    head = rows[0]
    if head.payload.get("to_state") not in TERMINAL_DECISION_STATES:
        return None
    return head


def _evidence_view(store: EvidenceStore, interp: Record, *, cited: bool,
                   decision_at: datetime, notes: list[str]) -> dict[str, Any]:
    payload = interp.payload
    item_id = payload.get("source_item_id")
    item = store.get(str(item_id)) if item_id else None
    provenance = None
    if item is not None and item.type == "feed_item":
        if item.recorded_at >= decision_at:
            notes.append(f"source item for {interp.id} was admitted after the "
                         "decision; provenance withheld")
        else:
            excerpt = (item.payload.get("normalized") or item.payload.get("text")
                       or item.payload.get("title") or "")
            provenance = {
                "reviewer_only": True,
                "id": item.id,
                "title": _line(item.payload.get("title"), 200),
                "event_type": item.payload.get("event_type"),
                "is_official": bool(item.payload.get("is_official")),
                "published_at": to_utc_iso(item.effective_at),
                "admitted_at": to_utc_iso(item.recorded_at),
                "excerpt": _line(excerpt, ITEM_EXCERPT_CHARS),
            }
    elif item_id:
        notes.append(f"source item for {interp.id} is missing; provenance withheld")
    return {
        "id": interp.id,
        "cited": cited,
        "admitted_at": to_utc_iso(interp.recorded_at),
        # the interpretation summary the decision context was supplied
        "shown": {
            "as_of": to_utc_iso(interp.effective_at),
            "source": payload.get("source", "unknown"),
            "sentiment": payload.get("sentiment"),
            "importance": payload.get("importance"),
            "summary": str(payload.get("reasoning_summary", ""))[:SHOWN_SUMMARY_CHARS],
        },
        "provenance": provenance,
    }


def _orders_by_decision(store: EvidenceStore,
                        cutoff: datetime) -> dict[str, list[dict[str, Any]]]:
    """Last order state per order, grouped by decision, as of the cutoff."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for order in store.query(type="order", as_of=cutoff, limit=100000):
        decision_id = str(order.payload.get("decision_id") or "")
        if not decision_id:
            continue
        transitions = store.query(type="order_transition", subject=order.id,
                                  as_of=cutoff, limit=100)
        last = transitions[0] if transitions else None
        state = (last.payload.get("to_state") if last
                 else order.payload.get("initial_state"))
        grouped.setdefault(decision_id, []).append({
            "order_id": order.id,
            "side": order.payload.get("side"),
            "quantity": order.payload.get("quantity"),
            "state": state,
            "filled_qty": last.payload.get("filled_qty") if last else None,
            "avg_fill_price": last.payload.get("avg_fill_price") if last else None,
            "last_update": to_utc_iso(last.recorded_at if last else order.recorded_at),
        })
    return grouped


def _price_move(store: EvidenceStore, ticker: str, since: datetime,
                cutoff: datetime) -> dict[str, Any] | None:
    """Close-to-close move over bars that closed after the decision."""
    if not ticker:
        return None
    rows = store.query(type="bar", subject=ticker, since=since, until=cutoff,
                       limit=10000)
    if len(rows) < 2:
        return None
    newest, oldest = rows[0].payload, rows[-1].payload
    try:
        first = float(oldest["close"])
        last = float(newest["close"])
    except (KeyError, TypeError, ValueError):
        return None
    if first <= 0:
        return None
    return {
        "from_bar_end": oldest.get("end"),
        "to_bar_end": newest.get("end"),
        "first_close": first,
        "last_close": last,
        "change_pct": round((last - first) / first * 100.0, 3),
        "bars": len(rows),
    }


def _build_case(store: EvidenceStore, decision: Record, terminal: Record,
                cutoff: datetime, orders: dict[str, list[dict[str, Any]]]
                ) -> ReviewCase:
    payload = decision.payload
    decided_at = decision.recorded_at
    ticker = str(payload.get("ticker") or "")
    supplied = _str_list(payload.get("evidence_ids"))
    if not supplied:
        raise PacketError("evidence_ids_missing")
    if len(set(supplied)) != len(supplied):
        raise PacketError("evidence_ids_duplicated")

    proposal = store.latest("proposal", subject=decision.id, as_of=cutoff)
    if proposal is None:
        raise PacketError("proposal_missing")
    proposal_payload = proposal.payload
    thesis = proposal_payload.get("thesis")
    if not isinstance(thesis, str) or not thesis.strip():
        raise PacketError("proposal_incomplete")

    cited = _str_list(proposal_payload.get("thesis_evidence_ids"))
    extra_cited = proposal_payload.get("cited_evidence_ids")
    if extra_cited is None:
        extra_cited = []
    else:
        extra_cited = _str_list(extra_cited)
    if cited is None or extra_cited is None:
        raise PacketError("cited_evidence_ids_missing")
    cited_set = set(cited) | set(extra_cited)
    # a proposal may cite evidence from its wider context, not just the
    # trigger packet; require it to exist and predate the decision
    outside = sorted(cited_set - set(supplied))
    for evidence_id in outside:
        record = store.get(evidence_id)
        if record is None:
            raise PacketError("cited_evidence_not_supplied", evidence_id)
        if record.recorded_at >= decided_at:
            raise PacketError("cited_evidence_admitted_after_decision", evidence_id)

    notes: list[str] = []
    if outside:
        notes.append(f"{len(outside)} cited record(s) are outside the supplied "
                     "packet; listed by ID only")
    evidence: list[dict[str, Any]] = []
    other_supplied = 0
    for evidence_id in supplied:
        record = store.get(evidence_id)
        if record is None:
            raise PacketError("evidence_record_missing", evidence_id)
        if record.recorded_at >= decided_at:
            raise PacketError("evidence_admitted_after_decision", evidence_id)
        if record.type != "interpretation":
            other_supplied += 1
            continue
        evidence.append(_evidence_view(
            store, record, cited=evidence_id in cited_set,
            decision_at=decided_at, notes=notes))
    if other_supplied:
        notes.append(f"{other_supplied} supplied record(s) are raw source "
                     "items, not interpreted summaries; listed by ID only")

    trigger = payload.get("trigger") if isinstance(payload.get("trigger"), dict) else {}
    retrospective = {
        "not_visible_to_decision_agent": True,
        "terminal_state": terminal.payload.get("to_state"),
        "terminal_reason": _line(terminal.payload.get("reason"), 300),
        "closed_at": to_utc_iso(terminal.recorded_at),
        "orders": list(orders.get(decision.id) or []),
        "price_move": _price_move(store, ticker, decided_at, cutoff),
        "note": ("observed after the decision (terminal transition, order "
                 "states, bar closes); not per-decision trade P&L"),
    }
    if not retrospective["orders"]:
        notes.append("no order was recorded for this decision")

    def number(name: str) -> float | None:
        value = proposal_payload.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    return ReviewCase(
        decision_id=decision.id, ticker=ticker,
        action=str(proposal_payload.get("action") or "unknown"),
        decided_at=to_utc_iso(decided_at),
        terminal_state=str(terminal.payload.get("to_state")),
        terminal_at=to_utc_iso(terminal.recorded_at),
        trigger_kind=str(trigger.get("kind") or "unknown"),
        thesis=_line(thesis, THESIS_CHARS),
        invalidation=_line(proposal_payload.get("invalidation"), 500),
        horizon=str(proposal_payload.get("horizon") or ""),
        confidence=number("confidence"),
        target_weight=number("target_weight"),
        reference_price=number("reference_price"),
        cited_ids=sorted(cited_set), supplied_ids=sorted(set(supplied)),
        evidence=evidence, retrospective=retrospective, packet_notes=notes,
    )


def build_review_packet(store: EvidenceStore, *, cutoff: datetime,
                        max_cases: int, per_ticker_cap: int = 3,
                        max_evidence_per_case: int = 20,
                        min_age_minutes: int = 240,
                        since: datetime | None = None) -> Selection:
    """Bounded selection of terminal decisions before ``cutoff``.

    Eligibility is structural: a terminal transition old enough to have an
    aftermath, a proposal with a thesis, and reconstructable supplied evidence.
    ``since`` excludes decisions an earlier daily run already covered.
    Inclusion then applies a per-ticker cap and ``max_cases``, newest first.
    Every skipped decision is counted with a stable reason.
    """
    decisions = store.query(type="decision", since=since, as_of=cutoff,
                            limit=100000)
    skipped: Counter = Counter()
    eligible: list[ReviewCase] = []
    orders = _orders_by_decision(store, cutoff)
    maturity = timedelta(minutes=max(0, min_age_minutes))
    for decision in decisions:
        terminal = _terminal_transition(store, decision.id, cutoff)
        if terminal is None:
            skipped["open"] += 1
            continue
        if terminal.recorded_at > cutoff - maturity:
            skipped["too_recent"] += 1
            continue
        supplied = decision.payload.get("evidence_ids")
        if isinstance(supplied, list) and len(supplied) > max_evidence_per_case:
            skipped["evidence_packet_too_large"] += 1
            continue
        try:
            eligible.append(_build_case(store, decision, terminal, cutoff, orders))
        except PacketError as exc:
            skipped[exc.reason] += 1
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            # A stored payload can carry corrupt scalar fields; skip that case
            # instead of aborting the whole review.
            skipped["invalid_decision_payload"] += 1

    eligible.sort(key=lambda case: (case.decided_at, case.decision_id), reverse=True)
    included: list[ReviewCase] = []
    per_ticker: Counter = Counter()
    for case in eligible:
        if per_ticker[case.ticker] >= per_ticker_cap:
            skipped["per_ticker_cap"] += 1
            continue
        if len(included) >= max_cases:
            skipped["max_cases"] += 1
            continue
        included.append(case)
        per_ticker[case.ticker] += 1

    report = {
        "cutoff": to_utc_iso(cutoff),
        "since": to_utc_iso(since) if since is not None else None,
        "min_age_minutes": int(min_age_minutes),
        "decisions": len(decisions),
        "eligible": len(eligible),
        "included": len(included),
        "skipped": dict(sorted(skipped.items())),
        "included_case_ids": [case.decision_id for case in included],
    }
    return Selection(cases=included, report=report)
