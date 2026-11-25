"""Self-contained markdown report for one offline dream run.

The report is the human approval surface: it shows selection counts, the
reconstructed point-in-time packet for every reviewed decision, the aftermath
in a clearly separated retrospective block, validated proposals with their
audit IDs, the merge/dedupe result, and the data limitations. It is written
next to (never instead of) the append-only run record.
"""

from __future__ import annotations

from typing import Any

from .packet import ReviewCase, Selection
from .proposals import COUNTEREXAMPLE_MAX, Proposal

_SECTION = "─" * 72


def _cell(value: Any, limit: int = 160) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text.replace("|", "\\|")[:limit]


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return f"{value:.{digits}f}"
    return str(value)


def _skipped_text(skipped: dict[str, Any]) -> str:
    return ", ".join(f"{key}={value}" for key, value in skipped.items()) or "none"


def _status_line(run: dict[str, Any]) -> str:
    status = run.get("status")
    if status == "staged":
        base = run.get("base_version")
        base_text = f"v{base}" if base is not None else "no active memory"
        return (f"staged memory v{run.get('staged_version')} from {base_text} — "
                "report-only; staged notes are inert until explicitly approved")
    if status == "empty":
        return "no eligible terminal decisions at this cutoff — nothing reviewed"
    if status == "failed":
        if any("stage" in error for error in run.get("errors") or []):
            return "staging skipped or failed; this run staged nothing"
        return "reviewer failed; this run staged nothing"
    if status == "no_proposals":
        return "reviewer returned no reusable lessons; memory unchanged"
    if status == "conflicts":
        return "proposals conflicted with approved notes; memory unchanged"
    if status == "capped":
        return "proposals exceeded the note limit; memory unchanged"
    if status == "no_changes":
        return "proposals matched existing approved notes; memory unchanged"
    return str(status)


def _case_block(index: int, case: ReviewCase) -> list[str]:
    lines = [
        f"### {index}. {case.ticker} — decision `{case.decision_id}`",
        "",
        f"- decision_at: `{case.decided_at}` · action: `{case.action}` · "
        f"trigger: `{case.trigger_kind or 'unknown'}`",
        f"- terminal: `{case.terminal_state}` at `{case.terminal_at}`",
        f"- proposal: target weight {_num(case.target_weight, 4)} · confidence "
        f"{_num(case.confidence)} · horizon `{_cell(case.horizon, 60) or '—'}` · "
        f"reference price {_num(case.reference_price)}",
        f"- invalidation: {_cell(case.invalidation, 400) or '—'}",
        "",
        f"Thesis (as proposed): “{_cell(case.thesis, 1200)}”",
        "",
        f"Cited evidence IDs ({len(case.cited_ids)}): "
        f"{', '.join(f'`{i}`' for i in case.cited_ids) or 'none'}",
        "",
        f"Supplied evidence IDs ({len(case.supplied_ids)}): "
        f"{', '.join(f'`{i}`' for i in case.supplied_ids)}",
        "",
    ]
    if case.evidence:
        lines += [
            "| evidence | cited | admitted | published | source | title |",
            "|---|---|---|---|---|---|",
        ]
        for item in case.evidence:
            provenance = item.get("provenance") or {}
            shown = item.get("shown") or {}
            lines.append(
                f"| `{_cell(item.get('id'), 40)}` | "
                f"{'yes' if item.get('cited') else 'no'} | "
                f"{_cell(item.get('admitted_at'), 30)} | "
                f"{_cell(provenance.get('published_at'), 30)} | "
                f"{_cell(shown.get('source'))} | "
                f"{_cell(provenance.get('title') or shown.get('summary'), 120)} |")
        lines.append("")
        lines.append("Shown summaries (the interpretation text supplied to the "
                     "decision context):")
        lines.append("")
        for item in case.evidence:
            shown = item.get("shown") or {}
            lines.append(f"- `{_cell(item.get('id'), 40)}` "
                         f"[{_cell(shown.get('source'))}, {_cell(shown.get('as_of'), 30)}] "
                         f"{_cell(shown.get('summary'), 500)}")
        lines.append("")
    if case.packet_notes:
        lines += ["Packet notes:"] + [f"- {_cell(note, 300)}"
                                      for note in case.packet_notes] + [""]
    retro = case.retrospective
    lines += [
        "**Retrospective — written after the decision; not visible to the "
        "decision agents:**",
        f"- terminal state `{retro.get('terminal_state')}`: "
        f"{_cell(retro.get('terminal_reason'), 300) or 'no reason recorded'} "
        f"(closed `{retro.get('closed_at')}`)",
    ]
    orders = retro.get("orders") or []
    if orders:
        lines += ["",
                  "| order | side | quantity | state | filled | avg fill | last update |",
                  "|---|---|---|---|---|---|---|"]
        for order in orders:
            lines.append(
                f"| `{_cell(order.get('order_id'), 40)}` | "
                f"{_cell(order.get('side'))} | {_cell(order.get('quantity'))} | "
                f"{_cell(order.get('state'))} | {_cell(order.get('filled_qty'))} | "
                f"{_num(order.get('avg_fill_price'), 4)} | "
                f"{_cell(order.get('last_update'), 30)} |")
    else:
        lines.append("- no order was recorded for this decision")
    move = retro.get("price_move")
    if move:
        lines.append(
            f"- price move after the decision: {move.get('change_pct')}% over "
            f"{move.get('bars')} bars "
            f"(`{move.get('from_bar_end')}` → `{move.get('to_bar_end')}`)")
    else:
        lines.append("- no completed-bar price path available after the decision")
    lines += [
        f"- {_cell(retro.get('note'), 300)}",
        "",
        _SECTION,
        "",
    ]
    return lines


def _proposal_block(proposal: Proposal, status: str) -> list[str]:
    lines = [
        f"### `{proposal.key}` — {status}",
        "",
        f"Note: “{_cell(proposal.note, 400)}”",
        "",
        f"- tags: {', '.join(proposal.tags)} · baskets: "
        f"{', '.join(proposal.baskets) or 'all'}",
        f"- source decisions: {', '.join(f'`{i}`' for i in proposal.source_case_ids)}",
        f"- historical evidence: {', '.join(f'`{i}`' for i in proposal.evidence_ids)}",
        f"- supporting cases: {proposal.supporting_cases}",
        f"- observed error: {_cell(proposal.observed_error, 500)}",
        f"- counterexamples in batch: "
        f"{'; '.join(_cell(c, 160) for c in proposal.counterexamples) or 'none'}",
        f"- fingerprint: `{proposal.fingerprint}`",
        "",
    ]
    return lines


def render_report(*, run: dict[str, Any], selection: Selection, merge: dict[str, Any],
                  proposal_status: dict[str, str], observations: list[dict[str, Any]],
                  rejected: list[dict[str, Any]], errors: list[dict[str, Any]],
                  reviewer: dict[str, Any]) -> str:
    lines = [
        f"# Dream review — {run.get('created_at')}",
        "",
        f"- run: `{run.get('run_id')}`",
        f"- input cutoff: `{run.get('cutoff')}`",
        f"- status: {_status_line(run)}",
        f"- reviewer: role `{reviewer.get('role')}` · prompt "
        f"`{reviewer.get('prompt_version')}` · agent "
        f"`{reviewer.get('agent_id') or 'unset'}`"
        f"{' v' + str(reviewer.get('agent_version')) if reviewer.get('agent_version') else ''}",
        "- mode: report-only (no live injection in this bot)",
        "",
        "This pass only proposes general evidence-check reminders. It never "
        "changes theses, sizing, orders, policy, or any rule; proposals remain "
        "inert even after approval.",
        "",
        _SECTION,
        "",
        "## Selection",
        "",
        f"- decisions considered: {selection.report.get('decisions')}",
        f"- maturity floor: {selection.report.get('min_age_minutes')} minutes",
        f"- eligible terminal decisions: {selection.report.get('eligible')}",
        f"- included: {selection.report.get('included')}",
        f"- skipped: {_skipped_text(selection.report.get('skipped') or {})}",
        f"- included decision IDs: "
        f"{', '.join(f'`{i}`' for i in selection.report.get('included_case_ids') or []) or 'none'}",
        "",
        _SECTION,
        "",
        "## Reviewed decisions",
        "",
    ]
    if not selection.cases:
        lines += ["No cases were reviewed in this run.", "", _SECTION, ""]
    for index, case in enumerate(selection.cases, start=1):
        lines += _case_block(index, case)

    lines += ["## Proposals", ""]
    proposals = run.get("proposals") or []
    if not proposals:
        lines += ["No valid proposals. Zero proposals is a valid outcome.", ""]
    for item in proposals:
        proposal = Proposal(
            proposal_id=item["note_id"], key=item["key"], note=item["note"],
            tags=list(item["tags"]), baskets=list(item["baskets"]),
            source_case_ids=list(item["source_case_ids"]),
            evidence_ids=list(item["evidence_ids"]),
            observed_error=item["observed_error"],
            supporting_cases=int(item["supporting_cases"]),
            counterexamples=list(item["counterexamples"]),
            fingerprint=item["fingerprint"])
        lines += _proposal_block(proposal, proposal_status.get(
            item["note_id"], "not staged"))

    lines += [
        _SECTION,
        "",
        "## Merge and dedupe",
        "",
        f"- added: {', '.join(merge.get('added') or []) or 'none'}",
        f"- merged into existing note: {', '.join(merge.get('merged') or []) or 'none'}",
        f"- unchanged: {', '.join(merge.get('unchanged') or []) or 'none'}",
        f"- duplicates by text under another key: "
        f"{', '.join(merge.get('duplicates') or []) or 'none'}",
        f"- conflicts (not staged): {len(merge.get('conflicts') or [])}",
        f"- capped by note limit (not staged): "
        f"{', '.join(merge.get('capped') or []) or 'none'}",
    ]
    if merge.get("truncated_counterexamples"):
        lines.append(
            f"- truncated counterexamples (capped at {COUNTEREXAMPLE_MAX}): "
            f"{', '.join(merge.get('truncated_counterexamples') or [])}")
    lines += [""]
    for conflict in merge.get("conflicts") or []:
        lines += [
            f"- conflict `{conflict.get('key')}` — existing “{_cell(conflict.get('existing_note'), 240)}” "
            f"vs proposed “{_cell(conflict.get('proposed_note'), 240)}”",
        ]
    lines += [""]

    lines += ["## Observations (not memory notes)", ""]
    if observations:
        for observation in observations:
            lines += [f"- [{observation.get('reason')}] "
                      f"{_cell(observation.get('note'), 400)} "
                      f"({', '.join(observation.get('case_ids') or [])})"]
    else:
        lines.append("None.")
    lines += [""]

    lines += ["## Rejected reviewer output", ""]
    truncated = run.get("truncated") or {}
    if (rejected or errors or truncated.get("observations")
            or truncated.get("proposals")):
        for item in rejected:
            lines.append(f"- {_cell(item.get('reason'), 300)}")
        if truncated.get("observations") or truncated.get("proposals"):
            lines.append(
                "- truncated before validation (20-per-type batch cap): "
                f"{truncated.get('observations', 0)} observations, "
                f"{truncated.get('proposals', 0)} proposals")
        for item in errors:
            if "stage" in item:
                lines.append(f"- staging: {_cell(item.get('stage'), 300)}")
            elif "report" in item:
                lines.append(f"- report: {_cell(item.get('report'), 300)}")
            else:
                lines.append(f"- batch {item.get('batch')}: {_cell(item.get('error'), 300)}")
    else:
        lines.append("None.")
    lines += [
        "",
        _SECTION,
        "",
        "## Data limitations",
        "",
        "- Only decisions that reached a terminal state older than the maturity "
        "floor, carried a proposal with a thesis, and have a fully "
        "reconstructable supplied-evidence packet can be reviewed; all others "
        "are counted in the skip list above.",
        "- The agents saw the interpreted summaries shown here; raw source "
        "items are listed by ID only. Provenance text is reviewer-only and may "
        "include admission-time gaps; it is not proof of what the agent saw.",
        "- Retrospectives use the terminal transition, recorded order states and "
        "completed-bar closes; they are not per-decision trade P&L.",
        "- Staged notes are inert: no code path in this bot injects them into "
        "any live prompt, approved or not.",
        "",
    ]
    return "\n".join(lines)
