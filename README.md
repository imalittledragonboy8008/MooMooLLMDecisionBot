# moomoo-bot

LLM paper trading bot for US equities via the MooMoo OpenAPI MCP connector — **paper only**.
Implements PRD v1.1 (`../Project_PRD_MooMoo.md`) per `../implementation-plan.md`.

Deterministic application plumbing + guardrails; Qoder Cloud Agents do the
research and judgment. Python 3.12, asyncio single process, SQLite evidence store.

Built for the **Moomoo x Qoder AI Paper Trading Agent Challenge**: $100k virtual
funds, 200 executed orders/day, 100 positions, ≤40% single-stock exposure,
US stocks/ETFs only (no sub-$1 stocks, no companies below $500m). These ceilings
are enforced in code on every entry and never block an exit — see
[docs/competition-rules.md](docs/competition-rules.md).

## Status — Phase 1 (S1, S2, S3)

| Story | Deliverable | State |
| --- | --- | --- |
| S1 | Broker wrapper (`broker/`), 9-gate probe (`scripts/probe_gates.py`), findings (`docs/gate-findings.md`) | Wrapper + probe done; **live gates pending** — the moomoo MCP connector must be authorized in Qoder |
| S2 | Plain config + hot reload + hash/snapshot, secrets separation, clock/calendar/trading-day semantics | Done, tested |
| S3 | Append-only bitemporal SQLite store, frozen schemas, retrieval contract, decision log, citation validator | Done, tested |

## Setup

```bash
uv sync                     # Python 3.12 + deps
cp config/secrets.example.yaml config/secrets.yaml   # fill in; gitignored
uv run pytest               # test suite
```

No local gateway is needed: the broker talks to the moomoo MCP server through
Qoder's MCP proxy, authenticated with `qoder_cloud.api_key` from
`config/secrets.yaml`. The moomoo connector also needs a one-time OAuth consent;
approve it in Qoder (or open the authorization URL the probe prints).

## Live gate verification (S1)

Authorize the moomoo connector in Qoder, then:

```bash
uv run python scripts/probe_gates.py
```

The probe runs all 9 §17.2 gates against the pinned paper account, cleans up its
probe orders, and rewrites `docs/gate-findings.md` + `.json`. Until it passes,
every gate's fallback decision in that doc applies (notably: if client-order-ID
duplicate rejection fails, §10.1 intent-ledger reconciliation is mandatory in S11).

## Layout

```
config/config.yaml        all PRD keys incl. v1.1; edit anytime, effective next cycle
config/secrets.yaml       credentials — never in agent context or config snapshots
src/moomoo_bot/
  clock.py                UTC storage / ET session logic (frozen interface, §15)
  config.py               hot reload, hash + effective snapshot, secrets separation
  calendar.py             broker + local fallback calendar, conservative-closed,
                          daily-loss window from prior session close
  store/                  append-only bitemporal evidence store (§3)
    schemas.py            FROZEN persisted schemas + state names + provenance_key
    store.py              envelope, supersedes, point-in-time queries
    retrieval.py          search/get/for_thesis/similar (shingle default, Laya plugs in)
    decision_log.py       transitions, materialized state, config snapshot
    citations.py          exists / not-superseded / ticker-or-macro / before-start
  broker/                 reusable client wrapper (§17.1)
    session.py            rate limits, supervised reconnect, fail-closed reads
    mcp.py                MCP JSON-RPC client (Qoder proxy, auth/consent errors)
    moomoo_mcp.py         moomoo MCP transport (sim_trade_* only, pinned account)
    fake.py               in-memory broker for tests + failure injection
  competition.py        challenge guardrails: order budget, position cap, 40%
                          ceiling, universe eligibility, simulator cost reserve
scripts/probe_gates.py    §17.2 verification gates
docs/competition-rules.md challenge rules, where each is enforced, interpretations
tests/                    broker wrapper, DST week, half-day, holiday, overnight gap,
                          store invariants, competition guardrails, and the probe
                          against the fake broker
```

## Frozen interfaces (rename = data migration)

- Record envelope + ID semantics (`recorded_at`/`effective_at`, `supersedes`)
- Decision/order state names (`store/schemas.py`)
- Time semantics (`clock.py`, `calendar.py`)
- `provenance_key` = `<scope>:<risk_type>:<origin>`