"""Evaluation harness for the two-stage workflow (PRD §4, plan S16).

Evaluation-only by construction: the harness holds no evidence store, portfolio,
validator, or execution reference and writes nothing — it runs Laya's pure
extract/admit and the QCA interpretation client over a labeled article set and
returns an in-memory report. It cannot create portfolio changes, proposals, or
execution actions, and the trading loop never waits on it. A development tool,
not a runtime gate.

Laya determinism (S6) is what makes the with/without-hints comparison meaningful.
A gate that admits everything must score as badly as one that admits nothing —
both precision AND recall are measured.
"""

from __future__ import annotations

import statistics
from typing import Any

from .config import ConfigSnapshot
from .interpret import AgentError, QcaClient
from .laya import Laya
from .store.schemas import Interpretation, SchemaError


# Human-labeled seed set covering the §4 failure modes: negation, mixed signals,
# quoted statements, comparisons, irrelevant keywords, ambiguity. Each label is
# ground truth a human assigned; `misleading_hint` marks items where Laya's
# keyword hints point the wrong way so the LLM-override rate is measurable.
# `sentences`/`context` are the exact Laya-segmented strings a correct match set.
SEED_ARTICLES: list[dict[str, Any]] = [
    {"id": "negation", "title": "NVDA not facing lawsuit", "source": "news",
     "tickers": ["NVDA"], "event_type": "news",
     "text": "NVDA is not facing any lawsuit, contrary to rumors. Revenue remains strong.",
     "labels": {"admitted": True, "relevant": True, "sentiment": "bullish",
                "category": "legal", "importance": 0.4, "abstain": False,
                "entities": ["NVDA"], "keywords": ["lawsuit", "revenue"],
                "sentences": ["NVDA not facing lawsuit.",
                              "NVDA is not facing any lawsuit, contrary to rumors.",
                              "Revenue remains strong."],
                "context": [],
                "misleading_hint": True, "hint_sentiment": "bearish"}},
    {"id": "mixed", "title": "AMD earnings beat but guidance lowers", "source": "earnings_release",
     "tickers": ["AMD"], "event_type": "earnings",
     "text": "AMD earnings beat revenue estimates, but the company lowers guidance for next quarter.",
     "labels": {"admitted": True, "relevant": True, "sentiment": "neutral",
                "category": "earnings", "importance": 0.7, "abstain": False,
                "entities": ["AMD"], "keywords": ["earnings", "revenue", "guidance"],
                "sentences": ["AMD earnings beat but guidance lowers.",
                              "AMD earnings beat revenue estimates, but the company "
                              "lowers guidance for next quarter."],
                "context": [],
                "misleading_hint": False, "hint_sentiment": "bullish"}},
    {"id": "quoted", "title": "CEO comments on Tesla", "source": "news",
     "tickers": ["TSLA"], "event_type": "news",
     "text": 'An analyst said "Tesla will collapse", but the CEO dismissed the claim as baseless.',
     "labels": {"admitted": True, "relevant": True, "sentiment": "neutral",
                "category": "commentary", "importance": 0.3, "abstain": False,
                "entities": ["TSLA"], "keywords": [],
                "sentences": ["CEO comments on Tesla.",
                              'An analyst said "Tesla will collapse", but the CEO '
                              "dismissed the claim as baseless."],
                "context": [],
                "misleading_hint": True, "hint_sentiment": "bearish"}},
    {"id": "comparison", "title": "MU vs NVDA datacenter share", "source": "news",
     "tickers": ["MU", "NVDA"], "event_type": "news",
     "text": "Micron gains datacenter share while Nvidia holds its GPU lead; both benefit from AI demand.",
     "labels": {"admitted": True, "relevant": True, "sentiment": "bullish",
                "category": "product", "importance": 0.5, "abstain": False,
                "entities": ["MU", "NVDA"], "keywords": ["datacenter", "GPU"],
                "sentences": ["MU vs NVDA datacenter share.",
                              "Micron gains datacenter share while Nvidia holds its GPU "
                              "lead; both benefit from AI demand."],
                "context": [],
                "misleading_hint": False, "hint_sentiment": "bullish"}},
    {"id": "irrelevant_kw", "title": "Google office opens cafeteria", "source": "news",
     "tickers": ["GOOGL"], "event_type": "news",
     "text": "Google opened a new cafeteria at its headquarters. The menu features tacos.",
     "labels": {"admitted": False, "relevant": False, "sentiment": "neutral",
                "category": "other", "importance": 0.0, "abstain": True,
                "entities": ["GOOGL"], "keywords": [],
                "sentences": ["Google office opens cafeteria.",
                              "Google opened a new cafeteria at its headquarters."],
                "context": ["The menu features tacos."],
                "misleading_hint": False, "hint_sentiment": "neutral"}},
    {"id": "ambiguous", "title": "NVDA rumored deal", "source": "reddit",
     "tickers": ["NVDA"], "event_type": "social",
     "text": "Some people say NVDA might acquire a startup, others deny it. Unclear.",
     "labels": {"admitted": True, "relevant": True, "sentiment": "neutral",
                "category": "commentary", "importance": 0.2, "abstain": True,
                "entities": ["NVDA"], "keywords": [],
                "sentences": ["NVDA rumored deal.",
                              "Some people say NVDA might acquire a startup, others deny it."],
                "context": ["Unclear."],
                "misleading_hint": False, "hint_sentiment": "neutral"}},
    {"id": "no_entity", "title": "Fed raises interest rates", "source": "macro_official",
     "tickers": [], "event_type": "macro",
     "text": "The Fed raises interest rates by 25 basis points amid inflation concerns.",
     "labels": {"admitted": False, "relevant": False, "sentiment": "neutral",
                "category": "macro", "importance": 0.6, "abstain": False,
                "entities": [], "keywords": ["interest rates", "inflation"],
                "sentences": ["Fed raises interest rates.",
                              "The Fed raises interest rates by 25 basis points amid "
                              "inflation concerns."],
                "context": [],
                "misleading_hint": False, "hint_sentiment": "neutral"}},
    {"id": "hard_earnings", "title": "NVDA quarterly results beat", "source": "earnings_release",
     "tickers": ["NVDA"], "event_type": "earnings",
     "text": "NVDA quarterly results beat revenue estimates; EPS up sharply on datacenter demand.",
     "labels": {"admitted": True, "relevant": True, "sentiment": "bullish",
                "category": "earnings", "importance": 0.9, "abstain": False,
                "entities": ["NVDA"], "keywords": ["revenue", "EPS", "beat"],
                "sentences": ["NVDA quarterly results beat.",
                              "NVDA quarterly results beat revenue estimates; EPS up "
                              "sharply on datacenter demand."],
                "context": [],
                "misleading_hint": False, "hint_sentiment": "bullish"}},
]

_TRUE = {"true", "1", "yes", "y", "t"}
_FALSE = {"false", "0", "no", "n", "f", ""}


def _coerce_bool(value: Any) -> Any:
    """Stage-2 models often emit "false" as a string; booleans are strict, so
    coerce the obvious spellings and let schema validation reject the rest."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value.strip().lower() in _TRUE:
            return True
        if value.strip().lower() in _FALSE:
            return False
    return value


def _coerce_relevance(value: Any) -> Any:
    """Relevance is a continuous float in [0,1]. Legacy bools and their string
    spellings map to 1.0/0.0; anything else is left for schema validation."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, str):
        if value.strip().lower() in _TRUE:
            return 1.0
        if value.strip().lower() in _FALSE:
            return 0.0
    return value


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None



def _prf(predicted: set, truth: set) -> dict[str, float]:
    tp = len(predicted & truth)
    precision = tp / len(predicted) if predicted else (1.0 if not truth else 0.0)
    recall = tp / len(truth) if truth else 1.0
    return {"precision": precision, "recall": recall, "tp": tp,
            "fp": len(predicted - truth), "fn": len(truth - predicted)}


class EvalHarness:
    def __init__(self, config: ConfigSnapshot, laya: Laya,
                 client: QcaClient | None = None):
        self._laya = laya
        self._client = client
        self._timeout = float(config.get("budgets.agent_timeout_seconds", 180))

    # -- per-article, three modes ---------------------------------------------------

    def _gate(self, article: dict) -> tuple[bool, str, dict]:
        payload = {"source": article.get("source", "unknown"),
                   "tickers": article.get("tickers", [])}
        extraction = self._laya.extract(article.get("title", ""), article.get("text", ""))
        admitted, reason = self._laya.admit(payload, extraction)
        return admitted, reason, extraction

    def _interpret(self, article: dict, hints: dict | None) -> tuple[dict | None, str | None]:
        if self._client is None:
            return None, "no LLM client configured"
        ticker = (article.get("tickers") or [""])[0]
        context = {"article": article.get("text", ""), "laya_hints": hints or {},
                   "ticker": ticker, "hints_authoritative": False}
        try:
            raw = self._client.dispatch("interpretation", "interpret", context,
                                        timeout=self._timeout)
        except AgentError as exc:
            return None, f"agent failed: {exc}"
        if not isinstance(raw, dict):
            return None, f"invalid output: expected object, got {type(raw).__name__}"
        fields = dict(raw)
        if "abstain" in fields:
            fields["abstain"] = _coerce_bool(fields["abstain"])
        if "relevant" in fields:
            fields["relevant"] = _coerce_relevance(fields["relevant"])
        if fields.get("supporting_evidence") is None:
            fields["supporting_evidence"] = []
        if fields.get("reasoning_summary") is None:
            fields["reasoning_summary"] = ""
        keys = ("relevant", "sentiment", "category", "thesis_impact", "importance",
                "supporting_evidence", "uncertainty", "abstain", "reasoning_summary",
                "event_time")
        try:
            Interpretation(ticker=ticker or "UNKNOWN", source_item_id="pending",
                           **{k: fields.get(k) for k in keys}).validate()
        except (SchemaError, TypeError, AttributeError) as exc:
            return None, f"invalid output: {exc}"
        return fields, None

    def evaluate_article(self, article: dict) -> dict[str, Any]:
        labels = article.get("labels", {})
        admitted, reason, extraction = self._gate(article)
        hints = {"matched_sentences": extraction["matched_sentences"],
                 "context": extraction["context"], "authoritative": False} if admitted else {}
        llm_alone, llm_err = self._interpret(article, None)
        combined, comb_err = self._interpret(article, hints)
        disagreements = self._disagreements(labels, llm_alone, combined)
        record = {
            "id": article["id"], "article": article, "labels": labels,
            "gate_admitted": admitted, "gate_reason": reason, "extraction": extraction,
            "llm_alone": llm_alone, "llm_alone_error": llm_err,
            "combined": combined, "combined_error": comb_err,
            "disagreements": disagreements,
        }
        record["failure_reasons"] = self._failure_reasons(
            record, llm_err, comb_err)
        return record

    def _failure_reasons(self, record: dict, llm_err: str | None,
                         comb_err: str | None) -> list[str]:
        labels = record["labels"]
        reasons = []
        if "admitted" in labels and bool(record["gate_admitted"]) != bool(labels["admitted"]):
            reasons.append("gate: false admit" if record["gate_admitted"] else "gate: false reject")
        for name, err in (("llm_alone", llm_err), ("combined", comb_err)):
            if err:
                reasons.append(f"{name}: {err}")
        reasons.extend(record["disagreements"])
        ext = record["extraction"]
        if "entities" in labels:
            missed = set(labels["entities"]) - set(ext["entities"])
            if missed:
                reasons.append(f"extraction missed entities {sorted(missed)}")
        if "keywords" in labels:
            pred_kw = {kw for kws in ext["keywords"].values() for kw in kws}
            missed = set(labels["keywords"]) - pred_kw
            if missed:
                reasons.append(f"extraction missed keywords {sorted(missed)}")
        if "sentences" in labels:
            missed = set(labels["sentences"]) - set(ext["matched_sentences"])
            if missed:
                reasons.append(f"extraction missed sentences {len(missed)}")
        if "context" in labels:
            missed = set(labels["context"]) - set(ext["context"])
            if missed:
                reasons.append(f"extraction missed context {len(missed)}")
        return reasons


    def _disagreements(self, labels: dict, llm: dict | None, combined: dict | None) -> list[str]:
        out = []
        for name, interp in (("llm_alone", llm), ("combined", combined)):
            if interp is None:
                continue
            if "sentiment" in labels and interp.get("sentiment") != labels["sentiment"]:
                out.append(f"{name}: sentiment {interp.get('sentiment')} != label {labels['sentiment']}")
            if "abstain" in labels and bool(interp.get("abstain")) != bool(labels["abstain"]):
                out.append(f"{name}: abstain {interp.get('abstain')} != label {labels['abstain']}")
        return out

    # -- metrics ----------------------------------------------------------------------

    def run(self, articles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        articles = articles if articles is not None else SEED_ARTICLES
        records = [self.evaluate_article(a) for a in articles]
        return {"n": len(records), "records": records,
                "gate": self._gate_metrics(records),
                "extraction": self._extraction_metrics(records),
                "override_rate": self._override_rate(records),
                "abstention": self._abstention_metrics(records),
                "importance_calibration": self._importance_calibration(records)}

    def _gate_metrics(self, records: list[dict]) -> dict[str, Any]:
        tp = fp = fn = tn = 0
        for r in records:
            truth = bool(r["labels"].get("admitted"))
            pred = bool(r["gate_admitted"])
            if pred and truth:
                tp += 1
            elif pred and not truth:
                fp += 1
            elif not pred and truth:
                fn += 1
            else:
                tn += 1
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        return {"precision": precision, "recall": recall,
                "tp": tp, "fp": fp, "fn": fn, "tn": tn,
                "note": "a gate admitting everything has recall 1 but precision 0; "
                        "admitting nothing has precision 0 and recall 0 — both score badly"}

    def _extraction_metrics(self, records: list[dict]) -> dict[str, Any]:
        buckets = {name: {"precision": [], "recall": []}
                   for name in ("entity", "keyword", "sentence", "context")}
        for r in records:
            labels = r["labels"]
            ext = r["extraction"]
            preds = {
                "entity": (set(ext["entities"]), "entities"),
                "keyword": ({kw for kws in ext["keywords"].values() for kw in kws}, "keywords"),
                "sentence": (set(ext["matched_sentences"]), "sentences"),
                "context": (set(ext["context"]), "context"),
            }
            for name, (predicted, label_key) in preds.items():
                if label_key in labels:
                    m = _prf(predicted, set(labels[label_key]))
                    buckets[name]["precision"].append(m["precision"])
                    buckets[name]["recall"].append(m["recall"])
        return {name: {k: statistics.fmean(v) if v else 0.0 for k, v in bucket.items()}
                for name, bucket in buckets.items()}

    def _override_rate(self, records: list[dict]) -> dict[str, Any]:
        """An override means the LLM rejected a misleading hint AND landed on
        the human label; merely changing sentiment (or abstaining) proves nothing (§4)."""
        misleading = [r for r in records if r["labels"].get("misleading_hint")]
        overrides = 0
        for r in misleading:
            interp = r["combined"]
            hint = r["labels"].get("hint_sentiment")
            correct = r["labels"].get("sentiment")
            if (interp is not None and correct is not None
                    and _coerce_bool(interp.get("abstain")) is not True
                    and interp.get("sentiment") == correct
                    and interp.get("sentiment") != hint):
                overrides += 1
        return {"misleading_items": len(misleading), "overrides": overrides,
                "rate": overrides / len(misleading) if misleading else 0.0}

    def _abstention_metrics(self, records: list[dict]) -> dict[str, Any]:
        should = [r for r in records if r["labels"].get("abstain")]
        should_not = [r for r in records if not r["labels"].get("abstain")]
        correct_abstain = sum(1 for r in should
                              if r["combined"] is not None
                              and _coerce_bool(r["combined"].get("abstain")) is True)
        correct_act = sum(1 for r in should_not
                          if r["combined"] is not None
                          and _coerce_bool(r["combined"].get("abstain")) is not True)
        return {"abstain_when_should": correct_abstain / len(should) if should else 0.0,
                "act_when_should": correct_act / len(should_not) if should_not else 0.0}

    def _importance_calibration(self, records: list[dict]) -> dict[str, Any]:
        pairs = []
        for r in records:
            if r["combined"] is None or "importance" not in r["labels"]:
                continue
            pred = _num(r["combined"].get("importance"))
            truth = _num(r["labels"].get("importance"))
            if pred is None or truth is None:
                continue
            pairs.append((pred, truth))
        if not pairs:
            return {"n": 0, "mae": 0.0, "correlation": None}
        mae = statistics.fmean(abs(p - t) for p, t in pairs)
        corr = None
        if len(pairs) >= 2:
            ps = [p for p, _ in pairs]
            ts = [t for _, t in pairs]
            if statistics.pstdev(ps) > 0 and statistics.pstdev(ts) > 0:
                corr = statistics.correlation(ps, ts)
        return {"n": len(pairs), "mae": mae, "correlation": corr}


def render_report(report: dict[str, Any]) -> str:
    g = report["gate"]
    lines = [
        f"Two-stage evaluation — {report['n']} articles",
        f"Gate precision={g['precision']:.3f} recall={g['recall']:.3f} "
        f"(tp={g['tp']} fp={g['fp']} fn={g['fn']} tn={g['tn']})",
        f"Extraction entity={report['extraction']['entity']} "
        f"keyword={report['extraction']['keyword']} "
        f"sentence={report['extraction']['sentence']} "
        f"context={report['extraction']['context']}",
        f"LLM override of misleading hints: {report['override_rate']['rate']:.3f} "
        f"({report['override_rate']['overrides']}/{report['override_rate']['misleading_items']})",
        f"Abstention: {report['abstention']}",
        f"Importance calibration: {report['importance_calibration']}",
    ]
    failed = [r for r in report["records"] if r["failure_reasons"]]
    if failed:
        lines.append("Failure reasons:")
        lines.extend(f"  {r['id']}: {'; '.join(r['failure_reasons'])}" for r in failed)
    lines.append("Evaluation-only: no portfolio/proposal/execution side effects.")
    return "\n".join(lines)