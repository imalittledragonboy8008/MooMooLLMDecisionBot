"""Offline end-to-end demo — the real pipeline, no account and no credentials.

`BarReplay` drives the production steps over a synthetic path: eligibility,
scoring, ranking, entry confirmation, deterministic sizing, every competition
cap, validation and pessimistic fills. Only the LLM is replaced, by a scripted
agent that approves each ranked candidate, so the run is deterministic, fast and
spends no tokens.

This proves the package runs end to end without a Moomoo paper account or a
Qoder key. It is NOT a backtest: one synthetic path with scripted agents shows
mechanics, not model judgment or edge.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from .config import DEFAULT_CONFIG_PATH, ConfigManager, ConfigSnapshot
from .replay import BarReplay, synthetic_bars


class ScriptedDemoTransport:
    """Agent stand-in: buy every ranked candidate at 50% (sizing anchors it)."""

    def _proposal(self, context: dict[str, Any], ids: list[str]) -> dict[str, Any]:
        quote = context.get("quote") or {}
        return {"action": "buy", "ticker": context.get("ticker", ""),
                "target_weight": 0.5, "thesis": "scripted demo thesis",
                "thesis_evidence_ids": list(ids),
                "invalidation": "scripted invalidation", "horizon": "days",
                "confidence": 0.7, "cited_evidence_ids": list(ids),
                "reference_price": float(quote.get("price") or 100.0)}

    def dispatch(self, role: str, task: str, context: dict[str, Any],
                 timeout: float) -> tuple[dict[str, Any], int]:
        ticker = str(context.get("ticker", ""))
        if task in ("propose", "revise"):
            ids = [e["id"] for e in (context.get("evidence") or []) if "id" in e][:3]
            return self._proposal(context, ids), 0
        if task == "repair":
            return self._proposal(context, context.get("available_evidence_ids") or []), 0
        if task == "critique":
            return {"summary": "scripted critic", "failure_modes": [],
                    "contradictory_evidence": [], "missing_assumptions": [],
                    "evidence_gaps": [], "missing_evidence_queries": [],
                    "severity": 0.0, "recommend_revision": False, "evidence_ids": []}, 0
        if task == "assess_threshold":
            return {"ticker": "portfolio", "investigate": False, "risk_level": 0.0,
                    "reason": "scripted assessment", "trigger_type": "drawdown",
                    "evidence_ids": [], "abstain": False, "abstain_reason": None}, 0
        if role == "fundamental_analyst":
            return {"ticker": ticker, "summary": "scripted",
                    "financial_health": {"assessment": "ok", "evidence_ids": []},
                    "positive_factors": [], "negative_factors": [], "confidence": 0.5}, 0
        if role == "news_macro_analyst":
            return {"ticker": ticker, "summary": "scripted", "material_events": [],
                    "macro_backdrop": "", "confidence": 0.5}, 0
        return {"ticker": ticker, "trend": "sideways", "vwap_read": "",
                "momentum_read": "", "evidence_ids": [], "confidence": 0.5}, 0


def render_demo(report: dict[str, Any]) -> str:
    kinds = ", ".join(f"{k}={v}" for k, v in sorted(report["decision_kinds"].items())) or "none"
    lines = [
        "moomoo-bot offline demo - synthetic bars, scripted agents, no broker or credentials",
        "",
        f"sessions : {report['days']} ({report['start']} .. {report['end']})"
        f"   {report['bars']} bars in {report['elapsed_seconds']}s",
        f"universe : {', '.join(report['tickers'])}",
        f"decisions: {report['decisions']} ({kinds})",
        f"orders   : {report['orders']}   fills: {report['fills']}",
        f"equity   : ${report['final_equity']:,.2f} "
        f"({report['return_pct']:+.2%}) from ${report['capital']:,.0f}",
    ]
    if report.get("vs_control"):
        lines.append(f"vs control: {report['vs_control']['statement']}")
    for f in report.get("fill_detail", [])[:10]:
        lines.append(f"  {f['side']:<4} {f['ticker']:<5} {f['quantity']:g} "
                     f"@ {f['price']:.2f}  {f['at']}")
    lines += [
        "",
        "scripted agents demonstrate the pipeline, not model judgment; one synthetic",
        "path is an upper bound on edge, not an estimate. Nothing was written to disk.",
        f"config {report['config_hash'][:12]} | fill model {report['fill_model']}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(
        prog="moomoo-bot-demo",
        description="Offline end-to-end demo: no Moomoo account, API key or network")
    parser.add_argument("--days", type=int, default=3, help="synthetic sessions (default 3)")
    parser.add_argument("--capital", type=float, default=100_000.0,
                        help="starting equity (default 100000)")
    parser.add_argument("--json", action="store_true", help="print the raw report")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be >= 1")

    values = ConfigManager(DEFAULT_CONFIG_PATH).current().values
    # the replay store is in-memory; a weekly digest file has no meaning in a demo
    values.setdefault("measurement", {})["digest_weekday"] = 0
    config = ConfigSnapshot(values)

    started = time.time()
    replay = BarReplay(synthetic_bars(args.days), config=config,
                       transport=ScriptedDemoTransport(), capital=args.capital)
    try:
        report = replay.run()
    finally:
        replay.close()
    report["elapsed_seconds"] = round(time.time() - started, 1)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        # table cells may carry typographic dashes; a cp1252 console must not crash
        print(render_demo(report).encode("ascii", "replace").decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
