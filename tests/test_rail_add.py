"""US bull add rail (prism_core/rail_add.py): trigger, next-session execution and safety, no network/orders."""
import asyncio
import json
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from prism_core import add_plan as P
from prism_core import rail_add as R

NY = ZoneInfo("America/New_York")
TABLES = {"US": ("us_stock_holdings", "us_trading_history"), "KR": ("stock_holdings", "trading_history")}


class _FakeTrading:
    calls = []  # noqa: RUF012 - shared fake order log

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute_buy(self, **kwargs):
        _FakeTrading.calls.append(kwargs)
        return {"success": True, "status": "submitted"}


def _setup(tmp_path, monkeypatch, market="US", block_extra=None):
    from observability import b3_ae_capture as capture
    from observability import events
    from prism_core import execution_service
    from prism_core import micro_split_live as live
    from prism_core.b3_ae_shadow import B3AeShadowStore
    from prism_core.b3_ae_worker import B3AeWorker

    monkeypatch.setattr(P, "USE_EXCHANGE_CALENDAR", False)
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    for name in ("MICRO_SPLIT_LIVE_ADDS_ENABLED", "MICRO_SPLIT_LIVE_MARKETS", "BULL_MONEY_SLOT_MARKETS", R.SWITCH):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("B3_AE_SHADOW_DB", str(tmp_path / "b3.sqlite"))
    emitted = []
    monkeypatch.setattr(events, "emit_event", lambda name, **kw: emitted.append((name, kw)))
    monkeypatch.setattr(execution_service.ExecutionService, "us", _FakeTrading, raising=False)
    monkeypatch.setattr(execution_service.ExecutionService, "domestic", _FakeTrading, raising=False)
    _FakeTrading.calls.clear()

    entered = datetime(2026, 10, 2, 10, 0, tzinfo=NY)  # Friday; first rail session is Monday 10/5
    bars, day = [], date(2026, 9, 1)
    while day < entered.date():
        if day.weekday() < 5:
            bars.append({"date": day.isoformat(), "open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0,
                         "volume": 1000.0})
        day += timedelta(days=1)
    agent = SimpleNamespace(_decision_input_bars={"AAPL": {"market": market, "bars": bars,
                                                           "captured_at": entered.isoformat()}})
    plan = capture.build_plan(agent, market=market, ticker="AAPL", entry_price=100, stop_loss=93,
                              decision_ref="report:x.pdf", entered_at=entered.isoformat())
    capture.capture_entry(agent, market=market, ticker="AAPL", account_key="acc", position_id=f"legacy:{market}:7",
                          entry_price=100, stop_loss=93, decision_ref="report:x.pdf", plan=plan, mode="LIVE")
    block = live.entry_record(plan=plan, unit_amount=10_000, market=market, entered_at=plan["created_at"])
    block["allocation"] = block["legs"][0]["allocation"] = "0.40"
    block.update(block_extra or {})
    holdings, history = TABLES[market]
    db = tmp_path / "holdings.sqlite"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute(f"CREATE TABLE {holdings} (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                 "account_key TEXT, scenario TEXT, buy_price REAL, stop_loss REAL)")
    conn.execute(f"CREATE TABLE {history} (ticker TEXT, account_key TEXT, buy_date TEXT, sell_date TEXT, "
                 "sell_price REAL, exit_kind TEXT)")
    conn.execute(f"INSERT INTO {holdings} VALUES (7, 'AAPL', 'Apple', 'acc', ?, 100, 93)",
                 (json.dumps({"stop_loss": 93, "micro_split": block}),))
    conn.commit()
    executor = SimpleNamespace(conn=conn, cursor=conn.cursor(), db_path=str(db), message_queue=[], _msg_types=[],
                               account_configs=[{"account_key": "acc", "name": "primary"}],
                               _set_active_account=lambda account: None)
    store = B3AeShadowStore(tmp_path / "b3.sqlite")
    calls = []

    def live_add(campaign, decision, at):
        calls.append(decision)
        if not live.plan_adds_enabled(market):
            return {"status": "ADDS_PAUSED"}
        return asyncio.run(live.execute_add(executor, market=market, campaign=campaign, decision=decision, now=at))

    env = SimpleNamespace(session=None, price=100.0, regimes={}, calls=calls, conn=conn, executor=executor,
                          emitted=emitted, store=store, holdings=holdings)
    providers = {"session_open": lambda moment: False, "intraday": None, "market": dict,
                 "quote": lambda plan, position_id, now: {"price": env.price},
                 "close_ready": lambda moment: env.session,
                 "add_inputs": lambda *a, **k: dict(status="MISSING", reason="NO_DATA"), "live_add": live_add,
                 "previous_regime": lambda session: env.regimes.get(session)}
    env.worker = B3AeWorker(market, store=store, holdings_db=db, providers=providers,
                            clock=lambda: datetime(2026, 10, 2, 15, 50, tzinfo=NY).isoformat())
    return env


def _run(env, session, price, regime=None):
    """One close-window tick of ``session`` with ``regime`` as the previous session's label."""
    env.session, env.price = session, price
    if regime is not None:
        env.regimes[R.previous_session("US", date.fromisoformat(session)).isoformat()] = regime
    return [r for r in env.worker.once()["rows"] if r.get("kind") == "rail_add"]


def _block(env):
    return json.loads(env.conn.execute(f"SELECT scenario FROM {env.holdings}").fetchone()[0])["micro_split"]


def test_trigger_next_session_execution_and_growing_levels(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch)
    assert _run(env, "2026-10-02", 106, "strong_bull")[0]["reason"] == "ENTRY_SESSION"  # no trigger on the buy day
    rows = _run(env, "2026-10-05", 105, "strong_bull")  # close >= first x 1.05 after a bull session
    assert rows[0]["status"] == "TRIGGERED" and rows[0]["step"] == 1 and env.calls == []
    assert _run(env, "2026-10-05", 105) == []  # once per row and session
    # Next session: bought at its close price whatever the regime; no new trigger without a bull prior session.
    rows = _run(env, "2026-10-06", 106, "sideways")
    assert rows[0]["execution"]["status"] == "EXECUTED" and rows[0]["reason"] == "PREVIOUS_SESSION_NOT_BULL"
    order = _FakeTrading.calls[-1]
    assert order["limit_price"] == 106 and order["buy_amount"] == 2500  # min(0.25, 0.40, 0.60) x $10,000
    leg = _block(env)["legs"][-1]
    assert _block(env)["allocation"] == "0.65" and leg["rail"] == R.RAIL and leg["rail_step"] == 1
    assert leg["bar_end"] == "rail-add:2026-10-05:1" and leg["source"] == "rail_add" and "plan_hash" not in leg
    assert leg["execute_session"] == "2026-10-06" and "session" not in leg  # AI one-add-per-session ignores it
    assert "상승 단계 추가 매수 1단계" in env.executor.message_queue[-1]
    executed = [kw for name, kw in env.emitted if name == "micro_split.add_executed"][-1]["attributes"]
    assert executed["rail"] == R.RAIL and executed["rail_step"] == 1
    # The second step needs +10 %.
    assert _run(env, "2026-10-07", 109.9, "moderate_bull")[0]["reason"] == "BELOW_LEVEL"
    assert _run(env, "2026-10-08", 110, "moderate_bull")[0]["status"] == "TRIGGERED"
    _run(env, "2026-10-09", 111, "sideways")
    assert _block(env)["allocation"] == "0.90"  # min(0.25, previous rail step 0.25, room 0.35)
    assert _run(env, "2026-10-12", 115, "strong_bull")[0]["step"] == 3
    _run(env, "2026-10-13", 116, "sideways")
    assert _block(env)["allocation"] == "1.00"  # the room caps the step at one slot
    assert _run(env, "2026-10-14", 120, "strong_bull")[0]["step"] == 4
    rows = _run(env, "2026-10-15", 121, "sideways")
    assert rows[0]["execution"] == {"status": "DROPPED", "reason": "BELOW_MIN_STEP"}
    assert len(_FakeTrading.calls) == 3


def test_no_trigger_without_a_bull_or_with_an_unknown_previous_session(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch)
    rows = _run(env, "2026-10-05", 108)
    assert rows[0]["reason"] == "REGIME_UNKNOWN"
    assert _run(env, "2026-10-05", 108)[0]["reason"] == "REGIME_UNKNOWN"  # retried inside the window
    assert _run(env, "2026-10-06", 108, "sideways")[0]["reason"] == "PREVIOUS_SESSION_NOT_BULL"
    assert env.calls == [] and env.store.snapshot(env.worker.store.active("US")[0]["campaign_id"]).get(
        "rail_triggers") is None


def test_pending_step_is_dropped_when_the_row_is_sold(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch)
    assert _run(env, "2026-10-05", 105, "strong_bull")[0]["status"] == "TRIGGERED"
    env.conn.execute(f"DELETE FROM {env.holdings}")
    env.conn.commit()
    assert _run(env, "2026-10-06", 106) == [] and env.calls == [] and _FakeTrading.calls == []


def test_sell_day_drops_the_pending_step(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch)
    _run(env, "2026-10-05", 105, "strong_bull")
    env.conn.execute("CREATE TABLE loop_b_position_state (ticker TEXT, market TEXT, last_breach_date TEXT)")
    env.conn.execute("INSERT INTO loop_b_position_state VALUES ('AAPL', 'US', '2026-10-06')")
    env.conn.commit()
    rows = _run(env, "2026-10-06", 106, "sideways")
    assert rows[0]["execution"] == {"status": "DROPPED", "reason": "TREND_BREACH"} and env.calls == []


def test_pyramid_rows_switch_off_and_kr_are_untouched(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, block_extra={"pyramid_row": {"entry_no": 2}})
    assert _run(env, "2026-10-05", 110, "strong_bull")[0]["reason"] == "NOT_ELIGIBLE"
    env = _setup(tmp_path / "off", monkeypatch)
    monkeypatch.setenv(R.SWITCH, "")
    assert _run(env, "2026-10-05", 110, "strong_bull") == []
    monkeypatch.delenv(R.SWITCH)
    assert R.markets() == {"US"} and not R.enabled("KR")
    env = _setup(tmp_path / "kr", monkeypatch, market="KR")
    assert _run(env, "2026-10-05", 110, "strong_bull") == []


def test_execute_add_keeps_the_plan_hash_rule_for_ai_adds(tmp_path, monkeypatch):
    from prism_core import micro_split_live as live
    env = _setup(tmp_path, monkeypatch)
    campaign = env.worker.store.active("US")[0]
    decision = dict(target_allocation="0.65", price=106, bar_end="x", add_plan={"scenario_id": "breakout_1"})
    assert asyncio.run(live.execute_add(env.executor, market="US", campaign=campaign, decision=decision,
                                        now="2026-10-06T19:50:00+00:00")) == {"status": "NOT_A_PLAN_ADD"}
    decision["add_plan"] = dict(decision["add_plan"], plan_hash="stale", session="2026-10-06")
    assert asyncio.run(live.execute_add(env.executor, market="US", campaign=campaign, decision=decision,
                                        now="2026-10-06T19:50:00+00:00")) == {"status": "PLAN_CHANGED"}
    monkeypatch.setenv(R.SWITCH, "")
    decision["add_plan"] = {"rail": R.RAIL, "rail_step": 1}
    assert asyncio.run(live.execute_add(env.executor, market="US", campaign=campaign, decision=decision,
                                        now="2026-10-06T19:50:00+00:00")) == {"status": "RAIL_OFF"}
    assert _FakeTrading.calls == []


def test_step_size_and_trigger_level():
    block = {"allocation": "0.5833", "legs": [{"allocation": "0.5833", "price": "100"}]}
    assert R.target(block) == Decimal("0.80")  # 0.5833 + 0.25 floored to the 5%p grid
    block = {"allocation": "0.70", "legs": [{"allocation": "0.40"}, {"allocation": "0.10", "rail": R.RAIL},
                                            {"allocation": "0.20"}]}
    assert R.target(block) == Decimal("0.80")  # the previous rail step bounds the next, not an AI leg
    assert R.target({"allocation": "1", "legs": [{"allocation": "1"}]}) is None
    assert R.level(100, 0) == Decimal("105.00") and R.level(100, 2) == Decimal("115.00")


@pytest.mark.parametrize("day, previous", [("2026-10-05", "2026-10-02"), ("2026-10-06", "2026-10-05")])
def test_previous_session(monkeypatch, day, previous):
    monkeypatch.setattr(P, "USE_EXCHANGE_CALENDAR", False)
    assert R.previous_session("US", date.fromisoformat(day)).isoformat() == previous


def test_the_weight_cap_pass_runs_once_per_session_only_when_switched_on(tmp_path, monkeypatch):
    from prism_core import weight_cap

    env = _setup(tmp_path, monkeypatch)
    passes, answer = [], {"status": "WAIT", "reason": "QUOTE_STALE_OR_FUTURE"}

    def cap(session, now):
        passes.append(session)
        return dict(answer)

    env.worker.providers["weight_cap"] = cap
    env.session = "2026-10-05"
    monkeypatch.delenv(weight_cap.SWITCH, raising=False)
    assert "weight_cap" not in env.worker.once() and passes == []      # off by default
    monkeypatch.setenv(weight_cap.SWITCH, "US")
    assert env.worker.once()["weight_cap"]["status"] == "WAIT"
    answer.update(status="DONE", orders=1)
    done = env.worker.once()                                            # a waiting pass is retried on the next tick
    assert done["weight_cap"]["status"] == "DONE" and done["orders_submitted"] == 1
    assert "weight_cap" not in env.worker.once() and passes == ["2026-10-05"] * 2      # once it is done, no more
    env.session = None
    assert "weight_cap" not in env.worker.once()                        # outside the close window
