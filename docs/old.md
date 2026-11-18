# Project PRD — LLM Paper Trading Bot (US Equities · MooMoo)

## Project brief

A simple automated paper-trading program for US equities. LLM agents running on **Qoder Cloud Agents** do the research and investment judgment. A thin deterministic application collects data, dispatches agents, validates proposals, enforces basic risk limits, places orders in a **MooMoo paper trading account**, and logs everything.

The application is a skeleton: agents do the work — research, analysis, and decisions. Application code owns only the plumbing and the guardrails. No routine human intervention is needed for individual trading decisions.

Everything is built to be easy to change: plain configuration files, simple schemas, no frozen contracts, no approval ceremonies. Wherever deterministic logic is efficient and reliable, use it; judgment belongs to the LLM.

Only trading results are shared publicly. Raw feed data, agent research, and internal analysis stay private.

### Edge thesis

> An LLM can combine financial and market evidence into investment decisions that outperform simpler approaches under comparable risk constraints.

This is a hypothesis to test. The system logs the LLM's evidence-backed thesis for every decision so results can be reviewed against simpler approaches (e.g., buy-and-hold of the same universe or an index benchmark).

## Trading scope

| Setting | Value |
| --- | --- |
| Market | US equities |
| Execution | MooMoo paper trading account via MooMoo OpenAPI (OpenD gateway). Paper only — no real money, no other venues. |
| Universe | Configurable tickers; default NVDA, AMD, GOOGL, MU, TSLA. Add or remove tickers in config at any time. |
| Capital | Paper account balance (default $10,000 simulated). MooMoo's paper account owns cash, positions, and fills. |
| Direction | Long-only |
| Decision frequency | Event-driven: relevant directional findings from the interpretation workflow, portfolio threshold moves, plus scheduled position reviews |
| Holding period | The agent's choice per position; no mandated holding clock |
| Market hours | The program reads US market state (open, closed, holidays, half-days) from MooMoo. Research runs any time; order placement follows market state. |

All values live in plain config and can be edited at any time. Changes take effect on the next decision cycle.

## Pipeline

```mermaid
flowchart TD
    F["Feeds: quotes, filings, earnings, news, macro, X, Reddit"] --> S["Evidence store (append-only, traceable)"]
    S --> L["Stage 1: Laya extraction"]
    L --> I["Stage 2: LLM interpretation"]
    I -->|linked to source item| S
    M["MooMoo: market and portfolio state"] --> FE["Feature engine (deterministic)"]
    M --> PR["Portfolio and risk engine (deterministic)"]
    FE -->|feature snapshots| S
    S --> TR["Decision triggers (deterministic)"]
    TR -->|relevant directional finding| ORC["Orchestrator"]
    PR -->|portfolio threshold move| PM["Portfolio manager agent"]
    PM -->|investigation needed| ORC
    ORC --> RD["Research and decision agents"]
    S --> RD
    RD --> CR["Critic and targeted evidence retrieval"]
    CR -->|one revision| RD
    RD --> V["Proposal validation and risk checks"]
    PR --> V
    V -->|approved| EX["Order placement via MooMoo paper API"]
    V -->|rejected or abstain| LOG["Decision log"]
    EX --> LOG
    LOG --> N["Telegram notifications"]
```

## Components

### 1. Data feeds

Deterministic ingestion connectors collect and timestamp:

- price and volume (MooMoo quotes);
- company filings;
- earnings releases;
- news;
- macroeconomic data;
- social posts from **X** and **Reddit** mentioning configured tickers.

Each item records its timestamp, source, affected ticker(s), raw content, and normalized content. Repeated items are deduplicated. Items land in the evidence store (§3), which agents and the analysis workflow read from.

X and Reddit are configurable, optional inputs. **API details for these feeds are not necessary to run the program** — endpoints, credentials, and rate limits are implementation concerns; the program runs with whichever feeds are enabled, and missing social data never blocks trading.

### 2. Two-stage article analysis

**Stage 1 — Laya extracts evidence.** Laya is a small local keyword/evidence extractor. Given a source article, it identifies:

- the title;
- relevant entities;
- keywords;
- topic signals;
- matched sentences;
- nearby context.

Its keyword matches are retrieval hints, not sentiment decisions. Laya makes no sentiment, relevance, or trading decisions.

**Stage 2 — the LLM interprets the evidence.** The LLM receives the full bounded article together with Laya's extracted keywords and context. It checks the surrounding language, handles negation and mixed signals, and may agree with, correct, or reject Laya's hints. It returns a structured interpretation covering:

- relevance to the instrument;
- sentiment toward the instrument;
- category (e.g., earnings, guidance, product, macro, commentary, other);
- thesis impact (supports, contradicts, or no effect on an active thesis, if any);
- supporting evidence (sentences or spans);
- uncertainty;
- whether it should abstain.

Laya's extraction and the LLM's interpretation are appended to the evidence store (§3), linked to the source item. Social posts from X and Reddit go through the same two-stage workflow.

### 3. Evidence store and traceability

A single append-only store that receives:

- raw feed items (§1);
- Laya extractions and LLM interpretations (§2);
- feature snapshots from the deterministic feature engine (§5).

Every record has an ID and explicit links: interpretation → extraction → source item; feature snapshot → timestamp and inputs. Agents read evidence from this store, and proposals cite evidence IDs — so any decision can be traced back through the interpretation to the original article or data point. Nothing overwrites history; corrections append new linked records.

### 4. Evaluation harness (evaluation-only)

A small harness evaluates the two-stage workflow against a small human-labeled article set. It evaluates both stages separately and together, and measures whether:

- Laya extracts the correct keywords, entities, sentences, and context;
- the LLM correctly interprets the article using both the source and Laya's hints;
- the LLM can override misleading or incomplete Laya output;
- the combined result handles negation, mixed signals, quoted statements, comparisons, and irrelevant keywords;
- the system abstains appropriately when the evidence is ambiguous.

For each article it records: the article, Laya's extraction, the LLM's interpretation, the final combined result, human labels, disagreements, and failure reasons.

The harness is evaluation-only: it must not create portfolio changes, trade proposals, or execution actions. It is a development tool, not a runtime gate — the trading loop never waits on harness results.

### 5. Feature engine

Deterministic, non-LLM. It calculates verified values so agents never compute numbers themselves:

- returns, moving averages, volatility, momentum;
- volume changes;
- current positions, available cash, portfolio exposure (queried from MooMoo).

Feature snapshots are appended to the evidence store (§3) with their timestamp and inputs.

### 6. Decision triggers

Deterministic rules decide when a decision cycle runs:

- **Directional findings:** a new interpretation marked relevant, with a directional finding for a configured ticker (bullish/bearish sentiment, or support/contradiction of an active thesis), creates a decision cycle for that ticker.
- **Portfolio moves:** portfolio equity or P&L crossing a configured threshold — up or down — is sent by the portfolio and risk engine (§9) to the portfolio manager agent, which decides whether an investigation is needed.
- **Scheduled reviews:** configurable periodic reviews of open positions.

A simple configurable cooldown merges repeated triggers about the same event so one story doesn't spawn duplicate cycles. All thresholds and toggles live in plain config.

### 7. Agents (Qoder Cloud Agents)

Each role is a configured Qoder Cloud Agent with an editable prompt, a selected model, and permitted tools. The application dispatches a task with context (evidence, interpretations, features, portfolio state, prior thesis), collects the structured result, and validates it before use.

Roles:

- **Orchestrator** — coordinates each decision cycle: which research steps run, in what order. It cannot place orders.
- **News and macro analyst** — interprets news, filings, and macro events; cites evidence IDs.
- **Fundamental analyst** — reviews earnings, valuation, guidance, and financial health.
- **Technical view (optional)** — deterministic features plus optional LLM interpretation of price/volume conditions.
- **Portfolio manager** — receives portfolio snapshots from the portfolio and risk engine whenever the portfolio crosses a configured threshold (up or down). It judges whether an investigation is needed (drawdown cause, concentration, thesis drift, rebalancing opportunity) and, if so, requests a research-and-decision cycle. It cannot place orders; anything it proposes goes through the normal proposal and risk path.
- **Research-and-decision agent** — synthesizes analyst output into an evidence-backed thesis and a structured trade proposal. It also performs the single revision after critic review.
- **Critic** — challenges exposure-changing proposals (configurable: all, or only large ones). It identifies specific failure modes, contradictory evidence, missing assumptions, and evidence that would materially change the decision. Gaps it identifies are filled by **targeted evidence retrieval** from the evidence store and feeds, after which the research-and-decision agent revises the proposal **once**. The revision may proceed, change, or become hold/no-action. One critic pass and one revision — no loops.

Agents read evidence and portfolio facts through application-provided context and tools. They cannot place orders directly, change risk settings, or edit configuration.

### 8. Structured trade proposal

Every decision produces a simple structured proposal:

- action: buy / sell / hold / no-action;
- ticker;
- target size (shares or % of portfolio);
- thesis: evidence-backed reasoning with supporting evidence IDs;
- invalidation: what would change the view;
- horizon: intended holding period, chosen freely by the agent.

The schema is defined in one editable place. Deterministic validation checks the schema and evidence references before risk checks. Invalid output gets one repair attempt, then the cycle abstains.

### 9. Portfolio and risk engine

Deterministic, with two jobs. All values are plain config, editable at any time.

**Pre-trade checks**, before any order:

- maximum position size (% of portfolio);
- long-only enforcement (no short orders);
- sufficient buying power for buys;
- daily loss stop — pause new entries beyond a configured daily loss;
- max drawdown kill switch — halt new entries on breach; operator resumes;
- stale or missing market data blocks the affected order.

**Portfolio monitoring:** tracks equity, positions, and P&L from MooMoo. Whenever the portfolio moves past a configured threshold — up or down — it sends a snapshot to the portfolio manager agent (§7), which decides whether to investigate. Monitoring continues during halts; risk-reducing exits are never blocked.

The LLM cannot bypass these checks.

### 10. Execution (MooMoo paper)

- Orders are placed through MooMoo OpenAPI against the paper account (market or marketable limit orders).
- MooMoo's paper system handles fills, positions, cash, and fees. The program does not simulate fills and keeps no separate execution ledger.
- The program tracks its orders and positions by querying MooMoo and records fills in the decision log.
- **Lightweight order recovery:** on restart, query MooMoo for open orders and positions before placing anything new; use client order IDs to avoid duplicates; never blindly resubmit an order whose status is unknown.
- Check market state before expecting fills; queued orders outside market hours are recorded as such.

### 11. Thesis history and position monitoring

- Each entry records a thesis (ID, supporting evidence, assumptions, invalidation conditions) in an append-only log. Updates append; they never rewrite history.
- Scheduled or event-triggered agent reviews re-check open positions against new evidence (article interpretations, social posts, price moves) and may propose exit, reduce, or hold. Interpretations that contradict an active thesis trigger a review through the decision triggers (§6).

### 12. Decision log and cost tracking

An append-only log records:

- each decision opportunity and its trigger;
- evidence supplied and agent outputs (role, model, prompt version);
- proposals, critic findings, targeted retrieval, revisions, risk decisions, orders, and fills;
- realized and unrealized P&L (from MooMoo);
- token usage and cost per decision;
- holds, no-actions, abstentions, and failures — logged alongside executed trades.

Every entry links to evidence-store IDs, so a decision traces back to its source interpretation and article. This log is the basis for reviewing the edge thesis against simpler approaches.

### 13. Notifications and operator controls

- Telegram notifications for trades, critical errors, and risk stops.
- Simple operator commands: **pause**, **resume**, **flatten** (exit all positions), **kill**.
- Pause distinguishes: stop new entries / cancel open orders / flatten positions. Pausing never silently implies liquidation.

### 14. Failure behavior (minimal)

- Agent timeout or error: bounded retries (default 2), then record the failure and abstain.
- Invalid structured output: one repair attempt, then abstain.
- Stale or missing data: block dependent orders; monitoring and logging continue.
- Restart: recover through the MooMoo state query (see Execution).
- Every failure is logged; nothing fails silently.

## Configuration

One plain config file (or a small set): tickers, capital, risk limits, decision-trigger and portfolio-move thresholds, critic trigger, agent prompts and models, feed toggles, review schedule. Editable at any time; no versioning or approval requirements.

## Deferred / out of scope

- **Historical replay and backtesting** (simulated clock, point-in-time reconstruction) — deferred to a later release. Forward paper trading is the primary evaluation; note that an LLM's training knowledge can contaminate historical results.
- **Live trading** — out of scope; paper only.
- No custom fill simulation, no classification platform beyond the Laya extractor, no learning/playbook system, no multi-strategy evaluation framework, no performance SLAs, no acceptance gates, no short-selling support.