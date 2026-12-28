"""Order path of the safe-asset sleeve against a fake broker: no real order, no network."""
import asyncio
import datetime as dt
import time
from types import SimpleNamespace

import pytest

from prism_core import safe_sleeve, safe_sleeve_live as live
from prism_core.execution_service import ExecutionService

A, B = safe_sleeve.PRODUCTS["KR"][1:3]
LIQUID = [(A, 1e12, 0.03), (B, 1e11, 0.03)]


class Broker:
    """One Korean account. Orders fill at once unless told otherwise."""

    mode, account_name, buy_amount = "real", "acct", 1000

    def __init__(self, cash=1_000_000.0, stocks=0.0, **units):
        self.cash, self.stocks, self.units = cash, stocks, dict(units)
        self.rows, self.calls, self.fill, self.answer = [], [], 1.0, "ok"
        self.portfolio_ok = self.executions_ok = True
        self.orderable, self.blind = "cash", False

    price = 1000.0

    def get_current_price(self, code):
        return {"current_price": self.price}

    def _get_portfolio_checked(self):
        rows = [{"stock_code": c, "quantity": q, "current_price": self.price, "eval_amount": q * self.price}
                for c, q in self.units.items() if q]
        return self.portfolio_ok, rows + [{"stock_code": "005930", "quantity": 1, "current_price": self.stocks,
                                          "eval_amount": self.stocks}]

    def get_account_summary(self):
        total = self.cash + self.stocks + sum(self.units.values()) * self.price
        return {"total_eval_amount": total, "total_cash": self.cash}

    def get_orderable_checked(self, code):
        amount = self.cash if self.orderable == "cash" else self.orderable
        return None if amount is None else {"amount": amount, "unit_price": self.price}

    def _order(self, side, code, qty):
        self.calls.append((side, code, qty))
        if self.answer == "reject":
            return {"success": False, "message": "Buy order failed: X - refused"}
        if self.answer != "lost":
            done = int(qty * self.fill)
            number = f"{len(self.calls):010d}"
            self.rows.append({"odno": number, "orgn_odno": "", "pdno": code, "ord_qty": str(qty),
                              "sll_buy_dvsn_cd": "02" if side == "buy" else "01", "tot_ccld_qty": str(done)})
            sign = 1 if side == "buy" else -1
            self.units[code] = self.units.get(code, 0) + sign * done
            self.cash -= sign * done * self.price
        if self.answer != "ok":
            return {"success": False, "message": "Error during order: read timed out"}
        return {"success": True, "order_no": number, "quantity": qty}

    def buy_limit_price(self, code, limit, amount):
        assert isinstance(limit, int) and limit > self.price
        return self._order("buy", code, int(amount // limit))

    def sell_all_market_price(self, code, quantity):
        return self._order("sell", code, min(quantity, self.units.get(code, 0)))

    def get_daily_executions_checked(self, start, end, side):
        return self.executions_ok, self.rows

    def get_revisable_orders_checked(self, code):
        return True, [{"order_no": r["odno"], "krx_fwdg_ord_orgno": "91252"} for r in self.rows]

    def cancel_order(self, code, order_no, krx_fwdg_ord_orgno):
        self.calls.append(("cancel", code, krx_fwdg_ord_orgno))
        return {"success": True}

    async def async_buy_stock(self, **kwargs):
        self.calls.append(("STOCK", kwargs["stock_code"], kwargs["buy_amount"]))
        return {"success": True, "order_no": "1"}


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "LEDGER", tmp_path / "sleeve.sqlite")
    monkeypatch.setattr(live, "tradable", lambda market, now=None: True)
    monkeypatch.setattr(live, "_emit", lambda *a, **k: None)
    monkeypatch.delenv("SAFE_SLEEVE_MAX_SHARE", raising=False)


def run(broker, on=True, **kw):
    return live.rebalance(broker, "KR", live=on, products=LIQUID, sleep=lambda s: None, **kw)


def owned(broker):
    with live.ledger() as conn:
        return live.held(conn, "KR", live.account_ref(broker))


def new_day(*, age=0.0):
    with live.ledger() as conn:
        conn.execute("DELETE FROM sleeve_runs")
        conn.execute("UPDATE sleeve_orders SET created_at = created_at - ?", (age,))


def test_buys_down_to_the_buffer_once_a_day():
    broker = Broker()
    assert run(broker) == {"reason": "OK", "resolved": True, "orders": 1}
    assert owned(broker) == {A: 799} and broker.cash == 201_000    # sized at the limit, so slightly under 80 %
    broker.cash += 1_000_000                                       # even with new money the same day is over
    assert run(broker)["reason"] == "ALREADY_RAN"
    assert len(broker.calls) == 1


def test_inside_the_band_or_dry_run_places_nothing():
    broker = Broker(cash=300_000, stocks=700_000)
    assert run(broker)["reason"] == "IN_BAND"
    assert run(Broker(), dry_run=True) == {"reason": "OK", "resolved": True, "orders": 1}
    assert broker.calls == []


@pytest.mark.parametrize("break_it, reason", [
    (lambda b: setattr(b, "portfolio_ok", False), "PORTFOLIO_UNAVAILABLE"),
    (lambda b: setattr(b, "get_account_summary", lambda: {}), "ACCOUNT_UNREADABLE"),
    (lambda b: setattr(b, "get_account_summary", lambda: {"total_eval_amount": 2e6, "total_cash": 2e6}), "ACCOUNT_UNREADABLE"),
    (lambda b: setattr(b, "orderable", None), "ORDERABLE_UNKNOWN"),
    (lambda b: setattr(b, "orderable", 0.0), "ORDERABLE_SHORT"),
])
def test_a_failed_or_blank_broker_answer_means_no_order(break_it, reason):
    broker = Broker(cash=900_000, stocks=100_000)
    break_it(broker)
    assert run(broker)["reason"] == reason and broker.calls == []


def test_small_start_ceiling(monkeypatch):
    monkeypatch.setenv("SAFE_SLEEVE_MAX_SHARE", "0.05")
    broker = Broker()
    run(broker)
    assert owned(broker) == {A: 49}
    new_day()
    assert run(broker)["reason"] == "BELOW_THRESHOLD"              # stays at the ceiling
    monkeypatch.setenv("SAFE_SLEEVE_MAX_SHARE", "5%")
    assert safe_sleeve.max_share() == 0.0


def test_unanswered_buy_is_never_repeated_blind():
    broker = Broker()
    broker.answer = "filled_but_timed_out"
    assert run(broker)["resolved"] is True                         # found by code, side and size in the execution list
    assert owned(broker) == {A: 799}
    lost = Broker()
    lost.account_name, lost.answer, lost.executions_ok = "other", "lost", False
    assert run(lost)["resolved"] is False
    new_day()
    lost.answer = "ok"
    assert run(lost)["reason"] == "UNRESOLVED_ORDER" and len(lost.calls) == 1
    lost.executions_ok = True
    new_day(age=120)
    assert run(lost)["reason"] == "OK" and owned(lost) == {A: 799}  # confirmed absent, so buying resumes


def test_unfilled_buy_is_cancelled_and_only_fills_count():
    broker = Broker()
    broker.fill = 0.5
    run(broker)
    assert broker.calls[-1] == ("cancel", A, "91252") and owned(broker) == {A: 399}


def test_low_cash_sells_and_switch_off_winds_down_only_own_units():
    broker = Broker(**{A: 100})                                    # 100 units the user bought
    run(broker)
    mine = owned(broker)[A]
    broker.cash, broker.stocks = 10_000, broker.cash - 10_000
    new_day()
    assert run(broker)["reason"] == "OK" and broker.calls[-1][0] == "sell"
    total = broker.get_account_summary()["total_eval_amount"]
    assert broker.cash == pytest.approx(0.2 * total, abs=broker.price)
    new_day()
    assert run(broker, on=False)["reason"] == "WIND_DOWN"
    assert owned(broker) == {} and broker.units[A] == 100 and mine > 0
    assert live.accounts("KR") == []
    assert run(broker, on=False)["reason"] == "NOTHING_PARKED"


def buy_stock(broker, amount, limit=1000):
    async def go():
        async with ExecutionService(broker) as service:
            return await service.execute_buy(stock_code="000660", buy_amount=amount, limit_price=limit)
    return asyncio.run(go())


def test_stock_buy_short_of_cash_sells_the_sleeve_first():
    broker = Broker()
    run(broker)
    broker.calls.clear()
    assert buy_stock(broker, 100_000)["success"] and [c[0] for c in broker.calls] == ["STOCK"]   # enough cash: untouched
    broker.calls.clear()
    broker.stocks, broker.cash = broker.cash, 0.0
    assert buy_stock(broker, 100_000)["success"]
    assert [c[0] for c in broker.calls] == ["sell", "STOCK"] and broker.cash >= 100_000
    assert broker.cash < 110_000                                   # only what was missing


@pytest.mark.parametrize("trouble", ["raises", "hangs", "refuses", "unknown_cash"])
def test_stock_buy_goes_ahead_whatever_the_sleeve_does(trouble, monkeypatch):
    broker = Broker()
    run(broker)
    broker.cash = 0.0
    monkeypatch.setattr(live, "HOOK_SECONDS", 1.2)
    if trouble == "raises":
        broker.get_orderable_checked = lambda code: 1 / 0
    elif trouble == "hangs":
        broker.get_orderable_checked = lambda code: time.sleep(2)
    elif trouble == "refuses":
        broker.answer = "reject"
    else:
        broker.orderable = None
    started = time.monotonic()
    broker_call = {}
    original = broker.async_buy_stock

    async def stamped(**kwargs):
        broker_call["after"] = time.monotonic() - started
        return await original(**kwargs)

    broker.async_buy_stock = stamped
    assert buy_stock(broker, 100_000)["success"] and broker_call["after"] < 1.8


def test_accounts_that_hold_no_sleeve_make_no_extra_call():
    broker = Broker(cash=0)
    broker.get_orderable_checked = lambda code: pytest.fail("no sleeve, no question")
    assert buy_stock(broker, 100_000)["success"] and not live.LEDGER.exists()
    run(Broker())                                                  # someone else's sleeve
    broker.account_name = "other"
    assert buy_stock(broker, 100_000)["success"]


def test_us_account_reads_and_limits():
    rows = [{"ticker": "SGOV", "quantity": 1, "current_price": 100.0, "eval_amount": 100.0}]
    good = {"exchange_rate": 1.0, "total_asset_usd": 1000.0, "usd_cash": 850.0, "net_unsettled_usd": 50.0}
    ask = lambda s: live._account(SimpleNamespace(get_account_summary=lambda: s), "US", rows)  # noqa: E731
    assert ask(good) == (1000.0, 900.0)
    assert ask({**good, "exchange_rate": 0.0}) is None and ask({**good, "usd_cash": 0.0}) is None and ask(None) is None
    assert live._limit("US", "buy", 100.0) == 100.1 and live._limit("US", "sell", 100.0) == 99.9
    assert live._limit("KR", "buy", 1_060_000) % 5 == 0 and live._limit("KR", "buy", 1500) == 1501


def test_korean_window_skips_open_and_close(monkeypatch):
    monkeypatch.undo()
    at = lambda h, m: live.tradable("KR", dt.datetime(2026, 12, 29, h, m, tzinfo=live.TZ["KR"]))  # noqa: E731
    assert [at(9, 4), at(9, 5), at(15, 14), at(15, 15)] == [False, True, True, False]


def test_tool_is_silent_when_off_and_winds_down_leftovers(monkeypatch):
    import sys
    sys.path.insert(0, "tools")
    import safe_sleeve_rebalance as tool

    seen = []
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(tool, "product_rows", lambda market, day: LIQUID)
    monkeypatch.setattr(tool, "make_trader", lambda market, name: SimpleNamespace(name=name))
    monkeypatch.setattr(live, "rebalance", lambda trader, market, live, products, dry_run: seen.append(
        (trader.name, live)) or {"reason": "OK", "resolved": True, "orders": 0})
    monkeypatch.delenv("SAFE_SLEEVE_MODE", raising=False)
    monkeypatch.setenv("SAFE_SLEEVE_LIVE_ACCOUNTS", "KR:main")
    assert tool.main(["--market", "kr"]) == 0 and seen == []       # off
    monkeypatch.setattr(live, "accounts", lambda market: ["real:old"])
    assert tool.main(["--market", "kr"]) == 0 and seen == [("old", False)]
    monkeypatch.setenv("SAFE_SLEEVE_MODE", "live")
    assert tool.main(["--market", "kr"]) == 0 and seen[1:] == [("main", True), ("old", False)]
    assert tool.main(["--market", "us"]) == 0 and seen[3:] == [("old", False)]   # the US is not listed


def test_korean_trader_reads_orderable_cash_strictly():
    from trading.domestic_stock_trading import DomesticStockTrading

    trader = DomesticStockTrading.__new__(DomesticStockTrading)
    trader.mode, trader.trenv = "real", SimpleNamespace(my_acct="0", my_prod="01")
    answer, seen = {"nrcvb_buy_amt": "5000", "psbl_qty_calc_unpr": "1300"}, {}

    def request(url, tr_id, params):
        seen.update(params, tr=tr_id)
        return SimpleNamespace(isOK=lambda: True, getBody=lambda: SimpleNamespace(output=answer))

    trader._request = request
    assert trader.get_orderable_checked("000660") == {"amount": 5000.0, "unit_price": 1300.0}
    assert seen["tr"] == "TTTC8908R" and seen["PDNO"] == "000660" and seen["ORD_DVSN"] == "01"
    answer["nrcvb_buy_amt"] = ""
    assert trader.get_orderable_checked("000660") is None          # blank is unknown, not zero


def test_korean_market_buy_needs_cash_at_the_brokers_sizing_price():
    broker = Broker(cash=110_000)
    broker.get_orderable_checked = lambda code: {"amount": 110_000.0, "unit_price": 1300.0}
    order = {"stock_code": "000660", "buy_amount": 100_000, "limit_price": 1000}
    assert live._shortage(broker, "KR", order) == pytest.approx(100 * 1300 * 1.001 - 110_000)
    assert live._shortage(broker, "KR", {**order, "strict_budget": True}) < 0
