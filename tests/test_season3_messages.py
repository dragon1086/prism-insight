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
    block = season.trade_stats_block(stats)
    assert "5건 · 승률 40.0% (2승 3패)" in block and "손익비 4.50" in block and "계좌 수익률과 다릅니다" in block
    assert "아직 청산한 매매가 없습니다" in season.trade_stats_block(season.closed_trade_stats([]))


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
    conn.execute("CREATE TABLE trading_history (profit_rate, scenario, account_key, sell_date)")
    conn.execute("INSERT INTO stock_holdings VALUES ('005930', '삼성전자', 100, 110, '2027-01-04 10:00:00', '{}', 130, 93, 'k')")
    conn.executemany("INSERT INTO trading_history VALUES (?, '{}', 'k', ?)",
                     [(50.0, "2026-12-20 10:00:00"), (10.0, "2027-01-05 10:00:00"), (-5.0, "2027-01-06 10:00:00")])
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.conn, agent.cursor = conn, conn.cursor()
    agent._account_scope = lambda: ("k", "primary")
    agent._stamp_scenario_market_regime = lambda scenario: {}
    agent.max_slots, agent.account_slots = 10, None
    text = asyncio.run(agent.generate_report_summary())
    assert "시즌3 · 가상 운용 기록" in text
    assert "목표가" not in text and "손절가: 93원" in text
    assert "2건 · 승률 50.0% (1승 1패)" in text  # the 2026 trade is outside the season
    assert "누적 수익률" not in text and "실제 매매와 무관" not in text
    assert "금융투자업자가 아니고" in text


def test_account_report_season3_layout():
    from trading.portfolio_telegram_reporter import PortfolioTelegramReporter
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
