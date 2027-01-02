import asyncio
import datetime as dt
import json
import sqlite3

import pytest

from prism_core import season


def test_season3_switches_on_kst_new_year():
    kst = season.KST
    assert not season.season3_active(dt.datetime(2026, 12, 31, 23, 59, tzinfo=kst))
    assert season.season3_active(dt.datetime(2027, 1, 1, 0, 0, tzinfo=kst))
    # 2026-12-31 15:30 in New York is already 2027-01-01 in Seoul
    assert season.season3_active(dt.datetime(2026, 12, 31, 15, 30, tzinfo=dt.timezone(dt.timedelta(hours=-5))))


def test_closed_trade_stats_split_wins_and_losses():
    stats = season.closed_trade_stats([12.0, -4.0, 6.0, -2.0, 0.0])
    assert (stats["count"], stats["wins"], stats["losses"]) == (5, 2, 3)
    assert stats["avg_win"] == pytest.approx(9.0)
    assert stats["avg_loss"] == pytest.approx(-2.0)
    assert stats["ratio"] == pytest.approx(4.5)
    none = season.closed_trade_stats([])
    block = season.trade_stats_block(stats, none)
    assert "5건 · 승률 40.0% (2승 3패)" in block and "손익비 4.50" in block and "계좌 수익률과 다릅니다" in block
    assert "시즌2" not in block
    assert "아직 청산한 매매가 없습니다" in season.trade_stats_block(none, none)


def test_trades_carried_over_from_season2_are_counted_apart():
    stats, carried = season.season3_trade_stats([
        (44.6, "2026-11-24 05:32:52"), (-3.0, "2026-12-31 23:59:59"), (8.0, "2027-01-01 00:00:00"), (-5.0, "2027-01-04 10:00:00")])
    assert (stats["count"], stats["avg_win"], stats["avg_loss"]) == (2, 8.0, -5.0)
    assert (carried["count"], carried["avg_win"], carried["avg_loss"]) == (2, 44.6, -3.0)
    only_carried = season.trade_stats_block(season.closed_trade_stats([]), carried)
    assert "아직 청산한 매매가 없습니다" in only_carried
    assert "시즌2에서 넘어온 종목의 청산 (위 통계에서 제외)\n- 2건" in only_carried and "+44.60%" in only_carried


def _rows():
    return [
        {"date": "2026-12-30", "total_assets": 12_000_000.0, "external_flow": 0.0},
        {"date": "2026-12-31", "total_assets": 12_000_000.0, "external_flow": 0.0},  # exchange holiday
        {"date": "2027-01-04", "total_assets": 15_300_000.0, "external_flow": 3_000_000.0},
        {"date": "2027-01-05", "total_assets": 14_994_000.0, "external_flow": 0.0},
    ]


def test_account_performance_removes_deposit_and_counts_sessions():
    closes = {"KOSPI": {"2026-12-30": 100.0, "2027-01-04": 101.0, "2027-01-05": 99.0}}
    perf = season.account_performance(_rows(), closes)
    # 12.0M -> 12.3M (+2.5%) then -2% => +0.45%
    assert perf["twr_pct"] == pytest.approx(0.45)
    assert perf["days"] == 2
    assert perf["invested"] == pytest.approx(15_000_000.0)
    assert perf["indexes"]["KOSPI"] == pytest.approx(-1.0)
    assert perf["mdd_pct"] == pytest.approx(-2.0)
    text = season.account_performance_block(perf, lambda v: f"{v:,.0f}원")
    assert "2026-12-30 종가 ~ 2027-01-05 종가 (2거래일)" in text
    assert "계좌 누적 수익률: +0.45%" in text and "KOSPI -1.00%" in text
    assert "투입 원금 15,000,000원 (시작 평가액 12,000,000원, 입출금 +3,000,000원)" in text


def test_account_performance_before_first_session_and_without_rows():
    perf = season.account_performance(_rows()[:1], {})
    assert "첫 거래일 마감 뒤부터" in season.account_performance_block(perf, str)
    assert season.account_performance([], {}) is None
    assert "표시하지 않습니다" in season.account_performance_block(None, str)


def test_season_rows_keep_only_the_base_and_season(tmp_path):
    from prism_core import account_nav as nav
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    assert season.season_rows(conn, "kr") == []
    nav.ensure_schema(conn)
    for date in ("2026-12-29", "2026-12-30", "2027-01-04"):
        conn.execute(nav.UPSERT_SQL, ["kr", date, "KRW", 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "x", "{}", None, "t"])
    assert [r["date"] for r in season.season_rows(conn, "kr")] == ["2026-12-30", "2027-01-04"]


def test_kr_simulator_message_season3(monkeypatch):
    from stock_tracking_agent import StockTrackingAgent
    monkeypatch.setattr(season, "season3_active", lambda now=None: True)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE stock_holdings (ticker, company_name, buy_price, current_price, buy_date, scenario,"
                 " target_price, stop_loss, account_key)")
    conn.execute("CREATE TABLE trading_history (profit_rate, scenario, account_key, sell_date, buy_date)")
    conn.execute("INSERT INTO stock_holdings VALUES ('005930', '삼성전자', 100, 110, '2027-01-04 10:00:00', '{}', 130, 93, 'k')")
    conn.executemany("INSERT INTO trading_history VALUES (?, '{}', 'k', ?, ?)",
                     [(50.0, "2026-12-20 10:00:00", "2026-12-01 10:00:00"), (10.0, "2027-01-05 10:00:00", "2027-01-04 10:00:00"),
                      (-5.0, "2027-01-06 10:00:00", "2027-01-04 10:00:00"), (44.0, "2027-01-06 10:00:00", "2026-11-24 10:00:00")])
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.conn, agent.cursor = conn, conn.cursor()
    agent._account_scope = lambda: ("k", "primary")
    agent._stamp_scenario_market_regime = lambda scenario: {}
    agent.max_slots, agent.account_slots = 10, None
    text = asyncio.run(agent.generate_report_summary())
    assert "시즌3 · 가상 운용 기록" in text
    assert "목표가" not in text and "손절가: 93원" in text
    assert "2건 · 승률 50.0% (1승 1패)" in text  # the 2026 trade is outside the season
    assert "제외)\n- 1건 · 승률 100.0% (1승 0패)\n- 평균 수익 +44.00%" in text  # bought in Season 2
    assert "누적 수익률" not in text and "실제 매매와 무관" not in text
    assert "금융투자업자가 아니고" in text


def test_account_report_season3_layout(tmp_path, monkeypatch):
    from trading import portfolio_telegram_reporter as mod
    from trading.portfolio_telegram_reporter import PortfolioTelegramReporter
    _nav_conn(tmp_path, []).commit()
    monkeypatch.setattr(mod, "NAV_DB", tmp_path / "nav.sqlite")
    reporter = PortfolioTelegramReporter.__new__(PortfolioTelegramReporter)
    reporter.trading_mode = "real"
    perf = season.account_performance(_rows(), {"KOSPI": {"2026-12-30": 100.0, "2027-01-05": 99.0}})
    summary = {"total_eval_amount": 14_994_000, "total_profit_amount": 0, "total_profit_rate": 0,
               "deposit": 14_994_000, "total_cash": 14_994_000}
    text = reporter.create_portfolio_message([], summary, [], {}, season3_perf={"kr": perf, "us": None})
    assert "*시즌3*" in text and "시간가중수익률" in text
    assert "시즌 수익" not in text and "시작금액" not in text
    assert "계좌 누적 수익률: +0.45%" in text
    assert text.rstrip().endswith("개별 투자 상담을 제공하지 않습니다.")
    old = reporter.create_portfolio_message([], summary, [], {})
    assert "*시즌2*" in old and "시즌 수익" in old


def _season2_text(tmp_path, monkeypatch, rows, total, cash=None, portfolio=()):
    from trading import portfolio_telegram_reporter as mod
    _nav_conn(tmp_path, rows).commit()
    monkeypatch.setattr(mod, "NAV_DB", tmp_path / "nav.sqlite")
    reporter = mod.PortfolioTelegramReporter.__new__(mod.PortfolioTelegramReporter)
    reporter.trading_mode = "real"
    cash = total if cash is None else cash
    summary = {"total_eval_amount": total, "total_profit_amount": 0, "total_profit_rate": 0,
               "deposit": cash, "total_cash": cash}
    return reporter.create_portfolio_message(list(portfolio), summary, [], {})


BASE = {"date": "2026-12-25", "total_assets": 11_986_052.0, "external_flow": 0.0}
DEPOSIT = {"date": "2026-12-28", "total_assets": 15_021_999.0, "external_flow": 3_029_992.0}


def test_season2_report_takes_the_deposit_out(tmp_path, monkeypatch):
    text = _season2_text(tmp_path, monkeypatch, [BASE, DEPOSIT], 15_021_999)
    assert "시즌 수익: `+2,022,206원` (+20.28%)" in text
    assert "입출금: `+3,029,992원` (수익에서 제외)" in text
    # +1% on the larger balance is +1% on the season return, not +1.5%
    later = _season2_text(tmp_path, monkeypatch, [], 15_021_999 * 1.01, cash=15_021_999)
    assert "(+21.49%)" in later


def test_season2_report_catches_a_deposit_before_the_next_snapshot(tmp_path, monkeypatch):
    text = _season2_text(tmp_path, monkeypatch, [BASE], 14_986_052)
    assert "시즌 수익: `+2,016,251원` (+20.22%)" in text and "입출금: `+3,000,000원`" in text
    # cash spent on a new holding is not a withdrawal
    bought = _season2_text(tmp_path, monkeypatch, [], 11_986_052, cash=10_986_052,
                           portfolio=[{"stock_code": "005930", "quantity": 10}])
    assert "(+20.22%)" in bought and "입출금" not in bought


def test_season2_report_without_flow_or_with_an_unknown_one(tmp_path, monkeypatch):
    text = _season2_text(tmp_path, monkeypatch, [BASE], 11_986_052)
    assert "시즌 수익: `+2,016,251원` (+20.22%)" in text and "입출금" not in text
    text = _season2_text(tmp_path, monkeypatch, [{**DEPOSIT, "external_flow": None}], 15_021_999)
    assert "입출금 확인 중" in text and "+50." not in text


def test_dashboard_card_return_takes_the_deposit_out(tmp_path):
    conn = _nav_conn(tmp_path, [BASE, DEPOSIT])
    account = {"total_eval_amount": 15_021_999.0, "total_cash": 15_021_999.0}
    fields = season.season2_dashboard_fields(conn, "kr", [], account)
    assert fields["season_return_pct"] == pytest.approx(20.283, abs=0.001)
    assert fields["season_net_flow"] == pytest.approx(3_029_992.0)
    assert season.season2_dashboard_fields(conn, "kr", [], {}) == {}
    us = season.season2_dashboard_fields(conn, "us", [{"ticker": "AAA", "quantity": 1}],
                                         {"total_asset_usd": 10_300.0, "usd_cash": 8_000.0, "net_unsettled_usd": 100.0})
    assert us["season_return_pct"] == pytest.approx(3.0) and us["season_net_flow"] == 0.0


def _nav_conn(tmp_path, rows):
    from prism_core import account_nav as nav
    conn = sqlite3.connect(tmp_path / "nav.sqlite")
    nav.ensure_schema(conn)
    for r in rows:
        conn.execute(nav.UPSERT_SQL, ["kr", r["date"], "KRW", r["total_assets"], r["total_assets"], 0.0, 0.0, 0.0, 0.0, 0.0,
                                      r["external_flow"], "x", "{}", None, "t"])
    return conn


def test_dashboard_block_is_off_before_the_season(tmp_path):
    before = dt.datetime(2026, 12, 31, 12, 0, tzinfo=season.KST)
    assert season.dashboard_block(_nav_conn(tmp_path, _rows()), "kr", {}, [], "2025-09-29", now=before) is None


def test_dashboard_block_account_curve_months_and_trade_stats(tmp_path):
    rows = _rows() + [{"date": "2027-02-01", "total_assets": 14_994_000.0 * 1.02, "external_flow": 0.0}]
    closes = {"KOSPI": {"2026-12-30": 100.0, "2027-01-04": 101.0, "2027-01-05": 99.0, "2027-02-01": 110.0},
              "KOSDAQ": {"2026-12-30": 50.0, "2027-01-05": 55.0}}
    trades = [{"sell_date": "2025-09-28 10:00:00", "profit_rate": 50.0},   # before the previous season
              {"sell_date": "2025-10-02 10:00:00", "profit_rate": 10.0},
              {"sell_date": "2026-12-30 14:00:00", "profit_rate": -5.0},
              {"buy_date": "2027-01-04 10:00:00", "sell_date": "2027-01-05 10:00:00", "profit_rate": 8.0},
              {"buy_date": "2026-12-30 15:08:45", "sell_date": "2027-01-05 10:00:00", "profit_rate": 30.0}]
    block = season.dashboard_block(_nav_conn(tmp_path, rows), "kr", closes, trades, "2025-09-29",
                                   now=dt.datetime(2027, 2, 2, tzinfo=season.KST))
    assert block["index_names"] == ["KOSPI", "KOSDAQ"]
    assert block["account"]["twr_pct"] == pytest.approx(1.0045 * 1.02 * 100 - 100)  # +0.45% in Jan, +2% in Feb
    # The 12-31 holiday snapshot is the base row; the period names the 12-30 close it carries
    assert [p["date"] for p in block["curve"]] == [r["date"] for r in rows[1:]]
    assert block["account"]["base_date"] == "2026-12-30"
    assert block["curve"][0]["account"] == 0 and block["curve"][-1]["idx1"] == pytest.approx(10.0)
    assert block["curve"][1]["idx2"] == pytest.approx(0.0)   # KOSDAQ has no 01-04 close: carries 12-30
    assert [m["month"] for m in block["monthly"]] == ["2027-01", "2027-02"]
    assert block["monthly"][0]["return_pct"] == pytest.approx(0.45)
    assert block["monthly"][1]["return_pct"] == pytest.approx(2.0)
    assert block["risk"] is None  # under 60 sessions
    assert (block["simulator_stats"]["count"], block["simulator_stats"]["wins"]) == (1, 1)
    assert (block["carried_stats"]["count"], block["carried_stats"]["avg_win"]) == (1, 30.0)
    prev = block["previous"]
    assert (prev["count"], prev["from"], prev["to"]) == (2, "2025-10-02", "2026-12-30")
    json.dumps(block)


def test_dashboard_risk_beta_and_volatility():
    import math
    bench, curve, g = {}, [], 1.0
    for i in range(70):
        date = (dt.date(2027, 1, 1) + dt.timedelta(days=i)).isoformat()
        r = 0.01 * math.sin(i)
        bench[date] = 100 * math.prod(1 + 0.01 * math.sin(k) for k in range(1, i + 1))
        if i:
            g *= 1 + 2 * r
        curve.append({"date": date, "twr_pct": (g - 1) * 100})
    risk = season._risk(curve, bench)
    assert risk["sessions"] == 69 and risk["beta"] == pytest.approx(2.0)
    assert risk["volatility_pct"] == pytest.approx(2 * risk["benchmark_volatility_pct"])


def test_hide_target_prices_strips_row_and_scenario():
    rows = [{"ticker": "A", "target_price": 130, "stop_loss": 93,
             "scenario": {"target_price": 130, "expected_return_pct": 30, "target_provenance": "x", "stop_loss": 93}},
            {"new_target_price": 120, "scenario": "not a dict"}]
    rows[0]["scenario"]["trading_scenarios"] = {"hold_conditions": [
        "목표 기준 267,000원에 도달하면 추적손절을 적용합니다.", "목표가·주요 저항선 도달은 매도 사유가 아닙니다."]}
    rows[0]["rationale"] = "목표가 $250 상향, 목표 수익률 +20%, 손절가 93원"
    rows[0]["reason"] = "247.40달러 목표의 R/R 1.6, 누적 목표 비중 55%"
    season.hide_target_prices(rows)
    assert rows[0]["scenario"]["trading_scenarios"]["hold_conditions"] == [
        "목표가(표시 안 함)에 도달하면 추적손절을 적용합니다.", "목표가·주요 저항선 도달은 매도 사유가 아닙니다."]
    assert rows[0]["rationale"] == "목표가(표시 안 함) 상향, 목표가(표시 안 함), 손절가 93원"
    assert rows[0]["reason"] == "목표가(표시 안 함)의 R/R 1.6, 누적 목표 비중 55%"
    del rows[0]["scenario"]["trading_scenarios"], rows[0]["rationale"], rows[0]["reason"]
    assert rows[0] == {"ticker": "A", "stop_loss": 93, "scenario": {"stop_loss": 93}}
    assert rows[1] == {"scenario": "not a dict"}
