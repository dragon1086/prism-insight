"""KR_ACCOUNT_SLOTS ("money:count", default off): KR account capacity as money slots and a count base.

Off = today's 10 slots / 10 names, value for value. On (e.g. "15:20"): one slot = operating amount / 15,
rows outside a bull regime up to 20, bull row cap 32, a new bull row needs 0.75 slot, pyramid reserve
3 slots below 16 names, sector cap 6 names / 30 % from 8 holdings, the AI's 6~10 answer x 1.5.
The US account never reads the switch.
"""
import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from prism_core import account_slots
from prism_core import micro_split_live as live
from prism_core.account_slots import DEFAULT, Slots

ROOT = Path(__file__).resolve().parents[1]
ON = Slots(15, 20)


def _micro(allocation, stamp=None):
    scenario = {"micro_split": {"contract": "micro-split-live-v1", "allocation": str(allocation)}}
    if stamp:
        scenario[account_slots.STAMP] = stamp
    return json.dumps(scenario)


@pytest.mark.parametrize("raw, expected", [(None, DEFAULT), ("", DEFAULT), ("  ", DEFAULT), ("15:20", ON),
                                           (" 12:24 ", Slots(12, 24)), ("10:10", DEFAULT)])
def test_switch_parses_money_and_count(monkeypatch, raw, expected):
    monkeypatch.delenv("KR_ACCOUNT_SLOTS", raising=False)
    if raw is not None:
        monkeypatch.setenv("KR_ACCOUNT_SLOTS", raw)
    assert account_slots.kr_slots() == expected


@pytest.mark.parametrize("raw", ["15", "15:20:30", "a:b", "15.5:20", "0:20", "-15:20", "20:15", "15:"])
def test_malformed_switch_warns_and_keeps_the_default(monkeypatch, caplog, raw):
    monkeypatch.setenv("KR_ACCOUNT_SLOTS", raw)
    with caplog.at_level(logging.WARNING, logger="prism_core.account_slots"):
        assert account_slots.kr_slots() == DEFAULT
    assert "KR_ACCOUNT_SLOTS" in caplog.text


def test_derived_values_follow_the_engine_formulas():
    # Account formulas: names cap CN*16//10, new row SLN/CN, reserve (0.2*SLN, 0.8*CN), sector (3*CN//10, 4*CN//10)
    assert (ON.row_cap, ON.new_row_room, ON.pyramid_reserve, ON.sector) == (32, 0.75, (3.0, 16.0), (6, 8))
    assert (DEFAULT.row_cap, DEFAULT.new_row_room, DEFAULT.pyramid_reserve, DEFAULT.sector) == (16, 1.0, (2.0, 8.0), (3, 4))


def test_rows_full_off_keeps_ten_rows(monkeypatch):
    monkeypatch.delenv("BULL_MONEY_SLOT_MARKETS", raising=False)
    full = lambda rows: live.rows_full(rows, 10, market="KR", regime="sideways", scenarios=lambda: [])
    assert not full(9) and full(10)   # counter-example: without the switch the tenth row still fills the account


def test_rows_full_on_counts_twenty_rows_outside_a_bull_regime(monkeypatch):
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "KR")
    full = lambda rows, regime: live.rows_full(rows, ON.money, market="KR", regime=regime,
                                               scenarios=lambda: [_micro(0.5, 15)] * rows, slots=ON)
    assert not full(14, "sideways") and not full(19, "sideways") and full(20, "sideways")
    assert full(20, None)             # unknown regime keeps the count limit


def test_rows_full_on_bull_needs_three_quarters_of_a_slot_under_32_rows(monkeypatch):
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "KR")
    def full(rows, weight):
        return live.rows_full(rows, ON.money, market="KR", regime="strong_bull",
                              scenarios=lambda: [_micro(weight, 15)] * rows, slots=ON)
    assert not full(19, 0.75)         # 14.25 + 0.75 = 15
    assert full(19, 0.76)             # 14.44 + 0.75 > 15
    assert not full(31, 0.4) and full(32, 0.4)   # row cap 32
    assert live.rows_full(20, ON.money, market="KR", regime="strong_bull", slots=ON,
                          scenarios=lambda: (_ for _ in ()).throw(RuntimeError("db")))   # failed read = full


def test_a_row_bought_under_ten_slots_weighs_one_and_a_half_today():
    old, new = _micro(0.5), _micro(0.5, 15)
    assert live.used_slots([old, new, "{}"]) == pytest.approx(2.0)            # no account given: as before
    assert live.used_slots([old, new, "{}"], 15) == pytest.approx(0.75 + 0.5 + 1.5)
    assert account_slots.row_scale("not-json", 15) == 1.5 and account_slots.row_scale(None, 10) == 1.0
    scenario = {}
    account_slots.stamp(scenario, 10)
    assert scenario == {}             # nothing is written at the base count
    account_slots.stamp(scenario, 15)
    assert scenario == {account_slots.STAMP: 15}


def test_pyramid_reserve_on(monkeypatch):
    monkeypatch.delenv("PYRAMID_RESERVE_SLOTS", raising=False)
    monkeypatch.delenv("PYRAMID_RESERVE_BELOW_TICKERS", raising=False)
    names = lambda n: [f"T{i}" for i in range(n)]
    check = live.pyramid_reserve_check
    assert check(names(15), 15, slots=ON)[0]                 # rows: 20 - 16 = 4 free >= 3
    assert not check(names(15) + ["T0", "T1"], 15, slots=ON)[0]   # 20 - 18 = 2 < 3 while 15 names < 16
    assert check(names(16) + ["T0", "T1", "T2"], 15, slots=ON)[0]  # 16 names: no reserve, 20 - 20 = 0
    assert not check(names(16) + ["T0"] * 4, 15, slots=ON)[0]      # a 21st row
    assert check(names(10), 15, used=11.25, slots=ON)[0]     # money: 15 - (11.25 + 0.75) = 3
    assert not check(names(10), 15, used=11.5, slots=ON)[0]
    assert not check(names(32), 15, used=5.0, slots=ON)[0]   # 33 rows > 32
    assert check(names(7), 10)[0] and not check(names(7) + ["T0"], 10)[0]   # settings path unchanged: reserve 2 below 8 names


def _holdings(sectors):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE stock_holdings (account_key TEXT, ticker TEXT, scenario TEXT)")
    con.executemany("INSERT INTO stock_holdings VALUES ('a', ?, ?)",
                    [(f"T{i}", json.dumps({"sector": s})) for i, s in enumerate(sectors)])
    return con.cursor()


def test_sector_cap_on_is_six_names_and_thirty_percent_from_eight_holdings(monkeypatch):
    from prism_core.sector_cap import sector_cap_note
    from tracking.helpers import check_sector_diversity
    monkeypatch.delenv("PYRAMID_ROWS_MICRO_SPLIT_ENABLED", raising=False)
    names, start = ON.sector
    allowed = lambda sectors, **kw: check_sector_diversity(_holdings(sectors), "반도체", kw.pop("cap", names), 0.3,
                                                           account_key="a", **kw)
    assert allowed(["반도체"] * 2 + ["은행"] * 4, min_holdings=start)        # 2 of 6: the share check waits for 8
    assert not allowed(["반도체"] * 2 + ["은행"] * 4)                        # the default start (4 holdings) blocks it
    assert not allowed(["반도체"] * 3 + ["은행"] * 5, min_holdings=start)    # 3 of 8 = 37.5 %
    assert allowed(["반도체"] * 5 + [f"S{i}" for i in range(15)], min_holdings=start)      # 5 of 20 = 25 %
    assert not allowed(["반도체"] * 6 + [f"S{i}" for i in range(14)], min_holdings=start)  # six names
    agent = SimpleNamespace(cursor=_holdings(["반도체"] * 2 + ["은행"] * 4), MAX_SAME_SECTOR=names,
                            SECTOR_CONCENTRATION_RATIO=0.3, _account_scope=lambda: ("a", "x"), account_slots=ON)
    assert sector_cap_note(agent, "stock_holdings", "반도체") == ""
    agent.account_slots = None
    assert "30% 한도" in sector_cap_note(agent, "stock_holdings", "반도체")


def test_ai_answer_is_scaled_to_money_slots_only_when_on():
    assert account_slots.ai_cap(8, 15) == 12 and account_slots.ai_cap(6, 15) == 9
    assert account_slots.ai_cap(8, 10) == 8 and isinstance(account_slots.ai_cap(8, 10), int)
    src = (ROOT / "stock_tracking_agent.py").read_text(encoding="utf-8")
    assert "max_portfolio_size = ai_cap(max_portfolio_size, self.max_slots)" in src
    assert "ai_cap" not in (ROOT / "prism-us/us_stock_tracking_agent.py").read_text(encoding="utf-8")


def test_unit_amount_is_two_thirds_once_and_usd_is_untouched(monkeypatch):
    from trading import kis_auth as ka
    item = {"name": "kr", "mode": "demo", "account": "11112222", "product": "01", "market": "all",
            "buy_amount_krw": 300000, "buy_amount_usd": 250}
    monkeypatch.delenv("KR_ACCOUNT_SLOTS", raising=False)
    off = ka._build_normalized_account(0, dict(item))
    assert (off["buy_amount_krw"], off["buy_amount_usd"]) == (300000.0, 250.0)
    monkeypatch.setenv("KR_ACCOUNT_SLOTS", "15:20")
    on = ka._build_normalized_account(0, dict(item))
    assert on["buy_amount_krw"] == pytest.approx(200000) and on["buy_amount_usd"] == 250.0
    assert ka._kr_slot_amount(None) is None
    assert ka._build_normalized_account(0, {k: v for k, v in item.items() if k != "buy_amount_krw"})["buy_amount_krw"] is None


def test_us_tracker_and_shared_defaults_do_not_read_the_switch(monkeypatch):
    monkeypatch.setenv("KR_ACCOUNT_SLOTS", "15:20")
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "US")
    us = (ROOT / "prism-us/us_stock_tracking_agent.py").read_text(encoding="utf-8")
    assert "account_slots" not in us and "KR_ACCOUNT_SLOTS" not in us
    assert live.rows_full(10, 10, market="US", regime="sideways", scenarios=lambda: [])
    assert live.rows_full(12, 10, market="US", regime="strong_bull", scenarios=lambda: [_micro(0.8)] * 12)   # 9.6 + 1 > 10
    assert live.row_cap("US", "strong_bull", 10) == live.MONEY_SLOT_ROW_CAP == 16
    # another cap than 10 without the KR switch never rescales a row
    assert live.rows_full(6, 5, market="US", regime="strong_bull", scenarios=lambda: [_micro(0.9)] * 6)
    assert live.used_slots([_micro(0.5, 15), _micro(0.5)]) == 1.0
    assert live.pyramid_reserve_check([f"T{i}" for i in range(7)], 10)[0]
    assert live.usage_line(6, [_micro(0.35)] * 6, 10, "ko") == "보유 6종목 / 실제 사용 비중 2.1슬롯 (최대 10)"


def test_usage_line_and_row_cap_follow_the_slots(monkeypatch):
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "KR")
    assert live.usage_line(12, [_micro(0.65, 15)] * 12, 15, "ko", money=15) == "보유 12종목 / 실제 사용 비중 7.8슬롯 (최대 15)"
    assert live.usage_line(8, [_micro(0.65)] * 8, 15, "ko", money=15) == "보유 8종목 / 실제 사용 비중 7.8슬롯 (최대 15)"   # rows from before the switch
    assert live.row_cap("KR", "sideways", ON.count, ON.row_cap) == 20
    assert live.row_cap("KR", "strong_bull", ON.count, ON.row_cap) == 32


def test_virtual_ledger_sizes_a_stamped_row_by_its_own_slot_count():
    import importlib.util
    spec = importlib.util.spec_from_file_location("virtual_capacity_ledger_slots", ROOT / "tools/virtual_capacity_ledger.py")
    ledger = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ledger)
    assert ledger.SLOT_STAMP == account_slots.STAMP and ledger.SLOTS == account_slots.BASE


# Portfolio message / dashboard wording: money slots and the holding-count limit are separate numbers.
@pytest.mark.parametrize("market, args, regime, expected", [
    ("KR", (15, ON.count, ON.row_cap), "moderate_bear",
     "🔸 현재 보유: 0종목 (현재 최대 20종목)\n🔸 사용 자금: 0.0/15칸\n"
     "ℹ️ 자금은 15칸으로 나눠 운용하며, 최대 보유 종목 수는 시장 상황에 따라 달라집니다. "
     "현재는 보통 약세장이라 최대 20종목입니다(강세장에는 32종목).\n"),
    ("KR", (15, ON.count, ON.row_cap), "strong_bull",
     "🔸 현재 보유: 0종목 (현재 최대 32종목)\n🔸 사용 자금: 0.0/15칸\n"
     "ℹ️ 자금은 15칸으로 나눠 운용하며, 최대 보유 종목 수는 시장 상황에 따라 달라집니다. "
     "현재는 강한 강세장이라 최대 32종목입니다(평소에는 20종목).\n"),
    ("KR", (10,), "sideways",   # switch off = 10 / 10 / 16
     "🔸 현재 보유: 0종목 (현재 최대 10종목)\n🔸 사용 자금: 0.0/10칸\n"
     "ℹ️ 자금은 10칸으로 나눠 운용하며, 최대 보유 종목 수는 시장 상황에 따라 달라집니다. "
     "현재는 횡보장이라 최대 10종목입니다(강세장에는 16종목).\n"),
    ("US", (10,), "moderate_bull",
     "🔸 현재 보유: 0종목 (현재 최대 16종목)\n🔸 사용 자금: 0.0/10칸\n"
     "ℹ️ 자금은 10칸으로 나눠 운용하며, 최대 보유 종목 수는 시장 상황에 따라 달라집니다. "
     "현재는 보통 강세장이라 최대 16종목입니다(평소에는 10종목).\n"),
    ("US", (10,), None,         # regime unknown stays unknown
     "🔸 현재 보유: 0종목 (현재 최대 10종목)\n🔸 사용 자금: 0.0/10칸\n"
     "ℹ️ 자금은 10칸으로 나눠 운용하며, 최대 보유 종목 수는 시장 상황에 따라 달라집니다. "
     "현재 최대 10종목입니다(강세장에는 16종목).\n"),
])
def test_capacity_message_separates_money_slots_from_the_holding_limit(monkeypatch, market, args, regime, expected):
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "KR,US")
    assert live.capacity_message(0, 0, live.capacity(market, regime, *args)) == expected


def test_capacity_message_without_the_bull_mode_states_one_limit(monkeypatch):
    monkeypatch.delenv("BULL_MONEY_SLOT_MARKETS", raising=False)
    text = live.capacity_message(3, 2.25, live.capacity("US", "strong_bull", 10))
    assert text == ("🔸 현재 보유: 3종목 (현재 최대 10종목)\n🔸 사용 자금: 2.2/10칸\n"
                    "ℹ️ 자금은 10칸으로 나눠 운용하며, 최대 보유 종목 수는 10종목입니다.\n")


def test_dashboard_capacity_reads_the_newest_regime_stamp(monkeypatch):
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "KR,US")
    rows = [("2026-12-10 09:30:00", {"_deterministic_market_regime": "strong_bull"}),
            ("2026-12-14 15:10:00", {"_deterministic_market_regime": "sideways"}), ("2026-12-15 09:30:00", {}), (None, None)]
    cap = live.dashboard_capacity("KR", rows, ON)
    assert (cap["money_slots"], cap["max_holdings"], cap["max_holdings_base"], cap["max_holdings_bull"]) == (15, 20, 20, 32)
    assert (cap["regime"], cap["regime_ko"], cap["regime_as_of"]) == ("sideways", "횡보장", "2026-12-14")
    cap = live.dashboard_capacity("US", [])
    assert (cap["money_slots"], cap["max_holdings"], cap["max_holdings_bull"], cap["regime"], cap["regime_as_of"]) == (10, 10, 16, None, None)


def test_kr_portfolio_message_reads_slots_and_regime_from_the_agent(monkeypatch):
    import asyncio
    from stock_tracking_agent import StockTrackingAgent
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "KR")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE stock_holdings (ticker, company_name, buy_price, current_price, buy_date, scenario,"
                 " target_price, stop_loss, account_key)")
    conn.execute("CREATE TABLE trading_history (profit_rate, scenario, account_key, sell_date, buy_date)")
    conn.execute("INSERT INTO stock_holdings VALUES ('005930', '삼성전자', 100, 110, '2026-12-14 10:00:00', ?, 130, 93, 'k')",
                 (json.dumps({"regime_entry_policy": {"position_fraction": 0.5}, account_slots.STAMP: 15}),))
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.conn, agent.cursor = conn, conn.cursor()
    agent._account_scope = lambda: ("k", "primary")
    agent._stamp_scenario_market_regime = lambda scenario: {"_deterministic_market_regime": "sideways"}
    agent.max_slots, agent.account_slots = ON.money, ON
    text = asyncio.run(agent.generate_report_summary())
    assert "🔸 현재 보유: 1종목 (현재 최대 20종목)\n🔸 사용 자금: 0.5/15칸\n" in text
    assert "현재는 횡보장이라 최대 20종목입니다(강세장에는 32종목)." in text
    agent.max_slots, agent.account_slots = 10, None      # switch off: 10 / 10 / 16
    text = asyncio.run(agent.generate_report_summary())
    assert "(현재 최대 10종목)\n🔸 사용 자금: 0.5/10칸\n" in text and "최대 10종목입니다(강세장에는 16종목)." in text


def test_dashboard_summary_reports_money_slots_and_the_holding_limit(monkeypatch):
    import importlib.util
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "KR,US")
    monkeypatch.setenv("KR_ACCOUNT_SLOTS", "15:20")
    holding = {"buy_date": "2026-12-14 10:00:00", "profit_rate": 1.0, "allocation": 0.5,
               "scenario": {**json.loads(_micro(0.5, 15)), "_deterministic_market_regime": "sideways"}}
    for name, expected in (("generate_dashboard_json.py", ("1/20", 15, 20, 32)),
                           ("generate_us_dashboard_json.py", ("1/10", 10, 10, 16))):
        spec = importlib.util.spec_from_file_location(name[:-3] + "_capacity", ROOT / "examples" / name)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except ImportError as error:  # optional market-data dependencies
            pytest.skip(f"{name}: {error}")
        cls = next(v for v in vars(module).values() if isinstance(v, type) and hasattr(v, "calculate_portfolio_summary"))
        summary = cls.__new__(cls).calculate_portfolio_summary([holding])
        assert (summary["slot_usage"], summary["money_slots"], summary["max_holdings"], summary["max_holdings_bull"]) == expected
        assert (summary["used_money_slots"], summary["regime"], summary["regime_as_of"]) == (0.5, "sideways", "2026-12-14")
        empty = cls.__new__(cls).calculate_portfolio_summary([])
        assert empty["slot_usage"] == f"0/{expected[2]}" and empty["money_slots"] == expected[1] and empty["regime"] is None
