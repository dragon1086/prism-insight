"""Safe-asset sleeve: idle cash above a cash buffer parked in listed short-term bill funds.

This module only plans; tools/safe_sleeve_observe.py records the plan and prism_core/safe_sleeve_live.py
is the order path. Stock buys always come first; the sleeve is not a stock slot.
"""

from __future__ import annotations

import os
from typing import Dict, Optional, Sequence, Tuple

# Cash band, share of account value: nothing is traded between LOW and HIGH, outside it cash goes back to BUFFER.
LOW, BUFFER, HIGH = 0.05, 0.20, 0.40
MIN_TRADE = 0.01       # smaller trades (share of account value) are not worth an order
MIN_YIELD = {"KR": 0.01, "US": 0.02}   # annualised yield below which nothing new is bought; US round trips cost more
PARTICIPATION = 0.05   # a day's trade in one product, share of its 20-session median traded value

# Allow-list per market; KRW accounts hold KRW funds, USD accounts USD funds.
PRODUCTS: Dict[str, Tuple[str, ...]] = {"KR": ("459580", "357870", "423160"), "US": ("SGOV", "BIL", "SHV")}


def mode() -> str:
    """``live``, ``observe`` or ``off``; anything unrecognised is off."""
    raw = os.environ.get("SAFE_SLEEVE_MODE", "").strip().lower()
    return raw if raw in ("live", "observe") else "off"


def live_accounts(market: str, raw: Optional[str] = None) -> Tuple[str, ...]:
    """Account names switched on, from ``SAFE_SLEEVE_LIVE_ACCOUNTS=KR:name,US:name``: none unless the mode is live."""
    if raw is None:
        raw = os.environ.get("SAFE_SLEEVE_LIVE_ACCOUNTS", "") if mode() == "live" else ""
    pairs = (item.partition(":") for item in raw.split(","))
    return tuple(name.strip() for m, _, name in pairs if m.strip().upper() == market.upper() and name.strip())


def max_share(market: str, raw: Optional[str] = None) -> float:
    """Ceiling on these funds as a share of account value, from ``SAFE_SLEEVE_MAX_SHARE``: ``0.05`` for both markets
    or ``KR:0.4,US:0.05``. A market that is unset, malformed or named twice gets 0, no buys."""
    if raw is None:
        raw = os.environ.get("SAFE_SLEEVE_MAX_SHARE", "")
    if ":" in raw:
        named = [value for m, _, value in (item.partition(":") for item in raw.split(","))
                 if m.strip().upper() == market.upper()]
        raw = named[0] if len(named) == 1 else ""
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return value if 0 < value <= 1 else 0.0


def markets() -> Tuple[str, ...]:
    raw = os.environ.get("SAFE_SLEEVE_MARKETS", "KR,US")
    return tuple(m.strip().upper() for m in raw.split(",") if m.strip())


def split_rows(market: str, rows: Sequence[dict]) -> Tuple[list, list]:
    """(stock rows, sleeve rows) of a broker portfolio, KR or US row shape. The sleeve is waiting money, not stocks."""
    stocks, parked = [], []
    for row in rows or ():
        code = str(row.get("ticker") or row.get("stock_code") or "").upper()
        (parked if code in PRODUCTS[market.upper()] else stocks).append(row)
    return stocks, parked


def value_and_profit(rows: Sequence[dict]) -> Tuple[float, float, float]:
    """(value, profit, profit % of cost) of broker rows or dashboard rows."""
    value = sum(r.get("eval_amount", r.get("value", 0)) or 0 for r in rows)
    profit = sum(r.get("profit_amount", r.get("profit", 0)) or 0 for r in rows)
    cost = value - profit
    return value, profit, profit / cost * 100 if cost > 0 else 0.0


def plan(total: float, cash: float, parked: float,
         products: Sequence[Tuple[str, Optional[float], Optional[float]]],
         *, min_yield: float, room: float = float("inf")) -> dict:
    """Target and today's trade. ``cash`` excludes the sleeve; ``products`` = (code, traded value, yield);
    ``room`` is the most that may still be bought.

    Unknown traded value or yield stays unknown: such a product is never bought, and one without a
    known traded value is not sold through either.
    """
    out = {"buffer": BUFFER * total, "target": parked, "trade": 0.0, "deferred": 0.0, "legs": [], "pool": [],
           "reason": "OK"}
    if total <= 0:
        return {**out, "reason": "NO_ACCOUNT_VALUE"}
    if LOW * total <= cash <= HIGH * total:
        return {**out, "reason": "IN_BAND"}
    delta = BUFFER * total - cash
    if delta > 0:
        delta = -min(parked, delta)
    else:
        delta = min(-delta, max(0.0, room))
    if abs(delta) < MIN_TRADE * total:
        return {**out, "reason": "BELOW_THRESHOLD"}
    pool = sorted((p for p in products if p[1]), key=lambda p: -p[1])
    if delta > 0:
        pool = [p for p in pool if p[2] is not None and p[2] >= min_yield]
        if not pool:
            return {**out, "reason": _no_buy_reason(products)}
    out["target"] = parked + delta
    if not pool:
        return {**out, "deferred": delta, "reason": "MISSING_LIQUIDITY"}
    left, legs = abs(delta), []
    for code, value, _ in pool:
        amount = min(left, PARTICIPATION * value)
        if amount > 0:
            legs.append({"code": code, "amount": amount if delta > 0 else -amount})
            left -= amount
    trade = sum(leg["amount"] for leg in legs)
    return {**out, "trade": trade, "deferred": delta - trade, "legs": legs, "pool": pool,
            "reason": "CAPPED" if left > 1e-9 else "OK"}


def _no_buy_reason(products) -> str:
    if not any(p[1] for p in products):
        return "MISSING_LIQUIDITY"
    return "MISSING_YIELD" if all(p[2] is None for p in products if p[1]) else "YIELD_BELOW_MIN"
