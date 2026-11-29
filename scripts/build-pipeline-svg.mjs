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
  s.push(`<rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="9" fill="${fill}" stroke="${stroke}" stroke-width="1.3"${n.dashed ? ' stroke-dasharray="5 4"' : ""}/>`);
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
  return s.join("\n");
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
  const s = [`<path d="${roundedPath(pts)}" fill="none" stroke="${color}" stroke-width="1.5"${e.dash ? ' stroke-dasharray="6 5"' : ""} marker-end="url(#${marker})" stroke-linejoin="round"/>`];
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

const out = join(dirname(fileURLToPath(import.meta.url)), "..", "docs", "pipeline-flow.svg");
writeFileSync(out, svg);
console.log(`wrote ${out} (${svg.length} bytes, ${nodes.length} nodes, ${edges.length} edges, ${agentCount} agents)`);