"""S16 tests: gate precision AND recall, override rate, abstention, calibration,
and the hard evaluation-only guard (zero trading side effects) (§4)."""

import pytest

from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.harness import SEED_ARTICLES, EvalHarness, render_report
from moomoo_bot.interpret import BudgetLedger, QcaClient
from moomoo_bot.laya import Laya
from moomoo_bot.store.store import EvidenceStore


def make_config():
    return ConfigSnapshot({
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
        "laya": {"entities": {"NVDA": ["NVDA", "Nvidia"], "AMD": ["AMD"],
                              "GOOGL": ["GOOGL", "Google"], "MU": ["MU", "Micron"],
                              "TSLA": ["TSLA", "Tesla"]},
                 "category_keywords": {"earnings": ["earnings", "revenue", "EPS", "beat"],
                                       "guidance": ["guidance", "lowers"],
                                       "legal": ["lawsuit"], "product": ["datacenter", "GPU"],
                                       "macro": ["interest rates", "inflation"]},
                 "high_reliability_sources": ["sec_filing", "earnings_release", "macro_official"]},
        "budgets": {"daily_token_budget": 2000000, "monthly_token_budget": 30000000,
                    "agent_timeout_seconds": 180},
    })


class LabelTransport:
    """Returns near-ground-truth interpretations so override/abstention metrics
    are measurable; overrides misleading Laya hints on negation/quoted items."""

    def dispatch(self, role, task, context, timeout):
        art = context["article"]
        abstain = "Unclear" in art or "cafeteria" in art
        if "not facing" in art:
            sentiment = "bullish"
        elif "collapse" in art or "lowers guidance" in art:
            sentiment = "neutral"
        else:
            sentiment = "bullish"
        return {"relevant": True, "sentiment": sentiment, "category": "earnings",
                "thesis_impact": "no_effect", "importance": 0.5, "supporting_evidence": [],
                "uncertainty": 0.2, "abstain": abstain, "reasoning_summary": "x"}, 100


@pytest.fixture
def harness():
    config = make_config()
    laya = Laya(config)
    client = QcaClient(LabelTransport(), BudgetLedger(config))
    return EvalHarness(config, laya, client)


def test_seed_set_covers_failure_modes():
    ids = {a["id"] for a in SEED_ARTICLES}
    assert {"negation", "mixed", "quoted", "comparison", "irrelevant_kw", "ambiguous"} <= ids


def test_three_modes_recorded_per_item(harness):
    report = harness.run()
    assert report["n"] == len(SEED_ARTICLES)
    for r in report["records"]:
        assert "gate_admitted" in r and "extraction" in r
        assert "llm_alone" in r and "combined" in r
        assert "labels" in r and "disagreements" in r


def test_gate_precision_and_recall(harness):
    g = harness.run()["gate"]
    assert 0.0 <= g["precision"] <= 1.0 and 0.0 <= g["recall"] <= 1.0
    assert {"tp", "fp", "fn", "tn"} <= set(g)


def test_admit_everything_scores_badly(harness):
    # a gate that admits everything: recall 1 but precision dragged down by FPs
    records = [{"labels": {"admitted": True}, "gate_admitted": True},
               {"labels": {"admitted": False}, "gate_admitted": True},
               {"labels": {"admitted": False}, "gate_admitted": True}]
    g = harness._gate_metrics(records)
    assert g["recall"] == pytest.approx(1.0)
    assert g["precision"] == pytest.approx(1 / 3)
    # admitting nothing scores badly too
    none = [{"labels": {"admitted": True}, "gate_admitted": False}]
    g2 = harness._gate_metrics(none)
    assert g2["recall"] == 0.0


def test_override_rate_of_misleading_hints(harness):
    ov = harness.run()["override_rate"]
    assert ov["misleading_items"] == 2  # negation + quoted
    assert ov["rate"] == pytest.approx(1.0)  # LLM corrected both misleading hints


def test_abstention_appropriateness(harness):
    ab = harness.run()["abstention"]
    assert ab["abstain_when_should"] == pytest.approx(1.0)  # ambiguous item abstains


def test_importance_calibration(harness):
    cal = harness.run()["importance_calibration"]
    assert cal["n"] > 0 and cal["mae"] >= 0.0


def test_evaluation_only_zero_trading_side_effects(harness):
    # the harness holds no store/portfolio/execution reference and writes nothing
    shared = EvidenceStore()
    before = len(shared.query(limit=10000))
    report = harness.run()
    after = len(shared.query(limit=10000))
    assert before == after == 0
    for rtype in ("proposal", "decision", "order", "order_intent", "risk_observation"):
        assert shared.query(type=rtype, limit=100) == []
    assert not hasattr(harness, "_execution") and not hasattr(harness, "_portfolio")
    assert not hasattr(harness, "_store")
    assert report["n"] > 0
    shared.close()


def test_unconfigured_client_still_runs_laya_alone():
    config = make_config()
    harness = EvalHarness(config, Laya(config), client=None)
    report = harness.run()
    for r in report["records"]:
        assert r["llm_alone"] is None and r["llm_alone_error"]
        assert r["combined"] is None
        assert "gate_admitted" in r  # Laya gate still evaluated
    assert "precision" in report["gate"]


def test_render_report(harness):
    text = render_report(harness.run())
    assert "Gate precision" in text and "recall" in text
    assert "Evaluation-only" in text

def test_override_requires_label_agreement_not_just_change(harness):
    labels = {"misleading_hint": True, "hint_sentiment": "bearish", "sentiment": "bullish"}
    changed_but_wrong = [{"labels": labels,
                          "combined": {"sentiment": "neutral", "abstain": False}}]
    assert harness._override_rate(changed_but_wrong)["overrides"] == 0
    abstained = [{"labels": labels,
                  "combined": {"sentiment": "bullish", "abstain": True}}]
    assert harness._override_rate(abstained)["overrides"] == 0
    correct = [{"labels": labels,
                "combined": {"sentiment": "bullish", "abstain": False}}]
    assert harness._override_rate(correct)["overrides"] == 1


class BadTransport:
    def __init__(self, payload):
        self.payload = payload

    def dispatch(self, role, task, context, timeout):
        return self.payload, 10


def _harness_with(payload):
    config = make_config()
    return EvalHarness(config, Laya(config), QcaClient(BadTransport(payload), BudgetLedger(config)))


def test_malformed_stage2_output_is_recorded_not_crashing():
    payload = {"relevant": "false", "sentiment": "bullish", "category": "earnings",
               "thesis_impact": "no_effect", "importance": "very high",
               "supporting_evidence": None, "uncertainty": 0.2, "abstain": "false",
               "reasoning_summary": None}
    report = _harness_with(payload).run()
    record = report["records"][0]
    assert record["combined"] is None
    assert "importance" in record["combined_error"]
    assert any("invalid output" in reason for reason in record["failure_reasons"])
    assert report["importance_calibration"]["n"] == 0


def test_non_dict_stage2_output_is_recorded():
    report = _harness_with(["not", "an", "object"]).run()
    record = report["records"][0]
    assert record["combined"] is None and "expected object" in record["combined_error"]


def test_string_booleans_are_coerced():
    payload = {"relevant": "true", "sentiment": "bullish", "category": "earnings",
               "thesis_impact": "no_effect", "importance": 0.5, "supporting_evidence": None,
               "uncertainty": 0.2, "abstain": "false", "reasoning_summary": None}
    report = _harness_with(payload).run()
    record = report["records"][0]
    assert record["combined"] is not None
    # relevance is continuous: the legacy "true" spelling reads as 1.0
    assert record["combined"]["abstain"] is False
    assert record["combined"]["relevant"] == 1.0


def test_extraction_sentence_and_context_metrics(harness):
    report = harness.run()
    ext = report["extraction"]
    assert {"entity", "keyword", "sentence", "context"} <= set(ext)
    assert ext["sentence"]["recall"] == pytest.approx(1.0)
    assert ext["context"]["recall"] == pytest.approx(1.0)
    for r in report["records"]:
        assert isinstance(r["failure_reasons"], list)
        assert not any("extraction missed" in reason for reason in r["failure_reasons"])
