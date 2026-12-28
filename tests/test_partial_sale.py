"""Partial sale of an open row (prism_core.partial_sale): ledger, order, message, signal; no rule calls it yet."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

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
    assert sale["allocation"] == "0.100000" and sale["shares"] == 1     # half of 3 shares is 1: a third of 0.3 slot
    assert slot_fraction(twice) == pytest.approx(0.2) and row_ledger_quantity(twice) == 2


def test_refused_sales():
    once, _ = _sell(_row())
    with pytest.raises(ValueError, match="already recorded"):
        _sell(once)
    with pytest.raises(ValueError, match="leaves part"):
        _sell(_row(), fraction="0.96")
    with pytest.raises(ValueError, match="not a micro-split"):
        _sell({})
    with pytest.raises(ValueError, match="less than one share"):
        _sell(_row(), fraction="0.19")                                  # 0.95 of 5 shares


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
    assert row_id == 7 and slots / weight_cap.Decimal(str(value)) == weight_cap.Decimal("0.125")
    assert sale["shares"] == 1 and sale["allocation"] == "0.100000"     # an eighth of 10 shares, rounded down
    assert partial_sale.row_value(sold_row, 400) == pytest.approx(3.6)  # within a share of 35 % of the ledger


def _db(scenario):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE us_stock_holdings (id INTEGER PRIMARY KEY, ticker TEXT, account_key TEXT, "
                 "scenario TEXT, company_name TEXT)")
    conn.execute("INSERT INTO us_stock_holdings VALUES (1, 'NVDA', 'acct', ?, 'Nvidia')", (json.dumps(scenario),))
    conn.execute("INSERT INTO us_stock_holdings VALUES (2, 'AAPL', 'acct', '{}', 'Apple')")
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
    assert partial_sale.record_sale(conn, row_id=1, **dict(args, session="2026-12-29", fraction="0.3")) is None  # 0.9 share
    rows = conn.execute("SELECT ticker, account_key, allocation, entry_price, sell_price, profit_rate, shares "
                        "FROM partial_sales").fetchall()
    assert rows == [("NVDA", "acct", 0.2, 100.0, 200.0, 100.0, 2)]


def test_record_sale_rolls_back_a_sale_it_cannot_write():
    conn = _db(_row())
    with pytest.raises(ValueError):
        partial_sale.record_sale(conn, market="US", row_id=1, session="s", fraction="0.99", price=200, at="t1",
                                 reason=weight_cap.REASON)
    assert conn.execute("SELECT COUNT(*) FROM partial_sales").fetchone()[0] == 0 and not conn.in_transaction


class _Trading:
    open, result, calls = True, {"success": True, "status": "submitted", "quantity": 2, "intent_id": "i1"}, []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def is_market_open(self):
        return _Trading.open

    async def execute_sell(self, ticker, **kwargs):
        _Trading.calls.append((ticker, kwargs))
        return dict(_Trading.result)


@pytest.fixture
def sold(monkeypatch):
    """(agent, emitted events, published signals, run) on a US row of 5 shares bought at 100."""
    from observability import events
    from prism_core import execution_service

    conn = _db(_row())
    agent = SimpleNamespace(conn=conn, db_path=":memory:", message_queue=[], _msg_types=[],
                            account_configs=[{"account_key": "acct", "name": "primary"},
                                             {"account_key": "other", "name": "second"}],
                            _set_active_account=lambda account: None)
    emitted, signals = [], []

    async def publish(**kwargs):
        signals.append(kwargs)

    monkeypatch.setattr(events, "emit_event", lambda name, **kw: emitted.append((name, kw)))
    monkeypatch.setattr(execution_service.ExecutionService, "us", _Trading, raising=False)
    monkeypatch.setattr(partial_sale, "publish_signal", publish)
    monkeypatch.setattr(_Trading, "open", True)
    monkeypatch.setattr(_Trading, "result", {"success": True, "status": "submitted", "quantity": 2, "intent_id": "i1"})
    _Trading.calls.clear()

    def run(**kwargs):
        args = dict(market="US", row_id=1, fraction="0.4", price=200, session="2026-12-28", now="t1",
                    reason=weight_cap.REASON, why="한 종목 비중 상한 35% 초과분")
        return asyncio.run(partial_sale.execute(agent, **dict(args, **kwargs)))

    return agent, emitted, signals, run


def _stored(agent, row_id=1):
    return json.loads(agent.conn.execute("SELECT scenario FROM us_stock_holdings WHERE id=?", (row_id,)).fetchone()[0])


def test_execute_records_the_ledger_then_orders_the_shares_and_reports(sold):
    agent, emitted, signals, run = sold
    result = run()
    assert result["status"] == "SOLD" and result["ordered_shares"] == 2
    (ticker, order), = _Trading.calls
    intent = order["intent"]
    assert ticker == "NVDA" and order["quantity"] == 2 and intent.side == "SELL" and intent.quantity == 2
    assert intent.source == "partial_sale" and intent.source_position_id is None   # never the closing order's key
    assert slot_fraction(_stored(agent)) == pytest.approx(0.3) and row_ledger_quantity(_stored(agent)) == 3
    (text,) = agent.message_queue
    assert "일부 매도" in text and "보유 주식의 40.0%" in text and "+100.0%" in text and "남은 비중: 30%" in text
    assert "상한 35%" in text and "주문 접수" in text
    (signal,) = signals
    assert signal["fields"]["sell_fraction"] == 0.4 and signal["fields"]["position_id"] == "legacy:US:1"
    assert signal["fields"]["signal_id"] == intent.source_decision_id
    (name, event), = emitted
    assert name == "exit.partial_executed" and event["position_id"] == "legacy:US:1"
    assert event["attributes"]["shares"] == 2 and event["attributes"]["profit_rate"] == pytest.approx(100.0)
    # The same row, session and rule again: nothing more is recorded, ordered or sent.
    assert run()["status"] == "NOTHING_TO_SELL"
    assert len(_Trading.calls) == len(agent.message_queue) == len(signals) == len(emitted) == 1


def test_execute_skips_what_it_cannot_sell(sold):
    agent, emitted, signals, run = sold
    assert run(row_id=9)["status"] == "ROW_MISSING"
    assert run(row_id=2)["status"] == "NOTHING_TO_SELL"                 # no ledger record
    assert run(fraction="0.19")["status"] == "NOTHING_TO_SELL"          # under one share: judged again tomorrow
    agent.conn.execute("UPDATE us_stock_holdings SET account_key='gone' WHERE id=1")
    assert run()["status"] == "ACCOUNT_UNKNOWN"
    assert _Trading.calls == [] and agent.message_queue == [] and signals == [] and emitted == []
    assert agent.conn.execute("SELECT COUNT(*) FROM partial_sales").fetchone()[0] == 0


@pytest.mark.parametrize("market_open,result,wording", [
    (False, None, "정규장이 아니라"),
    (True, {"success": False, "intent_status": "FAILED", "message": "rejected"}, "접수되지 않았습니다"),
])
def test_a_sale_without_an_order_stays_in_the_ledger_and_keeps_its_shares(sold, monkeypatch, market_open, result,
                                                                          wording):
    agent, emitted, signals, run = sold
    monkeypatch.setattr(_Trading, "open", market_open)
    monkeypatch.setattr(_Trading, "result", result)
    assert run()["ordered_shares"] == 0
    assert len(_Trading.calls) == (1 if market_open else 0)             # a closed US market never queues the order
    stored = _stored(agent)
    assert slot_fraction(stored) == pytest.approx(0.3)                  # the strategy ledger sold
    assert row_ledger_quantity(stored) == 5                             # the account did not: they go with the exit
    assert agent.conn.execute("SELECT shares FROM partial_sales").fetchone()[0] == 0
    assert wording in agent.message_queue[0] and signals[0]["fields"]["trade_success"] is False
    assert emitted[0][1]["attributes"]["ordered_shares"] == 0


def test_a_secondary_account_sells_without_a_second_message_or_signal(sold):
    agent, emitted, signals, run = sold
    agent.conn.execute("UPDATE us_stock_holdings SET account_key='other' WHERE id=1")
    assert run()["status"] == "SOLD" and len(_Trading.calls) == 1 and _Trading.calls[0][1]["intent"].account_id == "other"
    assert agent.message_queue == [] and signals == [] and len(emitted) == 1


def test_displays_say_what_is_held_and_what_the_sales_realized():
    sold_row, _ = _sell(_row())                                         # 0.5 slot at 100, 0.2 of it sold at 200
    assert live.display(sold_row) == "비중 30% (50%에서 일부 매도 1회)"
    line = live.allocation_line(sold_row, profit_rate=50.0, market="US", language="ko")
    assert "슬롯 기준 손익 +15.00%" in line and "일부 매도 실현 손익 +20.00%(슬롯 기준)" in line
    fields = live.dashboard_fields(sold_row, buy_price=100, current_price=150)
    assert fields["allocation"] == pytest.approx(0.3) and fields["average_entry"] == pytest.approx(100)
    assert fields["partial_sale_count"] == 1 and fields["partial_sale_profit"] == pytest.approx(20.0)
    assert fields["slot_profit_rate"] == pytest.approx(35.0)            # 15 still held + 20 realized
    assert fields["partial_sales"][0]["profit_rate"] == pytest.approx(100.0)
    assert "partial_sale_count" not in live.dashboard_fields(_row(), buy_price=100, current_price=150)
    assert live.rows_cost_weighted_entry([(100, sold_row), (300, {})]) == pytest.approx(1.3 / (0.3 / 100 + 1 / 300))


def test_a_closed_row_counts_once_with_the_sold_parts_in_its_return(tmp_path):
    from prism_core.sell_message import return_line
    from prism_core.slot_weight import weighted_profit_rate

    sold_row, _ = _sell(_row())                                         # 0.2 slot sold at +100 %, 0.3 slot left
    assert live.position_profit_rate(50.0, sold_row) == pytest.approx((50 * 0.3 + 100 * 0.2) / 0.5)   # 70 %
    assert live.position_profit_rate(50.0, _row()) == 50.0 and live.position_profit_rate(50.0, "not json") == 50.0
    conn = _db(sold_row)
    entry, closed = live.exit_basis(conn.cursor(), "US", [1], "{}")
    assert entry == pytest.approx(100) and json.loads(conn.execute(
        "SELECT scenario FROM us_stock_holdings WHERE id=1").fetchone()[0]) == sold_row   # the open row is untouched
    assert slot_fraction(closed) == 0.5                                 # the trade weighs all it bought again
    assert weighted_profit_rate(70.0, closed) == pytest.approx(35.0)    # = 15 on the rest + 20 on the sold part
    assert row_ledger_quantity(closed) == 3                             # the closing order still sells what is left
    assert live.dashboard_fields(closed, buy_price=100, current_price=150)["slot_profit_rate"] == pytest.approx(35.0)
    assert return_line(70.0, closed).endswith("· 앞서 일부 매도 1회 포함") and "일부 매도" not in return_line(70.0, _row())
    assert "일부 매도 실현" not in live.allocation_line(closed, profit_rate=70.0, market="US", language="ko")
    assert live.display(json.loads(closed)) == "비중 50% (일부 매도 1회 포함)"
