"""The retrospective reads what the ledger recorded for the trade: buys, stop changes and peak (KR/US).

Regression for KR 263860 (2026-12-29): a review raised the stop 70,406 -> 74,400 and an add was bought, but
the journal saw only the first stop and the average price. Network-free; no LLM call.
"""
import ast
import asyncio
import importlib.util
import json
import logging
import sqlite3
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from prism_core import journal_facts as F

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
BUY = "2026-12-28 09:44:47"
TABLES = {"KR": ("portfolio_adjustment_log", "stock_holdings", "trading_history"),
          "US": ("us_portfolio_adjustment_log", "us_stock_holdings", "us_trading_history")}
LEGS = [{"kind": "INITIAL", "allocation": "0.35", "price": "74200.0", "at": "2026-12-28T00:44:44+00:00"},
        {"kind": "ADD", "allocation": "0.10", "price": "76500.0", "at": "2026-12-29T00:55:29+00:00",
         "scenario_type": "pullback_reclaim"}]
SCENARIO = {"stop_loss": 70406.0, "highest_price": 82200.0,
            "micro_split": {"contract": "micro-split-live-v1", "allocation": "0.45", "legs": LEGS}}


def _db(market, path=":memory:"):
    log, holdings, history = TABLES[market]
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE {log} (id INTEGER PRIMARY KEY, account_key TEXT, ticker TEXT, adjusted_at TEXT, "
                 "old_target_price REAL, new_target_price REAL, old_stop_loss REAL, new_stop_loss REAL, "
                 "adjustment_reason TEXT, urgency TEXT)")
    conn.execute(f"CREATE TABLE {holdings} (id INTEGER PRIMARY KEY, account_key TEXT, account_name TEXT, ticker TEXT, "
                 "company_name TEXT, buy_price REAL, buy_date TEXT, current_price REAL, scenario TEXT, "
                 "target_price REAL, stop_loss REAL, trigger_type TEXT, trigger_mode TEXT, sector TEXT)")
    conn.execute(f"CREATE TABLE {history} (id INTEGER PRIMARY KEY, account_key TEXT, account_name TEXT, ticker TEXT, "
                 "company_name TEXT, buy_price REAL, buy_date TEXT, sell_price REAL, sell_date TEXT, "
                 "profit_rate REAL, holding_days INTEGER, scenario TEXT, trigger_type TEXT, trigger_mode TEXT, "
                 "sector TEXT, exit_kind TEXT)")
    return conn


def _log(conn, market, at, old, new, reason="raise", account="acc", ticker="263860"):
    conn.execute(f"INSERT INTO {TABLES[market][0]} (account_key, ticker, adjusted_at, old_stop_loss, new_stop_loss, "
                 "adjustment_reason) VALUES (?,?,?,?,?,?)", (account, ticker, at, old, new, reason))


def _hold(conn, market, stop, scenario=SCENARIO):
    conn.execute(f"INSERT INTO {TABLES[market][1]} (id, account_key, account_name, ticker, company_name, buy_price, "
                 "buy_date, scenario, target_price, stop_loss) VALUES (7,'acc','primary','263860','지니언스',74200,?,?,89880,?)",
                 (BUY, json.dumps(scenario), stop))
    conn.commit()


def _stops(conn, market, scenario=SCENARIO, **kwargs):
    return F.stop_changes(conn.cursor(), market=market, holding_ids=[7], scenario=json.dumps(scenario),
                          account_key="acc", ticker="263860", buy_date=BUY, **kwargs)


def _prompt(stops, market="KR", scenario=SCENARIO):
    return F.prompt_block(scenario, stops, market=market, buy_price=74699.08)


@pytest.mark.parametrize("market", ["KR", "US"])
def test_only_this_trades_stop_changes_are_taken(market):
    conn = _db(market)
    _log(conn, market, "2026-12-20 14:59:00", 70406.0, 71000.0, "older trade")
    _log(conn, market, "2026-12-28 14:59:36", 70406.0, 74400.0, "other account", account="acc2")
    _log(conn, market, "2026-12-28 14:59:36", 70406.0, 74400.0, "other ticker", ticker="005930")
    _log(conn, market, "2026-12-28 14:59:30", 60000.0, 65000.0, "another row of the ticker")
    _log(conn, market, "2026-12-28 14:59:35", 70406.0, 70406.0, "target only")
    _log(conn, market, "2026-12-28 14:59:36", 70406.0, 74400.0, "후행 손절\n상향")
    _hold(conn, market, 74400.0)
    stops = _stops(conn, market)
    assert stops == {"initial": 70406.0, "final": 74400.0, "changes": [
        {"at": "2026-12-28 14:59", "from": 70406.0, "to": 74400.0, "reason": "후행 손절\n상향"}]}
    assert _stops(conn, market, until="2026-12-28 12:00:00")["changes"] == []


def test_prompt_states_buys_stop_changes_and_peak():
    text = _prompt({"initial": 70406.0, "final": 74400.0, "changes": [
        {"at": "2026-12-28 14:59", "from": 70406.0, "to": 74400.0, "reason": "후행 손절\n상향"}]})
    assert "  - 2026-12-28 09:44: 74,200 KRW, 35% of one slot (first buy)\n" in text
    assert "  - 2026-12-29 09:55: 76,500 KRW, 10% of one slot (add, pullback reclaim)\n" in text
    assert "(74,699 KRW) is the average cost of these buys" in text
    assert "  - 2026-12-28 14:59: 70,406 KRW → 74,400 KRW. Reason: 후행 손절 상향\n" in text
    assert "- Stop in force at the sale: 74,400 KRW\n" in text and "gap in this record" not in text
    assert "tracked by the system: 82,200 KRW" in text
    assert "$76,500.00" in _prompt(None, market="US")


def test_prompt_says_so_when_nothing_or_too_little_is_recorded():
    unknown = _prompt(None, scenario={})
    assert "no split-buy record" in unknown and "unknown, not 'none'" in unknown and "not recorded" in unknown
    assert "average cost" not in unknown
    none = _prompt({"initial": 70406.0, "changes": [], "final": 70406.0})
    assert "- Stop changes: none recorded\n" in none and "gap in this record" not in none
    gap = _prompt({"initial": 70406.0, "changes": [], "final": 74400.0})
    assert "Stop in force at the sale: 74,400 KRW" in gap and "gap in this record" in gap
    assert "Stop in force" not in _prompt({"initial": 70406.0, "changes": [], "final": None})


@pytest.mark.parametrize("market", ["KR", "US"])
def test_holding_rule_stop_moves_come_from_the_scenario(market):
    conn = _db(market)
    _log(conn, market, "2026-12-28 14:59:36", 70406.0, 78000.0)
    scenario = dict(SCENARIO, runner={"stop_set_at": "2026-12-29T01:00:00+00:00", "stop_set_from": 78000.0,
                                      "stop_set_to": 74200.0})
    _hold(conn, market, 74200.0, scenario)
    assert [(c["at"], c["from"], c["to"]) for c in _stops(conn, market, scenario)["changes"]] == [
        ("2026-12-28 14:59", 70406.0, 78000.0), ("2026-12-29 10:00", 78000.0, 74200.0)]
    scenario = dict(SCENARIO, core_hold={"proven_at": "2026-12-29T01:00:00+00:00", "entry_first": 74200.0})
    assert _stops(conn, market, scenario)["changes"][-1]["reason"].startswith("long-hold rule")


def test_an_unreadable_log_is_unknown_and_never_raises():
    conn = sqlite3.connect(":memory:")
    assert _stops(conn, "KR") is None and F.stop_changes(
        None, market="US", holding_ids=[], scenario=None, account_key=None, ticker=None, buy_date=None) is None


@pytest.mark.parametrize("market", ["KR", "US"])
def test_sell_stock_hands_the_history_to_the_journal(market, tmp_path):
    from test_sell_claim_concurrency import _load_real_sell_method

    conn = _db(market, tmp_path / "t.sqlite")
    _log(conn, market, "2026-12-28 14:59:36", 70406.0, 74400.0)
    _hold(conn, market, 74400.0)
    seen = []
    agent = type("Agent", (), {})()
    agent.conn, agent.cursor, agent.message_queue, agent._msg_types = conn, conn.cursor(), [], []
    agent._account_scope = lambda: ("acc", "primary")
    agent._get_trigger_win_rate = lambda _trigger: ""
    agent._mirror_position_closed = lambda **_kwargs: True
    agent.enable_journal = True

    async def journal(**kwargs):
        seen.append(kwargs["stock_data"])
        return True

    agent._create_journal_entry = journal
    agent.journal_manager = type("Manager", (), {"create_entry": staticmethod(journal)})()
    stock = {"id": 7, "ticker": "263860", "company_name": "지니언스", "buy_price": 74200.0, "buy_date": BUY,
             "current_price": 74000.0, "account_key": "acc", "account_name": "primary",
             "scenario": json.dumps(SCENARIO)}
    assert asyncio.run(_load_real_sell_method(market)(agent, stock, "TIER1_STOPLOSS")) is True
    stops = seen[0]["stop_changes"]
    assert stops["final"] == 74400.0 and [c["to"] for c in stops["changes"]] == [74400.0]
    # US deletes the log inside the sale, so the history must have been read before that.
    left = conn.execute(f"SELECT COUNT(*) FROM {TABLES[market][0]}").fetchone()[0]
    assert left == (0 if market == "US" else 1)


def _adjust_method(market):
    path, cls = {"KR": (ROOT / "stock_tracking_enhanced_agent.py", "EnhancedStockTrackingAgent"),
                 "US": (ROOT / "prism-us/us_stock_tracking_agent.py", "USStockTrackingAgent")}[market]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    method = next(m for c in tree.body if isinstance(c, ast.ClassDef) and c.name == cls for m in c.body
                  if isinstance(m, ast.AsyncFunctionDef) and m.name == "_process_portfolio_adjustment")
    namespace = {"Any": Any, "Dict": Dict, "Optional": Optional, "datetime": datetime, "logger": logging.getLogger("t"),
                 "traceback": traceback, "_DIRECTION_KO": {"upward": "상향", "downward": "하향", "maintained": "유지"}}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[method.name]


@pytest.mark.parametrize("market", ["KR", "US"])
@pytest.mark.parametrize("proposed, logged", [(74400, 74400.0), (70000, 70406.0), (90000, 70406.0)],
                         ids=["applied", "below the current stop", "above the price"])
def test_the_log_records_the_applied_stop_not_a_rejected_proposal(market, proposed, logged):
    conn = _db(market)
    _hold(conn, market, 70406.0)
    agent = type("Agent", (), {})()
    agent.conn, agent.cursor, agent.message_queue, agent._msg_types = conn, conn.cursor(), [], []
    agent._account_scope = lambda: ("acc", "primary")
    agent._safe_number_conversion = lambda value: float(value or 0)
    asyncio.run(_adjust_method(market)(
        agent, "263860", "지니언스", {"needed": True, "urgency": "high", "reason": "r", "new_target_price": 95000,
                                  "new_stop_loss": proposed}, {}, row_id=7, current_price=77500.0))
    log, holdings, _ = TABLES[market]
    assert conn.execute(f"SELECT new_target_price, old_stop_loss, new_stop_loss FROM {log}").fetchall() == [
        (95000.0, 70406.0, logged)]
    assert conn.execute(f"SELECT stop_loss FROM {holdings}").fetchone()[0] == logged


@pytest.mark.parametrize("market, path, cls", [("KR", "tracking/journal.py", "JournalManager"),
                                               ("US", "prism-us/tracking/journal.py", "USJournalManager")])
@pytest.mark.parametrize("language", ["ko", "en"])
def test_journal_prompt_carries_the_trade_record(language, market, path, cls):
    spec = importlib.util.spec_from_file_location(f"journal_facts_{market}", ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manager = getattr(module, cls).__new__(getattr(module, cls))
    manager.language = language
    text = manager._build_analysis_prompt(
        "지니언스", "263860", 74699.08, BUY, SCENARIO, 74000, -0.94, 1, "TIER1_STOPLOSS",
        stop_changes={"initial": 70406.0, "final": 74400.0, "changes": [
            {"at": "2026-12-28 14:59", "from": 70406.0, "to": 74400.0, "reason": "r"}]})
    stop, change = (("70406.0 KRW", "70,406 KRW → 74,400 KRW") if market == "KR"
                    else ("$70406.0", "$70,406.00 → $74,400.00"))
    assert f"Stop Loss (set at the buy): {stop}" in text
    assert text.index("Sell Reason") < text.index(change) < text.index("## Analysis Request")
