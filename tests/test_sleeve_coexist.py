"""A parked short-term bill fund must not look like a stock anywhere; without one nothing changes."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "examples"), str(ROOT / "tools")]

from prism_core import safe_sleeve  # noqa: E402

KR_STOCK = {"stock_code": "005930", "stock_name": "삼성전자", "quantity": 10, "avg_price": 100.0, "eval_amount": 1100.0,
            "profit_amount": 100.0, "profit_rate": 10.0}
KR_FUND = {"stock_code": "357870", "stock_name": "TIGER CD", "quantity": 5, "avg_price": 100.0, "eval_amount": 505.0,
           "profit_amount": 5.0, "profit_rate": 1.0}
US_STOCK = {"ticker": "AAPL", "stock_name": "APPLE", "quantity": 1, "avg_price": 100.0, "eval_amount": 90.0,
            "profit_amount": -10.0, "profit_rate": -10.0, "exchange": "NASD"}
US_FUND = {"ticker": "SGOV", "stock_name": "SGOV ETF", "quantity": 2, "avg_price": 100.0, "eval_amount": 201.0,
           "profit_amount": 1.0, "profit_rate": 0.5, "exchange": "AMEX"}


def test_split_and_profit():
    assert safe_sleeve.split_rows("KR", [KR_STOCK, KR_FUND]) == ([KR_STOCK], [KR_FUND])
    assert safe_sleeve.split_rows("us", [US_FUND]) == ([], [US_FUND])
    assert safe_sleeve.value_and_profit([KR_STOCK]) == (1100.0, 100.0, 10.0)
    assert safe_sleeve.value_and_profit([]) == (0, 0, 0.0)


def test_reconcile_ignores_the_fund_even_when_the_inverse_registry_is_unavailable(monkeypatch):
    import holdings_reconcile as hr

    class Service:
        account_key = "k"
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get_portfolio(self, strict): return [US_STOCK, US_FUND]

    monkeypatch.setattr(hr, "inverse_lane_products", lambda market: set())
    ok, broker, _ = asyncio.run(hr.broker_view("US", {"name": "a", "account_key": "k"}, with_quotes=None,
                                               service_factory=lambda *a: Service()))
    assert ok and set(broker) == {"AAPL"}


def test_fill_chaser_leaves_the_fund_orders_alone():
    import fill_chaser as fc

    kr = [{"order_no": n, "stock_code": c, "sll_buy_dvsn_cd": "02", "psbl_qty": 1, "ord_unpr": 10} for n, c in (("1", "005930"), ("2", "357870"))]
    us = [{"order_no": n, "ticker": c, "sll_buy_dvsn_cd": "02", "nccs_qty": 1, "ord_unpr": 10} for n, c in (("1", "AAPL"), ("2", "SGOV"))]
    trader = SimpleNamespace(get_revisable_orders=lambda: kr, get_unfilled_orders=lambda: us)
    assert [o["ticker"] for o in asyncio.run(fc._inquire_open_orders(trader, "KR"))] == ["005930"]
    assert [o["ticker"] for o in asyncio.run(fc._inquire_open_orders(trader, "US"))] == ["AAPL"]


def test_fund_takes_no_inverse_slot(monkeypatch):
    from prism_inverse.adapters import kis_broker as kb

    kr = kb.KrBroker.__new__(kb.KrBroker)
    kr.t, kr.slot_amount = SimpleNamespace(_get_portfolio_checked=lambda: (True, [KR_STOCK, KR_FUND])), 1000.0
    assert kr.used_slots() == 1.0
    monkeypatch.setitem(sys.modules, "us_stock_trading", SimpleNamespace(PortfolioQueryError=RuntimeError))
    us = kb.UsBroker.__new__(kb.UsBroker)
    us.t, us.slot_amount = SimpleNamespace(get_portfolio=lambda strict: [US_STOCK, US_FUND]), 100.0
    assert us.used_slots() == 1.0


def _message(kr, us, monkeypatch):
    pytest.importorskip("telegram")
    from trading import portfolio_telegram_reporter as mod

    seen = {}
    reporter = mod.PortfolioTelegramReporter.__new__(mod.PortfolioTelegramReporter)
    reporter.trading_mode = "real"
    monkeypatch.setattr(reporter, "_season2_profit_line",
                        lambda market, start, total, cash, quantities, cur: seen.update({market: quantities}) or "")
    text = reporter.create_portfolio_message(
        kr, {"total_eval_amount": 2000.0, "total_profit_amount": 105.0, "total_profit_rate": 7.0, "total_cash": 395.0},
        us, {"total_eval_amount": sum(r["eval_amount"] for r in us), "total_profit_amount": -9.0, "total_profit_rate": -3.0,
             "usd_cash": 109.0, "total_asset_usd": 400.0})
    return text, seen


def test_telegram_shows_waiting_money_on_its_own_line(monkeypatch):
    text, seen = _message([KR_STOCK, KR_FUND], [US_STOCK, US_FUND], monkeypatch)
    assert "대기 자금(단기채): `505원` (25.2%)" in text and "대기 자금(단기채): `$201.00` (50.2%)" in text
    assert "한국 보유종목* (1개)" in text and "미국 보유종목* (1개)" in text and "TIGER CD" not in text and "SGOV" not in text
    assert "평가손익: `+100원` (+10.00%)" in text and "보유주식: `$90.00`" in text and "평가손익: `$-10.00` (-10.00%)" in text
    assert seen == {"kr": {"005930": 10.0, "357870": 5.0}, "us": {"AAPL": 1.0, "SGOV": 2.0}}   # the season return sees everything
    plain, _ = _message([KR_STOCK], [US_STOCK], monkeypatch)
    assert "대기 자금" not in plain and "평가손익: `+105원` (+7.00%)" in plain and "(-3.00%)" in plain   # broker totals untouched


@pytest.mark.parametrize("module,rows,account", [
    ("generate_dashboard_json", ([KR_STOCK], [KR_FUND]), {"total_eval_amount": 2000.0, "total_profit_amount": 105.0, "total_profit_rate": 7.0}),
    ("generate_us_dashboard_json", ([US_STOCK], [US_FUND]), {"total_asset_usd": 400.0, "usd_cash": 109.0}),
])
def test_dashboard_summary(module, rows, account):
    pytest.importorskip("telegram")
    mod = __import__(module)
    generator = next(v for k, v in vars(mod).items() if k.endswith("DashboardDataGenerator"))
    stocks, parked = ([{"ticker": r.get("ticker") or r["stock_code"], "value": r["eval_amount"], "profit": r["profit_amount"]}
                       for r in part] for part in rows)
    calc = lambda *a: generator.calculate_real_trading_summary(None, *a)
    with_fund, without = calc(stocks, account, parked), calc(stocks, account)
    assert with_fund["total_stocks"] == 1 and with_fund["parked_amount"] == parked[0]["value"]
    assert with_fund["total_profit_amount"] == stocks[0]["profit"] and "parked_amount" not in without
    assert calc(stocks, account, []) == without


def test_sleeve_funds_never_reach_the_stock_screen_or_the_buy_decision():
    """KR: the master universe; US: the listed universe; both agents refuse a report about one."""
    from cores import kis_market_snapshot as snap

    master = SimpleNamespace(names={"005930": "a", "357870": "b"}, listed_dates={}, observed_date="20261229")
    seen = []

    class Cap:
        def reindex(self, codes):
            seen.extend(codes)
            raise snap.KisSnapshotError("stop here")

    master.cap_df = Cap()
    original = snap._today_kst, snap.previous_session
    snap._today_kst, snap.previous_session = (lambda: "20261229"), (lambda day: "20261228")
    try:
        with pytest.raises(snap.KisSnapshotError):
            snap.build_kis_snapshot_bundle("20261229", master_fetcher=lambda: master)
    finally:
        snap._today_kst, snap.previous_session = original
    assert seen == ["005930"]


def test_kr_agent_refuses_a_report_about_a_sleeve_fund():
    pytest.importorskip("mcp_agent")
    from stock_tracking_agent import StockTrackingAgent

    async def info(path):
        return "357870", "TIGER CD"

    agent = SimpleNamespace(_get_db_lock=lambda: None, _extract_ticker_info=info)
    result = asyncio.run(StockTrackingAgent._analyze_report_core(agent, "357870_x.pdf"))
    assert result["success"] is False and "Safe-asset sleeve" in result["error"]
