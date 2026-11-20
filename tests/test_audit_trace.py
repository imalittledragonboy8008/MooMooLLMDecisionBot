"""S17 soak audit: order → decision → proposal → evidence → interpretation →
source item traceability, read-only."""

import importlib.util
import sys
from pathlib import Path

from helpers import add_news, config_with, store
from moomoo_bot.store.decision_log import append_transition, create_decision

spec = importlib.util.spec_from_file_location(
    "audit_trace", Path(__file__).resolve().parents[1] / "scripts" / "audit_trace.py")
audit = importlib.util.module_from_spec(spec)
sys.modules["audit_trace"] = audit
spec.loader.exec_module(audit)


def chain(st, cfg, *, ticker="NVDA", source_item="real"):
    if source_item == "real":
        item_id, interp_id = add_news(st, f"{ticker} beats", ticker=ticker)
    else:
        item_id = None
        interp_id = st.append("interpretation", {
            "ticker": ticker, "relevant": 0.9, "sentiment": "bullish",
            "category": "earnings", "thesis_impact": "supports", "importance": 0.8,
            "supporting_evidence": [], "uncertainty": 0.1, "abstain": False,
            "reasoning_summary": "", "source_item_id": source_item},
            producer="interpretation_worker", subject="ghost-item")
    did = create_decision(st, producer="orchestrator", trigger={"kind": "test"},
                          config_snapshot=cfg.as_dict(), evidence_ids=[interp_id],
                          ticker=ticker)
    st.append("proposal", {
        "action": "buy", "ticker": ticker, "target_weight": 0.1, "thesis": "t",
        "thesis_evidence_ids": [interp_id], "invalidation": "i", "horizon": "h",
        "confidence": 0.7, "cited_evidence_ids": [interp_id], "reference_price": 100.0},
        producer="orchestrator", subject=did)
    for state in ("validated", "risk_checked", "approved"):
        append_transition(st, did, state, actor="test", reason="ok")
    # shaped exactly as execution writes it: the order carries the intent's uuid
    st.append("order_intent", {"intent_id": f"intent-{did[:8]}", "decision_id": did,
                               "ticker": ticker, "side": "buy", "quantity": 10.0,
                               "order_type": "market", "limit_price": None,
                               "client_order_id": "c1", "portfolio_state_version": 1,
                               "reference_price": 100.0, "expires_at": "2026-11-16T15:30:00Z",
                               "attempt": 1},
              producer="execution", subject="c1")
    st.append("order", {"client_order_id": "c1", "decision_id": did, "ticker": ticker,
                        "side": "buy", "quantity": 10.0, "intent_id": f"intent-{did[:8]}"},
              producer="execution", subject="c1")
    return did, interp_id


def test_order_intent_id_matches_the_intent_payload():
    st = store()
    chain(st, config_with())
    results = audit.audit_orders(st)
    intent = st.query(type="order_intent")[0]
    assert results[0]["intent_id"] == intent.payload["intent_id"]
    assert results[0]["intent_id"] != intent.id  # row id is a different value
    assert results[0]["problems"] == []
    st.close()


def test_intent_id_mismatch_is_reported():
    st = store()
    cfg = config_with()
    did, _ = chain(st, cfg)
    coid = "moo-mismatch"
    intent_row = st.append("order_intent", {
        "intent_id": "uuid-abc", "decision_id": did, "ticker": "NVDA", "side": "buy",
        "quantity": 1.0, "order_type": "market", "limit_price": None,
        "client_order_id": coid, "portfolio_state_version": 1, "reference_price": 100.0,
        "expires_at": "2026-11-16T15:30:00Z", "attempt": 1},
        producer="execution", subject=coid)
    st.append("order", {"client_order_id": coid, "decision_id": did, "ticker": "NVDA",
                        "side": "buy", "quantity": 1.0, "intent_id": intent_row},
              producer="execution", subject=coid)
    results = audit.audit_orders(st)
    bad = next(r for r in results if r["client_order_id"] == coid)
    assert any("intent id mismatch" in p for p in bad["problems"])
    assert any("uuid-abc" in p for p in bad["problems"])
    st.close()


def test_complete_chain_has_no_problems():
    st = store()
    chain(st, config_with())
    results = audit.audit_orders(st)
    assert len(results) == 1 and results[0]["problems"] == []
    st.close()


def test_missing_decision_and_missing_source_item_are_reported():
    st = store()
    st.append("order", {"client_order_id": "orphan", "decision_id": "nope",
                        "ticker": "NVDA", "side": "buy", "quantity": 1.0},
              producer="execution")
    chain(st, config_with(), source_item="ghost")
    results = audit.audit_orders(st)
    assert any("missing decision" in r["problems"] for r in results)
    assert any("no source feed item" in "; ".join(r["problems"]) for r in results)
    st.close()


def test_superseded_citation_is_reported():
    st = store()
    cfg = config_with()
    _, interp_id = chain(st, cfg)
    st.append("interpretation", {"ticker": "NVDA", "relevant": 0.9,
                                 "sentiment": "neutral", "category": "earnings",
                                 "thesis_impact": "no_effect", "importance": 0.5,
                                 "supporting_evidence": [], "uncertainty": 0.2,
                                 "abstain": False, "reasoning_summary": "update",
                                 "source_item_id": "whatever"},
              producer="interpretation_worker", supersedes=interp_id)
    results = audit.audit_orders(st)
    assert any("superseded" in "; ".join(r["problems"]) for r in results)
    st.close()


def test_cli_exit_code_reflects_broken_links(tmp_path, capsys):
    from moomoo_bot.store.store import EvidenceStore
    path = tmp_path / "e.sqlite3"
    st = EvidenceStore(path)
    chain(st, config_with())
    st.close()
    assert audit.main(["--store", str(path)]) == 0
    st = EvidenceStore(path)
    st.append("order", {"client_order_id": "bad", "decision_id": "gone",
                        "ticker": "NVDA", "side": "buy", "quantity": 1.0},
              producer="execution")
    st.close()
    assert audit.main(["--store", str(path)]) == 1
    assert "broken traceability" in capsys.readouterr().out