"""Per-stock weight cap (US): one stock never stays above CAP of the strategy ledger. Pure, no I/O.

Everything is read from the strategy ledger, in slots; a broker account only mirrors the result. Judged
once per session in the close phase (that price counts as the close): the open rows of one ticker are
worth ``sum(values)`` (each row's slots at the close-phase price); when that is more than CAP x the
ledger's value (its slots plus the cumulative profit and loss, realized and open) and the excess is at
least MIN_EXCESS of one slot, the excess is sold in the same close phase. The largest row of the ticker
is trimmed, never more than MAX_ROW_SHARE of it, and the row stays open with its seat, stops and exit
rules. Nothing buys the trimmed part back: add rules keep reading the row's allocation as it was bought,
and the weight falling under CAP again triggers no purchase. Off unless WEIGHT_CAP_MARKETS names the
market.
"""
from __future__ import annotations

import os
from decimal import Decimal

SWITCH, DEFAULT_MARKETS = "WEIGHT_CAP_MARKETS", ""
CAP = Decimal("0.35")
MIN_EXCESS = Decimal("0.1")  # in slots: smaller excesses wait
MAX_ROW_SHARE = Decimal("0.95")
REASON = "WEIGHT_CAP_TRIM"


def markets():
    return {m.strip().upper() for m in os.getenv(SWITCH, DEFAULT_MARKETS).split(",") if m.strip()}


def enabled(market):
    return str(market).upper() in markets()


def trim(row_values, ledger_value):
    """(row id, slots to sell) for one ticker, or None.

    ``row_values`` maps the ticker's open rows to their value in slots at the close-phase price and
    ``ledger_value`` is the whole ledger in slots. An unknown or non-positive input never trims.
    """
    try:
        values = {row: Decimal(str(value)) for row, value in row_values.items()}
        ledger = Decimal(str(ledger_value))
    except (ArithmeticError, TypeError, ValueError):
        return None
    if not all(number.is_finite() for number in (*values.values(), ledger)):
        return None
    values = {row: value for row, value in values.items() if value > 0}
    if not values or ledger <= 0:
        return None
    excess = sum(values.values()) - CAP * ledger
    if excess < MIN_EXCESS:
        return None
    row = max(values, key=values.get)
    return row, min(excess, MAX_ROW_SHARE * values[row])
