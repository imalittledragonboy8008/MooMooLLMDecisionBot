"""Offline dream review: packet reconstruction, output validation, merge,
memory versioning, and the staged-only service run."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from moomoo_bot.bars import bar_to_payload
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.dreaming.memory import (DreamMemoryError, active_memory,
                                        approve_memory, disable_memory,
                                        memory_state, rollback_memory,
                                        stage_memory, staged_version)
from moomoo_bot.dreaming.packet import build_review_packet
from moomoo_bot.dreaming.proposals import (Proposal, merge_notes,
                                           note_fingerprint,
                                           validate_reviewer_output)
from moomoo_bot.dreaming.service import DreamService
from moomoo_bot.store.decision_log import append_transition, create_decision
from helpers import bar, config_with, store

T0 = datetime(2026, 11, 17, 14, 0, tzinfo=timezone.utc)  # Tue 09:00 ET
CUTOFF = T0 + timedelta(hours=6)
CFG = config_with()
FILLED_PATH = ("validated", "risk_checked", "approved", "submitted",
               "accepted", "filled")


def add_interpretation(store, *, ticker="AAPL", recorded_at, summary=None):
    summary = summary or "A supplier described softer orders for the quarter."
    item_id = store.append(
        "feed_item",
        {"source": "wire", "tickers": [ticker], "title": "Supplier update",
         "text": summary, "normalized": summary, "event_type": "news",
         "is_official": False, "url": None},
        producer="feed:test",
        effective_at=recorded_at - timedelta(minutes=10),
        recorded_at=recorded_at - timedelta(minutes=5),
        subject=uuid.uuid4().hex)
    return store.append(
        "interpretation",
        {"ticker": ticker, "relevant": True, "sentiment": "neutral",
         "category": "news", "thesis_impact": "supports", "importance": 0.6,
         "uncertainty": "medium", "abstain": False,
         "reasoning_summary": summary, "source_item_id": item_id,
         "event_time": to_utc_iso(recorded_at)},
        producer="interpretation_worker", recorded_at=recorded_at,
        subject=item_id, links=[{"rel": "source", "id": item_id}])


def close_decision(store, decision_id, state, at):
    path = FILLED_PATH if state == "filled" else (state,)
    when = at
    for to_state in path:
        append_transition(store, decision_id, to_state, actor="test",
                          reason=f"advanced to {to_state}", recorded_at=when)
        when += timedelta(seconds=1)


def add_order(store, decision_id, *, at, ticker="AAPL"):
    order_id = store.append(
        "order",
        {"client_order_id": f"coid-{decision_id[:6]}", "decision_id": decision_id,
         "ticker": ticker, "side": "buy", "quantity": 10,
         "order_type": "market", "limit_price": None,
         "intent_id": f"intent-{decision_id[:6]}", "initial_state": "created"},
        producer="execution", subject=decision_id[:6], id=f"order-{decision_id[:6]}",
        recorded_at=at)
    previous = "created"
    for index, state in enumerate(("submitted", "accepted", "filled")):
        payload = {"from_state": previous, "to_state": state, "actor": "broker",
                   "reason": f"broker reported {state}"}
        if state == "filled":
            payload.update({"filled_qty": 10, "avg_fill_price": 100.5})
        store.append("order_transition", payload, producer="execution",
                     subject=order_id, recorded_at=at + timedelta(seconds=index))
        previous = state
    return order_id


def add_bars(store, ticker, decided_at):
    for index, close in enumerate((101.0, 102.0, 102.5), start=1):
        b = bar(ticker, decided_at + timedelta(minutes=15 * index), close=close)
        store.append("bar", bar_to_payload(b, autype=1), producer="bar_recorder",
                     effective_at=b.end, recorded_at=CUTOFF, subject=ticker,
                     id=f"bar-{ticker}-{to_utc_iso(decided_at)}-{index}")


def add_case(store, *, ticker="AAPL", decide_at=T0, close=True,
             close_state="filled", close_at=None, evidence_at=None,
             cited=None, extra_cited=(), with_order=False):
    interp_id = add_interpretation(
        store, ticker=ticker, recorded_at=evidence_at or decide_at - timedelta(minutes=20))
    source_id = store.get(interp_id).payload["source_item_id"]
    decision_id = create_decision(
        store, producer="orchestrator", trigger={"kind": "leaderboard_entry"},
        config_snapshot=CFG.as_dict(), evidence_ids=[interp_id, source_id],
        ticker=ticker, recorded_at=decide_at)
    store.append(
        "proposal",
        {"action": "buy", "ticker": ticker, "target_weight": 0.05,
         "thesis": "Orders are recovering and margins should expand through the quarter.",
         "thesis_evidence_ids": cited if cited is not None else [interp_id],
         "invalidation": "Bookings fall below the prior quarter.",
         "horizon": "weeks", "confidence": 0.62,
         "cited_evidence_ids": list(extra_cited) if extra_cited is not None else None,
         "reference_price": 100.0},
        producer="orchestrator", subject=decision_id,
        recorded_at=decide_at + timedelta(minutes=1))
    if close:
        close_decision(store, decision_id, close_state, close_at or decide_at + timedelta(minutes=2))
    if with_order:
        add_order(store, decision_id, at=decide_at + timedelta(minutes=2))
    if with_order or ticker == "AAPL":
        add_bars(store, ticker, decide_at)
    return decision_id, interp_id


def make_note(key, note, sources=("case-a",), evidence=("ev-1",)):
    return {"note_id": uuid.uuid4().hex, "key": key, "note": note,
            "tags": ["evidence"], "baskets": [],
            "source_case_ids": list(sources), "evidence_ids": list(evidence),
            "observed_error": "misread summaries as independent",
            "supporting_cases": len(set(sources)), "counterexamples": [],
            "fingerprint": note_fingerprint(note)}


def make_proposal(key, note, sources=("case-a",), evidence=("ev-1",)):
    return Proposal(proposal_id=uuid.uuid4().hex, key=key, note=note,
                    tags=["evidence"], baskets=[], source_case_ids=list(sources),
                    evidence_ids=list(evidence),
                    observed_error="misread summaries as independent",
                    supporting_cases=len(set(sources)), counterexamples=[],
                    fingerprint=note_fingerprint(note))


def proposal_output(decision_id, evidence_id, **overrides):
    proposal = {
        "key": "repeated_summary_check",
        "note": "Check whether repeated summaries trace to one underlying announcement.",
        "tags": ["evidence"], "baskets": [],
        "source_case_ids": [decision_id], "evidence_ids": [evidence_id],
        "observed_error": "Treats repeated summaries as independent confirmations.",
        "supporting_cases": 1, "counterexamples": [],
    }
    proposal.update(overrides)
    return {"observations": [], "proposals": [proposal]}


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def dispatch(self, role, task, context, *, timeout):
        self.calls.append(context)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


# -- packet -------------------------------------------------------------------


def test_packet_reconstructs_terminal_decision():
    s = store()
    decision_id, interp_id = add_case(s, with_order=True)
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10)
    assert selection.report["included_case_ids"] == [decision_id]
    case = selection.cases[0]
    assert case.terminal_state == "filled"
    assert case.evidence[0]["id"] == interp_id
    assert case.evidence[0]["cited"] is True
    assert "softer orders" in case.evidence[0]["shown"]["summary"]
    orders = case.retrospective["orders"]
    assert len(orders) == 1 and orders[0]["state"] == "filled"
    assert orders[0]["avg_fill_price"] == 100.5
    move = case.retrospective["price_move"]
    assert move["bars"] == 3
    assert abs(move["change_pct"] - 1.485) < 0.01


def test_packet_skips_open_and_recent_decisions():
    s = store()
    add_case(s, ticker="MSFT", close=False)
    add_case(s, ticker="AAPL", close_at=CUTOFF - timedelta(hours=1))
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10)
    assert selection.cases == []
    assert selection.report["skipped"] == {"open": 1, "too_recent": 1}


def test_packet_since_floor_excludes_previously_covered_decisions():
    s = store()
    add_case(s, ticker="MSFT", decide_at=T0 - timedelta(hours=6))
    new_id, _ = add_case(s, ticker="AAPL", decide_at=T0)
    since = T0 - timedelta(minutes=30)
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10, since=since)
    assert selection.report["included_case_ids"] == [new_id]
    assert selection.report["since"] == to_utc_iso(since)


def test_packet_skips_evidence_admitted_after_decision():
    s = store()
    add_case(s, evidence_at=T0 + timedelta(minutes=1))
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10)
    assert selection.report["skipped"] == {"evidence_admitted_after_decision": 1}


def test_packet_skips_cited_evidence_not_supplied():
    s = store()
    add_case(s, cited=["evidence-from-elsewhere"])
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10)
    assert selection.report["skipped"] == {"cited_evidence_not_supplied": 1}


def test_packet_accepts_source_items_and_citations_outside_the_packet():
    s = store()
    other_id = add_interpretation(s, ticker="AAPL",
                                  recorded_at=T0 - timedelta(minutes=30))
    decision_id, interp_id = add_case(s, cited=[other_id])
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10)
    assert selection.report["included_case_ids"] == [decision_id]
    case = selection.cases[0]
    assert [item["id"] for item in case.evidence] == [interp_id]
    assert case.evidence[0]["cited"] is False
    assert case.cited_ids == [other_id]
    assert len(case.supplied_ids) == 2
    assert any("raw source" in note for note in case.packet_notes)
    assert any("outside the supplied packet" in note for note in case.packet_notes)


def test_packet_treats_missing_optional_citations_as_empty():
    s = store()
    decision_id, _ = add_case(s, extra_cited=None)
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10)
    assert selection.report["included_case_ids"] == [decision_id]


def test_packet_skips_cited_evidence_after_decision():
    s = store()
    late_id = add_interpretation(s, ticker="AAPL",
                                 recorded_at=T0 + timedelta(minutes=5))
    add_case(s, cited=[late_id])
    selection = build_review_packet(s, cutoff=CUTOFF, max_cases=10)
    assert selection.report["skipped"] == {"cited_evidence_admitted_after_decision": 1}


def test_packet_applies_ticker_cap_and_case_cap():
    s = store()
    for hours in (0, 1, 2):
        add_case(s, ticker="AAPL", decide_at=T0 - timedelta(hours=hours))
    add_case(s, ticker="MSFT", decide_at=T0 - timedelta(hours=3))
    capped = build_review_packet(s, cutoff=CUTOFF, max_cases=10, per_ticker_cap=1)
    assert capped.report["included"] == 2
    assert capped.report["skipped"]["per_ticker_cap"] == 2
    limited = build_review_packet(s, cutoff=CUTOFF, max_cases=1, per_ticker_cap=3)
    assert limited.report["included"] == 1
    assert limited.report["skipped"]["max_cases"] == 3


# -- validation ---------------------------------------------------------------


def test_validate_rejects_directive_and_keeps_valid_note():
    decision_id, evidence_id = "decision-a", "evidence-a"
    raw = {
        "observations": [{"case_ids": [decision_id], "note": "thin case",
                          "reason": "single_case"}],
        "proposals": [
            proposal_output(decision_id, evidence_id)["proposals"][0],
            proposal_output(decision_id, evidence_id, key="bad_directive",
                            note="Buy everything now before the close moves")["proposals"][0],
        ],
    }
    out = validate_reviewer_output(
        raw, case_ids=[decision_id], evidence_ids=[evidence_id], tickers=["AAPL"])
    assert [p.key for p in out.proposals] == ["repeated_summary_check"]
    assert len(out.rejected) == 1
    assert "trading/rule directive" in out.rejected[0]["reason"]
    assert out.observations[0]["case_ids"] == [decision_id]


def test_validate_rejects_ticker_names_and_foreign_ids():
    raw = {
        "observations": [],
        "proposals": [
            proposal_output("decision-a", "evidence-a", key="names_ticker",
                            note="Check whether the WMT item was company specific")["proposals"][0],
            proposal_output("decision-a", "evidence-a", key="foreign_case",
                            source_case_ids=["decision-z"])["proposals"][0],
            proposal_output("decision-a", "evidence-a", key="foreign_evidence",
                            evidence_ids=["evidence-z"])["proposals"][0],
        ],
    }
    out = validate_reviewer_output(
        raw, case_ids=["decision-a"], evidence_ids=["evidence-a"], tickers=["WMT"])
    assert out.proposals == []
    assert len(out.rejected) == 3


# -- merge --------------------------------------------------------------------


def test_merge_dedupes_conflicts_and_caps():
    base = [make_note("shared_key", "Check whether repeated summaries share one source.")]
    proposals = [
        make_proposal("shared_key", "Check whether repeated summaries share one source.",
                      sources=("case-b",)),
        make_proposal("shared_key", "Check whether every summary names a distinct source."),
        make_proposal("other_key", "Check whether repeated summaries share one source.",
                      sources=("case-c",)),
        make_proposal("new_key", "Check whether sector news is company specific."),
    ]
    notes, report = merge_notes(base, proposals, max_notes=1)
    assert len(notes) == 1
    assert notes[0]["source_case_ids"] == ["case-a", "case-b", "case-c"]
    assert report["merged"] == ["shared_key", "other_key"]
    assert len(report["conflicts"]) == 1
    assert report["duplicates"] == ["other_key"]
    assert report["capped"] == ["new_key"]


# -- memory versions ----------------------------------------------------------


def test_memory_stage_approve_rollback_disable():
    s = store()
    note = make_note("shared_key", "Check whether repeated summaries share one source.")
    t1 = T0 + timedelta(hours=1)
    staged = stage_memory(s, run_id="run-1", notes=[note], base_version=None,
                          diff={}, conflicts=[], now=t1)
    assert staged["version"] == 1
    assert active_memory(s) is None
    assert staged_version(s)["version"] == 1
    with pytest.raises(DreamMemoryError):
        stage_memory(s, run_id="run-2", notes=[note], base_version=None,
                     diff={}, conflicts=[], now=t1 + timedelta(minutes=1))
    approved = approve_memory(s, version=1, now=t1 + timedelta(minutes=2))
    assert approved["version"] == 2
    assert active_memory(s)["version"] == 2
    rolled = rollback_memory(s, to_version=2, now=t1 + timedelta(minutes=3))
    assert rolled["version"] == 3 and rolled["status"] == "active"
    assert len(rolled["notes"]) == 1
    disable_memory(s, now=t1 + timedelta(minutes=4))
    assert active_memory(s) is None
    assert memory_state(s)["state"] == "disabled"


# -- service ------------------------------------------------------------------


def test_service_stages_report_only_run(tmp_path):
    s = store()
    decision_id, evidence_id = add_case(s, with_order=True)
    client = FakeClient(proposal_output(decision_id, evidence_id))
    service = DreamService(s, CFG, client, now=lambda: CUTOFF,
                           report_dir=str(tmp_path))
    result = service.run(cutoff=CUTOFF, min_age_minutes=0)
    assert result["status"] == "staged"
    assert result["staged_version"] == 1
    assert active_memory(s) is None
    assert len(s.query(type="dream_run")) == 1
    assert len(s.query(type="dream_proposal")) == 1
    assert result["report_path"] and Path(result["report_path"]).exists()
    assert "report-only" in result["report"]
    assert decision_id in result["report"]
    assert client.calls[0]["case_count"] == 1


def test_service_allows_notes_citing_supplied_source_items(tmp_path):
    s = store()
    decision_id, interp_id = add_case(s, with_order=True)
    source_id = s.get(interp_id).payload["source_item_id"]
    client = FakeClient(proposal_output(decision_id, source_id))
    service = DreamService(s, CFG, client, now=lambda: CUTOFF,
                           report_dir=str(tmp_path))
    result = service.run(cutoff=CUTOFF, min_age_minutes=0)
    assert result["status"] == "staged"


def test_service_audits_failed_reviewer_run(tmp_path):
    s = store()
    add_case(s)
    service = DreamService(s, CFG, FakeClient(RuntimeError("boom")),
                           now=lambda: CUTOFF, report_dir=str(tmp_path))
    result = service.run(cutoff=CUTOFF, min_age_minutes=0)
    assert result["status"] == "failed"
    assert result["errors"][0]["error"].startswith("RuntimeError")
    runs = s.query(type="dream_run")
    assert len(runs) == 1 and runs[0].payload["status"] == "failed"
    assert active_memory(s) is None
