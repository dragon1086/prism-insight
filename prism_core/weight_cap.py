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


SLOTS = Decimal(10)  # the strategy book at the start of a season, in that season's slots


def season_start(session):
    """First day of the session's season: the unit amount is set anew every January 1 (user decision 2026-12-20)."""
    return f"{str(session)[:4]}-01-01"


def _row_flows(row, start):
    """One row in its own slots: (weight/price units held at the season start, cost bought since, proceeds of
    partial sales since, units held now)."""
    from prism_core.micro_split_live import held, leg_weight, record
    from prism_core.slot_weight import slot_fraction

    scenario = row["scenario"]
    block = record(scenario)
    if block is None:  # a legacy row: its slot fraction at buy_price
        weight = Decimal(str(slot_fraction(scenario)))
        units = weight / Decimal(str(row["buy_price"]))
        before = str(row["buy_date"])[:10] < start
        return (units if before else Decimal(0)), (Decimal(0) if before else weight), Decimal(0), units

    def old(item):
        return str(item["at"])[:10] < start

    sold = block.get("sold") or []
    carried = (sum((leg_weight(leg) / Decimal(leg["price"]) for leg in block["legs"] if old(leg)), Decimal(0))
               - sum((Decimal(s["allocation"]) / Decimal(s["entry_price"]) for s in sold if old(s)), Decimal(0)))
    cost = sum((leg_weight(leg) for leg in block["legs"] if not old(leg)), Decimal(0))
    proceeds = sum((Decimal(s["allocation"]) / Decimal(s["entry_price"]) * Decimal(s["price"])
                    for s in sold if not old(s)), Decimal(0))
    return carried, cost, proceeds, held(block)[1]


def ledger(open_rows, closed_rows, prices, start_prices, *, start, unit):
    """(the strategy ledger's value, {row id: value of an open row}), both in this season's slots; None when unknown.

    User decision 2026-12-28: the ledger is this season's ten slots plus this season's profit and loss, never
    a broker balance. Profit and loss is counted as money flows since ``start``: what the open rows are worth
    now, plus what was sold, minus what was bought, minus what the rows carried into the season were worth at
    its start (``start_prices``: the last close before it, by ticker). A row bought under another unit amount
    weighs its own amount over ``unit``. Rows: dicts with id, ticker, scenario (dict), buy_price, buy_date;
    closed rows (sold on or after ``start``) also sell_price. A missing price, start price or unit is unknown.
    """
    from prism_core.micro_split_live import record

    try:
        unit, flow, values = Decimal(str(unit)), Decimal(0), {}
        if unit <= 0:
            return None
        for row, closed in [(r, False) for r in open_rows] + [(r, True) for r in closed_rows]:
            block = record(row["scenario"])
            scale = Decimal(str(block["unit_amount"])) / unit if block is not None else Decimal(1)
            carried, cost, proceeds, units = _row_flows(row, start)
            price = Decimal(str(row["sell_price"] if closed else prices[row["ticker"]]))
            worth = units * price
            if carried > 0:
                cost += carried * Decimal(str(start_prices[row["ticker"]]))
            if not closed:
                values[row["id"]] = scale * worth
            flow += scale * (proceeds + worth - cost)  # sold at ``sell_price``, or still worth it
        total = SLOTS + flow
        return (total, values) if total.is_finite() and total > 0 else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def decide(open_rows, closed_rows, prices, start_prices, *, start, unit):
    """Partial sales the cap asks for now: [{row_id, ticker, fraction, price, weight, ledger}], [] when unknown.

    ``fraction`` is the share of the row to sell (prism_core.partial_sale rounds it down to whole shares)."""
    known = ledger(open_rows, closed_rows, prices, start_prices, start=start, unit=unit)
    if known is None:
        return []
    total, values = known
    sales = []
    for ticker in sorted({row["ticker"] for row in open_rows}):
        rows = {row["id"]: values[row["id"]] for row in open_rows if row["ticker"] == ticker}
        cut = trim(rows, total)
        if cut:
            sales.append({"row_id": cut[0], "ticker": ticker, "fraction": cut[1] / rows[cut[0]],
                          "price": prices[ticker], "weight": float(sum(rows.values()) / total),
                          "ledger": float(total)})
    return sales
