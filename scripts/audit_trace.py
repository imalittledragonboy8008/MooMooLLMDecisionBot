"""Read-only decision-log traceability audit (plan S17, soak step 5).

Walks every executed order back through its decision, proposal, cited
evidence, interpretations and source feed items, and reports broken links.
No broker connection, no writes of records — this script cannot trade.

Usage:
    uv run python scripts/audit_trace.py
    uv run python scripts/audit_trace.py --store data/evidence.sqlite3 --limit 50
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.store.store import EvidenceStore  # noqa: E402


def _check_evidence(store: EvidenceStore, eid: str) -> list[str]:
    rec = store.get(eid)
    if rec is None:
        return [f"citation {eid} missing"]
    problems = []
    if store.is_superseded(eid):
        problems.append(f"citation {eid} superseded")
    if rec.type == "interpretation":
        source = rec.payload.get("source_item_id")
        item = store.get(source) if source else None
        if item is None or item.type != "feed_item":
            problems.append(f"interpretation {eid} has no source feed item")
    return problems


def _check_intent(store: EvidenceStore, order, coid: str | None) -> list[str]:
    """An executed order must point at the write-ahead intent flushed for its
    client_order_id. The intent payload's `intent_id` is its own uuid; the store
    row id is a different value and must never be written in its place (a live
    run did exactly that and nothing else caught it)."""
    if not coid:
        return ["order has no client_order_id"]
    intents = [r for r in store.query(type="order_intent", subject=coid, limit=100)
               if r.payload.get("client_order_id") == coid]
    declared = order.payload.get("intent_id")
    if declared:
        if not intents:
            return [f"order references intent {declared} but no order_intent exists for {coid}"]
        uuids = {r.payload.get("intent_id") for r in intents}
        if declared not in uuids:
            return [f"intent id mismatch on {coid}: order.payload.intent_id={declared}, "
                    f"order_intent.payload.intent_id={sorted(uuids)} "
                    f"(store row ids are not intent ids)"]
        return []
    if intents and not order.payload.get("queued_moo"):
        return [f"order does not reference its flushed intent for {coid}"]
    # queued-MOO placeholders are created before their intent (flushed on
    # submission) and bind to it through client_order_id; nothing to compare yet
    return []


def audit_orders(store: EvidenceStore, *, limit: int = 10000) -> list[dict]:
    results = []
    for order in store.query(type="order", limit=limit):
        p = order.payload
        problems: list[str] = []
        did = p.get("decision_id")
        decision = store.get(did) if did else None
        if decision is None or decision.type != "decision":
            problems.append("missing decision")
        else:
            if not decision.payload.get("config_snapshot"):
                problems.append("decision lacks config snapshot")
            if not store.query(type="decision_transition", subject=did, limit=1):
                problems.append("no decision transitions")
            proposal = store.latest("proposal", subject=did)
            if proposal is None:
                problems.append("missing proposal")
            else:
                pp = proposal.payload
                cited = list(dict.fromkeys(list(pp.get("cited_evidence_ids") or [])
                                           + list(pp.get("thesis_evidence_ids") or [])))
                if not cited and pp.get("action") in ("buy", "sell"):
                    problems.append("exposure change without citations")
                for eid in cited:
                    problems.extend(_check_evidence(store, eid))
        problems.extend(_check_intent(store, order, p.get("client_order_id")))
        results.append({"order_id": order.id, "client_order_id": p.get("client_order_id"),
                        "ticker": p.get("ticker"), "decision_id": did,
                        "intent_id": p.get("intent_id"), "problems": problems})
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="read-only order→decision→evidence trace audit")
    parser.add_argument("--store", default=str(REPO_ROOT / "data" / "evidence.sqlite3"))
    parser.add_argument("--limit", type=int, default=10000)
    args = parser.parse_args(argv)
    store = EvidenceStore(args.store)
    try:
        results = audit_orders(store, limit=args.limit)
    finally:
        store.close()
    broken = 0
    for r in results:
        status = "OK" if not r["problems"] else "; ".join(r["problems"])
        broken += bool(r["problems"])
        print(f"{r['ticker']:<6} {r['client_order_id'] or r['order_id']:<24} "
              f"decision={r['decision_id'] or '-'}  {status}")
    print(f"\n{len(results)} orders audited, {broken} with broken traceability")
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())