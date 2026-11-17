"""Broker data types shared by the SDK transport, the fake broker, and callers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class BrokerError(Exception):
    """Broker call failed. Reads fail closed while the gateway is down (§17.1)."""


class NotConnectedError(BrokerError):
    pass


@dataclass(frozen=True)
class Quote:
    ticker: str
    price: float
    volume: float
    timestamp: datetime
    quote_type: str = "unknown"  # realtime | delayed | synthetic | unknown (gate 1/5)


@dataclass(frozen=True)
class OrderRequest:
    ticker: str
    side: str                     # buy | sell
    quantity: float
    order_type: str               # market | marketable_limit
    client_order_id: str
    limit_price: float | None = None
    time_in_force: str = "DAY"
    extended_hours: bool = False


@dataclass(frozen=True)
class OrderStatus:
    client_order_id: str
    broker_order_id: str
    state: str                    # ORDER_STATES (frozen, S3)
    filled_qty: float = 0.0
    remaining_qty: float = 0.0
    avg_fill_price: float | None = None
    fees: float | None = None     # None = broker does not report fees (gate 4)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AccountInfo:
    cash: float
    equity: float
    buying_power: float
    market_val: float


@dataclass(frozen=True)
class Position:
    ticker: str
    quantity: float
    market_val: float
    avg_cost: float
    unrealized_pl: float


@dataclass(frozen=True)
class InstrumentInfo:
    """Static/slow-moving instrument facts used for competition eligibility.

    market_cap 0 means unknown, which fails closed. instrument_type is one of
    stock | etf | option | index | warrant | future | unknown.
    """

    ticker: str
    instrument_type: str
    market_cap: float
    sec_status: str
    suspended: bool
    lot_size: int
    timestamp: datetime