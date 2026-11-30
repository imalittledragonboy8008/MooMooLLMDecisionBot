// Builds docs/pipeline-flow.svg — the end-to-end pipeline, top to bottom.
// Run: node scripts/build-pipeline-svg.mjs
import { writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const W = 1520, H = 2380;
const C = {
  bg: "#F5F1E8", ink: "#191712", muted: "#6F6759", hair: "#C4BAA8",
  detFill: "#FDFBF6", detStroke: "#B9AF9C",
  agentFill: "#213E70", agentStroke: "#162F58", agentText: "#F4F1E8", agentDetail: "#CBD6EE",
  chipBg: "rgba(245,241,232,0.16)", chipText: "#E9D7A6",
  extFill: "#E8E3D7", extStroke: "#A99E8A",
  ledgerFill: "#F3E7C9", ledgerStroke: "#C6A45C",
  termFill: "#1C1A15", termStroke: "#1C1A15", termText: "#F6F2EA", termDetail: "#D8CFB9",
  edge: "#55503F", dash: "#8A6A2A",
};

// ---------- content ----------
const nodes = [
  { id: "A", kind: "ext", x: 390, y: 168, w: 640, h: 92,
    title: "Macro feeds, news & broker facts",
    chip: "EXTERNAL",
    lines: ["Moomoo quotes + 15-min bars · RSS + Alpaca news · SEC filings & earnings",
            "Broker account: positions, cash, equity, fresh quotes"] },
  { id: "B", kind: "det", x: 470, y: 300, w: 480, h: 96,
    title: "Ingestion & universe gates",
    lines: ["feed connectors + bar recorder, provenance stamped",
            "eligibility · baskets · discovery · competition guardrails"] },
  { id: "C", kind: "det", x: 470, y: 436, w: 480, h: 100,
    title: "Laya — admission gate & retrieval index",
    lines: ["dedupe · relevance & quality · ticker binding",
            "admits items; emits classification hints + coverage warnings",
            "deterministic stage 1 — not an LLM"] },
  { id: "D1", kind: "agent", x: 470, y: 576, w: 480, h: 100,
    title: "interpretation-worker", chip: "QCA AGENT",
    lines: ["one admitted article / filing chunk",
            "returns a cited interpretation — or abstains"] },
  { id: "D2", kind: "ledger", x: 1100, y: 576, w: 340, h: 112,
    title: "Evidence store & decision log", chip: "LEDGER",
    lines: ["append-only SQLite WAL: evidence, citations",
            "every proposal, transition, usage, order",
            "auditable and replayable"] },
  { id: "E", kind: "det", x: 470, y: 716, w: 480, h: 104,
    title: "Deterministic features & score",
    lines: ["returns · vol · ATR · market conformity · momentum · trend",
            "composite → smoothing → percentile → rank",
            "news never scores — it only gates entries"] },
  { id: "F", kind: "det", x: 470, y: 860, w: 480, h: 104,
    title: "Rank bands & entry gate",
    lines: ["top-N only · band streak · same-session dedupe · cooldown",
            "basket & correlation caps · stale-snapshot block",
            "deterministic sizing anchor (ATR stop distance)"] },
  { id: "G", kind: "det", x: 470, y: 1004, w: 480, h: 104,
    title: "Trigger engine & serialized queue",
    lines: ["bar-close entries · clustering · fast/slow lanes · gaps",
            "safety events (halt / gap / breach / kill) get budget reserve",
            "scheduled + horizon reviews"] },
  { id: "H", kind: "det", x: 470, y: 1148, w: 480, h: 104,
    title: "Context assembly & cost governors",
    lines: ["evidence + interpretations + features + portfolio facts",
            "prior thesis + risk level + pinned config hash",
            "per-cycle token budget · research cooldown"] },

  { id: "J1", kind: "agent", x: 400, y: 1292, w: 180, h: 100, titleSize: 13.6, detailSize: 10.7,
    title: "news-macro-analyst", chip: "QCA",
    lines: ["news · filings · earnings", "macro · cited · no trades"] },
  { id: "J2", kind: "agent", x: 620, y: 1292, w: 180, h: 100, titleSize: 13.6, detailSize: 10.7,
    title: "fundamental-analyst", chip: "QCA",
    lines: ["filings · guidance", "valuation · cited · no trades"] },
  { id: "J3", kind: "agent", x: 840, y: 1292, w: 180, h: 100, titleSize: 13.6, detailSize: 10.7, dashed: true,
    title: "technical-view", chip: "OFF",
    lines: ["reads feature sets", "advisory · off by default"] },

  { id: "K", kind: "agent", x: 470, y: 1436, w: 480, h: 124,
    title: "research-decision", chip: "QCA AGENT",
    lines: ["synthesizes analyst outputs + evidence",
            "thesis · horizon · invalidation · target weight",
            "buy / sell / hold / no-action — proposes only",
            "never sizes and never places orders"] },
  { id: "L1", kind: "agent", x: 470, y: 1598, w: 250, h: 96,
    title: "critic", chip: "QCA AGENT",
    lines: ["one adversarial pass", "failure modes & evidence gaps",
            "below threshold → no revision"] },
  { id: "L2", kind: "det", x: 780, y: 1598, w: 220, h: 96,
    title: "Targeted retrieval",
    lines: ["≤ 5 critic queries", "fills evidence gaps", "for the revision"] },
  { id: "M", kind: "det", x: 470, y: 1732, w: 480, h: 120,
    title: "Validation & financial controls",
    lines: ["schema · citations · ticker consistency · idempotency",
            "entry anchor > agent weight · caps & rank rechecked",
            "pause / kill · daily-loss stop · drawdown kill",
            "one schema repair allowed"] },
  { id: "N", kind: "det", x: 470, y: 1892, w: 480, h: 110,
    title: "Order planning & execution",
    lines: ["write-ahead intent ledger · TTL revalidation",
            "order lifecycle + startup recovery",
            "risk exits never blocked by an entries pause"] },
  { id: "P1", kind: "ext", x: 470, y: 2042, w: 230, h: 88,
    title: "Paper execution", chip: "PAPER", lines: ["contest book", "Moomoo paper"] },
  { id: "P2", kind: "ext", x: 730, y: 2042, w: 240, h: 88,
    title: "Live integration", chip: "GATED", lines: ["authorized opt-in", "same gates apply"] },
  { id: "Q", kind: "terminal", x: 470, y: 2178, w: 480, h: 104,
    title: "ORDER SUBMITTED → fills reconciled", chip: "BROKER",
    lines: ["order transitions · fills · fees · positions",
            "outcomes recorded; portfolio snapshot refreshed"] },

  { id: "T1", kind: "det", x: 60, y: 436, w: 330, h: 104,
    title: "Portfolio state",
    lines: ["single owner of broker facts", "refreshed every tick · staleness guard",
            "cash · equity · positions · fresh quotes"] },
  { id: "T2", kind: "det", x: 60, y: 716, w: 330, h: 132,
    title: "Risk engine & exit logic",
    lines: ["observations + decay · trend validation", "daily-loss stop · drawdown kill",
            "caps · correlation · armed ATR stops", "exits queued with priority=risk"] },
  { id: "T3", kind: "agent", x: 60, y: 1004, w: 330, h: 112,
    title: "portfolio-manager", chip: "QCA AGENT",
    lines: ["assess_threshold on drawdown / P&L bands",
            "risk_action notice after auto exits",
            "decides whether a threshold needs research",
            "read-only — never orders, never reverses"] },

  { id: "R", kind: "det", x: 1100, y: 716, w: 340, h: 120,
    title: "Measurement & learning review",
    lines: ["control arm · attribution · exposure", "outcome classification per thesis",
            "replay + audit harness"] },
  { id: "S", kind: "ledger", x: 1100, y: 1148, w: 340, h: 112,
    title: "Prior theses, playbooks & observations", chip: "LEDGER",
    lines: ["thesis log: horizon · invalidation · outcome",
            "review schedule and learned playbooks"] },
  { id: "U", kind: "det", x: 1100, y: 1598, w: 340, h: 112,
    title: "Monitoring & operator visibility",
    lines: ["Telegram digest + alerts · liveness", "operator pause / kill / flatten",
            "audit view of every decision"] },
];

// ---------- edges ----------
// from/to: [nodeId, side, frac]. via: waypoints. label: {t, x, y, rot, anchor}
const edges = [
  { f: ["A", "bottom", 0.5], t: ["B", "top", 0.5] },
  { f: ["A", "bottom", 0.05], t: ["T1", "right", 0.55], via: [[422, 490]], label: { t: "broker facts", x: 414, y: 372, rot: -90 } },
  { f: ["B", "bottom", 0.5], t: ["C", "top", 0.5] },
  { f: ["C", "bottom", 0.5], t: ["D1", "top", 0.5] },
  { f: ["C", "right", 0.5], t: ["D2", "left", 0.3], via: [[1022, 486], [1022, 606]], label: { t: "admitted items", x: 958, y: 476, anchor: "start" } },
  { f: ["D1", "right", 0.5], t: ["D2", "left", 0.62], via: [[1048, 626], [1048, 645]], label: { t: "interpretations", x: 958, y: 616, anchor: "start" } },
  { f: ["D2", "left", 0.85], t: ["E", "right", 0.5], via: [[1034, 672], [1034, 768]], label: { t: "bars + evidence", x: 1042, y: 722, rot: -90 } },
  { f: ["E", "bottom", 0.5], t: ["F", "top", 0.5] },
  { f: ["F", "bottom", 0.5], t: ["G", "top", 0.5] },
  { f: ["G", "bottom", 0.5], t: ["H", "top", 0.5] },
  { f: ["D2", "bottom", 0.12], t: ["H", "right", 0.2], via: [[1130, 700], [1010, 700], [1010, 1168]], label: { t: "evidence into context", x: 1018, y: 950, rot: -90 } },
  { f: ["T1", "right", 0.8], t: ["H", "left", 0.5], via: [[424, 520], [424, 1200]], label: { t: "portfolio facts", x: 432, y: 900, rot: -90 } },
  { f: ["H", "bottom", 0.5], t: ["J1", "top", 0.5], via: [[710, 1272], [490, 1272]] },
  { f: ["H", "bottom", 0.5], t: ["J2", "top", 0.5] },
  { f: ["H", "bottom", 0.5], t: ["J3", "top", 0.5], via: [[710, 1272], [930, 1272]] },
  { f: ["J1", "bottom", 0.5], t: ["K", "top", 0.3], via: [[490, 1412], [620, 1412]] },
  { f: ["J2", "bottom", 0.5], t: ["K", "top", 0.5] },
  { f: ["J3", "bottom", 0.5], t: ["K", "top", 0.7], via: [[930, 1412], [800, 1412]] },
  { f: ["K", "bottom", 0.3], t: ["L1", "top", 0.6], label: { t: "proposal to critique", x: 636, y: 1588, anchor: "start" } },
  { f: ["K", "bottom", 0.75], t: ["M", "top", 0.68], via: [[830, 1578], [750, 1578], [750, 1714], [800, 1714]], label: { t: "to validation", x: 744, y: 1650, rot: -90 } },
  { f: ["L1", "right", 0.5], t: ["L2", "left", 0.5], label: { t: "evidence gaps", x: 750, y: 1640 } },
  { f: ["L2", "right", 0.25], t: ["K", "right", 0.5], via: [[1038, 1622], [1038, 1498]], label: { t: "revise · max 1", x: 956, y: 1492, anchor: "start" } },
  { f: ["M", "right", 0.22], t: ["K", "right", 0.11], via: [[1058, 1758], [1058, 1450]], label: { t: "schema repair · max 1", x: 956, y: 1444, anchor: "start" }, dash: true },
  { f: ["M", "bottom", 0.5], t: ["N", "top", 0.5] },
  { f: ["N", "bottom", 0.3], t: ["P1", "top", 0.5], via: [[620, 2022], [585, 2022]] },
  { f: ["N", "bottom", 0.69], t: ["P2", "top", 0.5], via: [[800, 2022], [850, 2022]] },
  { f: ["P1", "bottom", 0.5], t: ["Q", "top", 0.4], via: [[585, 2152], [660, 2152]] },
  { f: ["P2", "bottom", 0.5], t: ["Q", "top", 0.6], via: [[850, 2152], [760, 2152]] },
  { f: ["T1", "bottom", 0.5], t: ["T2", "top", 0.5], label: { t: "positions", x: 237, y: 634, anchor: "start" } },
  { f: ["T2", "bottom", 0.5], t: ["T3", "top", 0.5], label: { t: "threshold events", x: 237, y: 932, anchor: "start" } },
  { f: ["T3", "right", 0.5], t: ["G", "left", 0.54], label: { t: "investigate?", x: 430, y: 1050 } },
  { f: ["T2", "right", 0.76], t: ["M", "left", 0.15], via: [[444, 816], [444, 1750]] },
  { f: ["T2", "right", 0.88], t: ["N", "left", 0.4], via: [[462, 832], [462, 1936]], label: { t: "exit intents · risk priority", x: 458, y: 1926, anchor: "end" } },
  { f: ["Q", "right", 0.45], t: ["R", "right", 0.67], via: [[1452, 2224], [1452, 796]], label: { t: "reconciled outcomes", x: 1460, y: 1500, rot: -90 }, dash: true },
  { f: ["Q", "right", 0.25], t: ["U", "right", 0.55], via: [[1472, 2204], [1472, 1660]], label: { t: "execution status", x: 1480, y: 1960, rot: -90 }, dash: true },
  { f: ["R", "bottom", 0.5], t: ["S", "top", 0.5], label: { t: "outcome per thesis", x: 1282, y: 990, anchor: "start" }, dash: true },
  { f: ["S", "left", 0.48], t: ["G", "right", 0.73], via: [[990, 1202], [990, 1080]], label: { t: "reviews due", x: 1024, y: 1194, anchor: "start" } },
  { f: ["R", "top", 0.5], t: ["D2", "bottom", 0.5], label: { t: "audit", x: 1282, y: 706, anchor: "start" }, dash: true },
  { f: ["T2", "right", 0.58], t: ["U", "top", 0.5], via: [[412, 792], [412, 1574], [1270, 1574]], label: { t: "risk alerts", x: 1180, y: 1566, anchor: "end" }, dash: true },
  { f: ["U", "left", 0.45], t: ["M", "right", 0.37], via: [[1064, 1648], [1064, 1776]], label: { t: "pause / kill", x: 1042, y: 1766, anchor: "end" } },
  { f: ["U", "left", 0.73], t: ["N", "right", 0.27], via: [[1076, 1680], [1076, 1922]], label: { t: "flatten", x: 1042, y: 1912, anchor: "end" } },
  { f: ["Q", "left", 0.7], t: ["T1", "left", 0.5], via: [[30, 2250], [30, 488]], label: { t: "fills → portfolio refresh", x: 452, y: 2302, anchor: "end" }, dash: true },
];
// S→H uses S left lower half (not in list above? add)
edges.push({ f: ["S", "left", 0.75], t: ["H", "right", 0.54], label: { t: "prior theses", x: 1024, y: 1214, anchor: "middle" } });

// ---------- per-node details for the interactive page ----------
const DETAILS = {
  A: {
    tagline: "Everything the bot can know enters here — quoted, filed, or reported.",
    what: "Connectors pull Moomoo quotes and 15-minute bars, RSS and Alpaca news, SEC filings, earnings events and the broker's account state. Each item is stamped with source and time before anything downstream can use it.",
    points: ["Account numbers and credentials never enter agent context — only facts the application packages.", "Every raw item keeps its provenance so later claims can be traced to a source.", "Missing bars or dead feeds surface as coverage warnings, not silent gaps."],
    code: "src/moomoo_bot/feeds.py · bars.py · broker/session.py",
  },
  B: {
    tagline: "Raw feeds become an admissible, capped universe.",
    what: "Feed connectors and the bar recorder write provenance-stamped evidence; discovery syncs new names; eligibility gates prune by price, liquidity and data quality; baskets and competition guardrails bound what may be traded.",
    points: ["The universe stays config-driven; discovery only proposes additions.", "Eligibility runs before any research budget is spent.", "Baskets encode the sector/theme limits used later for concentration caps."],
    code: "src/moomoo_bot/feeds.py · discovery.py · eligibility.py · baskets.py · competition.py",
  },
  C: {
    tagline: "Stage-1 gate: cheap, deterministic, and deliberately not an LLM.",
    what: "Laya de-duplicates incoming items, scores relevance and quality, binds each item to a ticker and indexes it for retrieval. It emits admission decisions plus classification hints and hourly coverage warnings.",
    points: ["Deterministic admission keeps low-quality noise away from paid agents.", "Hints shape the interpretation prompt, but the agent still cites its own evidence.", "Coverage warnings flag thin data before a decision depends on it."],
    code: "src/moomoo_bot/laya.py",
  },
  D1: {
    tagline: "One bounded chunk in, one cited interpretation out — or an abstention.",
    what: "For each admitted article or filing chunk, the interpretation-worker returns the fixed interpretation schema: what the item says, how it relates to the ticker, and which evidence IDs support it. It may abstain when the chunk is unusable.",
    points: ["Read-only: it never proposes trades or delegates work.", "One fresh cloud session per dispatched turn; schema repaired at most once.", "Failures are logged and skipped — the cycle continues with whatever succeeded."],
    tasks: "qoder-agents/interpretation-worker/SKILL.md · tasks: interpret, repair",
  },
  D2: {
    tagline: "The audit spine — everything that happened, with citations.",
    what: "An append-only SQLite WAL store holds admitted evidence, interpretations, proposals, every decision-state transition, token usage and orders. Replay and audit tooling read from here.",
    points: ["Proposals must cite IDs that exist in the store.", "Decision transitions are legal-state-checked and append-only.", "The ledger is what makes the bot's behaviour explainable after the fact."],
    code: "src/moomoo_bot/store/store.py · decision_log.py · citations.py",
  },
  E: {
    tagline: "Deterministic math turns bars into rank.",
    what: "Features are computed from 15-minute bars and daily snapshots: returns, volatility, ATR, market conformity, momentum and trend. A smoothed composite becomes a percentile and a rank.",
    points: ["News never scores — it only gates or blocks entries.", "15-min bars with a 30-bar window; roughly 15 sessions of history is the ceiling.", "Rank, not raw score, drives the entry bands."],
    code: "src/moomoo_bot/features.py · scoring/ · ranking.py",
  },
  F: {
    tagline: "Only top ranks may become buys, and only with a deterministic size.",
    what: "On each bar close the entry pipeline turns rank bands into candidate entries: top-N only, with streak persistence, same-session dedupe, cooldowns, basket and correlation caps and a stale-snapshot block. It also fixes the target weight from ATR stop distance.",
    points: ["Agents cannot talk past rank or caps — the sizing anchor is deterministic.", "Stale quotes block entry; one refresh happens before the gate.", "Band streaks and cooldowns stop churn."],
    code: "src/moomoo_bot/ranking.py · orchestrator.py (EntryPipeline) · sizing.py",
  },
  G: {
    tagline: "Work is queued as auditable cycles, not ad-hoc calls.",
    what: "Triggers arrive from bar-close entries, correlation clustering, gaps, risk advisories, PM reviews and scheduled or horizon reviews. Each becomes a serialized cycle with a lane (fast/slow) and a budget.",
    points: ["Safety-critical triggers (halt, gap, breach, kill) add a token reserve so they complete.", "One queue and one cycle engine prevent stampedes.", "A failed cycle never auto-requeues."],
    code: "src/moomoo_bot/triggers.py",
  },
  H: {
    tagline: "Agents see exactly this context — and nothing else.",
    what: "The ContextBuilder pins a config snapshot and packs evidence, interpretations, features, portfolio facts, the prior thesis and the current risk level. Cost governors enforce per-cycle token budgets and research cooldowns before any agent is called.",
    points: ["The config hash is embedded so a decision is reproducible.", "Budget exhaustion abandons discretionary cycles — safety cycles still run.", "Agents never receive the execution engine or config write access."],
    code: "src/moomoo_bot/orchestrator.py (ContextBuilder) · config.py",
  },
  J1: {
    tagline: "Evidence-cited macro and news analysis, never a proposal.",
    what: "Given the packaged context, the news-macro-analyst interprets news, filings, earnings events and macro evidence for one ticker and returns a read-only, cited report.",
    points: ["Never proposes trades.", "If it fails, the failure is logged and the decision agent synthesizes what succeeded.", "Output is schema-checked before it can influence a decision."],
    tasks: "qoder-agents/news-macro-analyst/SKILL.md · task: analyze",
  },
  J2: {
    tagline: "Fundamentals read through the same evidence discipline.",
    what: "The fundamental-analyst reviews supplied fundamentals, filed results, guidance, valuation context and financial health, and returns a cited report with positive and negative factors.",
    points: ["Factor entries reference evidence IDs.", "Read-only by design.", "Disabled or failed roles are skipped visibly, never silently faked."],
    tasks: "qoder-agents/fundamental-analyst/SKILL.md · task: analyze",
  },
  J3: {
    tagline: "Optional technical view — off by default.",
    what: "When enabled, the technical-view agent interprets the deterministic price and volume feature set for one ticker. It is advisory only and can be disabled entirely.",
    points: ["Disabled by default in config.", "Cannot propose, size or execute.", "Deterministic features remain the source of truth for entry bands."],
    tasks: "qoder-agents/technical-view/SKILL.md · enabled: false",
  },
  K: {
    tagline: "The judgment step: synthesize everything into a thesis and a proposal.",
    what: "The research-decision agent combines analyst outputs and evidence into a thesis (with horizon and invalidation conditions) and a target-weight proposal: buy, sell, hold or no-action. It may revise once after critique and repair one schema failure.",
    points: ["Proposes only — it never computes quantities or calls a broker.", "Entry weights are re-anchored to deterministic sizing for leaderboard buys.", "Sells and reduces stay the agent's or risk engine's call; no reverse of an exit."],
    tasks: "qoder-agents/research-decision/SKILL.md · tasks: propose, revise, repair",
  },
  L1: {
    tagline: "One adversarial pass, bounded and optional.",
    what: "For exposure-changing proposals, the critic looks for failure modes and evidence gaps and returns findings. If severity is below the revision threshold, the proposal proceeds unrevisioned. If the entry is already blocked, the critic is skipped to save tokens.",
    points: ["At most one critique and one revision per cycle.", "Can demand targeted evidence but never revises or executes itself.", "Critic failures do not block the decision — they are logged."],
    tasks: "qoder-agents/critic/SKILL.md · task: critique",
  },
  L2: {
    tagline: "Fresh evidence, only where the critic pointed.",
    what: "Targeted retrieval runs the critic's missing-evidence queries (up to five, ten hits each) against the store and hands the results to the single revision.",
    points: ["Bounded queries and hits prevent open-ended research.", "Retrieved items are recorded so the revision is auditable.", "No critique means no retrieval and no extra cost."],
    code: "src/moomoo_bot/orchestrator.py (_critic_loop targeted retrieval)",
  },
  M: {
    tagline: "The line where judgment becomes an admissible order.",
    what: "The validator checks schema, citations, ticker consistency, idempotent sizing and target weight, then applies financial controls: entries pause/kill, daily-loss stop, drawdown kill switch, caps and fresh rank and quote rechecks. Approved proposals move through validated, risk_checked and approved.",
    points: ["Entry anchor outranks agent-supplied weight; thesis ATR never overrides the anchor.", "One schema repair is allowed before abandonment.", "Risk-reducing exits are never blocked by an entries pause."],
    code: "src/moomoo_bot/validation.py · orchestrator.py (_finish) · risk.py controls",
  },
  N: {
    tagline: "Write-ahead intents, TTL revalidation, no duplicate sends.",
    what: "Execution writes an intent before contacting the broker, revalidates price and freshness at send time, and walks the order through its lifecycle with startup recovery. Risk exits jump the queue with priority=risk.",
    points: ["Fresh data is required for entries; stale data never cancels an exit.", "Duplicate order IDs are not treated as rejections — ambiguity freezes the pipeline.", "Paper and live share the same path; only the venue differs."],
    code: "src/moomoo_bot/execution.py",
  },
  P1: {
    tagline: "Contest mode: the paper book.",
    what: "Paper execution targets a Moomoo paper account; the contest book 5829978 was retired when the contest ended on 2026-11-29. Fake broker sessions back the offline and replay suites.",
    points: ["Same validation, sizing and lifecycle as live.", "No real money moves in paper mode.", "The book disappears at contest teardown — the bot fails closed, it does not repoint."],
    code: "src/moomoo_bot/broker/fake.py · moomoo_mcp.py (paper mode)",
  },
  P2: {
    tagline: "Live mode is an explicit opt-in, not a switch that drifts.",
    what: "Authorized live integration sends the same approved intents to the live broker session when enabled. It was never used during the competition.",
    points: ["Live requires deliberate configuration and authorization.", "Identical gates and validation apply.", "Credentials stay in the session layer, never in agent context."],
    code: "src/moomoo_bot/broker/session.py · mcp.py",
  },
  Q: {
    tagline: "The spine ends here — and the learning loop begins.",
    what: "Order transitions, fills and fees are polled back, positions and cash refresh the portfolio snapshot, and outcomes are recorded for measurement. This is the last point where the bot can still be surprised.",
    points: ["Portfolio state is refreshed from broker facts, not assumed.", "Every fill and fee is reconciled against the intent ledger.", "Outside-session closes are submitted as market-on-open where needed."],
    code: "src/moomoo_bot/execution.py (poll_orders) · portfolio.py",
  },
  T1: {
    tagline: "One owner for broker truth.",
    what: "PortfolioState refreshes positions, cash, equity and quotes every tick, guards staleness and carries a state_version. If the gateway is down, the tick fails closed rather than trading on stale facts.",
    points: ["Context, risk and validation all read the same snapshot.", "Stale state blocks entries and is called out.", "State versioning makes concurrent changes visible."],
    code: "src/moomoo_bot/portfolio.py",
  },
  T2: {
    tagline: "Deterministic risk exits — the bot's own hand on the brake.",
    what: "The risk engine scores observations with decay and trend validation, applies per-ticker caps and correlation limits, watches daily-loss and drawdown thresholds, and manages armed ATR stops. Hard events can bypass limits once. Exits are queued with priority=risk.",
    points: ["Stop arming is epoch-safe; anchor outranks thesis ATR.", "Budget-aware retries; a killed retry never silently re-arms.", "Auto exits are deterministic — LLM 'mechanical exit' claims do not drive them."],
    code: "src/moomoo_bot/risk.py · sizing.py (stop distance) · execution.py",
  },
  T3: {
    tagline: "Advisory judgment on threshold events — no hands on the wheel.",
    what: "At drawdown and P&L bands the portfolio-manager agent assesses whether a research cycle should investigate a candidate ticker. It also receives a risk_action notice after every automatic exit. It can abstain.",
    points: ["Read-only: never places orders and never reverses an exit.", "The risk thresholds context is supplied by the app, not invented by the model.", "A failed call logs no-investigate and retries on the next pass."],
    tasks: "qoder-agents/portfolio-manager/SKILL.md · tasks: assess_threshold, risk_action",
  },
  R: {
    tagline: "Did the decision work? Measured, not narrated.",
    what: "Measurement classifies outcomes per thesis against a control arm, tracks attribution and exposure, and feeds a replay/audit harness and the periodic digest.",
    points: ["Outcome classes are recorded with the decision, not reconstructed later.", "Replay cannot reproduce abstentions — a known limit.", "The digest surfaces risk actions and open positions."],
    code: "src/moomoo_bot/measurement.py · harness.py · replay.py",
  },
  S: {
    tagline: "Memory that changes the next decision.",
    what: "The thesis log stores horizon, invalidation conditions, review_by and outcomes; holds renew a thesis; scheduled and horizon reviews re-enter the trigger queue; prior theses and learned playbooks are retrieved into the next context.",
    points: ["Time stops are calendar-based; reviews skip weekends.", "Invalidated theses are recorded with the condition that broke them.", "Prior work enters context as evidence, not as an order."],
    code: "src/moomoo_bot/orchestrator.py (ThesisLog) · store/retrieval.py",
  },
  U: {
    tagline: "A human can always see it — and always stop it.",
    what: "Operator controls cover Telegram digest and alerts, liveness checks, pause variants, kill and flatten. Every decision is visible in an audit view of the ledger.",
    points: ["Operator commands are polled every tick.", "Pause affects entries only; exits still run.", "A missing or dead feed raises a liveness alert rather than silence."],
    code: "src/moomoo_bot/operator.py · runtime.py (digest, liveness)",
  },
};

// ---------- helpers ----------
const nodeById = Object.fromEntries(nodes.map(n => [n.id, n]));
const esc = s => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function anchor(n, side, frac) {
  if (side === "top") return [n.x + n.w * (frac ?? 0.5), n.y];
  if (side === "bottom") return [n.x + n.w * (frac ?? 0.5), n.y + n.h];
  if (side === "left") return [n.x, n.y + n.h * (frac ?? 0.5)];
  return [n.x + n.w, n.y + n.h * (frac ?? 0.5)];
}

function chipW(t) { return t.length * 6.1 + 16; }

function drawNode(n) {
  const s = [];
  const agent = n.kind === "agent", term = n.kind === "terminal";
  const fill = { det: C.detFill, agent: C.agentFill, ext: C.extFill, ledger: C.ledgerFill, terminal: C.termFill }[n.kind];
  const stroke = { det: C.detStroke, agent: C.agentStroke, ext: C.extStroke, ledger: C.ledgerStroke, terminal: C.termStroke }[n.kind];
  s.push(`<rect class="card" x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="9" fill="${fill}" stroke="${stroke}" stroke-width="1.3"${n.dashed ? ' stroke-dasharray="5 4"' : ""}/>`);
  if (agent) s.push(`<rect x="${n.x}" y="${n.y}" width="4.5" height="${n.h}" rx="2" fill="#B99646"/>`);
  const pad = 16;
  const titleX = n.x + pad + (agent ? 2 : 0);
  const titleSize = n.titleSize ?? 15.6;
  s.push(`<text x="${titleX}" y="${n.y + 39}" font-size="${titleSize}" font-weight="600" fill="${term ? C.termText : agent ? C.agentText : C.ink}" font-family="Segoe UI, Inter, system-ui, sans-serif">${esc(n.title)}</text>`);
  const ds = n.detailSize ?? 12.2;
  (n.lines ?? []).forEach((ln, i) => {
    s.push(`<text x="${titleX}" y="${n.y + 62 + i * 16.2}" font-size="${ds}" fill="${term ? C.termDetail : agent ? C.agentDetail : n.kind === "ledger" ? "#6E5A2E" : C.muted}" font-family="Segoe UI, Inter, system-ui, sans-serif">${esc(ln)}</text>`);
  });
  if (n.chip) {
    const cw = chipW(n.chip), ch = 17;
    const cx = n.x + n.w - pad - cw + 2, cy = n.y + 10;
    s.push(`<rect x="${cx}" y="${cy}" width="${cw}" height="${ch}" rx="3" fill="${agent ? C.chipBg : term ? "rgba(233,215,166,0.18)" : "rgba(25,23,18,0.06)"}"/>`);
    s.push(`<text x="${cx + 8}" y="${cy + 12.2}" font-size="8.8" letter-spacing="1.1" fill="${agent || term ? C.chipText : C.muted}" font-family="Segoe UI, Inter, system-ui, sans-serif">${esc(n.chip)}</text>`);
  }
  if (term) s.push(`<rect x="${n.x + 1}" y="${n.y + 1}" width="${n.w - 2}" height="3.5" rx="2" fill="#B99646"/>`);
  return `<g class="node" data-id="${n.id}" tabindex="0" role="button" aria-label="Open details: ${esc(n.title)}">\n${s.join("\n")}\n</g>`;
}

function roundedPath(pts, r = 8) {
  const d = [`M ${pts[0][0]} ${pts[0][1]}`];
  for (let i = 1; i < pts.length - 1; i++) {
    const [x0, y0] = pts[i - 1], [x1, y1] = pts[i], [x2, y2] = pts[i + 1];
    const v1 = [x1 - x0, y1 - y0], v2 = [x2 - x1, y2 - y1];
    const l1 = Math.hypot(...v1), l2 = Math.hypot(...v2);
    const k = Math.min(r, l1 / 2, l2 / 2);
    const p1 = [x1 - (v1[0] / l1) * k, y1 - (v1[1] / l1) * k];
    const p2 = [x1 + (v2[0] / l2) * k, y1 + (v2[1] / l2) * k];
    d.push(`L ${p1[0]} ${p1[1]}`, `Q ${x1} ${y1} ${p2[0]} ${p2[1]}`);
  }
  const last = pts[pts.length - 1];
  d.push(`L ${last[0]} ${last[1]}`);
  return d.join(" ");
}

function drawEdge(e) {
  const a = nodeById[e.f[0]], b = nodeById[e.t[0]];
  const p0 = anchor(a, e.f[1], e.f[2]);
  const p1 = anchor(b, e.t[1], e.t[2]);
  const pts = [p0, ...(e.via ?? []), p1];
  const color = e.dash ? C.dash : C.edge;
  const marker = e.dash ? "arrowDash" : "arrow";
  const s = [`<path class="edge" data-from="${e.f[0]}" data-to="${e.t[0]}" data-dash="${e.dash ? 1 : 0}" d="${roundedPath(pts)}" fill="none" stroke="${color}" stroke-width="1.5"${e.dash ? ' stroke-dasharray="6 5"' : ""} marker-end="url(#${marker})" stroke-linejoin="round"/>`];
  if (e.label) {
    const rot = e.label.rot ? ` transform="rotate(${e.label.rot} ${e.label.x} ${e.label.y})"` : "";
    const anchorAttr = e.label.anchor ? ` text-anchor="${e.label.anchor}"` : "";
    s.push(`<text x="${e.label.x}" y="${e.label.y}" font-size="10.8" fill="${C.muted}" font-style="italic"${anchorAttr}${rot} paint-order="stroke" stroke="${C.bg}" stroke-width="5" stroke-linejoin="round" font-family="Segoe UI, Inter, system-ui, sans-serif">${esc(e.label.t)}</text>`);
  }
  return s.join("\n");
}

function legend() {
  const items = [
    ["det", "Deterministic app step"],
    ["agent", "QCA agent · read-only"],
    ["ext", "External system"],
    ["ledger", "Ledger / audit store"],
    ["terminal", "Order submitted"],
    ["line", "Feedback / audit loop"],
  ];
  const parts = [];
  let x = 60;
  const y = 108;
  for (const [kind, label] of items) {
    if (kind === "line") {
      parts.push(`<line x1="${x}" y1="${y - 4}" x2="${x + 28}" y2="${y - 4}" stroke="${C.dash}" stroke-width="1.6" stroke-dasharray="6 5"/>`);
    } else {
      const fill = { det: C.detFill, agent: C.agentFill, ext: C.extFill, ledger: C.ledgerFill, terminal: C.termFill }[kind];
      const stroke = { det: C.detStroke, agent: C.agentStroke, ext: C.extStroke, ledger: C.ledgerStroke, terminal: C.termStroke }[kind];
      parts.push(`<rect x="${x}" y="${y - 13}" width="28" height="15" rx="3" fill="${fill}" stroke="${stroke}" stroke-width="1.2"/>`);
    }
    parts.push(`<text x="${x + 36}" y="${y}" font-size="12" fill="${C.muted}" font-family="Segoe UI, Inter, system-ui, sans-serif">${esc(label)}</text>`);
    x += 36 + label.length * 6.3 + 34;
  }
  return parts.join("\n");
}

// ---------- assemble ----------
const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Qoder trading pipeline flowchart">
<defs>
  <marker id="arrow" markerWidth="9" markerHeight="9" refX="7.5" refY="4.5" orient="auto"><path d="M0,0 L8,4.5 L0,9 z" fill="${C.edge}"/></marker>
  <marker id="arrowDash" markerWidth="9" markerHeight="9" refX="7.5" refY="4.5" orient="auto"><path d="M0,0 L8,4.5 L0,9 z" fill="${C.dash}"/></marker>
  <marker id="arrowLit" markerWidth="9" markerHeight="9" refX="7.5" refY="4.5" orient="auto"><path d="M0,0 L8,4.5 L0,9 z" fill="#8A6A2A"/></marker>
  <marker id="arrowDashLit" markerWidth="9" markerHeight="9" refX="7.5" refY="4.5" orient="auto"><path d="M0,0 L8,4.5 L0,9 z" fill="#8A6A2A"/></marker>
</defs>
<rect width="${W}" height="${H}" fill="${C.bg}"/>
<text x="60" y="54" font-size="27" font-weight="600" fill="${C.ink}" font-family="Iowan Old Style, Georgia, 'Times New Roman', serif">From macro feed to submitted order</text>
<text x="60" y="80" font-size="13" fill="${C.muted}" font-family="Segoe UI, Inter, system-ui, sans-serif">Qoder Trading Challenge · end-to-end pipeline · indigo cards are the seven QCA agents; every other step is deterministic code</text>
${legend()}
<line x1="60" y1="132" x2="${W - 60}" y2="132" stroke="${C.hair}" stroke-width="1"/>
${edges.map(drawEdge).join("\n")}
${nodes.map(drawNode).join("\n")}
<line x1="60" y1="2322" x2="${W - 60}" y2="2322" stroke="${C.hair}" stroke-width="1"/>
<text x="${W / 2}" y="2348" text-anchor="middle" font-size="12.5" fill="${C.muted}" font-family="Segoe UI, Inter, system-ui, sans-serif">Agents receive application-built context and return schema-checked, cited output. Gates, budgets, sizing, stops and orders never leave deterministic code.</text>
<text x="${W - 60}" y="2348" text-anchor="end" font-size="11" fill="${C.muted}" font-family="Segoe UI, Inter, system-ui, sans-serif">docs/pipeline-flow.svg</text>
</svg>`;

// ---------- self-check ----------
const ids = nodes.map(n => n.id);
if (new Set(ids).size !== ids.length) throw new Error("duplicate node id");
for (const e of edges) {
  if (!nodeById[e.f[0]] || !nodeById[e.t[0]]) throw new Error(`unknown edge endpoint ${e.f[0]}→${e.t[0]}`);
  for (const [x, y] of [anchor(nodeById[e.f[0]], e.f[1], e.f[2]), anchor(nodeById[e.t[0]], e.t[1], e.t[2]), ...(e.via ?? [])]) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error(`bad coordinate in ${e.f[0]}→${e.t[0]}`);
  }
}
const agentCount = nodes.filter(n => n.kind === "agent").length;
if (agentCount !== 7) throw new Error(`expected 7 agents, got ${agentCount}`);

for (const n of nodes) if (!DETAILS[n.id]) throw new Error(`missing details for node ${n.id}`);
const detailData = Object.fromEntries(nodes.map(n => [n.id, { kind: n.kind, title: n.title, ...DETAILS[n.id] }]));

const html = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Qoder Trading Bot — pipeline showcase</title>
<style>
:root{--paper:#F5F1E8;--ink:#191712;--muted:#6F6759;--hair:#CFC6B5;--gold:#8A6A2A;--panel:#FDFBF6}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:"Segoe UI",Inter,system-ui,sans-serif}
.bar{position:sticky;top:0;z-index:15;display:flex;justify-content:space-between;align-items:center;gap:16px;padding:10px 28px;background:rgba(245,241,232,.93);backdrop-filter:blur(6px);border-bottom:1px solid var(--hair)}
.brand{font-family:Georgia,"Times New Roman",serif;font-size:15.5px;letter-spacing:.02em}
.hint{font-size:12.5px;color:var(--muted)}
.hint b{color:var(--gold);font-weight:600}
.stage{max-width:1580px;margin:0 auto;padding:22px 32px 60px;transition:padding-right .28s ease}
body.panel-open .stage{padding-right:456px}
.canvas svg{width:100%;height:auto;display:block}
g.node{cursor:pointer;transition:opacity .25s ease,filter .2s ease}
g.node:hover{filter:drop-shadow(0 0 7px rgba(138,106,42,.5))}
g.node.selected .card{stroke:#8A6A2A;stroke-width:2.6}
g.node.dim{opacity:.3}
path.edge{transition:stroke .2s ease,stroke-width .2s ease}
path.edge.lit{stroke:#8A6A2A;stroke-width:2.2}
#panel{position:fixed;top:0;right:0;width:420px;height:100vh;background:var(--panel);border-left:1px solid var(--hair);box-shadow:-14px 0 40px rgba(25,23,18,.12);transform:translateX(103%);transition:transform .28s ease;z-index:30;overflow-y:auto;padding:26px 28px 40px}
#panel.open{transform:translateX(0)}
.p-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
.p-type{font-size:9.5px;letter-spacing:1.3px;text-transform:uppercase;padding:4px 9px;border-radius:3px;border:1px solid}
.p-type.det{color:#5F584A;border-color:#B9AF9C;background:#F4EFE4}
.p-type.agent{color:#E9D7A6;background:#213E70;border-color:#162F58}
.p-type.ext{color:#5F584A;border-color:#A99E8A;background:#E8E3D7}
.p-type.ledger{color:#6E5A2E;border-color:#C6A45C;background:#F3E7C9}
.p-type.terminal{color:#E9D7A6;border-color:#1C1A15;background:#1C1A15}
.p-close{border:0;background:none;font-size:22px;line-height:1;color:var(--muted);cursor:pointer;padding:2px 6px}
.p-close:hover{color:var(--ink)}
#panel h2{font-family:Georgia,"Times New Roman",serif;font-size:23px;line-height:1.25;margin:2px 0 8px}
.tag{font-size:13px;font-style:italic;color:var(--muted);margin:0 0 18px;line-height:1.5}
#panel h3{font-size:10px;letter-spacing:1.4px;text-transform:uppercase;color:var(--muted);margin:20px 0 8px;border-top:1px solid var(--hair);padding-top:12px}
#panel p{font-size:13.4px;line-height:1.62;margin:0}
#panel ul{margin:0;padding:0;list-style:none}
#panel li{position:relative;padding-left:16px;font-size:13px;line-height:1.55;margin-bottom:7px;color:#3B372E}
#panel li::before{content:"";position:absolute;left:0;top:7px;width:6px;height:6px;background:#B99646;border-radius:1px}
#panel code{display:block;font-family:"Cascadia Mono",Consolas,monospace;font-size:11.8px;line-height:1.5;background:#F3EEDF;border:1px solid #E0D6C2;border-radius:4px;padding:8px 10px;color:#4A4438;word-break:break-word}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{border:1px solid #CFC6B5;background:#FBF8F0;color:#4A4438;font-size:11.5px;padding:4px 9px;border-radius:12px;cursor:pointer}
.chip:hover{border-color:#8A6A2A;color:#6E5320}
.chips .none{font-size:12px;color:var(--muted)}
@media (max-width:1000px){
  #panel{width:100%;height:72vh;top:auto;bottom:0;border-left:0;border-top:1px solid var(--hair);transform:translateY(103%);border-radius:14px 14px 0 0}
  #panel.open{transform:translateY(0)}
  body.panel-open .stage{padding-right:32px}
  .hint{display:none}
}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<header class="bar">
  <div class="brand">Qoder Trading Bot — pipeline showcase</div>
  <div class="hint"><b>Click any box</b> to expand · Esc closes · deep links: <b>#node</b></div>
</header>
<main class="stage"><div class="canvas">${svg}</div></main>
<aside id="panel" aria-label="Node details" aria-hidden="true"></aside>
<script>
(function(){
var DETAILS = ${JSON.stringify(detailData).replace(/</g, "\\u003c")};
var KIND = {det:"Deterministic", agent:"QCA agent", ext:"External system", ledger:"Ledger / store", terminal:"Order submitted"};
var panel = document.getElementById("panel");
var gs = Array.prototype.slice.call(document.querySelectorAll("g.node"));
var es = Array.prototype.slice.call(document.querySelectorAll("path.edge"));
var cur = null;
function esc(s){return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}
function uniq(a){return a.filter(function(v,i){return a.indexOf(v)===i;});}
function chips(ids){
  if(!ids.length) return '<span class="none">—</span>';
  return ids.map(function(id){
    var title = DETAILS[id] ? DETAILS[id].title : id;
    return '<button class="chip" data-jump="' + id + '">' + esc(title) + '</button>';
  }).join("");
}
function show(id, instant){
  var d = DETAILS[id]; if(!d) return;
  cur = id;
  gs.forEach(function(g){
    var sel = g.getAttribute("data-id") === id;
    g.classList.toggle("selected", sel);
    g.classList.toggle("dim", !sel);
  });
  es.forEach(function(p){
    var on = p.getAttribute("data-from") === id || p.getAttribute("data-to") === id;
    var dash = p.getAttribute("data-dash") === "1";
    p.classList.toggle("lit", on);
    p.setAttribute("marker-end", on ? (dash ? "url(#arrowDashLit)" : "url(#arrowLit)") : (dash ? "url(#arrowDash)" : "url(#arrow)"));
  });
  var ins = [], outs = [];
  es.forEach(function(p){
    var f = p.getAttribute("data-from"), t = p.getAttribute("data-to");
    if(t === id) ins.push(f);
    if(f === id) outs.push(t);
  });
  var h = '<div class="p-head"><span class="p-type ' + d.kind + '">' + esc(KIND[d.kind] || d.kind) + '</span><button class="p-close" aria-label="Close details">×</button></div>';
  h += '<h2>' + esc(d.title) + '</h2><p class="tag">' + esc(d.tagline) + '</p>';
  h += '<h3>What happens</h3><p>' + esc(d.what) + '</p>';
  if(d.points && d.points.length) h += '<h3>Guardrails</h3><ul>' + d.points.map(function(p){return '<li>' + esc(p) + '</li>';}).join("") + '</ul>';
  if(d.code) h += '<h3>Code</h3><code>' + esc(d.code) + '</code>';
  if(d.tasks) h += '<h3>QCA agent skill</h3><code>' + esc(d.tasks) + '</code>';
  h += '<h3>Receives from</h3><div class="chips">' + chips(uniq(ins)) + '</div>';
  h += '<h3>Feeds into</h3><div class="chips">' + chips(uniq(outs)) + '</div>';
  panel.innerHTML = h;
  panel.classList.add("open");
  panel.setAttribute("aria-hidden", "false");
  document.body.classList.add("panel-open");
  try { history.replaceState(null, "", "#" + id); } catch(e) {}
  setTimeout(function(){
    var g = document.querySelector('g.node[data-id="' + id + '"]');
    if(!g) return;
    var r = g.getBoundingClientRect();
    var avail = window.innerWidth > 1000 ? window.innerHeight : window.innerHeight * 0.3;
    var target = window.scrollY + r.top + r.height / 2 - avail / 2;
    window.scrollTo({top: Math.max(0, target), behavior: instant ? "auto" : "smooth"});
  }, 340);
}
function close(){
  cur = null;
  gs.forEach(function(g){ g.classList.remove("selected", "dim"); });
  es.forEach(function(p){
    p.classList.remove("lit");
    p.setAttribute("marker-end", p.getAttribute("data-dash") === "1" ? "url(#arrowDash)" : "url(#arrow)");
  });
  panel.classList.remove("open");
  panel.setAttribute("aria-hidden", "true");
  document.body.classList.remove("panel-open");
  if(location.hash) { try { history.replaceState(null, "", location.pathname + location.search); } catch(e) {} }
}
gs.forEach(function(g){
  g.addEventListener("click", function(){ show(g.getAttribute("data-id")); });
  g.addEventListener("keydown", function(e){
    if(e.key === "Enter" || e.key === " "){ e.preventDefault(); show(g.getAttribute("data-id")); }
  });
});
panel.addEventListener("click", function(e){
  if(e.target.closest(".p-close")){ close(); return; }
  var j = e.target.closest("[data-jump]");
  if(j){ show(j.getAttribute("data-jump")); }
});
document.addEventListener("keydown", function(e){ if(e.key === "Escape") close(); });
window.addEventListener("hashchange", function(){
  var id = location.hash.slice(1);
  if(DETAILS[id]) show(id, true); else close();
});
var start = location.hash.slice(1);
if(DETAILS[start]) show(start, true);
})();
</script>
</body>
</html>`;

const dir = join(dirname(fileURLToPath(import.meta.url)), "..", "docs");
const out = join(dir, "pipeline-flow.svg");
const outHtml = join(dir, "pipeline-flow.html");
writeFileSync(out, svg);
writeFileSync(outHtml, html);
console.log(`wrote ${out} (${svg.length} bytes, ${nodes.length} nodes, ${edges.length} edges, ${agentCount} agents)`);
console.log(`wrote ${outHtml} (${html.length} bytes, interactive)`);