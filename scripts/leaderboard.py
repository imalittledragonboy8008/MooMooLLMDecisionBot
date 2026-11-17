"""Read-only leaderboard view (plan P4).

Reads persisted `leaderboard_snapshot` records and prints the audit table:
raw and smoothed score, rank, percentile, components, persistence, score age,
spread/liquidity, sector + cluster, and the eligibility failure reason.

No broker connection, no scoring, no orders — this script cannot trade.

Usage:
    uv run python scripts/leaderboard.py
    uv run python scripts/leaderboard.py --basket high_vol --rows 10
    uv run python scripts/leaderboard.py --ticker NVDA --json
    uv run python scripts/leaderboard.py --summary
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.clock import parse_utc  # noqa: E402
from moomoo_bot.config import ConfigManager  # noqa: E402
from moomoo_bot.ranking import format_table, latest_rows, summary  # noqa: E402
from moomoo_bot.store.store import EvidenceStore  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only intraday leaderboard")
    parser.add_argument("--config", default=str(REPO_ROOT / "config" / "config.yaml"))
    parser.add_argument("--store", default=None, help="evidence store path (default: store.path)")
    parser.add_argument("--basket", default=None)
    parser.add_argument("--ticker", action="append", default=None)
    parser.add_argument("--as-of", default=None, help="UTC ISO timestamp: reconstruct that moment")
    parser.add_argument("--rows", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args(argv)

    config = ConfigManager(args.config).current()
    path = Path(args.store) if args.store else REPO_ROOT / config.get("store.path", "data/evidence.sqlite3")
    store = EvidenceStore(path)
    try:
        rows = latest_rows(store, args.ticker,
                           as_of=parse_utc(args.as_of) if args.as_of else None)
    finally:
        store.close()
    if args.basket:
        rows = [r for r in rows if r.basket == args.basket]
    if not rows:
        print(f"no leaderboard snapshots in {path} — the runtime writes them on each bar close")
        return 0
    if args.json:
        print(json.dumps([r.as_dict() for r in rows], indent=2, sort_keys=True))
    elif args.summary:
        print(summary(rows))
    else:
        limit = args.rows if args.rows is not None else int(config.get("leaderboard.view.cli_rows", 25))
        print(format_table(rows, limit=limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())