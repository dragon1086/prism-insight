import asyncio
import json
import logging
import sqlite3
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import trading.domestic_stock_trading as domestic_trading
from stock_tracking_agent import StockTrackingAgent
from prism_core.positions import LegacyPositionWriteResult
from tracking.db_schema import TABLE_STOCK_HOLDINGS, TABLE_TRADING_HISTORY


@pytest.fixture(autouse=True)
def _offline_market_pulse(monkeypatch):
    monkeypatch.setattr("cores.regime_policy.get_market_pulse_state", lambda *_a, **_kw: "UPTREND")


def _ensure_reentry_schema(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS trading_history "
            "(ticker TEXT, account_key TEXT, sell_date TEXT, profit_rate REAL, exit_kind TEXT)"
        )


class _FakeAsyncTradingContext:
    def __init__(self, account_name=None, **kwargs):
        self.account_name = account_name

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def async_buy_stock(self, stock_code, limit_price=None, buy_amount=None, quote_validator=None):
        # buy_amount mirrors the real DomesticStockTrading.async_buy_stock signature
        # (None = full size; set only under PULSE_PILOT_REEXPOSURE pilot sizing).
        return {
            "success": True,
            "message": f"bought for {self.account_name}",
            "partial_success": self.account_name == "kr-primary",
            "successful_accounts": ["kr-primary"],
            "failed_accounts": ["kr-secondary"],
        }

    async def async_sell_stock(self, stock_code, limit_price=None, quantity=None):
        return {
            "success": True,
            "message": f"sold for {self.account_name}",
        }


@pytest.mark.parametrize("pyramiding", [False, True], ids=["single", "pyramiding"])
def test_concurrent_sell_guard_allows_one_kr_order_and_publish(tmp_path, pyramiding):
    from prism_core.execution_service import ExecutionService
    from prism_core.positions import PositionStore

    db_path = tmp_path / "kr-concurrent-sell.sqlite"
    setup = sqlite3.connect(db_path)
    setup.execute("PRAGMA journal_mode=WAL")
    setup.execute(TABLE_STOCK_HOLDINGS)
    setup.execute(TABLE_TRADING_HISTORY)
    target_row_id = setup.execute(
        """INSERT INTO stock_holdings
           (account_key, account_name, ticker, company_name, buy_price, buy_date)
           VALUES ('ACC1', 'primary', '005930', 'Samsung', 70000,
                   '2026-07-01 09:00:00')"""
    ).lastrowid
    if pyramiding:
        setup.execute(
            """INSERT INTO stock_holdings
               (account_key, account_name, ticker, company_name, buy_price, buy_date)
               VALUES ('ACC1', 'primary', '005930', 'Samsung', 68000,
                       '2026-06-15 09:00:00')"""
        )
    position_store = PositionStore(setup)
    position_store.ensure_schema()
    assert position_store.backfill_legacy_positions("KR")["inserted"] == (
        2 if pyramiding else 1
    )
    setup.commit()
    setup.close()

    barrier = threading.Barrier(2)

    effects = {"broker": 0, "publish": 0, "journal": 0}
    effects_lock = threading.Lock()

    class Broker:
        async def async_sell_stock(self, *args, **kwargs):
            with effects_lock:
                effects["broker"] += 1
            return {"success": True}

    stock = {
        "ticker": "005930",
        "company_name": "Samsung",
        "buy_price": 70000,
        "buy_date": "2026-07-01 09:00:00",
        "current_price": 71000,
        "account_key": "ACC1",
        "account_name": "primary",
        "id": target_row_id,
    }

    def run_competitor():
        conn = sqlite3.connect(db_path, timeout=1, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=1000")
        agent = StockTrackingAgent.__new__(StockTrackingAgent)
        agent.conn = conn
        agent.cursor = conn.cursor()
        agent.message_queue = []
        agent._msg_types = []
        agent._account_scope = lambda: ("ACC1", "primary")
        agent._get_trigger_win_rate = lambda _trigger: ""

        async def create_journal(**_kwargs):
            with effects_lock:
                effects["journal"] += 1
            return True

        agent._create_journal_entry = create_journal

        async def exercise():
            barrier.wait(timeout=5)
            sold = await agent.sell_stock(dict(stock), "concurrency regression")
            if sold:
                await ExecutionService(Broker()).execute_sell("005930", quantity=1)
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
    history_count = verify.execute("SELECT COUNT(*) FROM trading_history").fetchone()[0]
    remaining_prices = verify.execute(
        "SELECT buy_price FROM stock_holdings ORDER BY id"
    ).fetchall()
    position_states = verify.execute(
        "SELECT legacy_holding_id, status FROM positions ORDER BY legacy_holding_id"
    ).fetchall()
    verify.close()

    assert sorted(sold for sold, _messages in results) == [False, True]
    assert sum(messages for _sold, messages in results) == 1
    assert history_count == 1
    assert remaining_prices == ([(68000.0,)] if pyramiding else [])
    assert position_states == (
        [(str(target_row_id), "CLOSED"), (str(target_row_id + 1), "OPEN")]
        if pyramiding
        else [(str(target_row_id), "CLOSED")]
    )
    assert effects == {"broker": 1, "publish": 1, "journal": 1}


@pytest.mark.asyncio
async def test_kr_buy_dual_writes_open_position():
    from prism_core.positions import PositionStore

    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(TABLE_STOCK_HOLDINGS)
    PositionStore(agent.cursor).ensure_schema()
    agent.conn.commit()
    agent.position_ledger_shadow_enabled = True
    agent.max_slots = 10
    agent.message_queue = []
    agent._msg_types = []
    agent._account_scope = lambda: ("ACC1", "primary")
    agent._get_trigger_win_rate = lambda _trigger: ""

    async def no_holding(_ticker):
        return False

    async def no_slots():
        return 0

    agent._is_ticker_in_holdings = no_holding
    agent._get_current_slots_count = no_slots

    assert await agent.buy_stock(
        "005930", "Samsung", 70000, {"sector": "Technology"}
    )
    legacy = agent.conn.execute(
        "SELECT id, account_key, ticker, buy_price, buy_date FROM stock_holdings"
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
async def test_kr_mirror_failures_keep_buy_and_sell_legacy_commits(monkeypatch):
    """Shadow failures must be observable without blocking the legacy ledger."""
    from prism_core.positions import PositionStore

    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.conn = sqlite3.connect(":memory:")
    agent.conn.row_factory = sqlite3.Row
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(TABLE_STOCK_HOLDINGS)
    agent.cursor.execute(TABLE_TRADING_HISTORY)
    PositionStore(agent.cursor).ensure_schema()
    agent.conn.commit()
    agent.position_ledger_shadow_enabled = True
    agent.max_slots = 10
    agent.message_queue = []
    agent._msg_types = []
    agent._account_scope = lambda: ("ACC1", "primary")
    agent._get_trigger_win_rate = lambda _trigger: ""

    async def no_holding(_ticker):
        return False

    async def no_slots():
        return 0

    async def no_journal(**_kwargs):
        return True

    agent._is_ticker_in_holdings = no_holding
    agent._get_current_slots_count = no_slots
    agent._create_journal_entry = no_journal

    original_open = PositionStore.open_legacy_position

    def fail_open(*_args, **_kwargs):
        raise RuntimeError("open mirror injected failure token=top-secret")

    monkeypatch.setattr(PositionStore, "open_legacy_position", fail_open)
    assert await agent.buy_stock(
        "005930", "Samsung", 70000, {"sector": "Technology"}
    )
    holding = dict(agent.conn.execute("SELECT * FROM stock_holdings").fetchone())
    assert agent.conn.execute("SELECT COUNT(*) FROM stock_holdings").fetchone()[0] == 1
    assert agent.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0
    open_comparison = PositionStore(agent.conn).compare_legacy_positions("KR")
    assert not open_comparison["matches"]
    assert len(open_comparison["missing_positions"]) == 1
    assert [row["operation"] for row in open_comparison["unresolved_mirror_errors"]] == [
        "open"
    ]

    monkeypatch.setattr(PositionStore, "open_legacy_position", original_open)
    assert PositionStore(agent.conn).backfill_legacy_positions("KR")["inserted"] == 1
    agent.conn.commit()

    def fail_close(*_args, **_kwargs):
        raise RuntimeError("close mirror injected failure password=hunter2")

    monkeypatch.setattr(PositionStore, "close_legacy_position", fail_close)
    holding["current_price"] = 71000
    assert await agent.sell_stock(holding, "fail-open regression")

    assert agent.conn.execute("SELECT COUNT(*) FROM stock_holdings").fetchone()[0] == 0
    assert agent.conn.execute("SELECT COUNT(*) FROM trading_history").fetchone()[0] == 1
    assert agent.conn.execute("SELECT status FROM positions").fetchone()[0] == "OPEN"
    comparison = PositionStore(agent.conn).compare_legacy_positions("KR")
    assert not comparison["matches"]
    assert len(comparison["extra_open_positions"]) == 1
    assert [row["operation"] for row in comparison["unresolved_mirror_errors"]] == [
        "open",
        "close",
    ]
    assert "top-secret" not in str(comparison)
    assert "hunter2" not in str(comparison)


@pytest.mark.asyncio
@pytest.mark.parametrize("journal_fails", [False, True])
async def test_kr_deferred_journal_changes_only_when_it_is_written(journal_fails):
    async def sell(deferred):
        agent = StockTrackingAgent.__new__(StockTrackingAgent)
        agent.conn = sqlite3.connect(":memory:")
        agent.cursor = agent.conn.cursor()
        agent.cursor.execute(TABLE_STOCK_HOLDINGS)
        agent.cursor.execute(TABLE_TRADING_HISTORY)
        agent.position_ledger_shadow_enabled = False
        agent.message_queue, agent._msg_types = [], []
        agent._account_scope = lambda: ("ACC1", "primary")
        agent._get_trigger_win_rate = lambda _trigger: ""
        agent._create_journal_entry = AsyncMock(
            side_effect=RuntimeError("journal unavailable") if journal_fails else None)
        stock = {"id": 1, "ticker": "005930", "company_name": "Samsung", "buy_price": 100.0,
                 "buy_date": "2026-07-01 09:00:00", "current_price": 92.0, "account_key": "ACC1",
                 "account_name": "primary", "scenario": json.dumps({"stop_loss": 93})}
        agent.cursor.execute(
            "INSERT INTO stock_holdings (id, account_key, ticker, company_name, buy_price, buy_date) "
            "VALUES (1, 'ACC1', '005930', 'Samsung', 100.0, '2026-07-01 09:00:00')")
        agent.conn.commit()
        journals = [] if deferred else None
        assert await agent.sell_stock(stock, "stop", exit_kind="stop", deferred_journals=journals) is True
        ledger = agent.conn.execute(
            "SELECT ticker, buy_price, sell_price, profit_rate, holding_days, scenario, exit_kind "
            "FROM trading_history").fetchall()
        assert agent.conn.execute("SELECT COUNT(*) FROM stock_holdings").fetchone() == (0,)
        if deferred:
            agent._create_journal_entry.assert_not_awaited()
            assert len(journals) == 1
            await journals[0]()  # a failing journal is swallowed here, as it was inline
        agent._create_journal_entry.assert_awaited_once()
        return ledger, agent.message_queue, agent._create_journal_entry.await_args

    assert await sell(deferred=True) == await sell(deferred=False)


def test_kr_position_kill_switch_skips_shadow_write():
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()
    agent.position_ledger_shadow_enabled = False

    assert agent._mirror_position_open(
        legacy_holding_id=1,
        account_key="ACC1",
        account_name="primary",
        ticker="005930",
        entry_price=70000,
        opened_at="2026-07-18",
    )
    assert (
        agent.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='positions'"
        ).fetchone()
        is None
    )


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


@pytest.mark.asyncio
async def test_process_reports_analyzes_once_and_dedupes_signals(monkeypatch, caplog, tmp_path):
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.db_path = str(tmp_path / "stock_tracking.sqlite")
    _ensure_reentry_schema(agent.db_path)
    agent.account_configs = [
        {"name": "kr-primary", "account_key": "vps:kr-primary:01"},
        {"name": "kr-secondary", "account_key": "vps:kr-secondary:01"},
    ]
    agent.active_account = None
    agent.max_slots = 10

    core_calls = []
    holdings_checks = []
    slot_checks = []
    sector_checks = []
    buy_calls = []
    link_calls = []
    redis_calls = []
    gcp_calls = []

    async def fake_core(report_path):
        core_calls.append(report_path)
        return {
            "success": True,
            "ticker": "005930",
            "company_name": "Samsung Electronics",
            "current_price": 70000,
            "scenario": {
                "buy_score": 8, "min_score": 7, "sector": "Technology",
                "target_price": 77000, "stop_loss": 65000,
                "risk_reward_ratio": 1.4,
            },
            "decision": "Enter",
            "sector": "Technology",
            "rank_change_msg": "Up",
            "rank_change_percentage": 12.0,
        }

    async def fake_update_holdings():
        return []

    async def fake_is_ticker_in_holdings(ticker):
        holdings_checks.append((agent.active_account["name"], ticker))
        return False

    async def fake_get_current_slots_count():
        slot_checks.append(agent.active_account["name"])
        return 0

    async def fake_check_sector_diversity(sector):
        sector_checks.append((agent.active_account["name"], sector))
        return True

    async def fake_buy_stock(ticker, company_name, current_price, scenario, rank_change_msg):
        buy_calls.append((agent.active_account["name"], ticker))
        return LegacyPositionWriteResult(True, len(buy_calls))

    def fake_link_position_entry_intent(**kwargs):
        link_calls.append(kwargs)
        return True

    agent._analyze_report_core = fake_core
    agent._refresh_buy_boundary = AsyncMock(return_value=70000)
    agent.update_holdings = fake_update_holdings
    agent._is_ticker_in_holdings = fake_is_ticker_in_holdings
    agent._get_current_slots_count = fake_get_current_slots_count
    agent._check_sector_diversity = fake_check_sector_diversity
    agent._buy_stock_with_position = fake_buy_stock
    agent._link_position_entry_intent = fake_link_position_entry_intent
    agent._buy_floor_regime = MagicMock(return_value="strong_bull")

    monkeypatch.setattr(domestic_trading, "AsyncTradingContext", _FakeAsyncTradingContext)
    _install_signal_modules(monkeypatch, redis_calls, gcp_calls)

    caplog.set_level(logging.WARNING)

    buy_count, sell_count = await StockTrackingAgent.process_reports(agent, ["report-a.pdf"])

    assert buy_count == 2
    assert sell_count == 0
    assert core_calls == ["report-a.pdf"]
    assert holdings_checks == [("kr-primary", "005930"), ("kr-secondary", "005930")]
    assert slot_checks == ["kr-primary", "kr-secondary"]
    assert sector_checks == [("kr-primary", "Technology"), ("kr-secondary", "Technology")]
    assert buy_calls == [("kr-primary", "005930"), ("kr-secondary", "005930")]
    assert [call["legacy_holding_id"] for call in link_calls] == [1, 2]
    assert all(call["intent_id"] for call in link_calls)
    intent_sources = sqlite3.connect(agent.db_path).execute(
        "SELECT account_id, source_position_id FROM order_intents ORDER BY account_id"
    ).fetchall()
    assert intent_sources == [
        ("vps:kr-primary:01", "legacy:KR:1"),
        ("vps:kr-secondary:01", "legacy:KR:2"),
    ]
    assert len(redis_calls) == 1
    assert len(gcp_calls) == 1
    assert "partial success" in caplog.text.lower()


@pytest.mark.parametrize("configured_budget", [None, 0, 1000, 1_000_000])
@pytest.mark.parametrize("broker_success", [False, True])
@pytest.mark.parametrize("enhanced", [False, True])
@pytest.mark.asyncio
async def test_sideways_uptrend_score_six_uses_half_size_kr_order(monkeypatch, tmp_path, configured_budget, broker_success, enhanced, caplog):
    from cores import regime_policy
    from stock_tracking_enhanced_agent import EnhancedStockTrackingAgent
    caplog.set_level(logging.INFO)

    agent_class = EnhancedStockTrackingAgent if enhanced else StockTrackingAgent
    agent = agent_class.__new__(agent_class)
    agent.db_path = str(tmp_path / "kr-rebound-pilot.sqlite")
    _ensure_reentry_schema(agent.db_path)
    agent.account_configs = [{
        "name": "kr-primary",
        "account_key": "vps:kr-primary:01",
        "buy_amount_krw": configured_budget,
    }]
    agent.active_account = agent.account_configs[0] if enhanced else None
    agent.max_slots = 10
    agent._position_pending_kr_ready = False

    async def fake_core(_report_path):
        return {
            "success": True,
            "ticker": "005930",
            "company_name": "Samsung Electronics",
            "current_price": 70000,
            "scenario": {
                "decision": "진입",
                "buy_score": 6,
                "min_score": 5,
                "sector": "Technology",
                "target_price": 77000,
                "stop_loss": 66500,
                "risk_reward_ratio": 2.0,
                "_deterministic_market_regime": "sideways",
            },
            "decision": "Enter",
            "sector": "Technology",
            "rank_change_msg": "Up",
        }

    agent._analyze_report_core = fake_core
    agent._refresh_buy_boundary = AsyncMock(return_value=70000)
    agent.update_holdings = AsyncMock(return_value=[])
    agent._is_ticker_in_holdings = AsyncMock(return_value=False)
    agent._get_current_slots_count = AsyncMock(return_value=0)
    agent._check_sector_diversity = AsyncMock(return_value=True)
    agent._buy_floor_regime = lambda: "sideways"
    agent.conn = sqlite3.connect(":memory:")
    agent.cursor = agent.conn.cursor()
    from tracking.db_schema import TABLE_STOCK_HOLDINGS
    agent.cursor.execute(TABLE_STOCK_HOLDINGS)
    agent.message_queue = []
    agent._msg_types = []
    agent._mirror_position_open = MagicMock()
    agent._get_trigger_win_rate = lambda *_a: None
    entry_events = []
    monkeypatch.setattr(sys.modules[StockTrackingAgent.__module__], "emit_trading_context",
                        lambda kind, **kwargs: entry_events.append((kind, kwargs)))
    agent._buy_stock_with_position = AsyncMock(
        wraps=agent_class._buy_stock_with_position.__get__(agent)
    )
    agent._link_position_entry_intent = lambda **_kwargs: True

    buy_amounts = []

    class PilotTradingContext(_FakeAsyncTradingContext):
        async def async_buy_stock(self, stock_code, limit_price=None, buy_amount=None, quote_validator=None, strict_budget=False):
            assert strict_budget is True
            buy_amounts.append(buy_amount)
            return {"success": broker_success, "message": "fake accepted" if broker_success else "fake rejected"}

    redis_calls, gcp_calls = [], []
    _install_signal_modules(monkeypatch, redis_calls, gcp_calls)
    monkeypatch.setattr(domestic_trading, "AsyncTradingContext", PilotTradingContext)
    monkeypatch.setattr(regime_policy, "get_market_pulse_state", lambda _market: "UPTREND")
    monkeypatch.setenv("REGIME_MIN_SCORE_FLOOR", "true")
    monkeypatch.setenv("POSITION_PENDING_KR_ENABLED", "false")

    buy_count, sell_count = await agent_class.process_reports(
        agent, ["report-a.pdf"]
    )

    assert (buy_count, sell_count) == (1, 0)
    policy = agent._buy_stock_with_position.call_args.args[3]["regime_entry_policy"]
    assert policy["mode"] == "rebound_pilot"
    assert policy["position_fraction"] == 0.5
    stored = agent.cursor.execute("SELECT scenario FROM stock_holdings").fetchall()
    assert len(stored) == 1
    assert json.loads(stored[0][0])["regime_entry_policy"] == policy
    entries = [payload for kind, payload in entry_events if kind == "entry.executed"]
    assert len(entries) == 1
    assert entries[0]["scenario"]["regime_entry_policy"] == policy
    assert "Strategy entry recorded:" in caplog.text
    assert "Strategy entries: 1" in caplog.text
    assert "purchase complete" not in caplog.text.lower()
    assert "Purchased:" not in caplog.text
    if configured_budget != 1_000_000:
        assert buy_amounts == []
        assert "Actual purchase failed: Pilot broker budget unavailable" in caplog.text
        assert policy["cash_budget"] == (None if not configured_budget else configured_budget * 0.5)
        return
    assert buy_amounts == [500_000]
    assert redis_calls[0]["scenario"]["regime_entry_policy"] == {
        "mode": "rebound_pilot",
        "position_fraction": 0.5,
        "cash_budget": 500_000,
        "budget_semantics": "maximum_order_notional",
        "regime": "sideways",
        "market_pulse": "UPTREND",
    }
    cash_amount = sqlite3.connect(agent.db_path).execute(
        "SELECT cash_amount FROM order_intents"
    ).fetchone()[0]
    assert int(cash_amount) == 500_000


@pytest.mark.asyncio
async def test_kr_pending_gate_false_preserves_legacy_message_broker_publish_order(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("POSITION_PENDING_KR_ENABLED", "false")
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.db_path = str(tmp_path / "legacy-order.sqlite")
    _ensure_reentry_schema(agent.db_path)
    agent.account_configs = [
        {"name": "kr-primary", "account_key": "vps:kr-primary:01"},
    ]
    agent.active_account = None
    agent.max_slots = 10
    agent.message_queue = []
    agent._msg_types = []
    events = []

    async def fake_core(_report_path):
        return {
            "success": True,
            "ticker": "005930",
            "company_name": "Samsung Electronics",
            "current_price": 70000,
            "scenario": {
                "buy_score": 8, "min_score": 7, "sector": "Technology",
                "target_price": 77000, "stop_loss": 65000,
                "risk_reward_ratio": 1.4,
            },
            "decision": "Enter",
            "sector": "Technology",
            "rank_change_msg": "Up",
            "rank_change_percentage": 12.0,
        }

    async def fake_buy_stock(*_args, **_kwargs):
        events.append("legacy")
        agent.message_queue.append("legacy buy message")
        agent._msg_types.append("analysis")
        events.append("message")
        return LegacyPositionWriteResult(True, 1)

    class OrderedTradingContext(_FakeAsyncTradingContext):
        async def async_buy_stock(self, stock_code, limit_price=None, buy_amount=None, quote_validator=None):
            events.append("broker")
            return await super().async_buy_stock(
                stock_code, limit_price=limit_price, buy_amount=buy_amount
            )

    class OrderedCalls(list):
        def __init__(self, event):
            super().__init__()
            self.event = event

        def append(self, value):
            events.append(self.event)
            super().append(value)

    agent._analyze_report_core = fake_core
    agent._refresh_buy_boundary = AsyncMock(return_value=70000)
    agent.update_holdings = AsyncMock(return_value=[])
    agent._is_ticker_in_holdings = AsyncMock(return_value=False)
    agent._get_current_slots_count = AsyncMock(return_value=0)
    agent._check_sector_diversity = AsyncMock(return_value=True)
    agent._buy_stock_with_position = fake_buy_stock
    agent._link_position_entry_intent = MagicMock(return_value=True)
    agent._buy_floor_regime = MagicMock(return_value="strong_bull")
    monkeypatch.setattr(domestic_trading, "AsyncTradingContext", OrderedTradingContext)
    redis_calls = OrderedCalls("redis")
    gcp_calls = OrderedCalls("gcp")
    _install_signal_modules(monkeypatch, redis_calls, gcp_calls)

    result = await StockTrackingAgent.process_reports(agent, ["report-a.pdf"])

    assert result == (1, 0)
    assert events == ["legacy", "message", "broker", "redis", "gcp"]
    assert len(agent.message_queue) == 1
    assert len(redis_calls) == 1
    assert len(gcp_calls) == 1


@pytest.mark.asyncio
async def test_process_reports_returns_zero_for_empty_accounts(caplog):
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.account_configs = []
    agent.active_account = None
    agent.max_slots = 10

    caplog.set_level(logging.WARNING)

    buy_count, sell_count = await StockTrackingAgent.process_reports(agent, ["report-a.pdf"])

    assert (buy_count, sell_count) == (0, 0)
    assert "no accounts configured" in caplog.text.lower()


@pytest.mark.asyncio
async def test_batch_story_messages_survive_when_telegram_is_disabled():
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.message_queue = ["삼성전자 가상운용 판단: 관망"]
    agent._msg_types = ["analysis"]
    agent._msg_effect_ids = [None]
    agent.last_batch_messages = []
    agent.generate_report_summary = AsyncMock(
        return_value="실시간 포트폴리오 4/10"
    )

    sent = await StockTrackingAgent.send_telegram_message(
        agent, None, portfolio_force=True
    )

    assert sent is True
    assert agent.last_batch_messages == [
        ("analysis", "삼성전자 가상운용 판단: 관망"),
        ("portfolio", "실시간 포트폴리오 4/10"),
    ]
    assert agent.message_queue == []


@pytest.mark.asyncio
async def test_process_reports_saves_watchlist_once_when_not_traded(monkeypatch):
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.account_configs = [
        {"name": "kr-primary", "account_key": "vps:kr-primary:01"},
        {"name": "kr-secondary", "account_key": "vps:kr-secondary:01"},
    ]
    agent.active_account = None
    agent.max_slots = 10

    watchlist_calls = []

    async def fake_core(report_path):
        return {
            "success": True,
            "ticker": "005930",
            "company_name": "Samsung Electronics",
            "current_price": 70000,
            "scenario": {"buy_score": 6, "min_score": 7, "sector": "Technology"},
            "decision": "Skip",
            "sector": "Technology",
            "rank_change_msg": "Flat",
        }

    async def fake_update_holdings():
        return []

    async def fake_is_ticker_in_holdings(ticker):
        return False

    async def fake_get_current_slots_count():
        return 0

    async def fake_check_sector_diversity(sector):
        return True

    async def fake_buy_stock(*args, **kwargs):
        raise AssertionError("buy_stock should not be called for non-entry decisions")

    async def fake_save_watchlist_item(**kwargs):
        watchlist_calls.append(kwargs)
        return True

    agent._analyze_report_core = fake_core
    agent._refresh_buy_boundary = AsyncMock(return_value=70000)
    agent.update_holdings = fake_update_holdings
    agent._is_ticker_in_holdings = fake_is_ticker_in_holdings
    agent._get_current_slots_count = fake_get_current_slots_count
    agent._check_sector_diversity = fake_check_sector_diversity
    agent._buy_stock_with_position = fake_buy_stock
    agent._save_watchlist_item = fake_save_watchlist_item

    buy_count, sell_count = await StockTrackingAgent.process_reports(agent, ["report-a.pdf"])

    assert (buy_count, sell_count) == (0, 0)
    assert len(watchlist_calls) == 1
    assert watchlist_calls[0]["ticker"] == "005930"
    assert watchlist_calls[0]["decision"] == "Skip"


@pytest.mark.asyncio
async def test_update_holdings_gate_false_preserves_legacy_broker_publish_order(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("POSITION_PENDING_KR_ENABLED", "false")
    events = []
    db_path = tmp_path / "stock_tracking.sqlite"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(TABLE_STOCK_HOLDINGS)
    conn.execute(
        """INSERT INTO stock_holdings
           (account_key, account_name, ticker, company_name, buy_price, buy_date,
            current_price, scenario)
           VALUES ('ACC1', 'primary', '005930', 'Samsung', 70000,
                   '2026-07-01 09:00:00', 71000, '{}')"""
    )
    conn.commit()

    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.db_path = str(db_path)
    agent.conn = conn
    agent.cursor = conn.cursor()
    agent.active_account = {"name": "primary", "account_key": "ACC1"}
    agent.message_queue = []
    agent._msg_types = []
    agent._get_live_regime_safe = lambda: None

    async def current_price(_ticker):
        return 72000

    async def sell_decision(_stock):
        return True, "Take profit"

    async def legacy_close_and_message(_stock, _reason, exit_kind=None, deferred_journals=None):
        events.append("legacy/message")
        return True

    def link_exit(**_kwargs):
        events.append("exit-link")
        return True

    class OrderedTradingContext(_FakeAsyncTradingContext):
        async def async_sell_stock(self, stock_code, limit_price=None, quantity=None):
            events.append("broker")
            return {"success": True, "message": "sold"}

    agent._get_current_stock_price = current_price
    agent._analyze_sell_decision = sell_decision
    agent.sell_stock = legacy_close_and_message
    agent._link_position_exit_intent = link_exit
    monkeypatch.setattr(domestic_trading, "AsyncTradingContext", OrderedTradingContext)

    redis_module = types.ModuleType("messaging.redis_signal_publisher")
    gcp_module = types.ModuleType("messaging.gcp_pubsub_signal_publisher")

    async def publish_redis(**_kwargs):
        events.append("redis")

    async def publish_gcp(**_kwargs):
        events.append("gcp")

    redis_module.publish_sell_signal = publish_redis
    gcp_module.publish_sell_signal = publish_gcp
    monkeypatch.setitem(sys.modules, "messaging.redis_signal_publisher", redis_module)
    monkeypatch.setitem(sys.modules, "messaging.gcp_pubsub_signal_publisher", gcp_module)

    sold = await StockTrackingAgent.update_holdings(agent)

    assert [stock["ticker"] for stock in sold] == ["005930"]
    assert events == [
        "legacy/message",
        "broker",
        "exit-link",
        "redis",
        "gcp",
    ]
    conn.close()


@pytest.mark.parametrize("case", ["filled", "refused", "broker_error", "journal_hangs"])
@pytest.mark.asyncio
async def test_batch_sell_orders_do_not_wait_for_journals(monkeypatch, tmp_path, case):
    monkeypatch.setenv("POSITION_PENDING_KR_ENABLED", "false")
    calls = []
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.db_path = str(tmp_path / "batch.sqlite")
    agent.conn = sqlite3.connect(agent.db_path)
    agent.conn.row_factory = sqlite3.Row
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(TABLE_STOCK_HOLDINGS)
    agent.cursor.executemany(
        """INSERT INTO stock_holdings
           (account_key, account_name, ticker, company_name, buy_price, buy_date, current_price, scenario)
           VALUES ('ACC1', 'primary', ?, ?, 100, '2026-07-01 09:00:00', 100, '{}')""",
        [("AAA", "AAA"), ("BBB", "BBB")],
    )
    agent.conn.commit()
    agent.active_account = {"name": "primary", "account_key": "ACC1"}
    agent.message_queue, agent._msg_types = [], []
    agent._get_live_regime_safe = lambda: None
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

    class Broker(_FakeAsyncTradingContext):
        async def async_sell_stock(self, stock_code, limit_price=None, quantity=None):
            calls.append(f"order:{stock_code}")
            if case == "broker_error":
                raise RuntimeError("connection lost")
            return {"success": case != "refused", "message": case}

    agent._get_current_stock_price = current_price
    agent._analyze_sell_decision = sell_decision
    agent.sell_stock = sell_stock
    published = []
    _install_signal_modules(monkeypatch, published, [])
    monkeypatch.setattr(domestic_trading, "AsyncTradingContext", Broker)

    run = StockTrackingAgent.update_holdings(agent)
    if case == "journal_hangs":
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(run, timeout=2)
        assert calls == ["ledger:AAA", "order:AAA", "ledger:BBB", "order:BBB", "journal:AAA"]
    elif case == "broker_error":  # an unknown outcome ends the KR pass; its journal is still written
        assert await run == []
        assert calls == ["ledger:AAA", "order:AAA", "journal:AAA"]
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


@pytest.mark.asyncio
async def test_update_holdings_masks_sold_account_payload(monkeypatch, tmp_path):
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent.db_path = str(tmp_path / "stock_tracking.sqlite")
    agent.conn = sqlite3.connect(":memory:")
    agent.conn.row_factory = sqlite3.Row
    agent.cursor = agent.conn.cursor()
    agent.cursor.execute(
        """
        CREATE TABLE stock_holdings (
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
        INSERT INTO stock_holdings
        (ticker, company_name, buy_price, buy_date, current_price, scenario, target_price,
         stop_loss, last_updated, trigger_type, trigger_mode, account_key, account_name, sector)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "005930",
            "Samsung Electronics",
            70000,
            "2026-03-01 09:00:00",
            71000,
            "{}",
            None,
            None,
            "2026-03-01 09:00:00",
            "AI Analysis",
            "morning",
            "vps:12345678:01",
            "kr-primary",
            "Technology",
        ),
    )
    agent.conn.commit()
    agent.active_account = {"name": "kr-primary", "account_key": "vps:12345678:01"}
    agent.message_queue = []
    agent._msg_types = []

    async def fake_get_current_stock_price(ticker):
        return 72000

    async def fake_analyze_sell_decision(stock):
        return True, "Take profit"

    async def fake_sell_stock(stock, reason, exit_kind=None, deferred_journals=None):
        return True

    agent._get_current_stock_price = fake_get_current_stock_price
    agent._analyze_sell_decision = fake_analyze_sell_decision
    agent.sell_stock = fake_sell_stock

    redis_calls = []
    gcp_calls = []
    monkeypatch.setattr(domestic_trading, "AsyncTradingContext", _FakeAsyncTradingContext)
    _install_signal_modules(monkeypatch, redis_calls, gcp_calls)

    sold = await StockTrackingAgent.update_holdings(agent)

    assert len(sold) == 1
    assert sold[0]["account_label"] == "kr-primary (vps:12****78:01)"
    assert "account_key" not in sold[0]


def test_safe_account_log_label_masks_account_key():
    label = StockTrackingAgent._safe_account_log_label(
        {"name": "kr-primary", "account_key": "vps:12345678:01"}
    )

    assert label == "kr-primary (vps:12****78:01)"
