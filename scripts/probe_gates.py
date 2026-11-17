"""S1 verification probe — runs the 9 PRD §17.2 gates against the live paper
environment and writes docs/gate-findings.md (+ JSON).

Runs against the moomoo OpenAPI MCP connector (Qoder MCP proxy); no OpenD
daemon or local socket is involved. Paper only: every call is scoped to
broker.paper_acc_id / broker.market_id and uses the sim_trade_* tools.

Usage:
    uv run python scripts/probe_gates.py [--acc-id 5829978] [--market-id 100]

If the MCP endpoint is unreachable or the operator has not yet approved the
moomoo OAuth consent, every gate is recorded as `pending` with its fallback
decision, so the findings doc is still produced and the build knows what is
unverified.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moomoo_bot.broker import (  # noqa: E402
    BrokerError,
    BrokerSession,
    MCPAuthRequired,
    NotConnectedError,
    OrderRequest,
    build_transport,
)
from moomoo_bot.calendar import MarketCalendar  # noqa: E402
from moomoo_bot.clock import now_et, now_utc, to_utc_iso  # noqa: E402
from moomoo_bot.config import ConfigManager, Secrets  # noqa: E402
from moomoo_bot.store.schemas import derive_client_order_id  # noqa: E402

DOCS = Path(__file__).resolve().parents[1] / "docs"


@dataclass
class GateResult:
    gate: int
    name: str
    status: str          # pass | fail | pending
    detail: str
    affected_sections: str
    fallback: str


FALLBACKS = {
    1: "No paper reachability ⇒ S1 cannot complete; do not build execution against assumptions. "
       "Transient MCP transport faults are bounded by BrokerSession's supervised reconnect; "
       "an unapproved moomoo OAuth consent is a stop condition, not a gateway fault.",
    2: "Client IDs not persisted/echoed or duplicates not rejected ⇒ §10.1 intent-ledger "
       "reconciliation becomes MANDATORY in S11: match (ticker, side, qty, price, time window) "
       "+ operator confirmation before resubmitting anything ambiguous.",
    3: "No fractional shares ⇒ round target-weight sizing to whole shares in S10; "
       "min_trade_notional prevents dust orders.",
    4: "No fee reporting ⇒ §16.1 control arm uses an explicit configured fee model; "
       "results stated as gross of fees (upper bound on edge).",
    5: "Delayed quotes ⇒ state_stale_seconds must exceed the delay or every order blocks; "
       "re-tune staleness gate in S4/S10 against measured latency. MCP quote timestamps are "
       "exchange epoch milliseconds (data_time) normalized to UTC, so no timezone assumption "
       "is needed; entitlement tier is reported as observed latency only.",
    6: "No extended-hours support ⇒ allow_extended_hours stays false; outside-session exits "
       "queue as market-on-open (§9.4, §10.4).",
    7: "No cancel ⇒ order expiry (§10.2) cannot cancel; switch partial_fill_policy to "
       "leave-tracked-with-expiry and rely on DAY TIF; re-verify S11 design. Modify is optional: "
       "§10.2 only needs cancel, so modify-unsupported with working cancel still passes.",
    8: "Observed rate limits ⇒ update broker.rate_limits config; wrapper already throttles.",
    9: "Unreliable market-state endpoint ⇒ local calendar table is authoritative; broker "
       "mismatches logged, conservative closed wins (§15). The endpoint reports the CURRENT "
       "state only, so it is queried for today in ET; the local table owns every other date.",
}

NAMES = {
    1: "Paper (SIMULATE) reachable; quote type (real-time/delayed/synthetic)",
    2: "Client order IDs persisted + echoed; duplicate submission rejected/detectable",
    3: "Fractional share support in paper",
    4: "Fee reporting in paper trades",
    5: "Quote latency and entitlement tier",
    6: "Extended-hours order support",
    7: "Order modify/cancel APIs",
    8: "Rate limits on order and quote calls",
    9: "Market-state / calendar endpoint reliability",
}

SECTIONS = {
    1: "§17.2, §10.1", 2: "§10.1", 3: "§8.1", 4: "§16.1", 5: "§5.1, §9.1",
    6: "§15, §9.4", 7: "§10.2", 8: "§17.1", 9: "§15",
}


def _cancel_probe(client, po: dict) -> bool:
    """Try client-id cancel, then broker-id cancel (echo-independent). True if one worked."""
    for fn, arg in ((client.cancel_order, po["client_id"]),
                    (client.cancel_order_by_broker_id, po["broker_id"])):
        try:
            fn(arg)
            return True
        except Exception:
            continue
    return False


def _cleanup(transport, probe_orders: list[dict], bought: dict[str, float],
             probe_id: str, notes: list[str]) -> None:
    """Best-effort, always run (finally). Cancel by broker id — precise even when
    the client-id echo failed or duplicates share a client id — and flatten probe
    buys with a unique client id per ticker. Anything left open is recorded."""
    seen: set[str] = set()
    for po in probe_orders:
        bid = po["broker_id"]
        if not bid or bid in seen:
            continue
        seen.add(bid)
        try:
            transport.cancel_order_by_broker_id(bid)
            continue
        except Exception:
            pass
        try:
            still_open = any(o.broker_order_id == bid for o in transport.get_open_orders())
        except Exception:
            still_open = True  # cannot verify ⇒ assume open conservatively
        if still_open:
            notes.append(f"probe order client_id={po['client_id']} broker_id={bid} "
                         f"left open (cancel failed)")
            continue
        # Cancel failed and not open: it may have filled between the status check
        # and the cancel attempt. Flatten the filled qty instead of leaking a
        # paper position; only a truly unresolvable order gets a note.
        try:
            st = transport.get_order_status(po["client_id"])
        except Exception:
            st = None
        if st is not None and st.state in ("filled", "partially_filled") and st.filled_qty > 0:
            bought[po["ticker"]] = bought.get(po["ticker"], 0.0) + st.filled_qty
        elif st is None or st.state not in ("cancelled", "rejected", "expired"):
            notes.append(f"probe order client_id={po['client_id']} broker_id={bid} "
                         f"unresolved (cancel failed, status={getattr(st, 'state', None)})")
    for ticker, qty in bought.items():
        sell_cid = derive_client_order_id(f"{probe_id}-flatten-{ticker}", 1)
        try:
            transport.submit_order(OrderRequest(ticker, "sell", qty, "market", sell_cid))
        except Exception as exc:
            notes.append(f"flatten {ticker} {qty} failed: {exc}")


def run_gates(session: BrokerSession) -> tuple[list[GateResult], list[str]]:
    results: list[GateResult] = []
    cleanup_notes: list[str] = []
    probe_id = f"probe-{int(time.time())}"
    probe_orders: list[dict] = []   # {client_id, broker_id, ticker} for every probe order
    bought: dict[str, float] = {}
    transport = session._t          # burst/cleanup hit the broker, not the wrapper

    def add(gate: int, status: str, detail: str) -> None:
        results.append(GateResult(gate, NAMES[gate], status, detail, SECTIONS[gate], FALLBACKS[gate]))

    def cid(attempt: int) -> str:
        return derive_client_order_id(probe_id, attempt)

    def track(st, client_id: str, ticker: str) -> None:
        probe_orders.append({"client_id": client_id, "broker_id": st.broker_order_id,
                             "ticker": ticker})

    try:
        # Gate 1 — reachability + quote type
        try:
            t0 = time.monotonic()
            q = session.get_quote("NVDA")
            latency_ms = (time.monotonic() - t0) * 1000
            age = (now_utc() - q.timestamp).total_seconds()
            kind = "real-time" if age < 10 else ("delayed" if age < 1200 else "stale/synthetic")
            add(1, "pass", f"SIMULATE reachable; NVDA last={q.price} roundtrip={latency_ms:.0f}ms "
                           f"quote_age={age:.0f}s ⇒ {kind}")
        except BrokerError as exc:
            add(1, "fail", f"{exc}")
            return results, cleanup_notes  # nothing else can run; finally still cleans up

        # Gate 2 — client order ID echo + duplicate rejection
        try:
            q = session.get_quote("NVDA")
            far_limit = round(q.price * 0.5, 2)  # non-marketable: rests open
            req = OrderRequest("NVDA", "buy", 1, "marketable_limit", cid(1), limit_price=far_limit)
            st = session.submit_order(req)
            track(st, cid(1), "NVDA")
            echoed = st.client_order_id == cid(1)
            status = session.get_order_status(cid(1))
            echoed = echoed and status.client_order_id == cid(1)
            dup_rejected = False
            try:
                st_dup = session.submit_order(req)
                track(st_dup, cid(1), "NVDA")  # gate-2 fail: duplicate accepted; track its broker id
            except BrokerError:
                dup_rejected = True
            ok = echoed and dup_rejected
            add(2, "pass" if ok else "fail",
                f"id_echoed={echoed} duplicate_rejected={dup_rejected}")
        except BrokerError as exc:
            add(2, "fail", f"{exc}")

        # Gate 3 — fractional shares (count bought only on a confirmed fill)
        try:
            req = OrderRequest("NVDA", "buy", 0.5, "market", cid(2))
            st = session.submit_order(req)
            if st.state == "rejected":
                add(3, "fail", "0.5-share market order rejected")
            else:
                state = st.state
                try:
                    time.sleep(2)
                    state = session.get_order_status(cid(2)).state
                except BrokerError:
                    pass  # echo broken; rely on the submit response
                if state == "filled":
                    bought["NVDA"] = bought.get("NVDA", 0.0) + 0.5
                    add(3, "pass", "0.5-share order filled ⇒ fractional supported")
                elif state in ("rejected", "cancelled", "expired"):
                    add(3, "fail", f"0.5-share order ended {state} without fill")
                else:
                    track(st, cid(2), "NVDA")  # resting fractional ⇒ cancel, do not oversell
                    add(3, "pass", f"0.5-share order accepted (state={state}); "
                                   f"fractional supported, resting tracked for cancel")
        except BrokerError as exc:
            add(3, "fail", f"0.5-share order error: {exc}")

        # Gate 4 — fee reporting (only judge fees on a confirmed fill)
        try:
            req = OrderRequest("NVDA", "buy", 1, "market", cid(3))
            st_sub = session.submit_order(req)
            time.sleep(2)
            try:
                st = session.get_order_status(cid(3))
            except BrokerError:
                st = st_sub
            if st.state == "filled":
                bought["NVDA"] = bought.get("NVDA", 0.0) + 1
                if st.fees is None:
                    add(4, "fail", f"no fee field reported (state={st.state})")
                else:
                    note = " (zero fees — flatter small trades, §16.1 limitation)" if st.fees == 0 else ""
                    add(4, "pass", f"fees={st.fees}{note}")
            else:
                # No fill in the probe window: cancel and fail honestly rather than
                # draw a false fee conclusion from an unfilled order.
                if not _cancel_probe(session, {"client_id": cid(3),
                                               "broker_id": st_sub.broker_order_id}):
                    track(st_sub, cid(3), "NVDA")
                add(4, "fail", "no fill during probe window (outside session?)")
        except BrokerError as exc:
            add(4, "fail", f"{exc}")

        # Gate 5 — quote latency / entitlements
        try:
            q = session.get_quote("NVDA")
            age = (now_utc() - q.timestamp).total_seconds()
            status = "pass" if age < 60 else "fail"
            add(5, status, f"quote age {age:.0f}s; MCP data_time is exchange epoch ms "
                           f"normalized to UTC; entitlement tier is reported as observed "
                           f"latency only")
        except BrokerError as exc:
            add(5, "fail", f"{exc}")

        # Gate 6 — extended hours
        try:
            q = session.get_quote("NVDA")
            req = OrderRequest("NVDA", "buy", 1, "marketable_limit", cid(4),
                               limit_price=round(q.price * 0.5, 2), extended_hours=True)
            st = session.submit_order(req)
            track(st, cid(4), "NVDA")
            add(6, "pass", f"extended-hours flag accepted (state={st.state}); verify fill "
                           f"behavior outside session before enabling allow_extended_hours")
        except BrokerError as exc:
            add(6, "fail", f"extended-hours order error: {exc}")

        # Gate 7 — modify and cancel tested SEPARATELY (§10.2 only needs cancel)
        try:
            target = probe_orders[0] if probe_orders else None
            if target is None:
                add(7, "fail", "no resting probe order to modify/cancel")
            else:
                q = session.get_quote("NVDA")
                modify_ok, modify_note = True, ""
                try:
                    session.modify_order(target["client_id"], limit_price=round(q.price * 0.45, 2))
                except BrokerError as exc:
                    modify_ok, modify_note = False, f"modify unsupported/failed ({exc})"
                st = None
                try:
                    st = session.cancel_order_by_broker_id(target["broker_id"])
                except BrokerError:
                    st = None
                cancel_ok = st is not None and st.state == "cancelled"
                if cancel_ok:
                    probe_orders.remove(target)
                if not cancel_ok:
                    add(7, "fail", f"cancel failed (state={getattr(st, 'state', None)}); {modify_note}")
                elif not modify_ok:
                    add(7, "pass", f"cancel ok; {modify_note} — §10.2 only needs cancel")
                else:
                    add(7, "pass", "modify ok; cancel ok")
        except BrokerError as exc:
            add(7, "fail", f"{exc}")

        # Gate 8 — rate limits: burst the TRANSPORT directly (bypass the session's
        # own limiter) so we measure the broker, not the wrapper. Fail on any error.
        try:
            order_errors = 0
            t0 = time.monotonic()
            for _ in range(15):
                try:
                    transport.get_open_orders()
                except BrokerError:
                    order_errors += 1
            order_elapsed = max(time.monotonic() - t0, 1e-9)
            quote_errors = 0
            t0 = time.monotonic()
            for _ in range(10):
                try:
                    transport.get_quote("NVDA")
                except BrokerError:
                    quote_errors += 1
            quote_elapsed = max(time.monotonic() - t0, 1e-9)
            errors = order_errors + quote_errors
            add(8, "fail" if errors else "pass",
                f"15 order queries in {order_elapsed:.1f}s ({15 / order_elapsed:.1f}/s, "
                f"{order_errors} err); 10 quote calls in {quote_elapsed:.1f}s "
                f"({10 / quote_elapsed:.1f}/s, {quote_errors} err); "
                f"set broker.rate_limits at or below observed throughput")
        except BrokerError as exc:
            add(8, "fail", f"{exc}")

        # Gate 9 — market state endpoint (today in ET, not host date)
        try:
            today = now_et().date()
            broker_info = session.get_market_state(today)
            local = MarketCalendar().local_session(today)
            if broker_info is None:
                add(9, "fail", "endpoint returned no usable state")
            else:
                agree = broker_info.is_open == local.is_open
                add(9, "pass" if agree else "fail",
                    f"broker open={broker_info.is_open} local open={local.is_open} agree={agree}")
        except BrokerError as exc:
            add(9, "fail", f"{exc}")
    finally:
        _cleanup(transport, probe_orders, bought, probe_id, cleanup_notes)
    return results, cleanup_notes


def pending_results(reason: str) -> list[GateResult]:
    return [GateResult(g, NAMES[g], "pending", reason, SECTIONS[g], FALLBACKS[g])
            for g in range(1, 10)]


def write_findings(results: list[GateResult], cleanup_notes: list[str] | None = None) -> None:
    DOCS.mkdir(exist_ok=True)
    (DOCS / "gate-findings.json").write_text(
        json.dumps([asdict(r) for r in results], indent=2), encoding="utf-8")
    lines = [
        "# S1 gate findings — PRD §17.2 verification",
        "",
        f"Generated: {to_utc_iso(now_utc())}",
        "",
        "| Gate | Status | Finding | Affected PRD |",
        "| --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(f"| {r.gate}. {r.name} | **{r.status}** | {r.detail} | {r.affected_sections} |")
    lines += ["", "## Fallback decisions (apply on fail/pending)", ""]
    for r in results:
        lines.append(f"- **Gate {r.gate}** ({r.status}): {r.fallback}")
    lines += ["", "## Cleanup", ""]
    if cleanup_notes:
        lines.append("The following probe orders/positions may be left open in the paper account:")
        lines += [f"- {n}" for n in cleanup_notes]
    else:
        lines.append("All probe orders cancelled and probe buys flattened; nothing left open. "
                     "(Pending run: no orders were placed.)")
    lines += [
        "",
        "## Smoke test",
        "",
        "Wrapper place+cancel of a 1-share paper order: verified against FakeBroker in",
        "`tests/test_broker.py` (same BrokerSession code path). Live smoke runs as part",
        "of gates 2/7 above when the moomoo MCP connector is authorized.",
        "",
    ]
    (DOCS / "gate-findings.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    cfg = ConfigManager().current()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--acc-id", default=str(cfg.get("broker.paper_acc_id", "")),
                    help="pinned paper account (default: broker.paper_acc_id)")
    ap.add_argument("--market-id", type=int, default=cfg.get("broker.market_id", 100))
    args = ap.parse_args()

    try:
        transport = build_transport(cfg, Secrets())
    except BrokerError as exc:
        print(f"REFUSING TO PROBE — {exc}")
        return 3
    if args.acc_id:
        transport.acc_id = str(args.acc_id)
    transport.market_id = args.market_id
    session = BrokerSession(transport)
    try:
        session.connect()
    except MCPAuthRequired as exc:
        print(f"moomoo MCP authorization required: {exc.url or exc}")
        results = pending_results(
            f"moomoo OAuth consent pending ({exc}). Approve the connector in Qoder "
            "or open the authorization URL, then re-run this probe.")
        write_findings(results)
        print(f"Wrote {DOCS / 'gate-findings.md'} with all gates pending.")
        return 2
    except NotConnectedError as exc:
        print(f"moomoo MCP endpoint unreachable: {exc}")
        results = pending_results(
            f"moomoo MCP endpoint unreachable ({exc}). Re-run this probe when the "
            "Qoder MCP connector is reachable.")
        write_findings(results)
        print(f"Wrote {DOCS / 'gate-findings.md'} with all gates pending.")
        return 2
    except BrokerError as exc:
        # A pin refusal (unset/unknown/market mismatch) is a stop condition,
        # not a transient endpoint fault: recording it as `pending` would tell
        # the build to proceed on gates it never verified.
        print(f"REFUSING TO PROBE — {exc}")
        return 3
    try:
        results, cleanup_notes = run_gates(session)
    finally:
        session.close()
    write_findings(results, cleanup_notes)
    for r in results:
        print(f"gate {r.gate}: {r.status:7s} {r.detail}")
    for n in cleanup_notes:
        print(f"cleanup: {n}")
    return 0 if all(r.status == "pass" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())