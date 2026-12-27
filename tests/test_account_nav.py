import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from prism_core import account_nav as nav

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("account_nav_snapshot", ROOT / "tools" / "account_nav_snapshot.py")
snap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(snap)


def _account(total, cash, holdings):
    return {"total": total, "cash": cash, "holdings_value": total - cash, "holdings": holdings, "unrealized": 0.0}


def test_trade_amounts_use_execution_price_and_flag_fallback():
    prev = {"A": {"quantity": 10, "price": 100.0}}
    now = {"A": {"quantity": 4, "price": 110.0}, "B": {"quantity": 5, "price": 50.0}}
    bought, sold, fallbacks = nav.trade_amounts(prev, now, {("A", "sell"): 105.0})
    assert sold == pytest.approx(6 * 105.0)
    assert bought == pytest.approx(5 * 50.0)
    assert fallbacks == ["B:buy"]


def test_build_row_separates_deposit_from_trading():
    prev = {"cash": 1_000_000.0, "total_assets": 10_000_000.0,
            "holdings_json": json.dumps({"005930": {"quantity": 10, "price": 70_000.0}})}
    # Sold all 10 at 72,000 (720,000 proceeds), bought nothing, and deposited 5,000,000.
    account = _account(16_720_000.0, 1_000_000.0 + 720_000.0 + 5_000_000.0, {})
    execs = [{"pdno": "005930", "sll_buy_dvsn_cd": "01", "tot_ccld_qty": "10", "avg_prvs": "72000",
              "ord_dt": "20270104", "ord_tmd": "100000"}]
    row = snap.build_row("kr", "2027-01-04", account, prev, execs)
    assert row["flow_source"] == "inferred"
    assert row["external_flow"] == pytest.approx(5_000_000.0)


def test_small_residual_stays_in_return_as_cost():
    prev = {"cash": 0.0, "total_assets": 10_000.0, "holdings_json": json.dumps({"AAPL": {"quantity": 10, "price": 200.0}})}
    # Sold 10 at 200 but cash only rose 1,998 (fees): residual -2 is a cost, not a withdrawal.
    row = snap.build_row("us", "2027-01-05", _account(9_998.0, 1_998.0, {}), prev,
                         [{"pdno": "AAPL", "sll_buy_dvsn_cd": "01", "ft_ccld_qty": "10", "ft_ccld_unpr3": "200",
                           "ord_dt": "20270105", "ord_tmd": "093500"}])
    assert row["flow_residual"] == pytest.approx(-2.0)
    assert row["external_flow"] == 0.0


def test_unknown_executions_keep_flow_unknown():
    prev = {"cash": 0.0, "total_assets": 1.0, "holdings_json": "{}"}
    row = snap.build_row("kr", "2027-01-04", _account(1.0, 1.0, {}), prev, None)
    assert row["external_flow"] is None and row["flow_source"] == "unknown"


def test_twr_removes_flows_and_stops_at_unknown():
    rows = [
        {"date": "2026-12-30", "total_assets": 100.0, "external_flow": 0.0},
        {"date": "2027-01-04", "total_assets": 110.0, "external_flow": 0.0},   # +10%
        {"date": "2027-01-05", "total_assets": 160.0, "external_flow": 50.0},  # deposit, flat market
        {"date": "2027-01-06", "total_assets": 144.0, "external_flow": 0.0},   # -10%
        {"date": "2027-01-07", "total_assets": 150.0, "external_flow": None},  # unknown: stop
    ]
    curve = nav.twr_curve(rows)
    assert [p["date"] for p in curve][-1] == "2027-01-06"
    assert curve[2]["twr_pct"] == pytest.approx(10.0)
    assert curve[3]["twr_pct"] == pytest.approx(-1.0)
    assert nav.max_drawdown_pct(curve) == pytest.approx(-10.0)


def test_upsert_keeps_manual_flow(tmp_path):
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    nav.ensure_schema(conn)
    base = {"market": "us", "date": "2027-01-05", "currency": "USD", "total_assets": 1.0, "cash": 1.0,
            "holdings_value": 0.0, "unrealized_pnl": 0.0, "bought_amount": 0.0, "sold_amount": 0.0,
            "flow_residual": 0.0, "external_flow": 0.0, "flow_source": "inferred", "holdings_json": "{}",
            "note": None, "captured_at": "x"}
    snap.upsert(conn, base)
    conn.execute("UPDATE account_nav_daily SET external_flow=500, flow_source='manual'")
    snap.upsert(conn, base)
    assert conn.execute("SELECT external_flow, flow_source FROM account_nav_daily").fetchone() == (500.0, "manual")


def test_holiday_run_records_nothing(tmp_path, monkeypatch):
    def no_broker(market):
        raise AssertionError("broker must not be queried on a holiday")
    monkeypatch.setattr(snap, "make_trader", no_broker)
    monkeypatch.setattr(snap, "is_session", lambda market, day: False)
    db = tmp_path / "nav.sqlite"
    assert snap.main(["--market", "kr", "--db", str(db)]) == 0
    assert not db.exists()  # the ledger is not even opened


def test_real_calendar_marks_year_end_holidays():
    import datetime as dt
    from prism_core.add_plan import is_session
    assert not is_session("kr", dt.date(2026, 12, 25)) and not is_session("kr", dt.date(2026, 12, 31))
    assert is_session("kr", dt.date(2026, 12, 30)) and is_session("us", dt.date(2026, 12, 31))
