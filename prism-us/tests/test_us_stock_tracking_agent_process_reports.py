import asyncio
import importlib.util
import json
import logging
import sqlite3
import sys
import threading
import types
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from importlib.machinery import SourceFileLoader

import pytest

PRISM_US_DIR = Path(__file__).parent.parent
PROJECT_ROOT = PRISM_US_DIR.parent


def _ensure_reentry_schema(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS us_trading_history "
            "(ticker TEXT, account_key TEXT, sell_date TEXT, profit_rate REAL, exit_kind TEXT)"
        )


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _load_us_agent_module():
    original_sys_path = list(sys.path)
    original_modules = {
        key: sys.modules.get(key)
        for key in [
            "tracking.db_schema",
            "tracking.journal",
            "tracking.compression",
            "trading.kis_auth",
        ]
    }

    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        sys.path.insert(0, str(PRISM_US_DIR))

        import cores.agents.trading_agents as trading_agents

        if not hasattr(trading_agents, "create_us_trading_scenario_agent"):
            trading_agents.create_us_trading_scenario_agent = lambda *args, **kwargs: None
        if not hasattr(trading_agents, "create_us_sell_decision_agent"):
            trading_agents.create_us_sell_decision_agent = lambda *args, **kwargs: None

        tracking_db_schema = types.ModuleType("tracking.db_schema")
        tracking_db_schema.create_us_tables = lambda *args, **kwargs: None
        tracking_db_schema.create_us_indexes = lambda *args, **kwargs: None
        tracking_db_schema.add_sector_column_if_missing = lambda *args, **kwargs: None
        tracking_db_schema.add_market_column_to_shared_tables = lambda *args, **kwargs: None
        tracking_db_schema.migrate_us_performance_tracker_columns = lambda *args, **kwargs: None
        tracking_db_schema.migrate_us_watchlist_history_columns = lambda *args, **kwargs: None
        tracking_db_schema.is_us_ticker_in_holdings = lambda *args, **kwargs: False
        tracking_db_schema.get_us_holdings_count = lambda *args, **kwargs: 0
        def get_us_existing_position_for_ticker(cursor, ticker, account_key=None):
            try:
                if account_key:
                    cursor.execute(
                        "SELECT buy_price FROM us_stock_holdings "
                        "WHERE ticker = ? AND account_key = ?",
                        (ticker, account_key),
                    )
                else:
                    cursor.execute(
                        "SELECT buy_price FROM us_stock_holdings WHERE ticker = ?",
                        (ticker,),
                    )
                prices = [float(row[0]) for row in cursor.fetchall()]
            except sqlite3.Error:
                prices = []
            return {
                "row_count": len(prices),
                "avg_buy_price": sum(prices) / len(prices) if prices else 0.0,
            }

        tracking_db_schema.get_us_existing_position_for_ticker = (
            get_us_existing_position_for_ticker
        )
        tracking_db_schema.evaluate_us_pyramid_add_gate = (
            lambda *args, **kwargs: (False, "no existing position")
        )
        tracking_db_schema.compute_us_fractional_sell_quantity = (
            lambda total, rows: int(total) if int(rows) <= 1 else int(total) // int(rows)
        )
        tracking_db_schema.decide_us_sell_plan = (
            lambda rows, will_queue: (
                "single_full" if int(rows) <= 1 else "full_exit" if will_queue else "fractional"
            )
        )
        sys.modules["tracking.db_schema"] = tracking_db_schema

        tracking_journal = types.ModuleType("tracking.journal")
        tracking_journal.USJournalManager = object
        sys.modules["tracking.journal"] = tracking_journal

        tracking_compression = types.ModuleType("tracking.compression")
        tracking_compression.USCompressionManager = object
        sys.modules["tracking.compression"] = tracking_compression

        kis_auth_module = types.ModuleType("trading.kis_auth")
        kis_auth_module.getEnv = lambda: {"default_mode": "demo"}
        kis_auth_module.get_configured_accounts = lambda **kwargs: []
        kis_auth_module.mask_account_number = lambda value: str(value)[:2] + "****" + str(value)[-2:]
        sys.modules["trading.kis_auth"] = kis_auth_module

        original_exec = SourceFileLoader.exec_module
        def isolated_exec(loader, module):
            if Path(loader.path).resolve() == (PROJECT_ROOT / "trading/kis_auth.py").resolve():
                module.getEnv = kis_auth_module.getEnv
                module.get_configured_accounts = kis_auth_module.get_configured_accounts
                module.mask_account_number = lambda value: str(value)[:2] + "****" + str(value)[-2:]
                return
            original_exec(loader, module)
        with patch.object(SourceFileLoader, "exec_module", isolated_exec):
            module = _load_module("prism_us_stock_tracking_agent_process_tests", PRISM_US_DIR / "us_stock_tracking_agent.py")
            # The broker module is now lazy; retain this fixture's explicit
            # account stub after the temporary import interception ends.
            module.ka = kis_auth_module
            return module
    finally:
        sys.path[:] = original_sys_path
        for key, original in original_modules.items():
            if original is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = original


us_agent_module = _load_us_agent_module()
USStockTrackingAgent = us_agent_module.USStockTrackingAgent


@pytest.mark.parametrize("capture_enabled,broken", [(False, False), (True, False), (True, True)])
def test_committed_exit_optional_oneil_tape(monkeypatch, capture_enabled, broken):
    from observability import oneil_capture
    monkeypatch.setenv("ONEIL_TAPE_CAPTURE_ENABLED", str(capture_enabled))
    tape = MagicMock()
    tape.campaign_id_for_position.return_value = "campaign"
    tape.bind_event_identity.side_effect = lambda _, event: event
    if broken:
        tape.append_exit.side_effect = RuntimeError("unavailable")
    monkeypatch.setattr(oneil_capture, "_tape", lambda: tape)
    monkeypatch.setattr(us_agent_module, "emit_trading_context", lambda *a, **kw: None)
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.conn = MagicMock()
    agent._live_market_context = {"regime": "bullish"}
    agent._emit_exit_context_snapshot(ticker="AAPL", company_name="Apple",
        scenario_json="{}", legacy_holding_ids=[17], trigger_type="test",
        trigger_mode="morning", sell_reason="test", exit_kind="ai", buy_price=100,
        sell_price=105, profit_rate=5, holding_days=1, account_key="test")
    assert tape.append_exit.call_count == int(capture_enabled)
    if capture_enabled:
        tape.campaign_id_for_position.assert_called_once_with("legacy:US:17")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "elapsed, expected_period, stored_days",
    [
        (timedelta(seconds=30), "1분 미만", 0),
        (timedelta(hours=18, minutes=6), "18시간 6분", 0),
        (timedelta(hours=24), "1일", 1),
        (timedelta(days=2, hours=3), "2일", 2),
    ],
)
async def test_sell_notice_distinguishes_reference_return_and_elapsed_time(
    monkeypatch, elapsed, expected_period, stored_days
):
    sold_at = datetime(2026, 9, 10, 9, 0)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return sold_at

    monkeypatch.setattr(us_agent_module, "datetime", FrozenDatetime)
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()
    agent.conn.executescript("""
        CREATE TABLE us_stock_holdings (
            id INTEGER PRIMARY KEY, ticker TEXT, account_key TEXT, buy_price REAL
        );
        INSERT INTO us_stock_holdings VALUES (1, 'SNDK', 'TEST', 100);
        CREATE TABLE us_trading_history (
            account_key TEXT, account_name TEXT, ticker TEXT, company_name TEXT,
            buy_price REAL, buy_date TEXT, sell_price REAL, sell_date TEXT,
            profit_rate REAL, holding_days INTEGER, scenario TEXT,
            trigger_type TEXT, trigger_mode TEXT, sector TEXT, exit_kind TEXT
        );
    """)
    agent._account_scope = lambda: ("TEST", "test")
    agent._mirror_position_closed = MagicMock()
    agent._emit_exit_context_snapshot = MagicMock()
    agent._get_trigger_win_rate = lambda _: ""
    agent.enable_journal = False
    agent.message_queue = []
    agent._msg_types = []
    try:
        assert await agent.sell_stock({
            "id": 1, "ticker": "SNDK", "company_name": "SanDisk",
            "buy_price": 100, "current_price": 95,
            "buy_date": (sold_at - elapsed).strftime("%Y-%m-%d %H:%M:%S"),
        }, "stop loss", exit_kind="stop")
        assert len(agent.message_queue) == 1
        message = agent.message_queue[0]
        assert f"보유기간: {expected_period}\n" in message
        assert "수익률(전략 기준): ⬇️ -5.00%" in message
        assert "증권사 확정 실현손익이 아닙니다" in message
        assert "보유기간: 0일" not in message
        assert agent._msg_types == ["analysis"]
        assert agent.conn.execute(
            "SELECT holding_days, profit_rate FROM us_trading_history"
        ).fetchone() == (stored_days, -5.0)
        assert agent.conn.execute("SELECT COUNT(*) FROM us_stock_holdings").fetchone() == (0,)
    finally:
        agent.conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("journal_fails", [False, True])
async def test_us_deferred_journal_changes_only_when_it_is_written(journal_fails):
    async def sell(deferred):
        agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
        agent.conn = sqlite3.connect(":memory:")
        agent.cursor = agent.conn.cursor()
        agent.conn.executescript("""
            CREATE TABLE us_stock_holdings (
                id INTEGER PRIMARY KEY, ticker TEXT, account_key TEXT, buy_price REAL
            );
            INSERT INTO us_stock_holdings VALUES (1, 'SNDK', 'TEST', 100);
            CREATE TABLE us_trading_history (
                account_key TEXT, account_name TEXT, ticker TEXT, company_name TEXT,
                buy_price REAL, buy_date TEXT, sell_price REAL, sell_date TEXT,
                profit_rate REAL, holding_days INTEGER, scenario TEXT,
                trigger_type TEXT, trigger_mode TEXT, sector TEXT, exit_kind TEXT
            );
        """)
        agent._account_scope = lambda: ("TEST", "test")
        agent._mirror_position_closed = MagicMock()
        agent._emit_exit_context_snapshot = MagicMock()
        agent._get_trigger_win_rate = lambda _: ""
        agent.enable_journal = True
        agent.journal_manager = MagicMock()
        write = agent.journal_manager.create_entry = AsyncMock(
            side_effect=RuntimeError("journal unavailable") if journal_fails else None)
        agent.message_queue, agent._msg_types = [], []
        journals = [] if deferred else None
        assert await agent.sell_stock({
            "id": 1, "ticker": "SNDK", "company_name": "SanDisk", "buy_price": 100, "current_price": 92,
            "buy_date": "2026-07-01 09:00:00", "scenario": json.dumps({"stop_loss": 93}),
        }, "stop loss", exit_kind="stop", deferred_journals=journals) is True
        ledger = agent.conn.execute(
            "SELECT ticker, buy_price, sell_price, profit_rate, holding_days, scenario, exit_kind "
            "FROM us_trading_history").fetchall()
        assert agent.conn.execute("SELECT COUNT(*) FROM us_stock_holdings").fetchone() == (0,)
        if deferred:
            write.assert_not_awaited()
            assert len(journals) == 1
            await journals[0]()  # a failing journal is swallowed here, as it was inline
        write.assert_awaited_once()
        agent.conn.close()
        return ledger, agent.message_queue, write.await_args

    assert await sell(deferred=True) == await sell(deferred=False)


@pytest.fixture(autouse=True)
def isolated_fresh_quotes(monkeypatch):
    import pandas as pd
    import yfinance as yf

    class OfflineTicker:
        info = {"regularMarketPrice": 180.5}

        def history(self, *args, **kwargs):
            return pd.DataFrame()

    monkeypatch.setattr(yf, "Ticker", lambda *args, **kwargs: OfflineTicker())
    monkeypatch.setattr(yf, "download", lambda *args, **kwargs: pd.DataFrame())
    async def quote(self, ticker):
        return 180.5 if ticker == "AAPL" else 100.0
    monkeypatch.setattr(USStockTrackingAgent, "_refresh_buy_quote", quote)

from prism_core.positions import LegacyPositionWriteResult


def test_us_entry_risk_contract_helpers() -> None:
    assert us_agent_module._scenario_slot_limit(
        {"max_portfolio_size": "6"}, hard_max=10
    ) == 6
    assert us_agent_module._scenario_slot_limit(
        {"max_portfolio_size": 99}, hard_max=10
    ) == 10
    assert us_agent_module._scenario_slot_limit({}, hard_max=10) == 10

    score = us_agent_module._effective_buy_score(
        {"buy_score": 6, "macro_adjustment": -1},
        journal_adjustment=1,
    )
    assert score == {
        "buy_score": 6.0,
        "macro_adjustment": -1.0,
        "journal_adjustment": 1.0,
        # 2026-10-19: like KR, the journal adjustment is recorded but not added.
        "effective_score": 5.0,
    }

class _FakeAsyncUSTradingContext:
    def __init__(self, account_name=None, **kwargs):
        self.account_name = account_name

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get_current_price(self, ticker, **kwargs):
        return {"current_price": 180.5}

    async def async_buy_stock(self, ticker, limit_price=None, buy_amount=None, quote_validator=None, strict_budget=False):
        # buy_amount mirrors the real USStockTrading.async_buy_stock signature
        # (None = full size; set only under PULSE_PILOT_REEXPOSURE pilot sizing).
        return {
            "success": True,
            "message": f"bought for {self.account_name}",
            "partial_success": self.account_name == "us-primary",
            "successful_accounts": ["us-primary"],
            "failed_accounts": ["us-secondary"],
        }

    async def async_sell_stock(self, ticker, limit_price=None, quantity=None):
        return {
            "success": True,
            "message": f"sold for {self.account_name}",
        }


@pytest.mark.parametrize("pyramiding", [False, True], ids=["single", "pyramiding"])
def test_concurrent_sell_guard_allows_one_us_order_and_publish(tmp_path, pyramiding):
    from prism_core.execution_service import ExecutionService
    from prism_core.positions import PositionStore

    db_path = tmp_path / "us-concurrent-sell.sqlite"
    setup = sqlite3.connect(db_path)
    setup.execute("PRAGMA journal_mode=WAL")
    setup.execute(
        """CREATE TABLE us_stock_holdings (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               account_key TEXT NOT NULL, account_name TEXT, ticker TEXT NOT NULL,
               company_name TEXT NOT NULL, buy_price REAL NOT NULL,
               buy_date TEXT NOT NULL, current_price REAL, scenario TEXT,
               trigger_type TEXT, trigger_mode TEXT, sector TEXT
           )"""
    )
    setup.execute(
        """CREATE TABLE us_trading_history (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               account_key TEXT NOT NULL, account_name TEXT, ticker TEXT NOT NULL,
               company_name TEXT NOT NULL, buy_price REAL NOT NULL,
               buy_date TEXT NOT NULL, sell_price REAL NOT NULL,
               sell_date TEXT NOT NULL, profit_rate REAL NOT NULL,
               holding_days INTEGER NOT NULL, scenario TEXT, trigger_type TEXT,
               trigger_mode TEXT, sector TEXT, exit_kind TEXT
           )"""
    )
    target_row_id = setup.execute(
        """INSERT INTO us_stock_holdings
           (account_key, account_name, ticker, company_name, buy_price, buy_date)
           VALUES ('ACC1', 'us-primary', 'AAPL', 'Apple', 180,
                   '2026-07-01 09:00:00')"""
    ).lastrowid
    if pyramiding:
        setup.execute(
            """INSERT INTO us_stock_holdings
               (account_key, account_name, ticker, company_name, buy_price, buy_date)
               VALUES ('ACC1', 'us-primary', 'AAPL', 'Apple', 175,
                       '2026-06-15 09:00:00')"""
        )
    position_store = PositionStore(setup)
    position_store.ensure_schema()
    assert position_store.backfill_legacy_positions("US")["inserted"] == (
        2 if pyramiding else 1
    )
    setup.commit()
    setup.close()

    barrier = threading.Barrier(2)

    effects = {"broker": 0, "publish": 0}
    effects_lock = threading.Lock()

    class Broker:
        async def async_sell_stock(self, *args, **kwargs):
            with effects_lock:
                effects["broker"] += 1
            return {"success": True}

    stock = {
        "ticker": "AAPL",
        "company_name": "Apple",
        "buy_price": 180,
        "buy_date": "2026-07-01 09:00:00",
        "current_price": 185,
        "account_key": "ACC1",
        "account_name": "us-primary",
        "sector": "Technology",
        "id": target_row_id,
    }

    def run_competitor():
        conn = sqlite3.connect(db_path, timeout=1, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=1000")
        agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
        agent.conn = conn
        agent.cursor = conn.cursor()
        agent.message_queue = []
        agent._msg_types = []
        agent.enable_journal = False
        agent.journal_manager = None
        agent._account_scope = lambda: ("ACC1", "us-primary")
        agent._get_trigger_win_rate = lambda _trigger: ""

        async def exercise():
            barrier.wait(timeout=5)
            sold = await agent.sell_stock(dict(stock), "concurrency regression")
            if sold:
                await ExecutionService(Broker()).execute_sell("AAPL", quantity=1)
                with effects_lock:
                    effects["publish"] += 1
            return sold, len(agent.message_queue)

        try:
            return asyncio.run(exercise())
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: run_competitor(), range(2)))

    verify = sqlite3.connect(db_path)
    history_count = verify.execute("SELECT COUNT(*) FROM us_trading_history").fetchone()[0]
    remaining_prices = verify.execute(
        "SELECT buy_price FROM us_stock_holdings ORDER BY id"
    ).fetchall()
    position_states = verify.execute(
        "SELECT legacy_holding_id, status FROM positions ORDER BY legacy_holding_id"
    ).fetchall()
    verify.close()

    assert sorted(sold for sold, _messages in results) == [False, True]
    assert sum(messages for _sold, messages in results) == 1
    assert history_count == 1
    assert remaining_prices == ([(175.0,)] if pyramiding else [])
    assert position_states == (
        [(str(target_row_id), "CLOSED"), (str(target_row_id + 1), "OPEN")]
        if pyramiding
        else [(str(target_row_id), "CLOSED")]
    )
    assert effects == {"broker": 1, "publish": 1}


@pytest.mark.asyncio
async def test_us_buy_dual_writes_open_position():
    from prism_core.positions import PositionStore

    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(
        """CREATE TABLE us_stock_holdings (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               account_key TEXT NOT NULL, account_name TEXT, ticker TEXT NOT NULL,
               company_name TEXT NOT NULL, buy_price REAL NOT NULL,
               buy_date TEXT NOT NULL, current_price REAL, last_updated TEXT,
               scenario TEXT, target_price REAL, stop_loss REAL,
               trigger_type TEXT, trigger_mode TEXT, sector TEXT
           )"""
    )
    PositionStore(agent.cursor).ensure_schema()
    agent.conn.commit()
    agent.position_ledger_shadow_enabled = True
    agent.max_slots = 10
    agent.message_queue = []
    agent._msg_types = []
    agent._account_scope = lambda: ("ACC1", "us-primary")
    agent._get_trigger_win_rate = lambda _trigger: ""

    async def no_holding(_ticker):
        return False

    async def no_slots():
        return 0

    agent._is_ticker_in_holdings = no_holding
    agent._get_current_slots_count = no_slots

    assert await agent.buy_stock(
        "AAPL", "Apple", 190.0, {"sector": "Technology"}
    )
    legacy = agent.conn.execute(
        "SELECT id, account_key, ticker, buy_price, buy_date FROM us_stock_holdings"
    ).fetchone()
    mirror = agent.conn.execute(
        "SELECT legacy_holding_id, account_id, symbol, entry_price, opened_at, status "
        "FROM positions"
    ).fetchone()
    assert mirror == (
        str(legacy[0]),
        legacy[1],
        legacy[2],
        legacy[3],
        legacy[4],
        "OPEN",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("owned_exit", [False, True])
async def test_us_mirror_failures_keep_buy_and_sell_legacy_commits(monkeypatch, owned_exit):
    """US shadow failures must stay observable and never block legacy writes."""
    from prism_core.positions import PositionStore
    if owned_exit:
        import prism_core.oneil_routing as routing
        def mark_owned(agent, stock, reason):
            stock["_oneil_owned_exit"] = True
            return True
        monkeypatch.setattr(routing, "route_exit", mark_owned)

    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.conn = sqlite3.connect(":memory:")
    agent.conn.row_factory = sqlite3.Row
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(
        """CREATE TABLE us_stock_holdings (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               account_key TEXT NOT NULL, account_name TEXT, ticker TEXT NOT NULL,
               company_name TEXT NOT NULL, buy_price REAL NOT NULL,
               buy_date TEXT NOT NULL, current_price REAL, last_updated TEXT,
               scenario TEXT, target_price REAL, stop_loss REAL,
               trigger_type TEXT, trigger_mode TEXT, sector TEXT
           )"""
    )
    agent.cursor.execute(
        """CREATE TABLE us_trading_history (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               account_key TEXT NOT NULL, account_name TEXT, ticker TEXT NOT NULL,
               company_name TEXT NOT NULL, buy_price REAL NOT NULL,
               buy_date TEXT NOT NULL, sell_price REAL NOT NULL,
               sell_date TEXT NOT NULL, profit_rate REAL NOT NULL,
               holding_days INTEGER NOT NULL, scenario TEXT, trigger_type TEXT,
               trigger_mode TEXT, sector TEXT, exit_kind TEXT
           )"""
    )
    PositionStore(agent.cursor).ensure_schema()
    agent.conn.commit()
    agent.position_ledger_shadow_enabled = True
    agent.max_slots = 10
    agent.message_queue = []
    agent._msg_types = []
    agent.enable_journal = False
    agent.journal_manager = None
    agent._account_scope = lambda: ("ACC1", "us-primary")
    agent._get_trigger_win_rate = lambda _trigger: ""

    async def no_holding(_ticker):
        return False

    async def no_slots():
        return 0

    agent._is_ticker_in_holdings = no_holding
    agent._get_current_slots_count = no_slots

    original_open = PositionStore.open_legacy_position

    def fail_open(*_args, **_kwargs):
        raise RuntimeError("open mirror injected failure api_key=top-secret")

    monkeypatch.setattr(PositionStore, "open_legacy_position", fail_open)
    assert await agent.buy_stock("AAPL", "Apple", 190.0, {"sector": "Technology"})
    holding = dict(agent.conn.execute("SELECT * FROM us_stock_holdings").fetchone())
    assert agent.conn.execute("SELECT COUNT(*) FROM us_stock_holdings").fetchone()[0] == 1
    assert agent.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0
    open_comparison = PositionStore(agent.conn).compare_legacy_positions("US")
    assert not open_comparison["matches"]
    assert len(open_comparison["missing_positions"]) == 1
    assert [row["operation"] for row in open_comparison["unresolved_mirror_errors"]] == [
        "open"
    ]

    monkeypatch.setattr(PositionStore, "open_legacy_position", original_open)
    assert PositionStore(agent.conn).backfill_legacy_positions("US")["inserted"] == 1
    agent.conn.commit()

    def fail_close(*_args, **_kwargs):
        raise RuntimeError("close mirror injected failure bearer private-token")

    monkeypatch.setattr(PositionStore, "close_legacy_position", fail_close)
    holding["current_price"] = 195.0
    assert await agent.sell_stock(holding, "fail-open regression")

    assert agent.conn.execute("SELECT COUNT(*) FROM us_stock_holdings").fetchone()[0] == 0
    assert agent.conn.execute("SELECT COUNT(*) FROM us_trading_history").fetchone()[0] == 1
    assert agent.conn.execute("SELECT status FROM positions").fetchone()[0] == "OPEN"
    comparison = PositionStore(agent.conn).compare_legacy_positions("US")
    assert not comparison["matches"]
    assert len(comparison["extra_open_positions"]) == 1
    assert [row["operation"] for row in comparison["unresolved_mirror_errors"]] == [
        "open",
        "close",
    ]
    assert "top-secret" not in str(comparison)
    assert "private-token" not in str(comparison)


@pytest.mark.asyncio
@pytest.mark.parametrize("tape_enabled", [False, True])
async def test_us_full_exit_closes_all_siblings_before_one_order_and_publish(
    monkeypatch, tmp_path, tape_enabled
):
    """A queued full exit closes every legacy/shadow row but emits one order."""
    from prism_core.positions import PositionStore

    events = []
    from observability import oneil_capture
    monkeypatch.setenv("ONEIL_TAPE_CAPTURE_ENABLED", str(tape_enabled))
    monkeypatch.setattr(us_agent_module, "emit_trading_context", lambda *a, **kw: None)
    tape = MagicMock()
    tape.campaign_id_for_position.return_value = "campaign"
    tape.bind_event_identity.side_effect = lambda _, event: event
    tape.append_exit.side_effect = lambda *_: events.append("tape")
    monkeypatch.setattr(oneil_capture, "_tape", lambda: tape)
    trading_module = types.ModuleType("trading.us_stock_trading")

    class FullExitTradingContext:
        def __init__(self, account_name=None, **_kwargs):
            self.account_name = account_name

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def is_market_open(self):
            return False

        def is_reserved_order_available(self):
            return False

        async def async_sell_stock(self, ticker, limit_price=None, quantity=None):
            events.append("broker")
            assert ticker == "AAPL"
            assert quantity is None
            return {"success": True, "message": "queued full exit"}

    trading_module.AsyncUSTradingContext = FullExitTradingContext
    monkeypatch.setitem(sys.modules, "trading.us_stock_trading", trading_module)

    redis_module = types.ModuleType("messaging.redis_signal_publisher")
    gcp_module = types.ModuleType("messaging.gcp_pubsub_signal_publisher")

    async def publish_sell_signal(**_kwargs):
        events.append("redis")

    async def gcp_publish_sell_signal(**_kwargs):
        events.append("gcp")

    redis_module.publish_sell_signal = publish_sell_signal
    gcp_module.publish_sell_signal = gcp_publish_sell_signal
    monkeypatch.setitem(sys.modules, "messaging.redis_signal_publisher", redis_module)
    monkeypatch.setitem(sys.modules, "messaging.gcp_pubsub_signal_publisher", gcp_module)

    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.db_path = str(tmp_path / "full-exit.sqlite")
    agent.conn = sqlite3.connect(agent.db_path)
    agent.conn.row_factory = sqlite3.Row
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(
        """CREATE TABLE us_stock_holdings (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               account_key TEXT NOT NULL, account_name TEXT, ticker TEXT NOT NULL,
               company_name TEXT NOT NULL, buy_price REAL NOT NULL,
               buy_date TEXT NOT NULL, current_price REAL, last_updated TEXT,
               scenario TEXT, target_price REAL, stop_loss REAL,
               trigger_type TEXT, trigger_mode TEXT, sector TEXT
           )"""
    )
    agent.cursor.execute(
        """CREATE TABLE us_trading_history (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               account_key TEXT NOT NULL, account_name TEXT, ticker TEXT NOT NULL,
               company_name TEXT NOT NULL, buy_price REAL NOT NULL,
               buy_date TEXT NOT NULL, sell_price REAL NOT NULL,
               sell_date TEXT NOT NULL, profit_rate REAL NOT NULL,
               holding_days INTEGER NOT NULL, scenario TEXT, trigger_type TEXT,
               trigger_mode TEXT, sector TEXT, exit_kind TEXT
           )"""
    )
    for price, opened_at in (
        (180.0, "2026-07-01 09:00:00"),
        (175.0, "2026-07-02 09:00:00"),
    ):
        agent.cursor.execute(
            """INSERT INTO us_stock_holdings
               (account_key, account_name, ticker, company_name, buy_price, buy_date,
                current_price, scenario, trigger_type, trigger_mode, sector)
               VALUES ('ACC1', 'us-primary', 'AAPL', 'Apple', ?, ?, ?, '{}',
                       'AI Analysis', 'morning', 'Technology')""",
            (price, opened_at, price),
        )
    store = PositionStore(agent.cursor)
    store.ensure_schema()
    assert store.backfill_legacy_positions("US")["inserted"] == 2
    agent.conn.commit()

    agent.position_ledger_shadow_enabled = True
    agent.message_queue = []
    agent._msg_types = []
    agent.enable_journal = False
    agent.journal_manager = None
    agent._account_scope = lambda: ("ACC1", "us-primary")
    agent._get_trigger_win_rate = lambda _trigger: ""
    agent._get_live_regime_safe = lambda: {}

    async def current_price(_ticker):
        return 190.0

    async def should_sell(_stock):
        return True, "queued full-exit regression"

    async def delete_decision(_ticker):
        return True

    agent._get_current_stock_price = current_price
    agent._analyze_sell_decision = should_sell
    agent._delete_holding_decision = delete_decision

    sold = await USStockTrackingAgent.update_holdings(agent)

    assert len(sold) == 2
    assert events == ["broker", "redis", "gcp"] + (["tape", "tape"] if tape_enabled else [])
    assert agent.conn.execute("SELECT COUNT(*) FROM us_stock_holdings").fetchone()[0] == 0
    assert agent.conn.execute("SELECT COUNT(*) FROM us_trading_history").fetchone()[0] == 2
    positions = agent.conn.execute(
        "SELECT status, exit_intent_id FROM positions ORDER BY legacy_holding_id"
    ).fetchall()
    assert [row[0] for row in positions] == ["CLOSED", "CLOSED"]
    assert positions[0][1]
    assert positions[0][1] == positions[1][1]
    assert agent.conn.execute(
        "SELECT source_position_id FROM order_intents WHERE id=?",
        (positions[0][1],),
    ).fetchone()[0] == "legacy:US:1,legacy:US:2"
    comparison = PositionStore(agent.conn).compare_legacy_positions("US")
    assert comparison["matches"]


def _install_signal_modules(monkeypatch, redis_calls, gcp_calls):
    redis_module = types.ModuleType("messaging.redis_signal_publisher")
    gcp_module = types.ModuleType("messaging.gcp_pubsub_signal_publisher")

    async def publish_buy_signal(**kwargs):
        redis_calls.append(kwargs)

    async def publish_sell_signal(**kwargs):
        redis_calls.append(kwargs)

    async def gcp_publish_buy_signal(**kwargs):
        gcp_calls.append(kwargs)

    async def gcp_publish_sell_signal(**kwargs):
        gcp_calls.append(kwargs)

    redis_module.publish_buy_signal = publish_buy_signal
    redis_module.publish_sell_signal = publish_sell_signal
    gcp_module.publish_buy_signal = gcp_publish_buy_signal
    gcp_module.publish_sell_signal = gcp_publish_sell_signal

    monkeypatch.setitem(sys.modules, "messaging.redis_signal_publisher", redis_module)
    monkeypatch.setitem(sys.modules, "messaging.gcp_pubsub_signal_publisher", gcp_module)


def _install_us_trading_module(monkeypatch):
    monkeypatch.setattr(USStockTrackingAgent, "_refresh_buy_quote", AsyncMock(return_value=180.5))
    module = types.ModuleType("trading.us_stock_trading")
    module.AsyncUSTradingContext = _FakeAsyncUSTradingContext
    monkeypatch.setitem(sys.modules, "trading.us_stock_trading", module)


@pytest.mark.parametrize("entry_quality_capture", ["0", "1"])
@pytest.mark.parametrize("micro_split_shadow", ["0", "1"])
@pytest.mark.parametrize("scenario_capture", ["0", "1", "failure"])
@pytest.mark.asyncio
async def test_process_reports_analyzes_once_and_dedupes_signals(
    monkeypatch, caplog, tmp_path, entry_quality_capture, micro_split_shadow, scenario_capture,
    real_strategy_write=False, broker_failure=False, adaptive_sidecar="0", owned_initial=False,
):
    if owned_initial:
        import prism_core.oneil_routing as routing
        async def intercept(*args, **kwargs):
            return dict(handled=True, strategy_recorded=False, reason="OWNED_INITIAL_UNAVAILABLE")
        monkeypatch.setattr(routing, "route_initial", intercept)
    from prism_core import oneil_batch_setup
    monkeypatch.setenv("ONEIL_AUTO_REVIEW_CAPTURE_ENABLED", "0" if adaptive_sidecar == "0" else "1")
    sidecar_calls = []
    def load_sidecar(path, **kwargs):
        sidecar_calls.append((path, kwargs))
        if adaptive_sidecar == "failure":
            raise RuntimeError("synthetic sidecar failure")
        return dict(contract_version="oneil-batch-linked-review-v1", market="US",
                    symbol=kwargs["symbol"], decision_ref=kwargs["decision_ref"], status="MISSING")
    monkeypatch.setattr(oneil_batch_setup, "load_review_sidecar", load_sidecar)
    monkeypatch.setenv("ENTRY_QUALITY_CAPTURE_ENABLED", entry_quality_capture)
    monkeypatch.setenv("MICRO_SPLIT_SHADOW_ENABLED", micro_split_shadow)
    monkeypatch.setenv("SCENARIO_SHADOW_CAPTURE_ENABLED", "0" if scenario_capture == "0" else "1")
    monkeypatch.setenv("SCENARIO_SHADOW_CAPTURE_DB", str(tmp_path / "capture.sqlite"))
    if scenario_capture == "failure":
        def broken_capture(**kwargs):
            raise RuntimeError("synthetic observer failure")
        monkeypatch.setattr(us_agent_module, "emit_scenario_shadow_capture", broken_capture)
    monkeypatch.setenv(
        "PRISM_OBSERVABILITY_SPOOL", str(tmp_path / "observability.jsonl")
    )
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.db_path = str(tmp_path / "us_stock_tracking.sqlite")
    _ensure_reentry_schema(agent.db_path)
    agent.account_configs = [
        {
            "name": "us-primary",
            "account_key": "vps:us-primary:01",
            "product": "01",
            "buy_amount_usd": 1000.0,
        },
        {
            "name": "us-secondary",
            "account_key": "vps:us-secondary:01",
            "product": "01",
            "buy_amount_usd": 2000.0,
        },
    ]
    agent.active_account = None
    agent.max_slots = 10
    agent.enable_journal = False
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()

    if real_strategy_write:
        agent.conn.execute("""CREATE TABLE us_stock_holdings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account_key TEXT, account_name TEXT,
            ticker TEXT, company_name TEXT, buy_price REAL, buy_date TEXT,
            current_price REAL, last_updated TEXT, scenario TEXT, target_price REAL,
            stop_loss REAL, trigger_type TEXT, trigger_mode TEXT, sector TEXT)""")
        agent.conn.commit()
        agent._mirror_position_open = MagicMock()
        agent._get_trigger_win_rate = lambda _trigger: ""
        agent._msg_types = []
        agent.message_queue = []

    core_calls = []
    holdings_checks = []
    slot_checks = []
    sector_checks = []
    buy_calls = []
    link_calls = []
    redis_calls = []
    gcp_calls = []
    watchlist_calls = []
    frozen_live_scenarios = []
    broker_calls = []

    original_broker_buy = _FakeAsyncUSTradingContext.async_buy_stock

    async def checked_broker_buy(context, *args, **kwargs):
        broker_calls.append((context.account_name, args, kwargs))
        if scenario_capture == "1":
            # Capture must precede this broker path, even when its result is partial.
            records = [json.loads(line) for line in (tmp_path / "observability.jsonl").read_text().splitlines()]
            assert any(record["event_type"].startswith("scenario_shadow.")
                       and record["position_id"] == f"legacy:US:{len(broker_calls)}" for record in records)
        if broker_failure:
            return {"success": False, "message": "synthetic broker rejection"}
        return await original_broker_buy(context, *args, **kwargs)

    monkeypatch.setattr(_FakeAsyncUSTradingContext, "async_buy_stock", checked_broker_buy)

    async def fake_core(report_path):
        core_calls.append(report_path)
        return {
            "success": True,
            "ticker": "AAPL",
            "company_name": "Apple Inc.",
            "current_price": 180.5,
            "scenario": {
                "decision": "entry", "expected_return_pct": (198 - 180.5) / 180.5 * 100,
                "expected_loss_pct": (180.5 - 170) / 180.5 * 100,
                "buy_score": 8, "min_score": 7, "sector": "Technology",
                "target_price": 198.0, "stop_loss": 170.0,
                "risk_reward_ratio": 1.75,
            },
            "decision": "entry",
            "raw_decision": "Enter",
            "sector": "Technology",
            "rank_change_msg": "Up",
            "rank_change_percentage": 9.0,
        }

    async def fake_update_holdings(**kwargs):
        return []

    async def fake_is_ticker_in_holdings(ticker):
        holdings_checks.append((agent.active_account["name"], ticker))
        return False

    async def fake_get_current_slots_count():
        slot_checks.append(agent.active_account["name"])
        return 0

    async def fake_check_sector_diversity(sector, is_pyramiding_add=False):
        sector_checks.append((agent.active_account["name"], sector))
        return True

    async def fake_buy_stock(
        ticker, company_name, current_price, scenario, rank_change_msg, is_add=False
    ):
        buy_calls.append((agent.active_account["name"], ticker))
        frozen_live_scenarios.append((scenario, json.dumps(scenario, sort_keys=True)))
        if real_strategy_write:
            return await USStockTrackingAgent._buy_stock_with_position(
                agent, ticker, company_name, current_price, scenario, rank_change_msg, is_add=is_add)
        return LegacyPositionWriteResult(True, len(buy_calls))

    def fake_link_position_entry_intent(**kwargs):
        link_calls.append(kwargs)
        return True

    async def fake_save_watchlist_item(**kwargs):
        watchlist_calls.append(kwargs)
        return True

    agent._analyze_report_core = fake_core
    agent.update_holdings = fake_update_holdings
    agent._is_ticker_in_holdings = fake_is_ticker_in_holdings
    agent._get_current_slots_count = fake_get_current_slots_count
    agent._check_sector_diversity = fake_check_sector_diversity
    agent._buy_stock_with_position = fake_buy_stock
    agent._link_position_entry_intent = fake_link_position_entry_intent
    agent._save_watchlist_item = fake_save_watchlist_item
    agent._buy_floor_regime = MagicMock(return_value="strong_bull")

    _install_signal_modules(monkeypatch, redis_calls, gcp_calls)
    _install_us_trading_module(monkeypatch)

    caplog.set_level(logging.WARNING)

    buy_count, sell_count = await USStockTrackingAgent.process_reports(agent, ["report-a.pdf"])

    if owned_initial:
        assert buy_count == sell_count == 0
        assert buy_calls == broker_calls == link_calls == redis_calls == gcp_calls == []
        assert core_calls == ["report-a.pdf"]
        return
    assert buy_count == 2
    assert sell_count == 0
    assert core_calls == ["report-a.pdf"]
    repeats = 2 if real_strategy_write else 1
    assert holdings_checks == [(name, "AAPL") for name in ("us-primary", "us-secondary") for _ in range(repeats)]
    assert slot_checks == [name for name in ("us-primary", "us-secondary") for _ in range(repeats)]
    assert sector_checks == [("us-primary", "Technology"), ("us-secondary", "Technology")]
    assert buy_calls == [("us-primary", "AAPL"), ("us-secondary", "AAPL")]
    assert len(broker_calls) == 2
    assert all(json.dumps(scenario, sort_keys=True) == original
               for scenario, original in frozen_live_scenarios)
    assert [call["legacy_holding_id"] for call in link_calls] == [1, 2]
    assert all(call["intent_id"] for call in link_calls)
    intent_sources = sqlite3.connect(agent.db_path).execute(
        "SELECT account_id, source_position_id FROM order_intents ORDER BY account_id"
    ).fetchall()
    assert intent_sources == [
        ("vps:us-primary:01", "legacy:US:1"),
        ("vps:us-secondary:01", "legacy:US:2"),
    ]
    # The signal mirrors the simulator whatever our own order did (LITE 2026-10-30, issue #1219).
    assert len(redis_calls) == 1
    assert len(gcp_calls) == 1
    assert gcp_calls[0]["trade_result"]["success"] is (not broker_failure)
    assert watchlist_calls == []
    if not broker_failure:
        assert "partial success" in caplog.text.lower()
    observed = [
        json.loads(line)
        for line in (tmp_path / "observability.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    candidates = [
        event for event in observed if event["event_type"] == "candidate.evaluated"
    ]
    reconciliations = [
        event for event in observed if event["event_type"] == "entry.fill_reconciled"
    ]
    micro_split_events = [
        event
        for event in observed
        if event["event_type"] == "micro_split.shadow_evaluated"
    ]
    assert len(candidates) == 2
    if entry_quality_capture == "1":
        assert all(
            "entry_quality_context" in event["attributes"] for event in candidates
        )
        assert len(reconciliations) == 2
        assert all(
            event["attributes"]["fill_provenance"]["status"]
            == ("REJECTED" if broker_failure else "SUBMITTED_ONLY")
            for event in reconciliations
        )
    else:
        assert all(
            "entry_quality_context" not in event["attributes"]
            for event in candidates
        )
        assert reconciliations == []

    if micro_split_shadow == "1":
        assert len(micro_split_events) == 2
        assert len(
            {
                event["attributes"]["execution_profile_ref"]
                for event in micro_split_events
            }
        ) == 2
        assert all(
            event["attributes"]["target_pct"] == 10
            for event in micro_split_events
        )
        assert sorted(
            event["attributes"]["projected_whole_share_quantity"]
            for event in micro_split_events
        ) == [0, 1]
    else:
        assert micro_split_events == []

    scenario_events = [event for event in observed if event["event_type"].startswith("scenario_shadow.")]
    if scenario_capture == "1":
        assert len(scenario_events) == 2
        assert {event["position_id"] for event in scenario_events} == {"legacy:US:1", "legacy:US:2"}
        assert {event["decision_id"] for event in scenario_events} == {"report:report-a.pdf"}
        if adaptive_sidecar != "0":
            assert len(sidecar_calls) == 2
            assert all(kwargs["decision_ref"] == "report:report-a.pdf"
                       and kwargs["symbol"] == "AAPL" for _, kwargs in sidecar_calls)
            assert all(event["attributes"]["adaptive_setup"]["status"] == "MISSING"
                       for event in scenario_events)
        else:
            assert sidecar_calls == []
            assert all("adaptive_setup" not in event["attributes"] for event in scenario_events)
    else:
        assert scenario_events == []
        assert not (tmp_path / "capture.sqlite").exists()
    if real_strategy_write:
        holdings = agent.conn.execute("SELECT id, buy_price, stop_loss, scenario FROM us_stock_holdings ORDER BY id").fetchall()
        assert [(row[0], row[1], row[2]) for row in holdings] == [(1, 180.5, 170.0), (2, 180.5, 170.0)]
        assert [json.loads(row[3]) for row in holdings] == [json.loads(raw) for _, raw in frozen_live_scenarios]
        entries = [event for event in observed if event["event_type"] == "entry.executed"]
        assert {event["position_id"] for event in entries} == {"legacy:US:1", "legacy:US:2"}
        if scenario_capture == "1":
            for event in scenario_events:
                assert any(entry["position_id"] == event["position_id"]
                           and entry["decision_id"] == event["decision_id"] for entry in entries)


@pytest.mark.parametrize("capture_mode", ["0", "1", "failure"])
@pytest.mark.asyncio
async def test_scenario_capture_real_strategy_commit_parity(monkeypatch, caplog, tmp_path, capture_mode):
    await test_process_reports_analyzes_once_and_dedupes_signals(
        monkeypatch, caplog, tmp_path, "1", "0", capture_mode, real_strategy_write=True)


@pytest.mark.asyncio
async def test_owned_initial_unavailable_cannot_fall_through_full_buy(monkeypatch, caplog, tmp_path):
    await test_process_reports_analyzes_once_and_dedupes_signals(
        monkeypatch, caplog, tmp_path, "0", "0", "0", owned_initial=True)


@pytest.mark.asyncio
async def test_scenario_capture_preserves_rejected_broker_strategy(monkeypatch, caplog, tmp_path):
    await test_process_reports_analyzes_once_and_dedupes_signals(
        monkeypatch, caplog, tmp_path, "1", "0", "1", real_strategy_write=True, broker_failure=True)


@pytest.mark.parametrize("sidecar_mode", ["0", "1", "failure"])
@pytest.mark.parametrize("broker_failure", [False, True])
@pytest.mark.asyncio
async def test_adaptive_sidecar_real_strategy_and_broker_parity(
    monkeypatch, caplog, tmp_path, sidecar_mode, broker_failure,
):
    await test_process_reports_analyzes_once_and_dedupes_signals(
        monkeypatch, caplog, tmp_path, "1", "0", "1", real_strategy_write=True,
        broker_failure=broker_failure, adaptive_sidecar=sidecar_mode)


@pytest.mark.parametrize("configured_budget", [None, 0, 1, 2000.0])
@pytest.mark.parametrize("broker_success", [False, True])
@pytest.mark.asyncio
async def test_sideways_uptrend_score_six_uses_half_size_us_order(monkeypatch, tmp_path, configured_budget, broker_success):
    regime_policy = _load_module(
        "root_regime_policy_rebound_test", PROJECT_ROOT / "cores" / "regime_policy.py"
    )

    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.db_path = str(tmp_path / "us-rebound-pilot.sqlite")
    _ensure_reentry_schema(agent.db_path)
    agent.account_configs = [{
        "name": "us-primary",
        "account_key": "vps:us-primary:01",
        "product": "01",
        "buy_amount_usd": configured_budget,
    }]
    agent.active_account = None
    agent.max_slots = 10
    agent.enable_journal = False
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()

    async def fake_core(_report_path):
        return {
            "success": True,
            "ticker": "AAPL",
            "company_name": "Apple Inc.",
            "current_price": 180.5,
            "scenario": {
                "decision": "진입", "expected_return_pct": (200 - 180.5) / 180.5 * 100,
                "expected_loss_pct": (180.5 - 170) / 180.5 * 100,
                "buy_score": 6,
                "min_score": 5,
                "sector": "Technology",
                "target_price": 200.0,
                "stop_loss": 170.0,
                "risk_reward_ratio": 2.0,
                "_deterministic_market_regime": "sideways",
            },
            "decision": "entry",
            "raw_decision": "Enter",
            "sector": "Technology",
            "rank_change_msg": "Up",
        }

    agent._analyze_report_core = fake_core
    agent.update_holdings = AsyncMock(return_value=[])
    agent._is_ticker_in_holdings = AsyncMock(return_value=False)
    agent._get_current_slots_count = AsyncMock(return_value=0)
    agent._check_sector_diversity = AsyncMock(return_value=True)
    agent._buy_floor_regime = lambda: "sideways"
    agent._regime_policy_mod = lambda: regime_policy
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()
    schema = _load_module("root_schema_pilot_test", PROJECT_ROOT / "tracking" / "db_schema.py")
    agent.cursor.execute(schema.TABLE_STOCK_HOLDINGS.replace("stock_holdings", "us_stock_holdings"))
    agent.message_queue = []
    agent._msg_types = []
    agent._mirror_position_open = MagicMock()
    agent._get_trigger_win_rate = lambda *_a: None
    entry_events = []
    monkeypatch.setitem(USStockTrackingAgent._buy_stock_with_position.__globals__, "emit_trading_context",
                        lambda kind, **kwargs: entry_events.append((kind, kwargs)))
    agent._buy_stock_with_position = AsyncMock(
        wraps=USStockTrackingAgent._buy_stock_with_position.__get__(agent)
    )
    agent._link_position_entry_intent = lambda **_kwargs: True
    agent._save_watchlist_item = AsyncMock(return_value=True)

    buy_amounts = []

    class PilotTradingContext(_FakeAsyncUSTradingContext):
        async def async_buy_stock(self, ticker, limit_price=None, buy_amount=None, quote_validator=None, strict_budget=False):
            assert strict_budget is True
            buy_amounts.append(buy_amount)
            return {"success": broker_success, "message": "fake accepted" if broker_success else "fake rejected"}

    module = types.ModuleType("trading.us_stock_trading")
    module.AsyncUSTradingContext = PilotTradingContext
    monkeypatch.setitem(sys.modules, "trading.us_stock_trading", module)
    redis_calls, gcp_calls = [], []
    _install_signal_modules(monkeypatch, redis_calls, gcp_calls)
    monkeypatch.setattr(regime_policy, "get_market_pulse_state", lambda _market: "UPTREND")
    monkeypatch.setenv("REGIME_MIN_SCORE_FLOOR", "true")

    buy_count, sell_count = await USStockTrackingAgent.process_reports(
        agent, ["report-a.pdf"]
    )

    assert (buy_count, sell_count) == (1, 0)
    policy = agent._buy_stock_with_position.call_args.args[3]["regime_entry_policy"]
    assert policy["mode"] == "rebound_pilot"
    assert policy["position_fraction"] == 0.5
    stored = agent.cursor.execute("SELECT scenario FROM us_stock_holdings").fetchall()
    assert len(stored) == 1
    assert json.loads(stored[0][0])["regime_entry_policy"] == policy
    entries = [payload for kind, payload in entry_events if kind == "entry.executed"]
    assert len(entries) == 1
    assert entries[0]["scenario"]["regime_entry_policy"] == policy
    if configured_budget != 2000.0:
        assert buy_amounts == []
        assert policy["cash_budget"] == (None if not configured_budget else configured_budget * 0.5)
        return
    assert buy_amounts == [1000.0]
    assert policy == {
        "mode": "rebound_pilot",
        "position_fraction": 0.5,
        "cash_budget": 1000.0,
        "budget_semantics": "maximum_order_notional",
        "regime": "sideways",
        "market_pulse": "UPTREND",
    }
    cash_amount = sqlite3.connect(agent.db_path).execute(
        "SELECT cash_amount FROM order_intents"
    ).fetchone()[0]
    assert float(cash_amount) == 1000.0


@pytest.mark.asyncio
async def test_process_reports_applies_macro_adjustment_to_final_score(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("SCENARIO_SHADOW_CAPTURE_ENABLED", "1")
    monkeypatch.setenv("SCENARIO_SHADOW_CAPTURE_DB", str(tmp_path / "capture.sqlite"))
    monkeypatch.setattr(us_agent_module, "emit_scenario_shadow_capture",
                        lambda **kwargs: pytest.fail("rejected candidate must not create a plan"))
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.db_path = str(tmp_path / "macro-score.sqlite")
    _ensure_reentry_schema(agent.db_path)
    agent.account_configs = [{
        "name": "us-primary",
        "account_key": "prod:us-primary:01",
        "product": "01",
        "buy_amount_usd": 1100.0,
    }]
    agent.active_account = None
    agent.max_slots = 10
    agent.enable_journal = False
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()

    async def fake_core(_report_path):
        return {
            "success": True,
            "ticker": "LAGGING",
            "company_name": "Lagging Inc.",
            "current_price": 100.0,
            "scenario": {
                "decision": "entry", "expected_return_pct": 15, "expected_loss_pct": 5,
                "buy_score": 5,
                "macro_adjustment": -1,
                "effective_score": 4,
                "min_score": 5,
                "sector": "Utilities",
                "target_price": 115.0,
                "stop_loss": 95.0,
                "risk_reward_ratio": 3.0,
                "max_portfolio_size": 6,
            },
            "decision": "entry",
            "raw_decision": "Enter",
            "sector": "Utilities",
            "rank_change_msg": "Flat",
        }

    gate_scores = []
    watchlist_calls = []

    def fake_gate(*args, **kwargs):
        gate_scores.append(kwargs["score_override"])
        return {"allowed": True, "reason": "", "findings": []}

    async def fake_save_watchlist_item(**kwargs):
        watchlist_calls.append(kwargs)
        return True

    agent._analyze_report_core = fake_core
    agent.update_holdings = AsyncMock(return_value=[])
    agent._is_ticker_in_holdings = AsyncMock(return_value=False)
    agent._get_current_slots_count = AsyncMock(return_value=0)
    agent._check_sector_diversity = AsyncMock(return_value=True)
    agent._buy_floor_regime = lambda: "strong_bull"
    agent._regime_policy_mod = lambda: None
    agent._evaluate_production_buy_gate = fake_gate
    agent._buy_stock_with_position = AsyncMock(
        side_effect=AssertionError("macro-adjusted score must block simulator")
    )
    agent._save_watchlist_item = fake_save_watchlist_item

    buy_count, sell_count = await USStockTrackingAgent.process_reports(
        agent, ["report-a.pdf"]
    )

    assert (buy_count, sell_count) == (0, 0)
    assert gate_scores == [4.0]
    agent._buy_stock_with_position.assert_not_awaited()
    assert not (tmp_path / "capture.sqlite").exists()
    assert "Insufficient score (4/5)" in watchlist_calls[0]["skip_reason"]


@pytest.mark.asyncio
async def test_process_reports_saves_watchlist_once_when_not_traded(monkeypatch):
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.account_configs = [
        {"name": "us-primary", "account_key": "vps:us-primary:01", "product": "01"},
        {"name": "us-secondary", "account_key": "vps:us-secondary:01", "product": "01"},
    ]
    agent.active_account = None
    agent.max_slots = 10
    agent.enable_journal = False
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()

    watchlist_calls = []

    async def fake_core(report_path):
        return {
            "success": True,
            "ticker": "MSFT",
            "company_name": "Microsoft",
            "current_price": 410.0,
            "scenario": {"buy_score": 6, "min_score": 7, "sector": "Technology"},
            "decision": "no_entry",
            "raw_decision": "No Entry",
            "sector": "Technology",
            "rank_change_msg": "Flat",
            "rank_change_percentage": 1.0,
        }

    async def fake_update_holdings(**kwargs):
        return []

    async def fake_is_ticker_in_holdings(ticker):
        return False

    async def fake_get_current_slots_count():
        return 0

    async def fake_check_sector_diversity(sector, is_pyramiding_add=False):
        return True

    async def fake_buy_stock(*args, **kwargs):
        raise AssertionError("buy_stock should not be called for no-entry decisions")

    async def fake_save_watchlist_item(**kwargs):
        watchlist_calls.append(kwargs)
        return True

    agent._analyze_report_core = fake_core
    agent.update_holdings = fake_update_holdings
    agent._is_ticker_in_holdings = fake_is_ticker_in_holdings
    agent._get_current_slots_count = fake_get_current_slots_count
    agent._check_sector_diversity = fake_check_sector_diversity
    agent._buy_stock_with_position = fake_buy_stock
    agent._save_watchlist_item = fake_save_watchlist_item

    buy_count, sell_count = await USStockTrackingAgent.process_reports(agent, ["report-a.pdf"])

    assert (buy_count, sell_count) == (0, 0)
    assert len(watchlist_calls) == 1
    assert watchlist_calls[0]["ticker"] == "MSFT"
    assert watchlist_calls[0]["decision"] == "no_entry"


@pytest.mark.asyncio
async def test_process_reports_returns_zero_for_empty_accounts(caplog):
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.account_configs = []
    agent.active_account = None
    agent.max_slots = 10
    agent.enable_journal = False

    caplog.set_level(logging.WARNING)

    buy_count, sell_count = await USStockTrackingAgent.process_reports(agent, ["report-a.pdf"])

    assert (buy_count, sell_count) == (0, 0)
    assert "no accounts configured" in caplog.text.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned_exit", [False, True])
async def test_update_holdings_masks_sold_account_payload(monkeypatch, tmp_path, owned_exit):
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.db_path = str(tmp_path / "us_stock_tracking.sqlite")
    agent.conn = sqlite3.connect(":memory:")
    agent.conn.row_factory = sqlite3.Row
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(
        """
        CREATE TABLE us_stock_holdings (
            id INTEGER PRIMARY KEY,
            ticker TEXT,
            company_name TEXT,
            buy_price REAL,
            buy_date TEXT,
            current_price REAL,
            scenario TEXT,
            target_price REAL,
            stop_loss REAL,
            last_updated TEXT,
            trigger_type TEXT,
            trigger_mode TEXT,
            account_key TEXT,
            account_name TEXT,
            sector TEXT
        )
        """
    )
    agent.cursor.execute(
        """
        INSERT INTO us_stock_holdings
        (ticker, company_name, buy_price, buy_date, current_price, scenario, target_price,
         stop_loss, last_updated, trigger_type, trigger_mode, account_key, account_name, sector)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "AAPL",
            "Apple Inc.",
            180.5,
            "2026-03-01 09:00:00",
            185.0,
            "{}",
            None,
            None,
            "2026-03-01 09:00:00",
            "AI Analysis",
            "morning",
            "vps:12345678:01",
            "us-primary",
            "Technology",
        ),
    )
    agent.conn.commit()
    agent.active_account = {"name": "us-primary", "account_key": "vps:12345678:01", "product": "01"}
    agent.message_queue = []
    agent._msg_types = []

    async def fake_get_current_stock_price(ticker):
        return 190.0

    async def fake_analyze_sell_decision(stock):
        return True, "Take profit"

    async def fake_sell_stock(stock, reason, exit_kind=None, deferred_journals=None):
        if owned_exit:
            stock["_oneil_owned_exit"] = True
        return True

    agent._get_current_stock_price = fake_get_current_stock_price
    agent._analyze_sell_decision = fake_analyze_sell_decision
    agent.sell_stock = fake_sell_stock

    redis_calls = []
    gcp_calls = []
    _install_signal_modules(monkeypatch, redis_calls, gcp_calls)
    _install_us_trading_module(monkeypatch)
    if owned_exit:
        monkeypatch.setattr(us_agent_module.ExecutionService, "us", MagicMock(side_effect=AssertionError("legacy broker forbidden")))

    sold = await USStockTrackingAgent.update_holdings(agent)

    assert len(sold) == 1
    assert sold[0]["account_label"] == "us-primary (vps:12****78:01)"
    assert "account_key" not in sold[0]
    if owned_exit:
        us_agent_module.ExecutionService.us.assert_not_called()


@pytest.mark.parametrize("case", ["filled", "refused", "broker_error", "journal_hangs"])
@pytest.mark.asyncio
async def test_batch_sell_orders_do_not_wait_for_journals(monkeypatch, tmp_path, case):
    calls = []
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.db_path = str(tmp_path / "batch.sqlite")
    agent.conn = sqlite3.connect(agent.db_path)
    agent.conn.row_factory = sqlite3.Row
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(
        """CREATE TABLE us_stock_holdings (
               id INTEGER PRIMARY KEY, account_key TEXT, account_name TEXT, ticker TEXT, company_name TEXT,
               buy_price REAL, buy_date TEXT, current_price REAL, last_updated TEXT, scenario TEXT,
               target_price REAL, stop_loss REAL, trigger_type TEXT, trigger_mode TEXT, sector TEXT
           )"""
    )
    agent.cursor.executemany(
        """INSERT INTO us_stock_holdings
           (account_key, account_name, ticker, company_name, buy_price, buy_date, current_price, scenario)
           VALUES ('ACC1', 'primary', ?, ?, 100, '2026-07-01 09:00:00', 100, '{}')""",
        [("AAA", "AAA"), ("BBB", "BBB")],
    )
    agent.conn.commit()
    agent.active_account = {"name": "primary", "account_key": "ACC1"}
    agent.message_queue, agent._msg_types = [], []
    agent._get_live_regime_safe = lambda: {}
    agent._link_position_exit_intent = lambda **_kwargs: True

    async def current_price(ticker):
        return {"AAA": 92.0, "BBB": 91.5}[ticker]

    async def sell_decision(_stock):
        return True, "trend broken"

    async def sell_stock(stock, _reason, *, deferred_journals):
        calls.append(f"ledger:{stock['ticker']}")

        async def write_journal():
            calls.append(f"journal:{stock['ticker']}")
            if case == "journal_hangs":
                await asyncio.sleep(60)

        deferred_journals.append(write_journal)
        return True

    class Broker(_FakeAsyncUSTradingContext):
        async def async_sell_stock(self, ticker, limit_price=None, quantity=None):
            calls.append(f"order:{ticker}")
            if case == "broker_error":
                raise RuntimeError("connection lost")
            return {"success": case != "refused", "message": case}

    agent._get_current_stock_price = current_price
    agent._analyze_sell_decision = sell_decision
    agent.sell_stock = sell_stock
    published = []
    _install_signal_modules(monkeypatch, published, [])
    _install_us_trading_module(monkeypatch)
    sys.modules["trading.us_stock_trading"].AsyncUSTradingContext = Broker

    run = USStockTrackingAgent.update_holdings(agent)
    if case == "journal_hangs":
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(run, timeout=2)
        assert calls == ["ledger:AAA", "order:AAA", "ledger:BBB", "order:BBB", "journal:AAA"]
    else:
        # one order per position, and the journals are there before the buy review starts
        assert len(await run) == 2
        assert calls == ["ledger:AAA", "order:AAA", "ledger:BBB", "order:BBB", "journal:AAA", "journal:BBB"]
    if case in ("filled", "refused"):
        assert [(p["ticker"], p["trade_result"]["success"]) for p in published] == [
            ("AAA", case == "filled"), ("BBB", case == "filled")]
        assert [tuple(row) for row in agent.conn.execute(
            "SELECT symbol, json_extract(raw_request_json, '$.decision_price') FROM order_intents ORDER BY symbol"
        )] == [("AAA", "92.0"), ("BBB", "91.5")]
    agent.conn.close()


def test_safe_account_log_label_masks_account_key():
    label = USStockTrackingAgent._safe_account_log_label(
        {"name": "us-primary", "account_key": "vps:12345678:01"}
    )

    assert label == "us-primary (vps:12****78:01)"


def test_us_portfolio_message_separates_money_slots_from_the_holding_limit(monkeypatch):
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", "US")
    monkeypatch.setenv("KR_ACCOUNT_SLOTS", "15:20")   # the US account never reads the KR switch
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE us_stock_holdings (ticker, company_name, buy_price, current_price, buy_date, scenario,"
                 " target_price, stop_loss, sector, account_key)")
    conn.execute("CREATE TABLE us_trading_history (profit_rate, scenario, account_key, sell_date, buy_date)")
    conn.execute("INSERT INTO us_trading_history VALUES (44.0, '{}', 'k', '2027-01-06 01:00:00', '2026-11-24 05:32:52')")
    agent = USStockTrackingAgent.__new__(USStockTrackingAgent)
    agent.conn, agent.cursor = conn, conn.cursor()
    agent._account_scope = lambda: ("k", "primary")
    agent.max_slots = agent.MAX_SLOTS
    agent._stamp_scenario_market_regime = lambda scenario: {"_deterministic_market_regime": "strong_bull"}
    text = asyncio.run(agent.generate_report_summary())
    assert "🔸 현재 보유: 0종목 (현재 최대 16종목)\n🔸 사용 자금: 0.0/10칸\n" in text
    assert "현재는 강한 강세장이라 최대 16종목입니다(평소에는 10종목)." in text
    assert "이후 매수)\n- 아직 청산한 매매가 없습니다.\n🔸 시즌2에서 넘어온 종목의 청산 (위 통계에서 제외)\n- 1건" in text
    agent._stamp_scenario_market_regime = lambda scenario: {"_deterministic_market_regime": None}
    text = asyncio.run(agent.generate_report_summary())
    assert "달라집니다. 현재 최대 10종목입니다(강세장에는 16종목)." in text


def test_us_agent_refuses_a_report_about_a_sleeve_fund():
    async def info(path):
        return "SGOV", "iShares 0-3 Month Treasury"

    agent = types.SimpleNamespace(_extract_ticker_info=info)
    result = asyncio.run(USStockTrackingAgent._analyze_report_core(agent, "SGOV_x.pdf"))
    assert result["success"] is False and "Safe-asset sleeve" in result["error"]
