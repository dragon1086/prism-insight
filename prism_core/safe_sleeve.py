"""Safe-asset sleeve: idle cash above a cash buffer parked in listed short-term bill funds.

Stage 1 is observe-only: this module plans what would be parked or sold; nothing here places an order.
Stock buys always come first (the buffer, then the sleeve); the sleeve is not a stock slot.
"""

from __future__ import annotations

import os
from typing import Dict, Optional, Sequence, Tuple

BUFFER = 0.20          # cash kept as cash, share of account value
SKIP = 0.03            # smaller target changes (share of account value) are not traded
MIN_YIELD = 0.01       # annualised product yield below which nothing new is bought
PARTICIPATION = 0.05   # a day's trade in one product, share of its 20-session median traded value

# Allow-list per market; KRW accounts hold KRW funds, USD accounts USD funds.
PRODUCTS: Dict[str, Tuple[str, ...]] = {"KR": ("459580", "357870", "423160"), "US": ("SGOV", "BIL", "SHV")}


def mode() -> str:
    """``observe`` or ``off``. Live orders are not implemented, so any other value is off."""
    return "observe" if os.environ.get("SAFE_SLEEVE_MODE", "").strip().lower() == "observe" else "off"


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
         products: Sequence[Tuple[str, Optional[float], Optional[float]]]) -> dict:
    """Target and today's trade. ``cash`` excludes the sleeve; ``products`` = (code, traded value, yield).

    Unknown traded value or yield stays unknown: such a product is never bought, and one without a
    known traded value is not sold through either.
    """
    out = {"buffer": BUFFER * total, "target": parked, "trade": 0.0, "deferred": 0.0, "legs": [], "reason": "OK"}
    if total <= 0:
        return {**out, "reason": "NO_ACCOUNT_VALUE"}
    liquid = sorted((p for p in products if p[1]), key=lambda p: -p[1])
    buyable = [p for p in liquid if p[2] is not None and p[2] >= MIN_YIELD]
    want = max(0.0, cash + parked - BUFFER * total)
    target = want if buyable else min(want, parked)   # without a buyable product: hold or shrink, never add
    delta = target - parked
    out["target"] = target
    if abs(delta) < SKIP * total:
        blocked = not buyable and want - parked >= SKIP * total
        return {**out, "reason": _no_buy_reason(products) if blocked else "BELOW_THRESHOLD"}
    pool = buyable if delta > 0 else liquid
    if not pool:
        return {**out, "deferred": delta, "reason": "MISSING_LIQUIDITY"}
    left, legs = abs(delta), []
    for code, value, _ in pool:
        amount = min(left, PARTICIPATION * value)
        if amount > 0:
            legs.append({"code": code, "amount": amount if delta > 0 else -amount})
            left -= amount
    trade = sum(leg["amount"] for leg in legs)
    return {**out, "trade": trade, "deferred": delta - trade, "legs": legs, "reason": "CAPPED" if left > 1e-9 else "OK"}


def _no_buy_reason(products) -> str:
    if not any(p[1] for p in products):
        return "MISSING_LIQUIDITY"
    return "MISSING_YIELD" if all(p[2] is None for p in products if p[1]) else "YIELD_BELOW_MIN"
