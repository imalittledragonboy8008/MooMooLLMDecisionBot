"""S17 soak audit: order → decision → proposal → evidence → interpretation →
source item traceability, read-only."""

import importlib.util
import sys
from datetime import timedelta
from pathlib import Path

from helpers import add_news, config_with, store
from moomoo_bot.store.decision_log import append_transition, create_decision
from moomoo_bot.store.schemas import Proposal
from test_mechanical_exits import carry, make_env, repriced, seed_thesis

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
    st.append("order", {"client_order_id": "c1", "decision_id": did, "ticker": ticker,
                        "side": "buy", "quantity": 10.0},
              producer="execution", subject=did)
    return did, interp_id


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


def test_mechanical_exit_store_audits_green_and_still_fails_a_broken_link(tmp_path):
    """A mechanical ATR exit has no agent proposal; the mechanical path writes a
    linked exit/full_close proposal so the strict audit passes, and the stored
    record re-validates against the proposal schema (a consumer rebuilding
    Proposal(**payload) must accept it). A genuinely broken order→decision link
    must still fail."""
    from moomoo_bot.store.store import EvidenceStore
    path = tmp_path / "mechanical.sqlite3"
    env = make_env(store_path=path)
    carry(env)
    seed_thesis(env, review_by=env.clock() + timedelta(days=2), entry_atr=3.0)
    repriced(env, 92.4)  # stop 92.5
    assert [a["reason"] for a in env.mechanical.evaluate()] == ["atr_stop"]
    env.engine.drain()
    proposal = env.store.latest("proposal", subject=env.store.query(
        type="decision", limit=1)[0].id)
    assert proposal is not None
    assert proposal.payload["action"] == "exit"
    assert proposal.payload["full_close"] is True
    assert proposal.payload["reason"] == "atr_stop"
    assert proposal.payload["quantity"] > 0
    assert proposal.payload["confidence"] == 1.0
    rebuilt = Proposal(**proposal.payload)
    rebuilt.validate(max_position_pct=0.25)  # schema-valid store record
    env.store.close()

    assert audit.main(["--store", str(path)]) == 0
    st = EvidenceStore(path)
    st.append("order", {"client_order_id": "broken", "decision_id": "gone",
                        "ticker": "NVDA", "side": "buy", "quantity": 1.0},
              producer="execution")
    st.close()
    assert audit.main(["--store", str(path)]) == 1