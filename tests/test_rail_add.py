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


# ---------------------------------------------------------------- late add (LATE_*): above one slot, its own stop

def _late_env(tmp_path, monkeypatch, allocation="1.00", others=0):
    """The rail env with the late add on and the rail off: a row at ``allocation`` of a slot bought at 100,
    next to ``others`` full legacy rows of the same account."""
    from prism_core import micro_split_live as live
    from prism_core import partial_sale
    from tools import run_micro_split_add as tool

    env = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv(R.SWITCH, "")
    monkeypatch.setenv(R.LATE_SWITCH, "US")
    scenario = json.loads(env.conn.execute(f"SELECT scenario FROM {env.holdings}").fetchone()[0])
    scenario["micro_split"]["allocation"] = scenario["micro_split"]["legs"][0]["allocation"] = allocation
    env.conn.execute(f"UPDATE {env.holdings} SET scenario=?", (json.dumps(scenario),))
    for n in range(others):
        env.conn.execute(f"INSERT INTO {env.holdings} VALUES (?, ?, 'Other', 'acc', '{{}}', 50, 45)", (100 + n, f"O{n}"))
    env.conn.commit()
    env.adds, env.trims = [], []

    async def publish_add(**kwargs):
        env.adds.append(kwargs["fields"])

    async def publish_trim(**kwargs):
        env.trims.append(kwargs["fields"])

    async def execute_sell(self, ticker, **kwargs):
        _FakeTrading.calls.append(dict(kwargs, sell=ticker))
        return {"success": True, "status": "submitted", "quantity": kwargs["quantity"]}

    monkeypatch.setattr(live, "publish_add_signal", publish_add)
    monkeypatch.setattr(partial_sale, "publish_signal", publish_trim)
    monkeypatch.setattr(_FakeTrading, "is_market_open", lambda self: True, raising=False)
    monkeypatch.setattr(_FakeTrading, "execute_sell", execute_sell, raising=False)
    env.worker.providers["late_stop"] = lambda campaign, session, price, at: asyncio.run(
        tool.late_stop(env.executor, "US", dict(campaign=campaign, session=session, price=price, now=at)))
    return env


def _late(env, session, price, regime=None):
    """One close-window tick of ``session`` (the clock is in it), late-add rows only."""
    env.worker.clock = lambda: datetime.fromisoformat(f"{session}T15:50").replace(tzinfo=NY).isoformat()
    env.session, env.price = session, price
    if regime is not None:
        env.regimes[R.previous_session("US", date.fromisoformat(session)).isoformat()] = regime
    return [r for r in env.worker.once()["rows"] if r.get("kind") == "late_add"]


def test_late_add_buys_above_the_slot_once_and_its_stop_sells_that_leg_alone(tmp_path, monkeypatch):
    from prism_core import micro_split_live as live
    from prism_core.loop_row_split import row_ledger_quantity
    from prism_core.slot_weight import slot_fraction

    env = _late_env(tmp_path, monkeypatch)
    assert _late(env, "2026-10-02", 121, "strong_bull")[0]["reason"] == "ENTRY_SESSION"
    assert _late(env, "2026-10-05", 119.9, "strong_bull")[0]["reason"] == "BELOW_LEVEL"   # first fill x 1.20
    # Above the level after a session that was not bull: it keeps waiting for the first bull one.
    assert _late(env, "2026-10-06", 122, "sideways")[0]["reason"] == "PREVIOUS_SESSION_NOT_BULL"
    assert _late(env, "2026-10-07", 125, "parabolic")[0]["status"] == "TRIGGERED" and env.calls == []
    assert _late(env, "2026-10-07", 125) == []  # once per row and session
    # Next session: bought at its close price whatever the regime.
    rows = _late(env, "2026-10-08", 126, "sideways")
    assert rows[0]["status"] == "EXECUTED"
    order = _FakeTrading.calls[-1]
    assert order["limit_price"] == 126 and order["buy_amount"] == 3000  # 0.30 of a $10,000 slot, not a fill to target
    block = _block(env)
    leg = block["legs"][-1]
    assert block["allocation"] == "1.00" and (leg["allocation"], leg["extra_allocation"]) == ("0", "0.30")
    assert leg["rail"] == R.LATE and leg["bar_end"] == "late-add:2026-10-07" and leg["source"] == "late_add"
    assert leg["execute_session"] == "2026-10-08" and "session" not in leg and "rail_step" not in leg
    stored = {"micro_split": block}
    assert slot_fraction(stored) == pytest.approx(1.3) and row_ledger_quantity(stored) == 100 + 23  # 3000 // 126
    assert live.display(stored) == "비중 130% (100%→130%)" and live.leader_extra_shares(block) == 23
    assert P.previous_step(block["legs"]) == Decimal("1.00") and R.target(block) is None  # not a step of the plans
    text = env.executor.message_queue[-1]
    assert "비중: 100% → 130%" in text and "1슬롯을 넘는 몫" in text and "이 몫만 매도" in text
    (add,) = env.adds
    assert (add["allocation_before"], add["allocation_after"], add["delta_fraction"]) == (1.0, 1.3, 0.3)
    assert (add["ticker_allocation_before"], add["ticker_allocation_after"]) == (1.0, 1.3)
    assert add["above_slot"] is True and add["signal_id"] == leg["decision_id"]
    executed = [kw for name, kw in env.emitted if name == "micro_split.add_executed"][-1]["attributes"]
    assert executed["rail"] == R.LATE and executed["above_slot"] == pytest.approx(0.3)
    # Its own stop: never judged on the fill session, then a close at or below the fill x 0.95.
    env.worker._late_done.clear()
    assert _late(env, "2026-10-08", 100)[0]["reason"] == "ABOVE_STOP"
    assert _late(env, "2026-10-09", 119.8)[0]["reason"] == "ABOVE_STOP"                   # 126 x 0.95 = 119.7
    assert _late(env, "2026-10-12", 119.7)[0]["status"] == "STOP_SIGNALLED" and len(_FakeTrading.calls) == 1
    # Sold in the next session's close phase whatever the price did since: the leg's 23 shares, the row stays.
    rows = _late(env, "2026-10-13", 131, "strong_bull")
    assert rows[0]["status"] == "STOP_SOLD"
    sale = _FakeTrading.calls[-1]
    assert sale["sell"] == "AAPL" and sale["quantity"] == 23
    block = _block(env)
    assert block["sold"][0]["reason"] == R.LATE_STOP_REASON and block["sold"][0]["shares"] == 23
    assert row_ledger_quantity({"micro_split": block}) == 100 and block["allocation"] == "1.00"
    assert "늦게 더 실은 몫" in env.executor.message_queue[-1]
    (trim,) = env.trims
    assert trim["sell_fraction"] == pytest.approx(23 / 123, abs=1e-4) and trim["reason"] == R.LATE_STOP_REASON
    assert trim["add_signal_id"] == add["signal_id"]  # a subscriber sells only what that ADD bought
    # One late add per row: nothing more, however far it runs.
    assert _late(env, "2026-10-14", 160, "strong_bull")[0]["reason"] == "LATE_LEG_CLOSED"
    assert len(_FakeTrading.calls) == 2 and len(env.calls) == 1


def test_late_add_is_sized_inside_the_row_and_account_limits(tmp_path, monkeypatch):
    from prism_core.slot_weight import slot_fraction

    env = _late_env(tmp_path, monkeypatch, allocation="0.85", others=9)  # 9.85 slots in use
    _late(env, "2026-10-05", 120, "moderate_bull")
    assert _late(env, "2026-10-06", 121)[0]["status"] == "EXECUTED"
    assert _FakeTrading.calls[-1]["buy_amount"] == 1500 and slot_fraction({"micro_split": _block(env)}) == pytest.approx(1.0)
    full = _late_env(tmp_path / "full", monkeypatch, others=9)           # the account is full
    _late(full, "2026-10-05", 120, "moderate_bull")
    rows = _late(full, "2026-10-06", 121)
    assert rows[0]["status"] == "LATE_NO_STEP" and R.late_leg(_block(full)) is None and _FakeTrading.calls == []
    assert _late(full, "2026-10-07", 150, "strong_bull")[0]["reason"] == "TRIGGER_USED"   # no second trigger


def test_late_add_expires_drops_and_stays_off(tmp_path, monkeypatch):
    from prism_core import micro_split_live as live

    env = _late_env(tmp_path, monkeypatch)
    _late(env, "2026-10-05", 120, "strong_bull")
    assert _late(env, "2026-10-07", 121)[0]["reason"] == "TRIGGER_USED" and env.calls == []  # its session passed
    env = _late_env(tmp_path / "sell", monkeypatch)
    _late(env, "2026-10-05", 120, "strong_bull")
    env.conn.execute("CREATE TABLE loop_b_position_state (ticker TEXT, market TEXT, last_breach_date TEXT)")
    env.conn.execute("INSERT INTO loop_b_position_state VALUES ('AAPL', 'US', '2026-10-06')")
    env.conn.commit()
    rows = _late(env, "2026-10-06", 121)
    assert rows[0]["execution"] == {"status": "DROPPED", "reason": "TREND_BREACH"} and env.calls == []
    env = _late_env(tmp_path / "pyramid", monkeypatch)
    scenario = json.loads(env.conn.execute(f"SELECT scenario FROM {env.holdings}").fetchone()[0])
    scenario["micro_split"]["pyramid_row"] = {"entry_no": 2}
    env.conn.execute(f"UPDATE {env.holdings} SET scenario=?", (json.dumps(scenario),))
    env.conn.commit()
    assert _late(env, "2026-10-05", 130, "strong_bull")[0]["reason"] == "NOT_ELIGIBLE"
    env = _late_env(tmp_path / "off", monkeypatch)
    monkeypatch.delenv(R.LATE_SWITCH)                                    # off by default
    assert _late(env, "2026-10-05", 130, "strong_bull") == []
    campaign = env.worker.store.active("US")[0]
    decision = dict(price=130, bar_end=R.late_key("2026-10-05"), add_plan={"rail": R.LATE})
    assert asyncio.run(live.execute_add(env.executor, market="US", campaign=campaign, decision=decision,
                                        now="2026-10-06T19:50:00+00:00")) == {"status": "LATE_OFF"}
    assert _FakeTrading.calls == [] and R.late_leg(_block(env)) is None


def test_late_leg_stop_survives_the_switch_and_a_failed_sale(tmp_path, monkeypatch):
    env = _late_env(tmp_path, monkeypatch)
    _late(env, "2026-10-05", 120, "strong_bull")
    _late(env, "2026-10-06", 120)
    monkeypatch.setenv(R.LATE_SWITCH, "")                                # turned off after the leg was bought
    assert _late(env, "2026-10-07", 114)[0]["status"] == "STOP_SIGNALLED"
    sale = env.worker.providers["late_stop"]
    env.worker.providers["late_stop"] = lambda *a: {"status": "ERROR", "error": "boom"}
    assert _late(env, "2026-10-08", 113)[0]["reason"] == "STOP_NOT_EXECUTED"
    assert _late(env, "2026-10-08", 113)[0]["reason"] == "STOP_PENDING"  # one attempt per session
    env.worker.providers["late_stop"] = sale
    assert _late(env, "2026-10-09", 113)[0]["status"] == "STOP_SOLD"     # the stop never expires
    assert _FakeTrading.calls[-1]["quantity"] == 25                      # 3000 // 120


def test_a_held_late_leg_counts_in_the_room_of_the_other_adds(tmp_path, monkeypatch):
    from prism_core import micro_split_live as live

    env = _late_env(tmp_path, monkeypatch, allocation="0.50")
    _late(env, "2026-10-05", 120, "strong_bull")
    _late(env, "2026-10-06", 121)                                        # the row holds 0.50 + 0.30
    block = _block(env)
    assert R.late_above(block) == Decimal("0.30") and R.slot_ceiling(block) == Decimal("0.70")
    assert R.target(block) == Decimal("0.70")                            # min(0.25, 0.80, room 0.20)
    campaign = env.worker.store.active("US")[0]
    plan = {"plan_hash": "h", "status": "ACTIVE", "valid_for": "2026-10-07", "scenarios": []}
    scenario = json.loads(env.conn.execute(f"SELECT scenario FROM {env.holdings}").fetchone()[0])
    scenario["micro_split"]["add_plan"] = plan
    env.conn.execute(f"UPDATE {env.holdings} SET scenario=?", (json.dumps(scenario),))
    env.conn.commit()
    decision = dict(target_allocation="0.90", price=122, bar_end="add-plan:2026-10-07:b1",
                    add_plan={"scenario_id": "b1", "plan_hash": "h", "session": "2026-10-07"})
    result = asyncio.run(live.execute_add(env.executor, market="US", campaign=campaign, decision=decision,
                                          now="2026-10-07T19:50:00+00:00"))
    assert result["status"] == "EXECUTED" and _block(env)["allocation"] == "0.70"   # clipped from 0.90
    decision["bar_end"] = "add-plan:2026-10-07:b2"
    assert asyncio.run(live.execute_add(env.executor, market="US", campaign=campaign, decision=decision,
                                        now="2026-10-07T19:55:00+00:00")) == {"status": "LATE_LEG_ROOM"}
    assert R.target(_block(env)) is None
    sold = dict(_block(env), sold=[{"reason": R.LATE_STOP_REASON, "allocation": "0.2", "entry_price": "105",
                                    "price": "114", "shares": 20}])
    assert R.late_above(sold) == 0 and R.slot_ceiling(sold) == 1         # the room returns once the leg is sold


def test_late_leg_fraction_follows_what_the_row_still_holds():
    block = {"unit_amount": "10000", "market": "US", "allocation": "1.00", "legs": [
        {"kind": "INITIAL", "allocation": "1.00", "price": "100", "at": "2026-10-02T14:00:00+00:00"},
        {"kind": "ADD", "allocation": "0", "extra_allocation": "0.30", "price": "126", "rail": R.LATE,
         "at": "2026-10-08T19:50:00+00:00"}]}
    assert int(123 * R.late_leg_fraction(block)) == 23
    block["sold"] = [{"reason": "WEIGHT_CAP_TRIM", "allocation": "0.13", "entry_price": "105", "price": "200",
                      "shares": 12}]                                     # trimmed since: the leg's share of the rest
    assert int(111 * R.late_leg_fraction(block)) == 20
    block["sold"].append({"reason": R.LATE_STOP_REASON, "allocation": "0.2", "entry_price": "105", "price": "119",
                          "shares": 20})
    assert R.late_leg_fraction(block) is None                            # sold once
    del block["sold"]
    block["legs"][1]["order_cash"] = "0"                                 # the leg's order bought nothing
    assert R.late_leg_fraction(block) is None
    assert R.late_leg_fraction({"legs": block["legs"][:1]}) is None
