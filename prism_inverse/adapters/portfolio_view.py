"""The live lane as the portfolio summary and the dashboard see it: ledger rows (read-only) joined with quotes.

Callers pass their own quote source; the lane's database is only read. A quote that fails or is 0 stays unknown.
"""

from __future__ import annotations

from pathlib import Path
from typing import Awaitable, Callable, Optional

from prism_inverse.adapters.sqlite_store import DEFAULT_PATH, live_rows
from prism_inverse.app.display import lane_view, mark, portfolio_block
from prism_inverse.domain.lane import ORDERED_BUY


async def portfolio_text(market: str, price_of: Callable[[str], Awaitable[float]], stock_count: int,
                         stock_trades: Optional[int] = None, stock_wins: Optional[int] = None,
                         path: Path = DEFAULT_PATH) -> str:
    """The inverse section (and the combined lines) of a market's portfolio summary; "" while the lane has no history."""
    view, prices = lane_view(market, live_rows(market, path)), {}
    for row in view["open"]:
        if row["status"] != ORDERED_BUY:
            try:
                prices[row["code"]] = await price_of(row["code"])
            except Exception:  # noqa: BLE001 - a quote failure must not drop the summary
                prices[row["code"]] = None
    return portfolio_block(mark(view, prices), stock_count, stock_trades, stock_wins)


def dashboard_block(market: str, price_of: Callable[[str], Optional[float]], path: Path = DEFAULT_PATH) -> dict:
    """{"market", "open", "closed", "stats"} for the dashboard file: labels, prices and returns only (no account,
    quantity or amount). ``price_of``: code -> last price, asked for filled rows only."""
    view = lane_view(market, live_rows(market, path))
    return mark(view, {r["code"]: price_of(r["code"]) for r in view["open"] if r["status"] != ORDERED_BUY})
