"""Partial sale of an open row in the strategy ledger (prism_core.partial_sale); nothing sells through it yet."""
import json
import sqlite3

import pytest

from prism_core import micro_split_live as live
from prism_core import partial_sale, weight_cap
from prism_core.loop_row_split import row_ledger_quantity
from prism_core.slot_weight import slot_fraction


def _row(allocation="0.5", price="100"):
    return {"micro_split": {"contract": live.CONTRACT, "market": "US", "unit_amount": "1000", "allocation": allocation,
                            "legs": [{"kind": "INITIAL", "allocation": allocation, "price": price, "at": "t0"}]}}


def _sell(scenario, fraction="0.4", price=200, key="US:1:2026-12-28:WEIGHT_CAP_TRIM"):
    return partial_sale.apply(scenario, key=key, fraction=fraction, price=price, at="t1", reason=weight_cap.REASON)


def test_a_row_without_a_sale_reads_as_before():
    row = _row()
    assert slot_fraction(row) == 0.5 and row_ledger_quantity(row) == 5
    assert partial_sale.row_value(row, 200) == pytest.approx(1.0)       # 0.5 slot bought at 100, now 200
    assert partial_sale.row_value({}, 200) is None and partial_sale.row_value("{}", 200) is None


def test_a_sale_leaves_the_row_open_with_less():
    row = _row()
    sold_row, sale = _sell(row)
    assert row == _row()                                                # the input is not changed
    assert sale["allocation"] == "0.200000" and sale["entry_price"] == "100.000000" and sale["shares"] == 2
    assert slot_fraction(sold_row) == pytest.approx(0.3) and live.used_slots([sold_row]) == pytest.approx(0.3)
    assert row_ledger_quantity(sold_row) == 3
    assert partial_sale.row_value(sold_row, 200) == pytest.approx(0.6)
    assert live.allocation(sold_row) == 0.5                             # the add rules still see what was bought


def test_a_second_sale_takes_its_share_of_what_is_left():
    once, _ = _sell(_row())
    twice, sale = _sell(once, fraction="0.5", key="US:1:2026-12-29:WEIGHT_CAP_TRIM")
    assert sale["allocation"] == "0.150000" and sale["shares"] == 1     # half of 0.3 slot, half of 3 shares
    assert slot_fraction(twice) == pytest.approx(0.15) and row_ledger_quantity(twice) == 2


def test_refused_sales():
    once, _ = _sell(_row())
    with pytest.raises(ValueError, match="already recorded"):
        _sell(once)
    with pytest.raises(ValueError, match="leaves part"):
        _sell(_row(), fraction="0.96")
    with pytest.raises(ValueError, match="not a micro-split"):
        _sell({})


def test_an_add_after_a_sale_averages_what_is_held():
    sold_row, _ = _sell(_row())                                         # holds 0.3 slot at 100
    added, average = live.apply_add(sold_row, delta="0.3", price=200, at="t2", bar_end="b1")
    assert added["micro_split"]["allocation"] == "0.8"                  # bought, for the next add's size
    assert slot_fraction(added) == pytest.approx(0.6)
    assert average == pytest.approx(0.6 / (0.3 / 100 + 0.3 / 200))      # not the 123.08 of all legs ever bought
    plain, average = live.apply_add(_row(), delta="0.3", price=200, at="t2", bar_end="b1")
    assert average == pytest.approx(float(live.weighted_entry(plain["micro_split"]["legs"])))


def test_the_weight_cap_decision_becomes_a_fraction_of_the_row():
    row = _row(allocation="1", price="100")
    value = partial_sale.row_value(row, 400)                            # 4 slots of a 10-slot ledger
    row_id, slots = weight_cap.trim({7: value}, 10)
    sold_row, sale = _sell(row, fraction=slots / weight_cap.Decimal(str(value)), price=400)
    assert row_id == 7 and sale["allocation"] == "0.125000"             # 0.5 slot of value = an eighth of the row
    assert partial_sale.row_value(sold_row, 400) == pytest.approx(3.5)  # back at 35 % of the ledger


def _db(scenario):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE us_stock_holdings (id INTEGER PRIMARY KEY, ticker TEXT, account_key TEXT, scenario TEXT)")
    conn.execute("INSERT INTO us_stock_holdings VALUES (1, 'NVDA', 'acct', ?)", (json.dumps(scenario),))
    conn.execute("INSERT INTO us_stock_holdings VALUES (2, 'AAPL', 'acct', '{}')")
    conn.commit()
    return conn


def test_record_sale_writes_the_row_and_the_table_once():
    conn = _db(_row())
    args = dict(market="us", session="2026-12-28", fraction="0.4", price=200, at="t1", reason=weight_cap.REASON)
    sale = partial_sale.record_sale(conn, row_id=1, **args)
    assert sale["key"] == "US:1:2026-12-28:WEIGHT_CAP_TRIM" and sale["shares"] == 2
    stored = json.loads(conn.execute("SELECT scenario FROM us_stock_holdings WHERE id=1").fetchone()[0])
    assert slot_fraction(stored) == pytest.approx(0.3)
    assert partial_sale.record_sale(conn, row_id=1, **args) is None     # the same row, session and rule again
    assert partial_sale.record_sale(conn, row_id=2, **args) is None     # a row without a ledger record
    assert partial_sale.record_sale(conn, row_id=9, **args) is None     # a row that is gone
    rows = conn.execute("SELECT ticker, account_key, allocation, entry_price, sell_price, profit_rate, shares "
                        "FROM partial_sales").fetchall()
    assert rows == [("NVDA", "acct", 0.2, 100.0, 200.0, 100.0, 2)]


def test_record_sale_rolls_back_a_sale_it_cannot_write():
    conn = _db(_row())
    with pytest.raises(ValueError):
        partial_sale.record_sale(conn, market="US", row_id=1, session="s", fraction="0.99", price=200, at="t1",
                                 reason=weight_cap.REASON)
    assert conn.execute("SELECT COUNT(*) FROM partial_sales").fetchone()[0] == 0 and not conn.in_transaction
