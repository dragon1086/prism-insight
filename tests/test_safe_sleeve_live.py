"""Order path of the safe-asset sleeve against a fake broker: no real order, no network."""
import asyncio
import datetime as dt
import json
import logging
import sys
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
        self.orderable, self.unlisted = "cash", ()

    price = 1000.0

    def get_current_price(self, code):
        return {"current_price": self.price}

    def _get_portfolio_checked(self):
        rows = [{"stock_code": c, "quantity": q, "current_price": self.price, "eval_amount": q * self.price}
                for c, q in self.units.items() if q and c not in self.unlisted]
        return self.portfolio_ok, rows + [{"stock_code": "005930", "quantity": 1, "current_price": self.stocks,
                                          "eval_amount": self.stocks}]

    def get_account_summary(self):
        total = self.cash + self.stocks + sum(self.units.values()) * self.price
        return {"total_eval_amount": total, "total_cash": self.cash}

    def get_orderable_checked(self, code, price):
        amount = self.cash if self.orderable == "cash" else self.orderable
        return None if amount is None else {"amount": amount, "unit_price": self.price}

    def _order(self, side, code, qty):
        self.calls.append((side, code, qty))
        if self.answer == "reject":
            return {"success": False, "quantity": qty, "message": "Buy order failed: X - refused"}
        if self.answer != "lost":
            done = int(qty * self.fill)
            number = f"{len(self.calls):010d}"
            self.rows.append({"odno": number, "orgn_odno": "", "pdno": code, "ord_qty": str(qty),
                              "sll_buy_dvsn_cd": "02" if side == "buy" else "01", "tot_ccld_qty": str(done)})
            sign = 1 if side == "buy" else -1
            self.units[code] = self.units.get(code, 0) + sign * done
            self.cash -= sign * done * self.price
        if self.answer != "ok":
            return {"success": False, "quantity": qty, "message": self.answer}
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
    for name, value in (("MODE", "live"), ("LIVE_ACCOUNTS", "KR:acct,KR:other"), ("MAX_SHARE", "1")):
        monkeypatch.setenv(f"SAFE_SLEEVE_{name}", value)


def run(broker, on=True, **kw):
    return live.rebalance(broker, "KR", live=on, products=LIQUID, sleep=lambda s: None, **kw)


def owned(broker):
    with live.ledger() as conn:
        return live.held(conn, "KR", live.account_ref(broker))


def new_day():
    yesterday = (dt.datetime.now(live.TZ["KR"]).date() - dt.timedelta(days=1)).isoformat()
    with live.ledger() as conn:
        conn.execute("DELETE FROM sleeve_runs")
        conn.execute("UPDATE sleeve_orders SET day = ?", (yesterday,))
        conn.execute("UPDATE sleeve_short SET day = ?", (yesterday,))


def test_buys_down_to_the_buffer_once_a_day():
    broker = Broker()
    assert run(broker) == {"reason": "OK", "resolved": True, "short": False, "orders": 1}
    assert owned(broker) == {A: 799} and broker.cash == 201_000    # sized at the limit, so slightly under 80 %
    broker.cash += 1_000_000                                       # even with new money the same day is over
    assert run(broker)["reason"] == "ALREADY_RAN"
    assert len(broker.calls) == 1


def test_korean_limit_is_a_valid_price_when_the_last_trade_is_not():
    assert live._limit("KR", "buy", 110_672) == 110_780            # last seen between 110,670 and 110,675
    assert live._limit("KR", "buy", 58_435) == 58_490 and live._limit("KR", "buy", 1000.0) == 1001


def test_inside_the_band_or_dry_run_places_nothing():
    broker = Broker(cash=300_000, stocks=700_000)
    assert run(broker)["reason"] == "IN_BAND"
    assert run(Broker(), dry_run=True) == {"reason": "OK", "resolved": True, "short": False, "orders": 1}
    assert broker.calls == []


@pytest.mark.parametrize("break_it, reason", [
    (lambda b: setattr(b, "portfolio_ok", False), "PORTFOLIO_UNAVAILABLE"),
    (lambda b: setattr(b, "get_account_summary", lambda: {}), "ACCOUNT_UNREADABLE"),
    (lambda b: setattr(b, "get_account_summary", lambda: {"total_eval_amount": 2e6, "total_cash": 2e6}), "ACCOUNT_UNREADABLE"),
    (lambda b: setattr(b, "orderable", None), "ORDERABLE_UNKNOWN"),
    (lambda b: setattr(b, "orderable", float("nan")), "ORDERABLE_UNKNOWN"),
    (lambda b: setattr(b, "orderable", 0.0), "ORDERABLE_SHORT"),
])
def test_a_failed_or_blank_broker_answer_means_no_order(break_it, reason):
    broker = Broker(cash=900_000, stocks=100_000)
    break_it(broker)
    assert run(broker)["reason"] == reason and broker.calls == []


@pytest.mark.parametrize("ceiling", ["0.05", "KR:0.05,US:1"])
def test_small_start_ceiling(ceiling, monkeypatch):
    monkeypatch.setenv("SAFE_SLEEVE_MAX_SHARE", ceiling)
    broker = Broker()
    run(broker)
    assert owned(broker) == {A: 49}
    new_day()
    assert run(broker)["reason"] == "BELOW_THRESHOLD"              # stays at the ceiling
    live.LEDGER.unlink()
    assert run(broker)["reason"] == "BELOW_THRESHOLD"              # a lost ledger does not reopen it
    monkeypatch.delenv("SAFE_SLEEVE_MAX_SHARE")
    assert run(Broker())["reason"] == "NO_CEILING"


def test_unanswered_buy_is_never_repeated_blind():
    broker = Broker()
    broker.answer = "Buy order failed: 504 - <html>Gateway Time-out</html>"
    assert run(broker)["resolved"] is True                         # found by code, side and size in the execution list
    assert owned(broker) == {A: 799}
    lost = Broker()
    lost.account_name, lost.answer, lost.executions_ok = "other", "lost", False
    assert run(lost)["resolved"] is False
    lost.answer, lost.executions_ok = "ok", True
    with live.ledger() as conn:
        assert live.refresh(conn, lost, "KR") is False             # absent today is not yet proof
    new_day()
    lost.executions_ok = False
    assert run(lost)["reason"] == "UNRESOLVED_ORDER" and len(lost.calls) == 1
    lost.executions_ok = True
    assert run(lost)["reason"] == "OK" and owned(lost) == {A: 799}  # absent after the session, so buying resumes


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


@pytest.mark.parametrize("amount", [50_000, 300_000, 700_000, 1_500_000])
def test_cover_is_enough_when_only_part_of_the_proceeds_counts(amount, monkeypatch):
    monkeypatch.setattr(live, "HOOK_SECONDS", 1.0)
    broker = Broker(cash=2_000_000)
    run(broker)
    broker.cash = 0.0
    orderable = lambda: 0.985 * broker.cash  # noqa: E731
    broker.get_orderable_checked = lambda code, price: {"amount": orderable(), "unit_price": broker.price}
    assert buy_stock(broker, amount)["success"] and amount <= orderable() < amount * 1.03


def test_cover_never_sells_more_than_the_ledger_owns(monkeypatch):
    monkeypatch.setattr(live, "HOOK_SECONDS", 1.0)
    broker = Broker()
    run(broker)
    broker.calls.clear()
    broker.cash, broker.units[A] = 0.0, broker.units[A] + 500      # 500 units bought by hand
    assert buy_stock(broker, 795_000)["success"]                   # with the spare this asks for more than 799
    assert broker.calls[0] == ("sell", A, 799) and broker.units[A] == 500


@pytest.mark.parametrize("trouble", ["raises", "hangs", "refuses", "unknown_cash"])
def test_stock_buy_goes_ahead_whatever_the_sleeve_does(trouble, monkeypatch):
    broker = Broker()
    run(broker)
    broker.cash = 0.0
    monkeypatch.setattr(live, "HOOK_SECONDS", 1.0)
    if trouble == "raises":
        broker.get_orderable_checked = lambda code, price: 1 / 0
    elif trouble == "hangs":
        broker.get_orderable_checked = lambda code, price: time.sleep(2)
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
    assert buy_stock(broker, 100_000)["success"] and broker_call["after"] < 1.6


def test_accounts_that_hold_no_sleeve_make_no_extra_call():
    broker = Broker(cash=0)
    broker.get_orderable_checked = lambda code, price: pytest.fail("no sleeve, no question")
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


def rebalance_tool():
    if "tools" not in sys.path:
        sys.path.insert(0, "tools")
    import safe_sleeve_rebalance

    return safe_sleeve_rebalance


def test_tool_log_has_no_account_or_money(monkeypatch, capsys):
    tool = rebalance_tool()

    def make_trader(market, name):
        logging.getLogger("trading.domestic_stock_trading").info("Account: %s (1111****), total 123,456,789 KRW", name)
        logging.getLogger("trading.domestic_stock_trading").error("Max retries exceeded with url: /x?CANO=11112222")
        return SimpleNamespace(name=name)

    monkeypatch.setattr(logging.root, "handlers", [])
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(tool, "product_rows", lambda market, day: LIQUID)
    monkeypatch.setattr(tool, "make_trader", make_trader)
    monkeypatch.setattr(live, "rebalance", lambda *a, **k: {"reason": "IN_BAND", "resolved": True, "short": False, "orders": 0})
    assert tool.main(["--market", "kr"]) == 0
    text = "".join(capsys.readouterr())
    assert "reason=IN_BAND" in text and not any(word in text for word in ("acct", "1111", "123,456"))


def test_tool_is_silent_when_off_and_winds_down_leftovers(monkeypatch):
    tool = rebalance_tool()
    seen = []
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(tool, "product_rows", lambda market, day: LIQUID)
    monkeypatch.setattr(tool, "make_trader", lambda market, name: SimpleNamespace(name=name))
    monkeypatch.setattr(live, "rebalance", lambda trader, market, live, products, dry_run: seen.append(
        (trader.name, live)) or {"reason": "OK", "resolved": True, "short": False, "orders": 0})
    monkeypatch.delenv("SAFE_SLEEVE_MODE", raising=False)
    monkeypatch.setenv("SAFE_SLEEVE_LIVE_ACCOUNTS", "KR:main")
    monkeypatch.setattr("logging.basicConfig", lambda **k: None)
    assert tool.main(["--market", "kr"]) == 0 and seen == []       # off
    monkeypatch.setattr(live, "accounts", lambda market: ["real:old"])
    assert tool.main(["--market", "kr"]) == 0 and seen == [("old", False)]
    monkeypatch.setenv("SAFE_SLEEVE_MODE", "live")
    assert tool.main(["--market", "kr"]) == 0 and seen[1:] == [("main", True), ("old", False)]
    assert tool.main(["--market", "us"]) == 0 and seen[3:] == [("old", False)]   # the US is not listed
    alerts = []
    monkeypatch.setattr(tool, "send_ops_alert_sync", alerts.append)
    monkeypatch.setattr(live, "rebalance", lambda *a, **k: {"reason": "IN_BAND", "resolved": True, "short": True, "orders": 0})
    assert tool.main(["--market", "us"]) == 1 and "장부보다 적어" in alerts[0] and "old" not in alerts[0]


def test_korean_trader_reads_orderable_cash_strictly():
    from trading.domestic_stock_trading import DomesticStockTrading

    trader = DomesticStockTrading.__new__(DomesticStockTrading)
    trader.mode, trader.trenv = "real", SimpleNamespace(my_acct="0", my_prod="01")
    answer, seen = {"nrcvb_buy_amt": "5000", "psbl_qty_calc_unpr": "1300"}, {}

    def request(url, tr_id, params):
        seen.update(params, tr=tr_id)
        return SimpleNamespace(isOK=lambda: True, getBody=lambda: SimpleNamespace(output=answer))

    trader._request = request
    assert trader.get_orderable_checked("000660", 1000.0) == {"amount": 5000.0, "unit_price": 1300.0}
    assert seen["tr"] == "TTTC8908R" and seen["PDNO"] == "000660" and (seen["ORD_DVSN"], seen["ORD_UNPR"]) == ("01", "1000")
    answer["nrcvb_buy_amt"] = ""
    assert trader.get_orderable_checked("000660", 1000.0) is None          # blank is unknown, not zero


LIMITED = '{"rt_cd":"1","msg1":"too many calls per second","msg_cd":"EGW00215"}'


def korean_trader(monkeypatch, refusals, total=1_000_000, text=LIMITED):
    """The real Korean trader; the first ``refusals`` answers of the broker are errors. Returns it with its call log."""
    import trading.domestic_stock_trading as kr

    trader = kr.DomesticStockTrading.__new__(kr.DomesticStockTrading)
    trader.mode, trader.trenv = "real", SimpleNamespace(my_acct="0", my_prod="01")
    trader.auto_trading, trader.buy_amount = True, 1000
    asked = []
    body = SimpleNamespace(output1=[], output2=[{"tot_evlu_amt": str(total), "scts_evlu_amt": "0"}],
                           output={"nrcvb_buy_amt": str(total), "psbl_qty_calc_unpr": "1000"})

    def request(url, tr_id, params, **kwargs):
        asked.append(tr_id)
        if len(asked) <= refusals:
            return kr.ka.APIRespError(500, text)
        return SimpleNamespace(isOK=lambda: True, getBody=lambda: body, getHeader=lambda: SimpleNamespace(tr_cont=""))

    trader._request = request
    monkeypatch.setattr(kr.time, "sleep", lambda s: None)
    return trader, asked


@pytest.mark.parametrize("refusals,text,reason,asks", [
    (1, LIMITED, "OK", 2), (2, LIMITED, "OK", 3), (9, LIMITED, "ACCOUNT_UNREADABLE", 3),
    (1, '{"msg_cd":"EGW00123"}', "ACCOUNT_UNREADABLE", 1)])
def test_daily_pass_asks_again_only_after_the_per_second_limit(refusals, text, reason, asks, monkeypatch):
    broker = Broker()
    trader, asked = korean_trader(monkeypatch, refusals, text=text)
    broker.get_account_summary = trader.get_account_summary
    assert run(broker)["reason"] == reason and len(asked) == asks
    assert len(broker.calls) == (reason == "OK")


def test_other_sleeve_reads_ask_again_but_an_order_is_sent_once(monkeypatch):
    trader, asked = korean_trader(monkeypatch, 1)
    assert trader.get_orderable_checked(A, 1000.0)["amount"] == 1_000_000 and len(asked) == 2
    trader, asked = korean_trader(monkeypatch, 1)
    assert trader.get_daily_executions_checked("20260102", "20260102", side="00") == (True, []) and len(asked) == 2
    trader, asked = korean_trader(monkeypatch, 9)
    assert not trader.buy_limit_price(A, 1000, 5000)["success"] and asked == ["TTTC0012U"]
    trader, asked = korean_trader(monkeypatch, 9)
    trader.get_holding_quantity = lambda code: 5
    assert not trader.sell_all_market_price(A, quantity=5)["success"] and asked == ["TTTC0011U"]


def test_korean_market_buy_needs_cash_at_the_brokers_sizing_price():
    broker = Broker(cash=110_000)
    broker.get_orderable_checked = lambda code, price: {"amount": 110_000.0, "unit_price": 1300.0}
    order = {"stock_code": "000660", "buy_amount": 100_000, "limit_price": 1000}
    assert live._shortage(broker, "KR", order) == pytest.approx(100 * 1300 * 1.001 - 110_000)
    assert live._shortage(broker, "KR", {**order, "strict_budget": True}) < 0


# ── found by the independent review of 2026-12-29 ────────────────────────────

def test_a_sell_accepted_behind_a_server_error_is_not_sold_again():
    broker = Broker(**{A: 100})                                    # the owner's
    run(broker)
    broker.answer = "Sell order failed: 502 - Bad Gateway"
    new_day()
    assert run(broker, on=False)["resolved"] is True and owned(broker) == {}
    new_day()
    assert run(broker, on=False)["reason"] == "NOTHING_PARKED" and broker.units[A] == 100


@pytest.mark.parametrize("env", [{"MODE": ""}, {"MODE": "observe"}, {"LIVE_ACCOUNTS": "KR:other,US:acct"}])
def test_switched_off_a_stock_buy_never_sells(env, monkeypatch):
    broker = Broker()
    run(broker)
    units, broker.cash = dict(broker.units), 0.0                   # as many as the ledger says: only the switch holds it back
    broker.calls.clear()
    for name, value in env.items():
        monkeypatch.setenv(f"SAFE_SLEEVE_{name}", value)
    buy_stock(broker, 100_000)
    assert [c[0] for c in broker.calls] == ["STOCK"] and broker.units == units


def test_units_sold_by_hand_leave_the_ledger():
    broker = Broker()
    run(broker)
    broker.units, broker.cash = {A: 300}, 0.0                      # 499 of 799 sold by hand
    broker.calls.clear()
    buy_stock(broker, 100_000)
    assert [c[0] for c in broker.calls] == ["STOCK"]               # still switched on, but whose are the 300?
    broker.cash = 100_000.0                                        # inside the band: nothing to sell
    for before, after in ((799, 799), (799, 300)):                 # the second session in a row settles it
        new_day()
        assert owned(broker) == {A: before}
        run(broker, dry_run=True)
        assert owned(broker) == {A: before}                        # a preview writes nothing
        assert run(broker)["short"] is True
        assert owned(broker) == {A: after}
    broker.units = {}
    new_day()
    assert run(broker, on=False)["reason"] == "BROKER_HAS_LESS" and live.accounts("KR") == ["real:acct"]
    new_day()
    assert run(broker, on=False)["short"] is True and live.accounts("KR") == []
    broker.units = {A: 50}                                         # bought by the owner afterwards
    assert run(broker, on=False)["orders"] == 0 and broker.units == {A: 50}


@pytest.mark.parametrize("on", [True, False])
def test_one_odd_balance_answer_leaves_the_ledger_alone(on):
    broker = Broker()
    run(broker)
    for _ in range(2):                                             # odd, fine, odd again: never two in a row
        new_day()
        broker.unlisted = (A,)                                     # "ok", but the fund's row is missing
        assert run(broker, on=on, dry_run=True)["short"] is True
        result = run(broker, on=on)
        assert result["short"] is True and result["orders"] == 0 and owned(broker) == {A: 799}
        new_day()
        broker.unlisted = ()
        assert run(broker, dry_run=True)["short"] is False
        assert run(broker)["short"] is False and owned(broker) == {A: 799}
    new_day()
    run(broker, on=False)
    assert broker.units == {A: 0} and owned(broker) == {}          # nothing stays behind after switching off


def test_only_what_was_missing_twice_leaves_the_ledger():
    broker = Broker()
    run(broker)
    broker.units = {A: 789}                                        # 10 sold by hand
    new_day()
    run(broker)
    new_day()
    broker.unlisted = (A,)
    run(broker, on=False)
    assert run(broker, on=False)["short"] is True and owned(broker) == {A: 789}   # the same day again proves nothing


def test_nothing_is_bought_while_the_broker_shows_less():
    broker = Broker()
    run(broker)
    broker.units, broker.cash = {A: 100}, 900_000.0
    new_day()
    assert run(broker)["reason"] == "BROKER_HAS_LESS" and len(broker.calls) == 1


def test_the_ceiling_counts_units_the_ledger_does_not_know(monkeypatch):
    monkeypatch.setenv("SAFE_SLEEVE_MAX_SHARE", "0.05")
    broker = Broker(cash=970_000, **{B: 30})
    run(broker)
    assert broker.units == {B: 30, A: 19}                          # 5 % of the account in all, not 5 % more


def test_a_blocked_duplicate_buy_sells_nothing(tmp_path):
    from prism_core.order_intents import IntentStore, OrderIntent

    broker, store = Broker(), IntentStore(str(tmp_path / "intents.sqlite"))
    run(broker)
    broker.cash = 0.0
    broker.calls.clear()
    intent = OrderIntent.create(market="KR", account_id="x", symbol="000660", side="buy", order_style="smart", source="s",
                                source_decision_id="d", source_position_id="p", cash_amount=1e5, limit_price=1e3, reason="r")
    assert store.reserve(intent)[0]

    async def go():
        async with ExecutionService(broker, intent_store=store) as service:
            return await service.execute_buy(stock_code="000660", buy_amount=100_000, limit_price=1000, intent=intent)

    assert not asyncio.run(go())["success"] and broker.calls == []


class Transport:
    """The Korean trader class over a fake KIS connection, so requests, the env lock and time limits are the real ones."""

    def __init__(self, monkeypatch):
        from trading import domestic_stock_trading as module

        self.broker, self.delay, self.sent, self.bad_gateway = Broker(), {}, [], set()
        ka = module.ka
        monkeypatch.setattr(ka.requests, "get", self.request)
        monkeypatch.setattr(ka.requests, "post", self.request)
        monkeypatch.setattr(ka, "getTREnv", lambda: SimpleNamespace(my_url=""))
        monkeypatch.setattr(ka, "_getBaseHeader", dict)
        monkeypatch.setattr(ka, "isPaperTrading", lambda: False)
        monkeypatch.setattr(ka, "_note_order_request", lambda *a, **k: None)
        self.trader = trader = module.DomesticStockTrading.__new__(module.DomesticStockTrading)
        trader.mode, trader.account_name, trader.auto_trading, trader.buy_amount = "real", "acct", True, 1000
        trader.trenv = SimpleNamespace(my_acct="0", my_prod="01")
        trader._activate_account = lambda: None

    def request(self, url, headers, timeout, params=None, data=None):
        name, p = url.rsplit("/", 1)[1], params or json.loads(data)
        self.sent.append((time.monotonic(), name))
        wait = self.delay.get(name, self.delay.get("*", 0))
        time.sleep(min(wait, timeout))
        if wait > timeout:
            raise OSError("read timed out")
        body = self.answer(name, headers["tr_id"], p)
        if name in self.bad_gateway:
            return SimpleNamespace(status_code=504, text="<html>Gateway Time-out</html>")
        return SimpleNamespace(status_code=200, headers={"tr_cont": ""}, json=lambda: {"rt_cd": "0", "msg_cd": "", "msg1": "", **body})

    def answer(self, name, tr_id, p):
        broker = self.broker
        if name == "inquire-balance":
            rows, summary = broker._get_portfolio_checked()[1], broker.get_account_summary()
            return {"output1": [{"pdno": r["stock_code"], "hldg_qty": str(r["quantity"]), "prpr": str(r["current_price"]),
                                 "evlu_amt": str(r["eval_amount"])} for r in rows],
                    "output2": [{"tot_evlu_amt": str(summary["total_eval_amount"]),
                                 "scts_evlu_amt": str(summary["total_eval_amount"] - summary["total_cash"])}]}
        if name == "inquire-price":
            return {"output": {"stck_prpr": str(int(broker.price)), "acml_vol": "1"}}
        if name == "inquire-psbl-order":
            return {"output": {"nrcvb_buy_amt": str(broker.cash), "psbl_qty_calc_unpr": str(broker.price)}}
        if name == "order-cash":
            return {"output": {"ODNO": broker._order("buy" if tr_id == "TTTC0012U" else "sell", p["PDNO"], int(p["ORD_QTY"]))["order_no"]}}
        assert name == "inquire-daily-ccld"
        return {"output1": broker.rows}


def test_a_buy_accepted_behind_a_server_error_is_not_bought_again(monkeypatch):
    monkeypatch.setenv("SAFE_SLEEVE_MAX_SHARE", "0.05")
    kis = Transport(monkeypatch)
    kis.bad_gateway = {"order-cash"}
    assert run(kis.trader)["resolved"] is True and owned(kis.trader) == {A: 49}
    kis.bad_gateway = set()
    new_day()
    assert run(kis.trader)["orders"] == 0 and kis.broker.units == {A: 49}


@pytest.mark.parametrize("delay", [{"*": 1.4}, {"inquire-balance": 60}, {"order-cash": 60}])
def test_nothing_of_the_sleeve_starts_after_the_time_limit(delay, monkeypatch):
    kis = Transport(monkeypatch)
    run(kis.trader)
    kis.broker.cash, kis.sent, kis.delay = 0.0, [], delay
    monkeypatch.setattr(live, "HOOK_SECONDS", 3.0)

    async def stock_order(**kwargs):   # the real one starts with a quote over the same connection
        return await asyncio.to_thread(kis.trader._request, "/quote-for-the-stock-order", "X", {"PDNO": "000660"})

    kis.answer = (lambda answer: lambda name, *a: {} if name.startswith("quote") else answer(name, *a))(kis.answer)
    kis.trader.async_buy_stock = stock_order
    started = time.monotonic()
    buy_stock(kis.trader, 100_000)
    time.sleep(1.5)                                                # an abandoned thread would show itself here
    (stock,) = [at for at, name in kis.sent if name.startswith("quote")]
    others = [at for at, name in kis.sent if not name.startswith("quote")]
    assert others and stock - started < 3.3 and max(others) < stock
