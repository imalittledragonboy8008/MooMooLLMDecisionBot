"""Whole-market discovery preview (read-only unless --apply).

Reuses the runtime's screener request and selection logic, so what this prints
is exactly what the next runtime discovery would write. `--apply` rewrites
low_vol/high_vol/leveraged in baskets.yaml; a running bot hot-adopts the file
on its next tick. No orders, no strategy state.

Usage:
    uv run python scripts/discover.py
    uv run python scripts/discover.py --apply
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.baskets import BasketManager, resolve_baskets_path  # noqa: E402
from moomoo_bot.broker import BrokerError, BrokerSession, build_transport  # noqa: E402
from moomoo_bot.config import DEFAULT_SECRETS_PATH, ConfigManager, Secrets  # noqa: E402
from moomoo_bot.discovery import (REWRITABLE, select, select_leveraged,  # noqa: E402
                                  write_baskets)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Universe discovery (read-only preview)")
    parser.add_argument("--config", default=str(REPO_ROOT / "config" / "config.yaml"))
    parser.add_argument("--secrets", default=str(DEFAULT_SECRETS_PATH))
    parser.add_argument("--apply", action="store_true",
                        help="rewrite low_vol/high_vol/leveraged")
    args = parser.parse_args(argv)

    cfg = ConfigManager(args.config).current()
    baskets = BasketManager(resolve_baskets_path(cfg))
    session = BrokerSession(build_transport(cfg, Secrets(args.secrets)))
    rows = []
    result = None
    try:
        session.connect()
        rows = session.screen_us_stocks(
            min_price=float(cfg.get("competition.min_price", 1.0)),
            min_market_cap=float(cfg.get("competition.min_market_cap", 500_000_000.0)),
            min_turnover_usd=float(
                cfg.get("leaderboard.eligibility.min_addv_usd", 20_000_000.0)),
            limit=int(cfg.get("discovery.screen_limit", 300)))
        current = baskets.current()
        rewrite = tuple(cfg.get("discovery.baskets", list(REWRITABLE)))
        fixed = {ticker for name in current.basket_names() if name not in rewrite
                 for ticker in current.baskets.get(name, ())}
        membership: dict[str, str] = {}
        for name in rewrite:
            for ticker in current.baskets.get(name, ()):
                membership.setdefault(ticker, name)
        held = {p.ticker for p in session.get_positions() if p.quantity > 0}
        result = select(
            rows, active_names=int(cfg.get("discovery.active_names", 30)),
            high_vol_share=float(cfg.get("discovery.high_vol_share", 0.5)),
            min_candidates=int(cfg.get("discovery.min_candidates", 15)),
            fixed=fixed, held=held, current=membership)
        lev_cfg = cfg.get("discovery.leveraged", {}) or {}
        lev_basket = str(lev_cfg.get("basket", "leveraged"))
        lev_names = int(lev_cfg.get("names", 5))
        if (result is not None and session.leveraged_universe_available
                and bool(lev_cfg.get("enabled", False)) and lev_names > 0):
            try:
                universe = session.leveraged_etf_universe(
                    direction=int(lev_cfg.get("direction", 1)),
                    multiple=int(lev_cfg.get("multiple", 3000)), limit=lev_names)
                leveraged = select_leveraged(
                    universe, names=lev_names,
                    held=held & set(current.baskets.get(lev_basket, ())))
            except BrokerError as exc:
                leveraged = None
                print(f"leveraged ETF scan failed: {exc} — keeping the current "
                      f"{lev_basket} list")
            result = replace(result, leveraged=leveraged)
    except BrokerError as exc:
        print(f"discovery failed: {exc}")
        return 2
    finally:
        session.close()

    if result is None:
        print(f"screener returned {len(rows)} rows — below min_candidates; nothing to do")
        return 2
    print(result.summary("preview"))
    if result.leveraged is not None:
        print(f"leveraged ({lev_basket}): {', '.join(result.leveraged) or 'none'}")
    print(f"{'TICKER':<8}{'BASKET':<10}{'TURNOVER_M':>11}{'RANGE_%':>9}{'PRICE':>9}{'MCAP_B':>9}")
    by_ticker = {row.ticker: row for row in rows}
    for ticker in result.active:
        row = by_ticker.get(ticker)
        basket = "high_vol" if ticker in result.high_vol else "low_vol"
        if row is None:
            print(f"{ticker:<8}{basket:<10}{'-':>11}{'-':>9}{'-':>9}{'-':>9}")
            continue
        print(f"{ticker:<8}{basket:<10}{(row.turnover_usd or 0) / 1e6:>11.1f}"
              f"{(row.range_pct or 0.0):>9.2f}{(row.price or 0.0):>9.2f}"
              f"{(row.market_cap or 0.0) / 1e9:>9.1f}")

    if not args.apply:
        print(f"\ndry run — pass --apply to rewrite {baskets.path}")
        return 0
    changed = write_baskets(baskets.path, current.values, result, rewrite=rewrite,
                            leveraged_basket=lev_basket)
    baskets.reload()
    print(("rewrote " if changed else "unchanged ") + str(baskets.path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
