"""Add orders that catch up with the money the strategy ledger put in (MICRO_SPLIT_ADD_CATCH_UP_MARKETS); no orders."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from prism_core import micro_split_live as live
from prism_core import rail_add
from prism_core.loop_row_split import leg_quantity, row_ledger_quantity
from prism_core.order_budget import whole_share_quantity

TABLES = {"KR": "stock_holdings", "US": "us_stock_holdings"}


class _Trading:
    calls = []  # noqa: RUF012 - shared fake order log
    held = 0

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get_holding_quantity_checked(self, symbol):
        return ("HELD", self.held) if self.held else ("FLAT", 0)

    async def execute_buy(self, **kwargs):
        _Trading.calls.append(kwargs)
        return {"success": True, "status": "submitted"}


def _block(market, unit, first, price, **leg):
    block = live.entry_record(plan={"initial_nominal": first, "policy_version": "v3", "plan_hash": "h",
                                    "entry_reference": price}, unit_amount=unit, market=market, entered_at="t0")
    block["legs"][0].update(leg)
    return {"micro_split": block}


def _due(blocks):
    return sum(float(b["unit_amount"]) * float(live.leg_weight(leg)) for b in blocks for leg in b["legs"])


def _paid(blocks):
    return sum(leg_quantity(b, leg) * float(leg.get("order_price") or leg["price"]) for b in blocks for leg in b["legs"])


@pytest.fixture
def account(monkeypatch, tmp_path):
    """account(market, *row scenarios) -> add(slots, price, late=False, held=None) -> (shares ordered, cash basis);
    the first row is added to and every order fills at once."""
    from observability import events
    from prism_core import execution_service

    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    for name in ("MICRO_SPLIT_LIVE_MARKETS", "BULL_MONEY_SLOT_MARKETS", live.ADD_CATCH_UP_SWITCH):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(rail_add.LATE_SWITCH, "KR,US")
    emitted = []
    monkeypatch.setattr(events, "emit_event", lambda name, **kw: emitted.append(kw["attributes"]))
    monkeypatch.setattr(execution_service.ExecutionService, "domestic", _Trading, raising=False)
    monkeypatch.setattr(execution_service.ExecutionService, "us", _Trading, raising=False)
    opened = []

    def make(market, *rows):
        table, db = TABLES[market], str(tmp_path / f"{len(opened)}.sqlite")
        conn = sqlite3.connect(db)
        opened.append(conn)
        conn.row_factory = sqlite3.Row
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                     "account_key TEXT, scenario TEXT, buy_price REAL, stop_loss REAL)")
        rows[0]["micro_split"]["add_plan"] = {"plan_hash": "ph", "status": "ACTIVE", "valid_for": "2026-10-05"}
        conn.executemany(f"INSERT INTO {table} VALUES (?, 'ABC', 'Abc', 'acc', ?, 1, 1)",
                         [(7 + i, json.dumps(row)) for i, row in enumerate(rows)])
        conn.commit()
        agent = SimpleNamespace(conn=conn, cursor=conn.cursor(), db_path=db, message_queue=[], _msg_types=[],
                                account_configs=[{"account_key": "acc", "name": "primary"}],
                                _set_active_account=lambda account: None)

        def scenarios():
            return [json.loads(r[0]) for r in conn.execute(f"SELECT scenario FROM {table} ORDER BY id")]

        def add(slots, price, late=False, held=None):
            before = scenarios()
            _Trading.held = sum(row_ledger_quantity(s) or 0 for s in before) if held is None else held
            _Trading.calls.clear()
            block = before[0]["micro_split"]
            key = f"add:{len(block['legs'])}"
            meta = ({"rail": rail_add.LATE} if late else
                    {"plan_hash": "ph", "scenario_id": key, "scenario_type": "breakout", "session": "2026-10-05"})
            result = asyncio.run(live.execute_add(
                agent, market=market, now="t1",
                campaign={"position_id": f"legacy:{market}:7", "account_key": "acc", "symbol": "ABC",
                          "campaign_id": "c1"},
                decision={"target_allocation": str(round(float(block["allocation"]) + slots, 4)), "price": price,
                          "bar_end": key, "add_plan": meta}))
            assert result["status"] == "EXECUTED"
            quantity = whole_share_quantity(result["cash"], price)
            assert bool(_Trading.calls) == (quantity > 0)
            basis = emitted[-1]["cash_basis"]
            after = [s["micro_split"] for s in scenarios() if "micro_split" in s]
            if basis != "delta":  # exit quantities count what was ordered
                assert leg_quantity(after[0], after[0]["legs"][-1]) == quantity
            if basis == "catch_up" and quantity:
                assert _paid(after) <= _due(after) + 1e-6  # never more money than the ledger put in
            return quantity, basis

        add.scenarios = scenarios
        return add

    yield make
    for conn in opened:
        conn.close()


@pytest.mark.parametrize("switch,market,expected", [
    ("", "KR", (0, "fill_to_target")), ("", "US", (0, "fill_to_target")),
    ("US", "KR", (0, "fill_to_target")), ("KR", "US", (0, "fill_to_target")),
    ("KR", "KR", (500, "catch_up")), ("kr, us", "US", (500, "catch_up"))])
def test_a_risen_stock_gets_the_full_step_only_in_a_switched_on_market(account, monkeypatch, switch, market, expected):
    # 5,000 shares bought at 100 are worth a full slot at 200, so filling to the target allocation orders nothing.
    monkeypatch.setenv(live.ADD_CATCH_UP_SWITCH, switch)
    if market == "US":
        monkeypatch.setattr(_Trading, "get_holding_quantity_checked", None)
        monkeypatch.setattr(_Trading, "get_holding_quantity", lambda self, symbol: self.held, raising=False)
    assert account(market, _block(market, 1_000_000, "0.5", 100))(.1, 200) == expected


def test_switched_off_never_reads_the_catch_up_sizing(account, monkeypatch):
    monkeypatch.setattr(live, "catch_up_cash", lambda *a, **k: pytest.fail("switched off"))
    assert account("KR", _block("KR", 1_000_000, "0.5", 100))(.2, 110) == (1363, "fill_to_target")  # 150,000 // 110
    assert account("KR", _block("KR", 1000, "0.4", 390))(.1, 400) == (1, "one_share_floor")
    assert account("KR", _block("KR", 1000, "0.4", 401))(.2, 200) == (1, "delta")                   # nothing held
    late = account("KR", _block("KR", 1_000_000, "0.5", 100, filled_qty="4000"))
    assert late(0, 100, late=True) == (3000, "delta")


@pytest.fixture
def on(monkeypatch, account):
    monkeypatch.setenv(live.ADD_CATCH_UP_SWITCH, "KR,US")
    return account


def test_order_is_rounded_down_and_falls_to_the_one_share_floor(on):
    assert on("KR", _block("KR", 1000, "0.4", 150))(.1, 100) == (2, "catch_up")          # 500 - 300 = 200
    assert on("KR", _block("KR", 1000, "0.4", 150))(.1, 101) == (1, "catch_up")
    add = on("KR", _block("KR", 1000, "0.4", 390))
    assert add(.1, 400) == (1, "one_share_floor")                                        # 110 left, 2 x 400 <= 1,000
    assert add(.1, 250) == (1, "one_share_floor")                                        # already ahead, 3 x 250 fits
    assert add(.1, 300) == (0, "catch_up")                                               # 4 x 300 passes one slot


def test_nothing_held_keeps_the_step_only_and_has_no_floor(on):
    # A first buy below one share stays unbought: its money joins only once the broker holds the stock.
    assert on("KR", _block("KR", 1000, "0.4", 401))(.1, 501) == (0, "delta")
    add = on("KR", _block("KR", 1000, "0.4", 401))
    assert add(.2, 200) == (1, "delta")
    assert add(.1, 200) == (2, "catch_up")                                               # 700 - 200


def test_unknown_money_uses_the_usual_sizing(on, monkeypatch):
    legacy = {"note": "bought before the micro-split record"}
    cases = [(on("KR", _block("KR", 1_000_000, "0.5", 100)), dict(held=4000)),           # broker and ledger differ
             (on("KR", _block("KR", 1_000_000, "0.5", 100)), dict(held=5001)),
             (on("KR", _block("KR", 1_000_000, "0.5", 100), legacy), dict(held=5000))]
    switched_on = [add(.2, 110, **kw) for add, kw in cases]
    monkeypatch.delenv(live.ADD_CATCH_UP_SWITCH)
    cases = [(on("KR", _block("KR", 1_000_000, "0.5", 100)), dict(held=4000)),
             (on("KR", _block("KR", 1_000_000, "0.5", 100)), dict(held=5001)),
             (on("KR", _block("KR", 1_000_000, "0.5", 100), legacy), dict(held=5000))]
    assert switched_on == [add(.2, 110, **kw) for add, kw in cases]
    assert {basis for _, basis in switched_on} == {"fill_to_target"}


def test_every_open_row_of_the_ticker_counts(on):
    # The second row's first buy filled 1,000 of its 4,000 shares: the next add of the first row covers that too.
    add = on("KR", _block("KR", 1_000_000, "0.5", 100), _block("KR", 1_000_000, "0.4", 100, filled_qty="1000"))
    assert add(.1, 200) == (2000, "catch_up")                                            # 100,000 + 300,000


def test_a_sold_part_is_never_bought_back(on):
    row = _block("KR", 1_000_000, "0.5", 100)
    row["micro_split"]["sold"] = [{"key": "k", "reason": "WEIGHT_CAP_TRIM", "allocation": "0.2", "entry_price": "100",
                                   "price": "150", "shares": 2000}]
    assert on("KR", row)(.1, 100) == (1000, "catch_up")                                  # holds 3,000, buys the step


def test_the_us_order_uses_the_broker_requote_and_whole_cents(on, monkeypatch):
    monkeypatch.setattr(_Trading, "get_holding_quantity_checked", None)
    monkeypatch.setattr(_Trading, "get_holding_quantity", lambda self, symbol: self.held, raising=False)
    add = on("US", _block("US", 1000, "0.5", 99.5, order_price="101.25"))                # 4 x 101.25 = 405 paid
    assert add(.2, 98.34) == (2, "catch_up") and _Trading.calls[0]["buy_amount"] == 295.0  # 3 x 98.34 = 295.02


def test_a_late_add_catches_up_and_its_stop_sells_the_whole_order(on):
    # The first buy is 100,000 short; the late add orders its 0.30 slot and that part on one leg.
    add = on("KR", _block("KR", 1_000_000, "0.5", 100, filled_qty="4000"))
    assert add(0, 100, late=True) == (4000, "catch_up")
    row = add.scenarios()[0]
    held = row_ledger_quantity(row)
    assert held == 8000 and int(held * rail_add.late_leg_fraction(row["micro_split"])) == 4000
