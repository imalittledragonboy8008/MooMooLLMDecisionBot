"""Basket classification surface (plan P1): assignments, sector/theme labels,
and static ETF look-through holdings.

Split from config.yaml on purpose: this file holds *classification* (which
ticker belongs to which basket, what sector it is, what an ETF owns), while
every numeric knob lives in the hot-reloaded `leaderboard:` config block. Both
files hot-reload; a bad edit keeps the last good snapshot rather than silently
reclassifying the universe mid-session.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from .config import ConfigError, _load_yaml, config_hash, default_root

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASKETS_PATH = REPO_ROOT / "config" / "baskets.yaml"
_BUNDLED_BASKETS = Path(__file__).resolve().parent / "_defaults" / "baskets.yaml"


def resolve_baskets_path(config) -> Path:
    raw = config.get("leaderboard.baskets_file", "config/baskets.yaml")
    path = Path(raw)
    if path.is_absolute():
        return path
    candidate = default_root() / path
    if candidate.exists() or raw != "config/baskets.yaml":
        return candidate
    # installed wheel without a checkout: fall back to the bundled default copy
    return _BUNDLED_BASKETS if _BUNDLED_BASKETS.exists() else candidate


def _validate(values: dict[str, Any], path: Path) -> None:
    baskets = values.get("baskets")
    if not isinstance(baskets, dict) or not baskets:
        raise ConfigError(f"baskets must be a non-empty mapping: {path}")
    for name, spec in baskets.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("tickers"), list):
            raise ConfigError(f"basket {name!r} needs a tickers list: {path}")
        for ticker in spec["tickers"]:
            if not isinstance(ticker, str) or not ticker:
                raise ConfigError(f"basket {name!r} has a non-string ticker: {path}")
    for key in ("labels", "etf_holdings"):
        node = values.get(key, {})
        if not isinstance(node, dict):
            raise ConfigError(f"{key} must be a mapping: {path}")
    for ticker, node in (values.get("etf_holdings") or {}).items():
        weights = node.get("weights") if isinstance(node, dict) else None
        if not isinstance(weights, dict):
            raise ConfigError(f"etf_holdings.{ticker} needs a weights mapping: {path}")
        for held, weight in weights.items():
            if not isinstance(weight, (int, float)) or not 0 <= weight <= 1:
                raise ConfigError(
                    f"etf_holdings.{ticker}.{held} weight must be in [0,1]: {path}")


class BasketSnapshot:
    """Immutable classification for one cycle."""

    def __init__(self, values: dict[str, Any]):
        self._values = values
        self.hash = config_hash(values)
        self.baskets: dict[str, tuple[str, ...]] = {
            name: tuple(dict.fromkeys(spec.get("tickers") or []))
            for name, spec in (values.get("baskets") or {}).items()
        }
        self._labels: dict[str, dict] = values.get("labels") or {}
        self._holdings: dict[str, dict] = values.get("etf_holdings") or {}

    @property
    def values(self) -> dict[str, Any]:
        return self._values

    def basket_names(self) -> tuple[str, ...]:
        return tuple(self.baskets)

    def tickers(self) -> tuple[str, ...]:
        """The trading universe: every basket member, deduplicated."""
        seen: dict[str, None] = {}
        for members in self.baskets.values():
            for ticker in members:
                seen.setdefault(ticker, None)
        return tuple(sorted(seen))

    def baskets_for(self, ticker: str) -> tuple[str, ...]:
        return tuple(name for name, members in self.baskets.items() if ticker in members)

    def labels(self, ticker: str) -> dict[str, Any]:
        return dict(self._labels.get(ticker) or {})

    def sector(self, ticker: str) -> str | None:
        return self._labels.get(ticker, {}).get("sector")

    def theme(self, ticker: str) -> str | None:
        return self._labels.get(ticker, {}).get("theme")

    def holdings(self, ticker: str) -> dict[str, float]:
        node = self._holdings.get(ticker) or {}
        return {str(k): float(v) for k, v in (node.get("weights") or {}).items()}

    def holdings_as_of(self, ticker: str) -> str | None:
        return (self._holdings.get(ticker) or {}).get("as_of")

    def holdings_coverage(self, ticker: str) -> float | None:
        value = (self._holdings.get(ticker) or {}).get("coverage")
        return float(value) if isinstance(value, (int, float)) else None

    def etf_tickers(self) -> tuple[str, ...]:
        return tuple(sorted(self._holdings))

    def as_dict(self) -> dict[str, Any]:
        return {"hash": self.hash, "baskets": {k: list(v) for k, v in self.baskets.items()}}


class BasketManager:
    """Hot reload with last-good retention, mirroring ConfigManager."""

    def __init__(self, path: Path | str = DEFAULT_BASKETS_PATH):
        self.path = Path(path)
        self._snapshot: BasketSnapshot | None = None
        self._mtime: float | None = None
        self.reload()

    def reload(self) -> BasketSnapshot:
        try:
            values = _load_yaml(self.path)
        except OSError as exc:
            raise ConfigError(f"baskets file unreadable: {self.path}") from exc
        _validate(values, self.path)
        self._snapshot = BasketSnapshot(values)
        self._mtime = self.path.stat().st_mtime
        return self._snapshot

    def current(self) -> BasketSnapshot:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            log.error("baskets file missing: %s — keeping last good classification", self.path)
            if self._snapshot is None:
                raise ConfigError(f"baskets file unavailable: {self.path}")
            return self._snapshot
        if self._snapshot is None or mtime != self._mtime:
            try:
                snap = self.reload()
                log.info("baskets reloaded hash=%s", snap.hash[:12])
                return snap
            except (ConfigError, yaml.YAMLError, OSError, TypeError, ValueError) as exc:
                log.error("baskets reload failed (%s) — keeping last good classification", exc)
                if self._snapshot is None:
                    raise
        return self._snapshot