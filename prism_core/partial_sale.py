"""Selling part of a holding row while the row stays open (strategy ledger, KR/US shared).

Not wired: nothing sells through this yet (prism_core.weight_cap, the late add of prism_core.rail_add).

The strategy ledger decides and records the sale; broker accounts only mirror it with orders. The row's
micro_split block keeps what was bought and lists what was sold since in ``sold``
(prism_core.micro_split_live.held). Each sale is also one row of ``partial_sales``. It is never a
trading_history row: the readers of that table count one row per closed position.
"""
from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from decimal import ROUND_FLOOR, Decimal

from prism_core.loop_row_split import _micro_block, row_ledger_quantity
from prism_core.micro_split_live import _UPDATE_SQL, _dec, held, record

MAX_FRACTION = Decimal("0.95")  # one sale never empties a row; closing a row is the ordinary sell
_SIX = Decimal("0.000001")

TABLE = """
CREATE TABLE IF NOT EXISTS partial_sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_key TEXT NOT NULL UNIQUE,     -- market:row id:session:reason = one sale of a row per session and rule
    market TEXT NOT NULL,
    holding_id INTEGER NOT NULL,
    account_key TEXT NOT NULL,
    ticker TEXT NOT NULL,
    session TEXT NOT NULL,
    reason TEXT NOT NULL,
    allocation REAL NOT NULL,          -- slot weight sold, at cost
    entry_price REAL NOT NULL,         -- cost-weighted entry of what the row held
    sell_price REAL NOT NULL,
    profit_rate REAL NOT NULL,         -- percent, on the sold part
    shares INTEGER NOT NULL,           -- ledger shares sold
    sold_at TEXT NOT NULL
)
"""
_ROW_SQL = {"KR": "SELECT ticker, account_key, scenario FROM stock_holdings WHERE id=?",
            "US": "SELECT ticker, account_key, scenario FROM us_stock_holdings WHERE id=?"}


def sale_key(market, row_id, session, reason):
    return f"{str(market).upper()}:{int(row_id)}:{session}:{reason}"


def row_value(scenario, price):
    """Market value of what the row holds, in slots of its own unit amount; None without a ledger record."""
    block = _micro_block(scenario)
    try:
        return float(held(block)[1] * _dec(price)) if block is not None else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def apply(scenario, *, key, fraction, price, at, reason):
    """(new scenario, sale) after selling ``fraction`` of what the row holds now at ``price``."""
    updated = deepcopy(scenario)
    block = record(updated)
    if block is None:
        raise ValueError("not a micro-split holding")
    fraction = _dec(fraction)
    if fraction > MAX_FRACTION:
        raise ValueError("a partial sale leaves part of the row open")
    if any(sale.get("key") == key for sale in block.get("sold") or []):
        raise ValueError("sale already recorded")
    weight, units = held(block)
    shares = (Decimal(row_ledger_quantity(updated) or 0) * fraction).to_integral_value(rounding=ROUND_FLOOR)
    sale = {"key": key, "at": at, "reason": reason, "allocation": str((weight * fraction).quantize(_SIX)),
            "entry_price": str((weight / units).quantize(_SIX)), "price": str(_dec(price)), "shares": int(shares)}
    block.setdefault("sold", []).append(sale)
    return updated, sale


def record_sale(conn, *, market, row_id, session, fraction, price, at, reason):
    """Write one partial sale to the row and to ``partial_sales`` in one transaction and return the sale.

    None when there is nothing to sell: the row is gone, has no micro-split record, or this row was already
    sold for this session and reason (the caller then sends no order). Any other failure rolls back and raises.
    """
    market = str(market).upper()
    key = sale_key(market, row_id, session, reason)
    conn.commit()
    conn.execute(TABLE)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(_ROW_SQL[market], (int(row_id),)).fetchone()
        scenario = json.loads(row[2]) if row and row[2] else None
        block = record(scenario)
        if block is None or any(sale.get("key") == key for sale in block.get("sold") or []):
            conn.rollback()
            return None
        updated, sale = apply(scenario, key=key, fraction=fraction, price=price, at=at, reason=reason)
        entry, sold = float(sale["entry_price"]), float(sale["price"])
        conn.execute(
            "INSERT INTO partial_sales (sale_key, market, holding_id, account_key, ticker, session, reason, allocation,"
            " entry_price, sell_price, profit_rate, shares, sold_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, market, int(row_id), row[1], row[0], session, reason, float(sale["allocation"]), entry, sold,
             (sold / entry - 1) * 100, sale["shares"], at))
        conn.execute(_UPDATE_SQL[market], (json.dumps(updated, ensure_ascii=False), int(row_id)))
        conn.commit()
        return sale
    except sqlite3.IntegrityError:  # the same sale written by another process in between
        conn.rollback()
        return None
    except Exception:
        conn.rollback()
        raise
