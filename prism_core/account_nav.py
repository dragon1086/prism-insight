"""Daily account valuation ledger and time-weighted return (public performance basis).

One row per market per trading day: the primary account's trade-date total assets after the
close. External deposits/withdrawals are not exposed by the KIS Open API, so they are inferred:

    flow = (cash_t - cash_prev) + bought_amount - sold_amount

where bought/sold amounts come from the day's holding-quantity changes priced at recent
execution prices. Fees, taxes and dividends leave a small residual; residuals below
FLOW_MIN_RATIO of the previous total stay in the return (net of costs), larger ones count as a
flow. A manual flow always wins. An unknown flow stays None and stops the return chain.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, Iterable, List, Optional

FLOW_MIN_RATIO = 0.005

SCHEMA = """
CREATE TABLE IF NOT EXISTS account_nav_daily (
    market TEXT NOT NULL,
    date TEXT NOT NULL,
    currency TEXT NOT NULL,
    total_assets REAL NOT NULL,
    cash REAL NOT NULL,
    holdings_value REAL NOT NULL,
    unrealized_pnl REAL,
    bought_amount REAL,
    sold_amount REAL,
    flow_residual REAL,
    external_flow REAL,
    flow_source TEXT NOT NULL,
    holdings_json TEXT NOT NULL,
    note TEXT,
    captured_at TEXT NOT NULL,
    PRIMARY KEY (market, date)
)
"""


COLUMNS = ("market", "date", "currency", "total_assets", "cash", "holdings_value", "unrealized_pnl",
           "bought_amount", "sold_amount", "flow_residual", "external_flow", "flow_source", "holdings_json",
           "note", "captured_at")
UPSERT_SQL = ("INSERT OR REPLACE INTO account_nav_daily (market, date, currency, total_assets, cash, holdings_value, "
              "unrealized_pnl, bought_amount, sold_amount, flow_residual, external_flow, flow_source, holdings_json, "
              "note, captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(SCHEMA)


def trade_amounts(prev_holdings: Dict[str, Dict[str, float]], holdings: Dict[str, Dict[str, float]],
                  exec_prices: Dict[tuple, float]) -> tuple[float, float, List[str]]:
    """Bought/sold amounts from quantity changes. exec_prices maps (code, 'buy'|'sell') to the latest
    execution price; a missing price falls back to the holding's close price and is listed."""
    bought = sold = 0.0
    fallbacks: List[str] = []
    for code in sorted(set(prev_holdings) | set(holdings)):
        before = prev_holdings.get(code, {})
        after = holdings.get(code, {})
        diff = float(after.get("quantity", 0)) - float(before.get("quantity", 0))
        if diff == 0:
            continue
        side = "buy" if diff > 0 else "sell"
        price = exec_prices.get((code, side))
        if price is None:
            price = float((after or before).get("price", 0))
            fallbacks.append(f"{code}:{side}")
        if diff > 0:
            bought += diff * price
        else:
            sold += -diff * price
    return bought, sold, fallbacks


def classify_flow(residual: float, prev_total: float, min_ratio: float = FLOW_MIN_RATIO) -> float:
    return residual if prev_total > 0 and abs(residual) >= min_ratio * prev_total else 0.0


def load_rows(conn: sqlite3.Connection, market: str, since: Optional[str] = None) -> List[Dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    cur = conn.execute("SELECT * FROM account_nav_daily WHERE market = ? AND date >= ? ORDER BY date",
                       (market, since or ""))
    return [dict(r) for r in cur]


def twr_curve(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Cumulative time-weighted return from the first row (the base). Flow is taken at the end of
    the day: r_t = (V_t - F_t) / V_prev - 1. Stops before the first row whose flow is unknown."""
    out: List[Dict[str, Any]] = []
    prev = None
    growth = 1.0
    for row in rows:
        if prev is not None:
            flow = row.get("external_flow")
            if flow is None or prev["total_assets"] <= 0:
                break
            growth *= (row["total_assets"] - flow) / prev["total_assets"]
        out.append({"date": row["date"], "total_assets": row["total_assets"],
                    "external_flow": row.get("external_flow") or 0.0, "twr_pct": (growth - 1) * 100})
        prev = row
    return out


def max_drawdown_pct(curve: List[Dict[str, Any]]) -> float:
    peak = 1.0
    worst = 0.0
    for point in curve:
        g = 1 + point["twr_pct"] / 100
        peak = max(peak, g)
        worst = min(worst, g / peak - 1)
    return worst * 100


def holdings_from_portfolio(portfolio: List[Dict[str, Any]], code_key: str) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {}
    for item in portfolio:
        code = str(item.get(code_key) or "").strip()
        qty = float(item.get("quantity") or 0)
        if not code or qty <= 0:
            continue
        out[code] = {"quantity": qty, "avg_price": float(item.get("avg_price") or 0),
                     "price": float(item.get("current_price") or 0),
                     "value": float(item.get("eval_amount") or 0)}
    return out


def dumps_holdings(holdings: Dict[str, Dict[str, float]]) -> str:
    return json.dumps(holdings, sort_keys=True, ensure_ascii=False)
