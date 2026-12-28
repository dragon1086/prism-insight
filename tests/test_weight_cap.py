"""Per-stock weight cap and late add: the pure decisions (no orders, default off)."""
from decimal import Decimal

from prism_core import rail_add as R
from prism_core import weight_cap as W


def test_cap_is_off_by_default(monkeypatch):
    monkeypatch.delenv(W.SWITCH, raising=False)
    monkeypatch.delenv(R.LATE_SWITCH, raising=False)
    assert not W.enabled("US") and not W.enabled("KR")
    assert not R.late_enabled("US") and not R.late_enabled("KR")
    monkeypatch.setenv(W.SWITCH, "us")
    monkeypatch.setenv(R.LATE_SWITCH, "US, ")
    assert W.enabled("US") and not W.enabled("KR")
    assert R.late_enabled("us") and not R.late_enabled("KR") and not R.late_enabled("")


def test_cap_trims_the_largest_row_down_to_the_cap():
    # ledger 13 slots: one ticker worth 5 slots = 38.5% -> sell 5 - 4.55 = 0.45 slot from the larger row
    assert W.trim({1: 4, 2: 1}, 13) == (1, Decimal("0.45"))
    # a single row never loses more than 95% of itself
    assert W.trim({7: 1}, 1) == (7, Decimal("0.65"))
    assert W.trim({7: 10}, 1) == (7, Decimal("9.50"))


def test_cap_keeps_a_stock_under_the_cap_or_with_a_small_excess():
    assert W.trim({1: "3.5"}, 10) is None                 # exactly at the cap
    assert W.trim({1: "3.59"}, 10) is None                # excess 0.09 slot
    assert W.trim({1: "3.6"}, 10) == (1, Decimal("0.10"))
    assert W.trim({1: 2, 2: 1}, 10) is None               # 30%


def test_cap_never_trims_on_unknown_inputs():
    for rows, ledger in (({}, 10), ({1: 5}, None), ({1: 5}, 0), ({1: "x"}, 10), ({1: 5}, float("nan")),
                         ({1: float("inf")}, 10), ({1: -5, 2: 0}, 1)):
        assert W.trim(rows, ledger) is None


def test_late_add_level_size_and_leg_stop():
    assert R.late_level("100") == Decimal("120.00")
    assert R.late_step("0.5", 5) == Decimal("0.30")       # a half first buy still adds the full step
    assert R.late_step("1.3", 5) == Decimal("0.2")        # room to 1.5 slots
    assert R.late_step("1.0", "0.12") == Decimal("0.12")  # free slots of the account
    assert R.late_step("1.495", 5) is None and R.late_step("1.0", 0) is None
    assert R.late_stopped(95, 100) and R.late_stopped("94.9", 100) and not R.late_stopped("95.01", 100)


# ── The strategy ledger (this season's ten slots + this season's money flows) and the pass over an account ──
import asyncio  # noqa: E402
import json  # noqa: E402
import sqlite3  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from prism_core import micro_split_live as live  # noqa: E402
from prism_core import weight_cap  # noqa: E402

START = "2027-01-01"


def _micro(row_id, ticker, at, price="100", unit="1000", allocation="1"):
    return {"id": row_id, "ticker": ticker, "buy_price": float(price), "buy_date": at + " 10:00:00",
            "scenario": {"micro_split": {"contract": live.CONTRACT, "market": "US", "unit_amount": unit,
                                         "allocation": allocation,
                                         "legs": [{"kind": "INITIAL", "allocation": allocation, "price": price,
                                                   "at": at + "T10:00:00"}]}}}


def _legacy(row_id, ticker, at="2027-02-01", price=50.0):
    return {"id": row_id, "ticker": ticker, "buy_price": price, "buy_date": at + " 10:00:00", "scenario": {}}


def test_ledger_is_ten_slots_plus_what_this_season_made():
    winner = _micro(1, "NVDA", "2027-02-01")                            # one slot at 100, now 600 = 6 slots
    others = [_legacy(10 + i, f"F{i}") for i in range(9)]               # nine flat slots
    prices = {"NVDA": 600, **{f"F{i}": 50.0 for i in range(9)}}
    total, values = weight_cap.ledger([winner, *others], [], prices, {}, start=START, unit=1000)
    assert total == 15 and values[1] == 6 and values[10] == 1
    closed = dict(_legacy(99, "OLD"), sell_price=75.0)                  # bought and sold this season at +50 %
    assert weight_cap.ledger([winner], [closed], prices, {}, start=START, unit=1000)[0] == Decimal("15.5")
    (sale,) = weight_cap.decide([winner, *others], [], prices, {}, start=START, unit=1000)
    assert sale["row_id"] == 1 and sale["weight"] == pytest.approx(0.4)
    assert float(sale["fraction"]) == pytest.approx(0.125)              # 0.75 slot of its 6


def test_a_row_carried_into_the_season_counts_from_its_start_price_and_its_own_unit():
    carried = _micro(1, "NVDA", "2026-06-01")                           # 10 units of the old 1000 slot
    args = dict(start=START, unit=1500)                                 # this season's slot is 1500
    total, values = weight_cap.ledger([carried], [], {"NVDA": 300}, {"NVDA": 300}, **args)
    assert total == 10 and values[1] == 2                               # last season's gain is inside the ten slots
    total, values = weight_cap.ledger([carried], [], {"NVDA": 450}, {"NVDA": 300}, **args)
    assert total == 11 and values[1] == 3                               # only the rise since the season start
    sold = dict(carried, sell_price=450.0)
    assert weight_cap.ledger([], [sold], {}, {"NVDA": 300}, **args)[0] == 11
    assert weight_cap.ledger([carried], [], {"NVDA": 450}, {}, **args) is None          # start price unknown
    assert weight_cap.ledger([carried], [], {}, {"NVDA": 300}, **args) is None          # price unknown
    assert weight_cap.ledger([carried], [], {"NVDA": 450}, {"NVDA": 300}, start=START, unit=None) is None
    assert weight_cap.decide([carried], [], {}, {"NVDA": 300}, **args) == []


def test_a_partial_sale_of_this_season_stays_in_the_ledger():
    from prism_core import partial_sale
    row = _micro(1, "NVDA", "2027-02-01")
    row["scenario"], _ = partial_sale.apply(row["scenario"], key="k", fraction="0.5", price=400,
                                            at="2027-03-01T15:50:00", reason=weight_cap.REASON)
    total, values = weight_cap.ledger([row], [], {"NVDA": 400}, {}, start=START, unit=1000)
    assert values[1] == 2 and total == 13                               # 2 slots sold + 2 held - 1 bought


def _agent(rows, closed=()):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE us_stock_holdings (id INTEGER PRIMARY KEY, ticker TEXT, account_key TEXT, "
                 "scenario TEXT, buy_price REAL, buy_date TEXT)")
    conn.execute("CREATE TABLE us_trading_history (ticker TEXT, account_key TEXT, scenario TEXT, buy_price REAL, "
                 "buy_date TEXT, sell_price REAL, sell_date TEXT)")
    for r in rows:
        conn.execute("INSERT INTO us_stock_holdings VALUES (?, ?, 'acct', ?, ?, ?)",
                     (r["id"], r["ticker"], json.dumps(r["scenario"]), r["buy_price"], r["buy_date"]))
    for r in closed:
        conn.execute("INSERT INTO us_trading_history VALUES (?, 'acct', ?, ?, ?, ?, ?)",
                     (r["ticker"], json.dumps(r["scenario"]), r["buy_price"], r["buy_date"], r["sell_price"],
                      r["sell_date"]))
    return SimpleNamespace(conn=conn, account_configs=[{"account_key": "acct", "name": "primary",
                                                        "buy_amount_usd": 1000}])


def test_the_pass_judges_each_account_and_sells_only_when_not_a_dry_run(monkeypatch):
    from prism_core import partial_sale
    from tools import run_weight_cap as tool

    rows = [_micro(1, "NVDA", "2027-02-01"), *[_legacy(10 + i, f"F{i}") for i in range(9)]]
    quotes = {"NVDA": 600.0, **{f"F{i}": 50.0 for i in range(9)}}
    executed = []

    async def execute(agent, **kwargs):
        executed.append(kwargs)
        return {"status": "SOLD", "order": {"success": True, "status": "submitted"}}

    monkeypatch.setattr(partial_sale, "execute", execute)

    def run(**kwargs):
        return asyncio.run(tool.cap_pass(_agent(rows), "US", "2027-03-05", price=quotes.__getitem__,
                                         season_price=lambda ticker, start: 1 / 0, now="t1", **kwargs))

    dry = run(dry_run=True)
    assert dry["status"] == "DONE" and executed == []
    assert dry["accounts"] == [{"account": 0, "status": "JUDGED", "ledger_slots": 15.0, "top_weight": 0.4}]
    assert dry["sales"] == [{"account": 0, "ticker": "NVDA", "weight": 0.4, "fraction": 0.125, "status": "DRY_RUN"}]
    done = run()
    assert done["orders"] == 1 and done["sales"][0]["status"] == "SOLD" and done["sales"][0]["order_success"]
    (call,) = executed
    assert call["row_id"] == 1 and float(call["fraction"]) == pytest.approx(0.125) and call["price"] == 600.0
    assert call["session"] == "2027-03-05" and call["reason"] == weight_cap.REASON and "35%" in call["why"]


def test_the_pass_waits_for_a_price_and_never_trims_an_unknown_ledger(monkeypatch):
    from prism_core import partial_sale
    from tools import run_weight_cap as tool

    async def execute(agent, **kwargs):
        raise AssertionError("nothing may be sold")

    monkeypatch.setattr(partial_sale, "execute", execute)

    def stale(ticker):
        raise ValueError("QUOTE_STALE_OR_FUTURE")

    rows = [_micro(1, "NVDA", "2026-06-01")]                            # carried: needs the season start price
    waiting = asyncio.run(tool.cap_pass(_agent(rows), "US", "2027-03-05", price=stale, now="t1"))
    assert waiting["status"] == "WAIT" and waiting["reason"] == "QUOTE_STALE_OR_FUTURE"
    agent = _agent(rows)
    agent.account_configs[0]["buy_amount_usd"] = None                   # the season's unit is unknown
    unknown = asyncio.run(tool.cap_pass(agent, "US", "2027-03-05", price=lambda t: 900.0,
                                        season_price=lambda t, start: 300.0, now="t1"))
    assert unknown["accounts"] == [{"account": 0, "status": "LEDGER_UNKNOWN"}] and unknown["sales"] == []


def test_the_season_start_price_asks_the_fetcher_in_the_form_it_takes(monkeypatch):
    from tools import collect_trend_replay_data as source
    from tools import run_weight_cap as tool

    def fetch(request):  # the real fetcher parses both ends with stamp(), which refuses a bare date
        assert source.stamp(request["start"]) < source.stamp(request["end"])
        return {"status": "received", "raw_rows": [
            {"provider_timestamp": "2026-12-30T00:00:00-05:00", "close": 90.0},
            {"provider_timestamp": "2026-12-31T00:00:00-05:00", "close": 100.0},
            {"provider_timestamp": "2027-01-04T00:00:00-05:00", "close": 110.0}]}

    monkeypatch.setattr(source, "fetch", fetch)
    assert tool.start_price("NVDA", "2027-01-01") == 100.0
    monkeypatch.setattr(source, "fetch", lambda request: {"status": "provider_error", "raw_rows": []})
    with pytest.raises(ValueError, match="SEASON_START_PRICE_UNAVAILABLE"):
        tool.start_price("NVDA", "2027-01-01")
