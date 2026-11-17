"""Citation validator (§3): cited IDs must (a) exist, (b) not be superseded,
(c) reference the proposal's ticker or a ticker-correlated macro item,
(d) have been recorded before the decision started.

"Valid ID" is not "relevant evidence" — this validator only claims the former.
"""

from __future__ import annotations

from datetime import datetime

from ..clock import to_utc
from .store import EvidenceStore


def validate_citations(
    store: EvidenceStore,
    cited_ids: list[str],
    ticker: str,
    decision_started_at: datetime,
    correlated_macro_tickers: set[str] | None = None,
) -> list[str]:
    """Returns a list of violation reasons; empty list means citations valid."""
    violations: list[str] = []
    started = to_utc(decision_started_at)
    for rid in cited_ids:
        rec = store.get(rid)
        if rec is None:
            violations.append(f"{rid}: does not exist")
            continue
        if store.is_superseded(rid):
            violations.append(f"{rid}: superseded")
        if rec.recorded_at >= started:
            violations.append(f"{rid}: recorded at/after decision start")
        if not _ticker_matches(rec.payload, ticker, correlated_macro_tickers):
            violations.append(f"{rid}: references neither {ticker} nor correlated macro")
    return violations


def _ticker_matches(payload: dict, ticker: str, correlated: set[str] | None) -> bool:
    if payload.get("ticker") == ticker:
        return True
    tickers = payload.get("tickers")
    if isinstance(tickers, list) and ticker in tickers:
        return True
    if payload.get("category") == "macro" or payload.get("event_type") in (
            "macro", "macro_print", "macro print"):
        # Broad macro (no ticker list) affects the whole universe; a macro item
        # with an explicit ticker list must include the ticker or an explicitly
        # configured correlated ticker.
        if not tickers:
            return True
        if correlated and (set(tickers) & correlated):
            return True
    return False