"""Decision-log append API (§8.2, §12).

Transitions append with actor/timestamp/reason; current state is materialized
from transitions, never stored as a mutable field. Every decision embeds the
effective-config snapshot and links to evidence IDs. Budget rules (one critic
pass, one revision) are enforced as legal transitions, not prompt instructions.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from ..clock import now_utc
from .schemas import (
    DECISION_TRANSITIONS,
    TERMINAL_DECISION_STATES,
    SchemaError,
    validate_state_transition,
)
from .store import EvidenceStore, Record, StoreError


def create_decision(
    store: EvidenceStore,
    *,
    producer: str,
    trigger: dict[str, Any],
    config_snapshot: dict[str, Any],
    evidence_ids: list[str],
    ticker: str | None = None,
    decision_id: str | None = None,
    recorded_at: datetime | None = None,
) -> str:
    if "hash" not in config_snapshot or "values" not in config_snapshot:
        raise StoreError("config_snapshot must be {hash, values} from ConfigSnapshot.as_dict()")
    did = decision_id or uuid.uuid4().hex
    links = [{"rel": "evidence", "id": eid} for eid in evidence_ids]
    payload = {
        "trigger": trigger,
        "ticker": ticker,
        "config_snapshot": config_snapshot,
        "evidence_ids": evidence_ids,
        "initial_state": "proposed",
    }
    return store.append(
        "decision", payload, producer=producer, subject=did,
        links=links, recorded_at=recorded_at, id=did,
    )


def append_transition(
    store: EvidenceStore,
    decision_id: str,
    to_state: str,
    *,
    actor: str,
    reason: str,
    evidence_ids: list[str] | None = None,
    extra: dict[str, Any] | None = None,
    recorded_at: datetime | None = None,
) -> str:
    decision = store.get(decision_id)
    if decision is None or decision.type != "decision":
        raise StoreError(f"unknown decision {decision_id}")
    current = current_state(store, decision_id)
    if current in TERMINAL_DECISION_STATES:
        raise SchemaError(f"decision {decision_id} already terminal ({current})")
    validate_state_transition(current, to_state, DECISION_TRANSITIONS, "decision")

    transitions = _transitions(store, decision_id)
    if to_state == "criticized" and any(t.payload["to_state"] == "criticized" for t in transitions):
        raise SchemaError("one critic pass only (§7)")
    if to_state == "revised" and any(t.payload["to_state"] == "revised" for t in transitions):
        raise SchemaError("one revision only (§7)")

    links = [{"rel": "decision", "id": decision_id}]
    links += [{"rel": "evidence", "id": eid} for eid in (evidence_ids or [])]
    payload = {
        "decision_id": decision_id,
        "from_state": current,
        "to_state": to_state,
        "actor": actor,
        "reason": reason,
        "evidence_ids": evidence_ids or [],
    }
    if extra:
        payload.update(extra)
    return store.append(
        "decision_transition", payload, producer=actor, subject=decision_id,
        links=links, recorded_at=recorded_at or now_utc(),
    )


def _transitions(store: EvidenceStore, decision_id: str) -> list[Record]:
    rows = store.query(type="decision_transition", subject=decision_id, limit=10000)
    return list(reversed(rows))  # oldest first


def current_state(store: EvidenceStore, decision_id: str) -> str:
    transitions = _transitions(store, decision_id)
    if transitions:
        return transitions[-1].payload["to_state"]
    decision = store.get(decision_id)
    if decision is None or decision.type != "decision":
        raise StoreError(f"unknown decision {decision_id}")
    return decision.payload["initial_state"]


def decision_history(store: EvidenceStore, decision_id: str) -> list[dict[str, Any]]:
    return [t.as_dict() for t in _transitions(store, decision_id)]