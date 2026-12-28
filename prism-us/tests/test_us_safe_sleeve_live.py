"""The sleeve's US order path through the real trader class with a fake KIS transport."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
for path in (str(ROOT), str(ROOT / "prism-us"), str(ROOT / "prism-us" / "trading")):
    if path not in sys.path:
        sys.path.insert(0, path)

import us_stock_trading as ust  # noqa: E402
from prism_core import safe_sleeve_live as live  # noqa: E402
from prism_core.execution_service import ExecutionService  # noqa: E402

LIQUID = [("SGOV", 1e9, 0.04), ("BIL", 1e8, 0.04)]


class Reply:
    def __init__(self, ok=True, header="", **body):
        self.ok, self.header, self.body = ok, header, body

    isOK = lambda self: self.ok  # noqa: E731
    getBody = lambda self: SimpleNamespace(**self.body)  # noqa: E731
    getHeader = lambda self: SimpleNamespace(tr_cont=self.header)  # noqa: E731
    getErrorCode = lambda self: "X"  # noqa: E731
    getErrorMessage = lambda self: "refused"  # noqa: E731


class Kis:
    """USD account: SGOV trades at 100, every order fills at 100."""

    def __init__(self, cash=1000.0, stock=0.0):
        self.cash, self.stock, self.sgov, self.orders, self.limited = cash, stock, 0, [], []
        self.fail_exchange = self.blank_orderable = self.blank = self.unlisted = False

    def __call__(self, url, tr_id, params, *, request_cont="", postFlag=False):
        self.limited.append(ust.ka.REQUEST_DEADLINE.get() is not None)
        name = url.rsplit("/", 1)[1]
        if name == "inquire-balance":
            venue = params["OVRS_EXCG_CD"]
            if self.fail_exchange and venue == "NYSE":
                return Reply(False)
            if self.unlisted and venue == "AMEX":
                return Reply(output1=[])
            held = {"AMEX": ("SGOV", self.sgov, self.sgov * 100.0), "NASD": ("AAPL", 1 if self.stock else 0, self.stock)}.get(venue)
            row = {"ovrs_pdno": held[0], "ovrs_cblc_qty": str(held[1]), "now_pric2": "100",
                   "ovrs_stck_evlu_amt": str(held[2])} if held and held[1] else None
            return Reply(output1=[{**row, **({self.blank: ""} if self.blank else {})}] if row else [])
        if name == "inquire-present-balance":
            return Reply(output2=[{"crcy_cd": "USD", "frcr_dncl_amt_2": str(self.cash), "frst_bltn_exrt": "1400",
                                   "frcr_buy_amt_smtl": "0", "frcr_sll_amt_smtl": "0"}], output3={})
        if name == "price":
            return Reply(output={"last": "" if self.blank == "last" else "100", "base": "101"})
        if name == "inquire-psamount":
            assert tr_id == "TTTS3007R" and float(params["OVRS_ORD_UNPR"]) > 0
            return Reply(output={"ovrs_ord_psbl_amt": "" if self.blank_orderable else str(self.cash)})
        if name == "order":
            side = "02" if tr_id == "TTTT1002U" else "01"
            qty = int(params["ORD_QTY"])
            self.orders.append((side, params["PDNO"], qty, params["OVRS_ORD_UNPR"], params["OVRS_EXCG_CD"]))
            if params["PDNO"] == "SGOV":
                self.sgov += qty if side == "02" else -qty
                self.cash += -qty * 100.0 if side == "02" else qty * 100.0
            return Reply(output={"ODNO": f"{len(self.orders):010d}"})
        if name == "inquire-ccnl":
            return Reply(output=[{"odno": f"{i:010d}", "orgn_odno": "", "pdno": code, "sll_buy_dvsn_cd": side,
                                  "ft_ord_qty": str(qty), "ft_ccld_qty": str(qty)}
                                 for i, (side, code, qty, *_) in enumerate(self.orders, start=1)])
        raise AssertionError(name)


@pytest.fixture
def account(monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LEDGER", tmp_path / "sleeve.sqlite")
    monkeypatch.setattr(live, "tradable", lambda market, now=None: True)
    monkeypatch.setattr(live, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(ust.time, "sleep", lambda s: None)
    for name, value in (("MODE", "live"), ("LIVE_ACCOUNTS", "US:acct"), ("MAX_SHARE", "1")):
        monkeypatch.setenv(f"SAFE_SLEEVE_{name}", value)
    monkeypatch.setattr(ust, "_EXCHANGE_CACHE", {"SGOV": "AMEX", "BIL": "AMEX", "AAPL": "NASD"})
    trader = ust.USStockTrading.__new__(ust.USStockTrading)
    trader.mode, trader.account_name, trader.auto_trading, trader.buy_amount = "real", "acct", True, 100.0
    trader.trenv = SimpleNamespace(my_acct="0", my_prod="01")
    trader._request = Kis()
    monkeypatch.setattr(trader, "is_market_open", lambda: True, raising=False)
    return trader


def rebalance(trader):
    return live.rebalance(trader, "US", live=True, products=LIQUID, sleep=lambda s: None)


def test_buy_then_sell_for_a_stock_order(account):
    kis = account._request
    assert rebalance(account) == {"reason": "OK", "resolved": True, "short": False, "orders": 1}
    assert kis.orders == [("02", "SGOV", 7, "100.10", "AMEX")]           # 800 of 1000, whole units at the limit
    assert rebalance(account)["orders"] == 0 and len(kis.orders) == 1
    kis.cash, kis.stock, kis.limited = 50.0, 250.0, []

    async def go():
        async def buy(**kwargs):
            kis.orders.append(("STOCK", kwargs["ticker"], kis.cash))
            kis.limited.append(ust.ka.REQUEST_DEADLINE.get() is not None)
            return {"success": True, "order_no": "9"}
        account.async_buy_stock = buy
        async with ExecutionService(account) as service:
            return await service.execute_buy(ticker="AAPL", buy_amount=200.0, limit_price=100.0)

    assert asyncio.run(go())["success"]
    assert kis.orders[1:] == [("01", "SGOV", 2, "99.90", "AMEX"), ("STOCK", "AAPL", 250.0)]
    assert all(kis.limited[:-1]) and not kis.limited[-1]                   # a time limit only for the sleeve's own calls


@pytest.mark.parametrize("flag", ["fail_exchange", "blank_orderable"])
def test_partial_answers_place_nothing(account, flag):
    setattr(account._request, flag, True)
    assert rebalance(account)["reason"] == {"fail_exchange": "PORTFOLIO_UNAVAILABLE", "blank_orderable": "ORDERABLE_UNKNOWN"}[flag]
    assert account._request.orders == []


@pytest.mark.parametrize("field", ["ovrs_cblc_qty", "now_pric2", "ovrs_stck_evlu_amt", "last"])
def test_a_blank_holding_or_quote_is_not_zero_or_yesterday(account, field):
    kis = account._request
    kis.cash, kis.stock, kis.blank = 450.0, 550.0, field
    assert rebalance(account)["reason"] == ("ORDERABLE_UNKNOWN" if field == "last" else "PORTFOLIO_UNAVAILABLE")
    assert kis.orders == []


def test_an_exchange_answering_an_empty_list_changes_and_buys_nothing(account):
    kis = account._request
    rebalance(account)
    with live.ledger() as conn:
        conn.execute("DELETE FROM sleeve_runs")
        conn.execute("UPDATE sleeve_orders SET day = '2026-01-02'")
    kis.unlisted, kis.cash = True, 1000.0
    assert rebalance(account)["reason"] == "BROKER_HAS_LESS" and len(kis.orders) == 1
    with live.ledger() as conn:
        assert live.held(conn, "US", "real:acct") == {"SGOV": 7}


def test_cancel_carries_the_remaining_quantity(account):
    sent = []
    account._request = lambda url, tr_id, params, **kw: sent.append((tr_id, params)) or Reply(output={"ODNO": "2"})
    with live.ledger() as conn:
        conn.execute("INSERT INTO sleeve_orders (market, account, day, side, code, qty, order_no, filled, status, created_at) "
                     "VALUES ('US','real:acct','2026-12-29','buy','SGOV',5,'0000000001',2,'SUBMITTED',0)")
        live._cancel_open_buys(conn, account, "US")
    (tr_id, params), = sent
    assert tr_id == "TTTT1004U" and json.loads(params["ORD_QTY"]) == 3 and params["ORGN_ODNO"] == "0000000001"
