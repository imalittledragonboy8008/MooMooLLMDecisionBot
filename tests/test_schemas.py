import pytest

from moomoo_bot.store import (
    DECISION_STATES,
    ORDER_STATES,
    Interpretation,
    OrderIntent,
    Proposal,
    RiskObservation,
    SchemaError,
    Thesis,
    derive_client_order_id,
    provenance_key,
)
from moomoo_bot.store.schemas import (
    DECISION_TRANSITIONS,
    ORDER_TRANSITIONS,
    validate_state_transition,
)


def interp(**kw):
    base = dict(ticker="NVDA", relevant=True, sentiment="bullish", category="earnings",
                thesis_impact="supports", importance=0.8, supporting_evidence=["q"],
                uncertainty=0.2, abstain=False, reasoning_summary="s",
                source_item_id="item-1")
    base.update(kw)
    return Interpretation(**base)


def test_interpretation_valid_and_invalid():
    interp().validate()
    with pytest.raises(SchemaError):
        interp(sentiment="positive").validate()
    with pytest.raises(SchemaError):
        interp(importance=1.5).validate()
    with pytest.raises(SchemaError):
        interp(category="vibes").validate()
    with pytest.raises(SchemaError):
        interp(thesis_impact="maybe").validate()


def test_relevance_is_continuous_in_unit_interval():
    for value in (0.0, 0.25, 0.42, 1.0):
        i = interp(relevant=value)
        i.validate()
        assert i.relevant == value
        assert isinstance(i.to_payload()["relevant"], float)
    assert not isinstance(interp(relevant=0.42).relevant, bool)


def test_legacy_boolean_relevance_reads_as_unit_float():
    # records written before relevance became continuous stored a bool
    assert interp(relevant=True).relevant == 1.0
    assert interp(relevant=False).relevant == 0.0
    assert interp(relevant=True).to_payload()["relevant"] == 1.0
    assert interp(relevant=False).to_payload()["relevant"] == 0.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"),
                                 -0.01, 1.01, 2, "0.5", None, [0.5]])
def test_invalid_relevance_is_rejected(bad):
    with pytest.raises(SchemaError):
        interp(relevant=bad)


def test_event_time_is_optional_iso8601_and_separate_from_receipt():
    assert interp().event_time is None
    i = interp(event_time="2026-11-16T14:30:00Z")
    i.validate()
    assert i.to_payload()["event_time"] == "2026-11-16T14:30:00Z"
    # an offset is accepted and normalised by the clock, never guessed
    interp(event_time="2026-11-16T09:30:00-05:00").validate()


@pytest.mark.parametrize("bad", ["2026-11-16T14:30:00", "not-a-time", "", 1700000000])
def test_invalid_event_time_is_rejected(bad):
    with pytest.raises(SchemaError):
        interp(event_time=bad).validate()


def test_proposal_target_weight_bounds():
    p = Proposal(action="buy", ticker="NVDA", target_weight=0.2, thesis="t",
                 thesis_evidence_ids=["e1"], invalidation="i", horizon="weeks",
                 confidence=0.7, cited_evidence_ids=["e1"])
    p.validate(max_position_pct=0.25)
    with pytest.raises(SchemaError):
        p.validate(max_position_pct=0.15)
    with pytest.raises(SchemaError):
        Proposal(action="buy", ticker="NVDA", target_weight=-0.1, thesis="t",
                 thesis_evidence_ids=[], invalidation="i", horizon="h",
                 confidence=0.5).validate()
    with pytest.raises(SchemaError):
        Proposal(action="buy", ticker="NVDA", target_weight=0.1, thesis="t",
                 thesis_evidence_ids=[], invalidation="i", horizon="h",
                 confidence=0.5).validate()  # no citations


def test_risk_observation_provenance_frozen():
    pk = provenance_key("NVDA", "news_severity", "cluster:abc123")
    assert pk == "NVDA:news_severity:cluster:abc123"
    obs = RiskObservation(ticker="NVDA", scope="ticker", risk_type="news_severity",
                          provenance=pk, severity=0.5, evidence_ids=["e1"])
    obs.validate()
    with pytest.raises(SchemaError):
        provenance_key("NVDA", "not_a_risk", "x")
    with pytest.raises(SchemaError):
        RiskObservation(ticker="NVDA", scope="ticker", risk_type="news_severity",
                        provenance="wrong-format", severity=0.5,
                        evidence_ids=[]).validate()
    portfolio = RiskObservation(ticker="portfolio", scope="portfolio",
                                risk_type="concentration",
                                provenance=provenance_key("portfolio", "concentration", "factor:semis"),
                                severity=0.7, evidence_ids=[])
    portfolio.validate()


def test_risk_observation_scope_ticker_consistency():
    with pytest.raises(SchemaError):
        RiskObservation(ticker="NVDA", scope="portfolio", risk_type="concentration",
                        provenance=provenance_key("NVDA", "concentration", "factor:semis"),
                        severity=0.5, evidence_ids=[]).validate()
    with pytest.raises(SchemaError):
        RiskObservation(ticker="portfolio", scope="ticker", risk_type="concentration",
                        provenance=provenance_key("portfolio", "concentration", "factor:semis"),
                        severity=0.5, evidence_ids=[]).validate()


def test_thesis_lifecycle():
    t = Thesis(ticker="NVDA", thesis_text="AI capex cycle", assumptions=["a"],
               supporting_evidence_ids=["e1"], invalidation_conditions=["guidance cut"])
    t.validate()
    with pytest.raises(SchemaError):
        Thesis(ticker="NVDA", thesis_text="x", assumptions=[], supporting_evidence_ids=[],
               invalidation_conditions=["c"], status="invalidated").validate()
    t2 = Thesis(ticker="NVDA", thesis_text="x", assumptions=[], supporting_evidence_ids=[],
                invalidation_conditions=["c"], status="invalidated", invalidated_by="c",
                invalidation_evidence_ids=["e2"])
    t2.validate()


def test_order_intent_fields():
    intent = OrderIntent(
        intent_id="i1", decision_id="d1", ticker="NVDA", side="buy", quantity=10,
        order_type="marketable_limit", limit_price=100.0,
        client_order_id=derive_client_order_id("d1", 1),
        portfolio_state_version=3, reference_price=100.0,
        expires_at="2026-11-17T15:00:00Z", attempt=1,
    )
    intent.validate()
    with pytest.raises(SchemaError):
        OrderIntent(intent_id="i1", decision_id="d1", ticker="NVDA", side="short",
                    quantity=10, order_type="market", limit_price=None,
                    client_order_id=derive_client_order_id("d1", 1),
                    portfolio_state_version=3,
                    reference_price=100.0, expires_at="2026-11-17T15:00:00Z",
                    attempt=1).validate()
    with pytest.raises(SchemaError):
        OrderIntent(intent_id="i1", decision_id="d1", ticker="NVDA", side="buy",
                    quantity=10, order_type="marketable_limit", limit_price=None,
                    client_order_id=derive_client_order_id("d1", 1),
                    portfolio_state_version=3,
                    reference_price=100.0, expires_at="2026-11-17T15:00:00Z",
                    attempt=1).validate()


def _intent(**kw):
    base = dict(intent_id="i1", decision_id="d1", ticker="NVDA", side="buy",
                quantity=10, order_type="market", limit_price=None,
                client_order_id=derive_client_order_id("d1", 1),
                portfolio_state_version=3, reference_price=100.0,
                expires_at="2026-11-17T15:00:00Z", attempt=1)
    base.update(kw)
    return OrderIntent(**base)


def test_order_intent_empty_ticker_rejected():
    with pytest.raises(SchemaError):
        _intent(ticker="").validate()


def test_order_intent_bad_expires_at_rejected():
    with pytest.raises(SchemaError):
        _intent(expires_at="not-a-date").validate()
    with pytest.raises(SchemaError):
        _intent(expires_at="2026-11-17T15:00:00").validate()  # naive


def test_order_intent_client_id_must_be_derived():
    with pytest.raises(SchemaError):
        _intent(client_order_id="c1").validate()
    with pytest.raises(SchemaError):
        _intent(client_order_id=derive_client_order_id("d1", 2)).validate()
    _intent(attempt=2, client_order_id=derive_client_order_id("d1", 2)).validate()


def test_client_order_id_deterministic():
    a = derive_client_order_id("decision-1", 1)
    assert a == derive_client_order_id("decision-1", 1)
    assert a != derive_client_order_id("decision-1", 2)
    assert a != derive_client_order_id("decision-2", 1)


def test_state_names_cover_prd():
    for s in ("proposed", "criticized", "revised", "validated", "risk_checked",
              "approved", "submitted", "accepted", "partially_filled", "filled",
              "rejected", "expired", "abandoned", "unknown"):
        assert s in DECISION_STATES
    for s in ("created", "submitted", "accepted", "partially_filled", "filled",
              "cancelled", "rejected", "expired", "unknown"):
        assert s in ORDER_STATES


def test_legal_and_illegal_transitions():
    validate_state_transition("proposed", "criticized", DECISION_TRANSITIONS, "decision")
    validate_state_transition("approved", "submitted", DECISION_TRANSITIONS, "decision")
    with pytest.raises(SchemaError):
        validate_state_transition("proposed", "approved", DECISION_TRANSITIONS, "decision")
    with pytest.raises(SchemaError):
        validate_state_transition("filled", "submitted", DECISION_TRANSITIONS, "decision")
    validate_state_transition("created", "submitted", ORDER_TRANSITIONS, "order")
    with pytest.raises(SchemaError):
        validate_state_transition("cancelled", "submitted", ORDER_TRANSITIONS, "order")
    # unknown is a state with reconciliation exits, not a retry
    assert "accepted" in ORDER_TRANSITIONS["unknown"]


def test_submitted_has_flatten_and_expiry_exits():
    validate_state_transition("submitted", "abandoned", DECISION_TRANSITIONS, "decision")
    validate_state_transition("submitted", "expired", DECISION_TRANSITIONS, "decision")
    validate_state_transition("submitted", "cancelled", ORDER_TRANSITIONS, "order")
    validate_state_transition("submitted", "expired", ORDER_TRANSITIONS, "order")