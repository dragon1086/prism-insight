"""B3 micro-split LIVE (KR/US): fractional entry, in-slot adds, allocation display."""
import asyncio
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from prism_core import micro_split_live as live
from prism_core.slot_weight import slot_fraction, weighted_profit_rate
from tracking.helpers import _stored_pyramid_ownership, evaluate_pyramid_add_gate

SEOUL = ZoneInfo("Asia/Seoul")
ENTERED = datetime(2026, 10, 2, 9, 35, tzinfo=SEOUL)


def _agent(market="KR", ticker="005930"):
    bars, day = [], date(2026, 9, 1)
    while day < date(2026, 10, 2):
        if day.weekday() < 5:
            bars.append(dict(date=day.isoformat(), open=9900.0, high=10100.0, low=9800.0, close=10000.0,
                             volume=1000.0))
        day += timedelta(days=1)
    captured = (ENTERED - timedelta(minutes=10)).astimezone(timezone.utc).isoformat()
    return SimpleNamespace(_decision_input_bars={ticker: dict(market=market, bars=bars, captured_at=captured)})


class _FrozenDateTime(datetime):
    """``datetime.now`` pinned to ENTERED so fixture bars never go stale as the calendar moves."""

    @classmethod
    def now(cls, tz=None):
        return ENTERED.astimezone(tz) if tz else ENTERED.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _frozen_now(monkeypatch):
    import observability.b3_ae_capture as capture
    monkeypatch.setattr(capture, "datetime", _FrozenDateTime)


@pytest.fixture
def live_on(monkeypatch):
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ADDS_ENABLED", "true")
    monkeypatch.delenv("MICRO_SPLIT_LIVE_MARKETS", raising=False)


def _prepared(market="KR", unit=1_000_000):
    plan, cash, scenario = live.prepare_entry(
        _agent(market), market=market, ticker="005930", current_price=10000,
        scenario={"stop_loss": 9300, "sector": "IT"}, decision_ref="report:x.pdf",
        account={"buy_amount_krw": unit, "buy_amount_usd": unit})
    return plan, cash, scenario


def test_live_flag_defaults_off_and_filters_markets(monkeypatch):
    monkeypatch.delenv("MICRO_SPLIT_LIVE_ENABLED", raising=False)
    assert not live.live_enabled("KR")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_MARKETS", "US")
    assert live.live_enabled("us") and not live.live_enabled("KR")


def test_off_keeps_the_legacy_full_slot(monkeypatch):
    monkeypatch.delenv("MICRO_SPLIT_LIVE_ENABLED", raising=False)
    plan, cash, scenario = _prepared()
    assert (plan, cash) == (None, None) and "micro_split" not in scenario
    assert slot_fraction(scenario) == 1.0


def test_scaled_cash_rounds_down_per_currency():
    assert live.scaled_cash(1_000_000, "0.7777", "KR") == 777_700
    assert live.scaled_cash(1000, "0.33333", "US") == 333.33
    with pytest.raises(ValueError):
        live.scaled_cash(1, "0.3", "KR")


def test_prepare_entry_sizes_the_first_order_from_atr(live_on):
    plan, cash, scenario = _prepared()
    # ATR14 = 300 -> stop proxy 4.5% -> initial = 0.035 / 0.045
    assert plan["initial_nominal"] == "0.7777"
    assert cash == 777_700
    block = scenario["micro_split"]
    assert block["contract"] == live.CONTRACT and block["allocation"] == "0.7777"
    assert block["legs"][0]["kind"] == "INITIAL" and block["unit_amount"] == "1000000"
    assert slot_fraction(scenario) == pytest.approx(0.7777)
    assert weighted_profit_rate(-5.0, scenario) == pytest.approx(-3.8885)


def test_prepare_entry_falls_back_without_decision_bars(live_on):
    plan, cash, scenario = live.prepare_entry(
        SimpleNamespace(_decision_input_bars={}), market="KR", ticker="005930", current_price=10000,
        scenario={"stop_loss": 9300}, decision_ref="r", account={"buy_amount_krw": 1_000_000})
    assert (plan, cash) == (None, None) and "micro_split" not in scenario


def test_apply_add_weights_entry_caps_one_slot_and_one_add_per_bar(live_on):
    _, _, scenario = _prepared()
    updated, average = live.apply_add(scenario, delta="0.0223", price=10200, at="t", bar_end="b1")
    assert updated["micro_split"]["allocation"] == "0.8000"
    # allocation-weighted harmonic mean of 10000 x 0.7777 and 10200 x 0.0223
    expected = 0.8 / (0.7777 / 10000 + 0.0223 / 10200)
    assert average == pytest.approx(expected)
    assert scenario["micro_split"]["allocation"] == "0.7777"  # input untouched
    with pytest.raises(ValueError, match="bar already used"):
        live.apply_add(updated, delta="0.1", price=10400, at="t", bar_end="b1")
    with pytest.raises(ValueError, match="exceed one slot"):
        live.apply_add(updated, delta="0.3", price=10400, at="t", bar_end="b2")


def test_display_lines_show_allocation_and_slot_weighted_pnl(live_on):
    _, _, scenario = _prepared()
    added, _ = live.apply_add(scenario, delta="0.2223", price=10400, at="t", bar_end="b1")
    assert live.display(scenario) == "비중 78%"
    assert live.display(added) == "비중 100% (78%→100%)"
    assert live.allocation_line(json.dumps(scenario), profit_rate=-5.0, market="KR", indent="  ") == \
        "  비중 78% (1슬롯 기준) / 슬롯 기준 손익 -3.89%\n"
    assert live.allocation_line(scenario, profit_rate=-5.0, market="US").startswith("Allocation 78% of one slot")
    pilot = {"regime_entry_policy": {"position_fraction": 0.5}}
    assert live.allocation_line(pilot) == "비중 50% (1슬롯 기준)\n"
    assert live.allocation_line({"sector": "IT"}) == ""
    assert live.used_slots([json.dumps(scenario), "{}", pilot]) == pytest.approx(2.2777)
    assert live.entry_message_block(scenario, "KR")[0].startswith("🧩 분할 매수: 1슬롯의 78%로 시작")
    assert live.entry_message_block(scenario, "US")[0].startswith("🧩 분할 매수: 1슬롯의 78%로 시작")
    assert live.entry_message_block({"sector": "IT"}, "KR") == []


def test_legacy_pyramid_is_blocked_for_micro_split_rows(live_on):
    _, _, scenario = _prepared()
    assert _stored_pyramid_ownership(json.dumps(scenario)) == "MICRO_SPLIT"
    ok, reason = evaluate_pyramid_add_gate("strong_bull", 10000, 11000, 1, ownership="MICRO_SPLIT")
    assert not ok and reason == "LEGACY_PYRAMID_BLOCKED_MICRO_SPLIT"


class _FakeTrading:
    calls = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute_buy(self, **kwargs):
        _FakeTrading.calls.append(kwargs)
        return {"success": True, "status": "submitted"}


@pytest.mark.parametrize("market,table,unit,price", [("KR", "stock_holdings", 1_000_000, 10200),
                                                     ("US", "us_stock_holdings", 1000, 102.0)])
def test_execute_add_updates_row_orders_delta_and_reports(live_on, monkeypatch, tmp_path, market, table, unit,
                                                          price):
    from observability import events
    from prism_core import execution_service

    scenario = {"stop_loss": 93, "micro_split": live.entry_record(
        plan={"initial_nominal": "0.5", "policy_version": "v3", "plan_hash": "h", "entry_reference": price / 1.02},
        unit_amount=unit, market=market, entered_at="t0")}
    scenario["micro_split"]["add_plan"] = {"plan_hash": "ph", "status": "ACTIVE", "valid_for": "2026-10-05"}
    meta = {"plan_hash": "ph", "scenario_id": "breakout_1", "scenario_type": "breakout", "lens": ["oneil"],
            "session": "2026-10-05", "trigger_price": price, "rationale": "prior high reclaimed on volume"}
    conn = sqlite3.connect(tmp_path / "h.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                 "account_key TEXT, scenario TEXT, buy_price REAL, stop_loss REAL)")
    conn.execute(f"INSERT INTO {table} VALUES (7, 'ABC', 'Abc', 'acc', ?, ?, ?)",
                 (json.dumps(scenario), price / 1.02, price * 0.93))
    conn.commit()
    agent = SimpleNamespace(conn=conn, cursor=conn.cursor(), db_path=str(tmp_path / "h.sqlite"),
                            account_configs=[{"account_key": "acc", "name": "primary"}],
                            _set_active_account=lambda account: None, message_queue=[], _msg_types=[])
    emitted = []
    monkeypatch.setattr(events, "emit_event", lambda name, **kw: emitted.append((name, kw)))
    monkeypatch.setattr(execution_service.ExecutionService, "domestic", _FakeTrading, raising=False)
    monkeypatch.setattr(execution_service.ExecutionService, "us", _FakeTrading, raising=False)
    _FakeTrading.calls.clear()
    campaign = {"position_id": f"legacy:{market}:7", "account_key": "acc", "symbol": "ABC", "campaign_id": "c1"}

    # The fixed ladder (no add_plan meta) and a stale plan never order.
    for decision, status in (({"target_allocation": "0.8", "price": price, "bar_end": "b1"}, "NOT_A_PLAN_ADD"),
                             ({"target_allocation": "0.8", "price": price, "bar_end": "b1",
                               "add_plan": dict(meta, plan_hash="old")}, "PLAN_CHANGED")):
        assert asyncio.run(live.execute_add(agent, market=market, campaign=campaign, decision=decision,
                                            now="t1"))["status"] == status
    assert _FakeTrading.calls == [] and agent.message_queue == []

    # H-1121 money slots: an add that would push the account's invested weight past MAX_SLOTS never orders.
    add = {"target_allocation": "0.8", "price": price, "bar_end": "add-plan:2026-10-05:breakout_1", "add_plan": meta}
    monkeypatch.setenv("BULL_MONEY_SLOT_MARKETS", market)
    conn.executemany(f"INSERT INTO {table} VALUES (?, ?, 'Full', 'acc', '{{}}', 1, 1)",
                     [(100 + i, f"F{i}") for i in range(10)])   # ten legacy full-slot rows: 10.5 slots used
    conn.commit()
    assert asyncio.run(live.execute_add(agent, market=market, campaign=campaign, decision=add,
                                        now="t1"))["status"] == "MONEY_SLOT_CAP"
    assert _FakeTrading.calls == [] and agent.message_queue == []
    conn.execute(f"DELETE FROM {table} WHERE id >= 100")
    conn.commit()

    result = asyncio.run(live.execute_add(agent, market=market, campaign=campaign, decision=add, now="t1"))

    assert result["status"] == "EXECUTED" and result["allocation"] == pytest.approx(0.8)
    stored = conn.execute(f"SELECT scenario, buy_price FROM {table} WHERE id=7").fetchone()
    assert json.loads(stored["scenario"])["micro_split"]["allocation"] == "0.8"
    leg = json.loads(stored["scenario"])["micro_split"]["legs"][-1]
    assert (leg["scenario_id"], leg["plan_hash"], leg["session"], leg["source"]) == (
        "breakout_1", "ph", "2026-10-05", "add_plan")
    with pytest.raises(ValueError, match="bar already used"):  # one add per scenario and session
        asyncio.run(live.execute_add(agent, market=market, campaign=campaign, now="t2", decision={
            "target_allocation": "0.9", "price": price, "bar_end": "add-plan:2026-10-05:breakout_1",
            "add_plan": meta}))
    assert stored["buy_price"] == pytest.approx(price / 1.02)  # initial entry stays (positions mirror, stop basis)
    average, fresh = live.exit_basis(conn.cursor(), market, [7], "{}")
    assert price / 1.02 < average < price and json.loads(fresh)["micro_split"]["allocation"] == "0.8"
    line = live.allocation_line(fresh, current_price=price, market=market)
    assert ("평균 매수가" if market == "KR" else "Average entry") in line
    order = _FakeTrading.calls[0]
    assert order["buy_amount"] == live.scaled_cash(unit, "0.3", market)
    assert order["strict_budget"] is True and order["limit_price"] == price
    assert "50% → 80%" in agent.message_queue[0] and agent._msg_types == ["analysis"]
    text = agent.message_queue[0]
    assert "근거: 돌파 조건 확인" in text
    assert "prior high reclaimed" not in text and "breakout_1" not in text  # no plan text, no internal scenario id
    assert (f"손절가: ${price * 0.93:,.2f} (손절 시 전량 매도)" if market == "US"
            else f"손절가: {price * 0.93:,.0f}원 (손절 시 전량 매도)") in text
    assert "주문: 주문 접수(체결은 별도 확인)" in text
    assert result["announced"] is True
    name, kw = emitted[0]
    assert name == "micro_split.add_executed"
    assert kw["attributes"]["allocation_before"] == 0.5 and kw["attributes"]["allocation_after"] == 0.8
    assert kw["attributes"]["scenario_id"] == "breakout_1" and kw["attributes"]["plan_hash"] == "ph"
    assert kw["attributes"]["lens"] == ["oneil"]


def test_exit_basis_ignores_legacy_rows():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE stock_holdings (id INTEGER PRIMARY KEY, scenario TEXT)")
    conn.execute("INSERT INTO stock_holdings VALUES (1, '{}')")
    assert live.exit_basis(conn.cursor(), "KR", [1], "{}") is None


def test_dashboard_signal_and_context_fields_carry_allocation(live_on, monkeypatch):
    from observability import trading_context
    from observability.shipper import build_otlp_payload

    _, _, scenario = _prepared()
    added, _ = live.apply_add(scenario, delta="0.0223", price=10200, at="t", bar_end="b1")
    fields = live.dashboard_fields(added, buy_price=10000, current_price=10500)
    assert fields["allocation"] == pytest.approx(0.8) and fields["add_count"] == 1
    assert fields["allocation_label"] == "비중 80% (78%→80%)"
    assert 10000 < fields["average_entry"] < 10200
    assert fields["slot_profit_rate"] == pytest.approx((10500 / fields["average_entry"] - 1) * 80)
    assert live.dashboard_fields({}, buy_price=100, current_price=110)["allocation_label"] is None

    context = trading_context.build_trading_context(market="KR", scenario=json.dumps(added))
    assert context["policy_context"]["slot_allocation"] == pytest.approx(0.8)
    assert context["policy_context"]["micro_split"]["allocation"] == "0.8000"
    payload = build_otlp_payload([{"event_type": "entry.executed", "attributes": {"slot_allocation": 0.8}}])
    attributes = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["attributes"]
    assert {"key": "prism.slot_allocation", "value": {"doubleValue": 0.8}} in attributes

    from messaging.redis_signal_publisher import SignalPublisher
    sent = []
    publisher = SignalPublisher.__new__(SignalPublisher)
    publisher._redis = SimpleNamespace(xadd=lambda stream, mid, data: sent.append(json.loads(data["data"])) or "1-0")
    monkeypatch.setattr(publisher, "_is_connected", lambda: True, raising=False)
    monkeypatch.setattr("messaging.redis_signal_publisher.signal_publishing_disabled", lambda: False)
    asyncio.run(publisher.publish_buy_signal(ticker="005930", company_name="삼성전자", price=10000, scenario=scenario))
    assert sent[0]["position_fraction"] == pytest.approx(0.7777)


def test_us_korean_summary_uses_dollars(live_on):
    scenario = {"micro_split": live.entry_record(
        plan={"initial_nominal": "0.8", "policy_version": "v3", "plan_hash": "h", "entry_reference": 230},
        unit_amount=1000, market="US", entered_at="t0")}
    added, _ = live.apply_add(scenario, delta="0.2", price=235, at="t", bar_end="b")
    line = live.allocation_line(added, current_price=240, market="US", language="ko")
    assert "평균 매수가 $" in line and "원" not in line and "슬롯 기준 손익" in line


PLAN = {"thesis_check": "intact", "invalidation": {"close_below": 9500},
        "scenarios": [{"id": "breakout_1", "lens": ["oneil"], "type": "breakout",
                       "trigger": {"price_above": 10500, "volume_pace_min": 1.5}, "target_allocation": 0.95},
                      {"id": "pullback_1", "lens": ["minervini"], "type": "pullback_reclaim",
                       "trigger": {"zone_low": 9800, "zone_high": 9950, "reclaim_above": 10100,
                                   "confirm": "daily_close"}, "target_allocation": 0.9}]}


def test_buy_add_plan_is_validated_onto_the_entry_record_and_summarized(live_on):
    _, _, scenario = live.prepare_entry(
        _agent(), market="KR", ticker="005930", current_price=10000,
        scenario={"stop_loss": 9300, "add_plan": PLAN}, decision_ref="report:x.pdf",
        account={"buy_amount_krw": 1_000_000})
    block = scenario["micro_split"]
    assert "add_plan" not in scenario and block["add_plan"]["status"] == "ACTIVE"
    assert block["add_plan"]["source"] == "BUY" and [s["id"] for s in block["add_plan"]["scenarios"]] == [
        "breakout_1", "pullback_1"]
    assert block["add_plan"]["valid_for"] > block["legs"][0]["at"][:10]  # never the entry session
    assert block["add_plan_history"][-1]["plan_hash"] == block["add_plan"]["plan_hash"]
    lines = live.entry_message_block(scenario, "KR")
    assert lines[1:] == ["  • 돌파 10,500원 → 95%", "  • 눌림 회복 10,100원 → 90%", "  • 손절 시 전량 매도"]
    assert "조건 확인 시 증액" in lines[0] and "+2%" not in "\n".join(lines)
    assert "  • 돌파 $10,500.00 → 95%" in live.entry_message_block(scenario, "US")
    # Missing or invalid plan: the entry stays, the position has no adds until a review sets one.
    _, _, bare = live.prepare_entry(_agent(), market="KR", ticker="005930", current_price=10000,
                                    scenario={"stop_loss": 9300, "add_plan": {"scenarios": []}},
                                    decision_ref="r", account={"buy_amount_krw": 1_000_000})
    assert "add_plan" not in bare["micro_split"] and bare["micro_split"]["add_plan_history"][0]["issues"]
    assert "  • 증액 조건은 다음 보유 점검에서 정합니다" in live.entry_message_block(bare, "KR")


def test_plan_adds_follow_live_with_an_adds_only_kill_switch(monkeypatch):
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    monkeypatch.delenv("MICRO_SPLIT_LIVE_ADDS_ENABLED", raising=False)
    monkeypatch.delenv("MICRO_SPLIT_LIVE_MARKETS", raising=False)
    assert live.plan_adds_enabled("KR") and live.plan_adds_enabled("US")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ADDS_ENABLED", "false")
    assert live.live_enabled("KR") and not live.plan_adds_enabled("KR")
    _, cash, scenario = _prepared()
    assert cash == 777_700  # the fractional first entry stays LIVE
    for market in ("KR", "US"):
        assert "  • 추가 매수는 현재 멈춰 있습니다" in live.entry_message_block(scenario, market)
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "false")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ADDS_ENABLED", "true")
    assert not live.plan_adds_enabled("KR")
    assert live.add_plan_buy_block(_agent(), market="KR", ticker="005930", language="ko") == ""
    assert live.review_prompt_block(json.dumps(scenario), market="KR", language="ko") == ""


def test_review_stores_next_session_plan_and_a_sell_cancels_it(live_on, tmp_path):
    _, _, scenario = _prepared()
    conn = sqlite3.connect(tmp_path / "r.sqlite")
    conn.execute("CREATE TABLE stock_holdings (id INTEGER PRIMARY KEY, scenario TEXT)")
    conn.execute("INSERT INTO stock_holdings VALUES (3, ?)", (json.dumps(scenario),))
    conn.commit()
    agent = SimpleNamespace(conn=conn, cursor=conn.cursor())

    def block():
        return json.loads(conn.execute("SELECT scenario FROM stock_holdings").fetchone()[0])["micro_split"]

    plan = {**PLAN, "scenarios": [dict(s, target_allocation=0.95) for s in PLAN["scenarios"]]}
    now = datetime(2026, 10, 5, 14, 46, tzinfo=SEOUL).astimezone(timezone.utc).isoformat()
    review = dict(market="KR", row_id=3, ticker="005930", now=now)
    assert live.apply_review(agent, decision={"should_sell": False, "next_session_add_plan": plan},
                             **review) == "ACTIVE"
    assert block()["add_plan"]["valid_for"] == "2026-10-06" and block()["add_plan"]["source"] == "REVIEW"
    # A missing key keeps the stored plan; a sell decision cancels it, including the same session.
    assert live.apply_review(agent, decision={"should_sell": False}, **review) == "NO_PLAN_KEY"
    assert live.apply_review(agent, decision={"should_sell": True}, **review) == "CANCELLED"
    assert block()["add_plan"]["status"] == "CANCELLED" and block()["add_plan"]["valid_for"] == "2026-10-06"
    assert [h["source"] for h in block()["add_plan_history"]] == ["BUY", "REVIEW", "SELL_DECISION"]


def test_peak_ratchet_keeps_an_add_written_after_its_snapshot(live_on):
    _, _, scenario = _prepared()
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE stock_holdings (id INTEGER PRIMARY KEY, scenario TEXT)")
    added, _ = live.apply_add(scenario, delta="0.0223", price=10200, at="t", bar_end="b1")
    conn.execute("INSERT INTO stock_holdings VALUES (5, ?)", (json.dumps(added),))
    stale = json.loads(json.dumps(scenario))
    stale["highest_price"] = 10300
    live.keep_fresh_record(conn.cursor(), "KR", 5, stale)
    assert stale["micro_split"]["allocation"] == "0.8000" and stale["highest_price"] == 10300
    assert live.keep_fresh_record(conn.cursor(), "KR", 5, {"highest_price": 1}) == {"highest_price": 1}


def test_score_floor_relaxes_only_verified_micro_split_entries(live_on, monkeypatch):
    agent = _agent()
    base = {"stop_loss": 9300, "buy_score": 6}
    floor, scenario = live.relaxed_min_score(agent, market="KR", ticker="005930", current_price=10000,
                                             scenario=base, min_score=8, is_add=False, rebound_pilot=False)
    assert floor == 5.0 and live.gate_score_override(scenario) == 5.0
    assert scenario[live.SCORE_POLICY_KEY]["legacy_required_score"] == 8.0
    for kwargs in ({"is_add": True, "rebound_pilot": False}, {"is_add": False, "rebound_pilot": True}):
        assert live.relaxed_min_score(agent, market="KR", ticker="005930", current_price=10000, scenario=base,
                                      min_score=8, **kwargs) == (8, base)
    assert live.relaxed_min_score(agent, market="KR", ticker="005930", current_price=10000, scenario=base,
                                  min_score=4, is_add=False, rebound_pilot=False) == (4, base)
    no_bars = SimpleNamespace(_decision_input_bars={})
    assert live.relaxed_min_score(no_bars, market="KR", ticker="005930", current_price=10000, scenario=base,
                                  min_score=8, is_add=False, rebound_pilot=False) == (8, base)
    monkeypatch.setenv("MICRO_SPLIT_MIN_SCORE", "off")
    assert live.score_floor("KR") is None and live.buy_prompt_block("KR") == ""
    monkeypatch.delenv("MICRO_SPLIT_LIVE_ENABLED")
    monkeypatch.setenv("MICRO_SPLIT_MIN_SCORE", "5")
    assert live.score_floor("US") is None and live.buy_prompt_block("US", "en") == ""


def test_buy_prompt_block_and_gate_override(live_on):
    assert "시장 국면과 관계없이 5점" in live.buy_prompt_block("KR", "ko")
    assert "minimum entry score is 5" in live.buy_prompt_block("US", "en")
    from cores.buy_gate import evaluate_production_buy_gate
    scenario = {"decision": "Enter", "buy_score": 6, "min_score": 8, "target_price": 12000, "stop_loss": 9500,
                "momentum_signal_count": 2, "additional_confirmation_count": 1}
    kwargs = dict(current_price=10000, market_regime="sideways", score_override=6, market_pulse="UNDER_PRESSURE")
    codes = lambda r: {f["code"] for f in r.get("findings", [])}  # noqa: E731
    assert "score_below_floor" in codes(evaluate_production_buy_gate(scenario, **kwargs))
    relaxed = evaluate_production_buy_gate(scenario, required_score_override=5, **kwargs)
    assert "score_below_floor" not in codes(relaxed)
    assert "score_below_floor" in codes(evaluate_production_buy_gate(dict(scenario, buy_score=4), **{
        **kwargs, "score_override": 4}, required_score_override=5))
    assert "score_below_floor" in codes(evaluate_production_buy_gate(scenario, required_score_override=5,
                                                                      is_add=True, **kwargs))


def test_journal_and_compression_carry_position_size(live_on):
    _, _, scenario = _prepared()
    added, average = live.apply_add(scenario, delta="0.0223", price=10200, at="t", bar_end="b1")
    line = live.journal_position_line(added, profit_rate=5.0)
    assert "80% of one slot" in line and "initial 78%, 1 add(s)" in line and "slot-weighted return +4.00%" in line
    assert live.journal_position_line({"sector": "IT"}, 5.0) == ""
    data = live.journal_stock_data({"ticker": "A", "buy_price": 10000}, buy_price=average, scenario=json.dumps(added))
    assert data["buy_price"] == average and json.loads(data["scenario"])["micro_split"]["allocation"] == "0.8000"

    from tracking.journal import JournalManager
    manager = JournalManager.__new__(JournalManager)
    manager.language = "ko"
    full = manager._build_analysis_prompt("A", "000001", 10000, "2026-10-02", {}, 10500, 5.0, 3, "target")
    partial = manager._build_analysis_prompt("A", "000001", average, "2026-10-02", added, 10500, 5.0, 3, "target")
    assert "Position Size" not in full and "Position Size (micro-split)" in partial

    from tracking.compression import _slot_note
    assert _slot_note({"buy_scenario": json.dumps(added)}) == " (slot 80%)"
    assert _slot_note({"buy_scenario": "{}"}) == ""


def test_weekly_report_marks_partial_positions(live_on):
    import weekly_insight_report as weekly
    _, _, scenario = _prepared()
    added, _ = live.apply_add(scenario, delta="0.0223", price=10200, at="t", bar_end="b1")
    suffix = weekly._slot_suffix(json.dumps(added), 10000, 10500)
    assert suffix.startswith(" · 비중 80% (78%→80%)") and "슬롯 기준" in suffix
    assert weekly._slot_suffix("{}", 10000, 10500) == "" and weekly._slot_suffix(None, 10000, None) == ""


def test_buy_prompt_block_states_the_frame_and_what_it_supersedes(live_on):
    """2026-10-03 framing: scout entry, asymmetric error cost, and explicit overrides of shared lines."""
    ko = live.buy_prompt_block("KR", "ko")
    # 2026-10-19: a missed entry is re-caught only by the re-entry rule (not "never again"), and the shared
    # constraint 4 now states system sizing, so the frame no longer has to supersede "all-in/all-out".
    assert "정찰병 진입" in ko and "놓친 진입은 재진입 규칙이 신호를 낼 때에만 다시 잡히고" in ko
    assert "되돌릴 수 없습니다" not in ko and "올인/올아웃" not in ko and "parabolic" not in ko
    assert "이번 매수는 초분할(최초 비중 + 증액 시나리오)이고 매도는 기존대로 전량입니다(시스템 제약 4)" in ko
    assert "effective_score ≥ 5" in ko and "손익비 ≥ 현재 국면 floor" in ko
    # 2026-11-11 prompt diet (audit M1): the shared BUY prompt no longer has the "-10% support" reason, so the
    # frame no longer carves out an exception for it.
    assert "단독 사유 1" not in ko and "지지선이 -10% 이하" not in ko
    assert "현재가 +3% 이내이면 그 저항은 목표가 아니라 증액 조건" in ko and "횡보·약세" in ko
    en = live.buy_prompt_block("US", "en")
    assert "scout entry" in en and "(system constraint 4)" in en and "within +3% of the current" in en
    assert "re-caught only when the re-entry rule fires" in en
    assert "cannot be recovered" not in en and "all-in/all-out" not in en and "parabolic" not in en
    assert "no-entry reason 1" not in en and "effective_score >= 5" in en
    # 2026-11-11 prompt diet (audit M7, user decision): the LLM-only 7-holdings "buy_score >= 6" rule is gone
    # from the shared prompt and from this frame.
    assert "7개 이상" not in ko and "7 or more holdings" not in en
    assert live.buy_prompt_block("US", "ko") == ko  # US Korean prompt gets the same block


# ---------------------------------------------------------------- conviction tilt (2026-10-04, design 2)

def _wide_agent(market="KR", ticker="005930"):
    """Decision bars with ATR14 = 600 -> stop proxy 9% -> B3 initial 0.3888 (room for the tilt)."""
    agent = _agent(market, ticker)
    for bar in agent._decision_input_bars[ticker]["bars"]:
        bar.update(high=10300.0, low=9700.0)
    return agent


def _tilted(market="KR", trigger="일중 상승률 상위주", score=8, unit=1_000_000, **extra):
    return live.prepare_entry(
        _wide_agent(market), market=market, ticker="005930", current_price=10000,
        scenario=dict({"stop_loss": 9300, "sector": "IT", "buy_score": score}, **extra), decision_ref="report:x.pdf",
        account={"buy_amount_krw": unit, "buy_amount_usd": unit}, trigger_type=trigger)


@pytest.mark.parametrize("market,trigger,score,expected", [
    ("KR", "일중 상승률 상위주", 8, "0.5888"), ("KR", "갭 상승 모멘텀 상위주", 9.5, "0.5888"),
    ("KR", "일중 상승률 상위주", 7.9, None), ("KR", "거래량 급증 상위주", 9, None), ("KR", None, 9, None),
    ("KR", "Intraday Rise Top", 9, None),  # the US name never tilts a KR entry
    ("US", "Intraday Rise Top", 8, "0.5888"), ("US", "Gap Up Momentum Top", 10, "0.5888"),
    ("US", "Volume Surge Top", 9, None), ("US", "일중 상승률 상위주", 9, None)])
def test_conviction_tilt_matrix(live_on, market, trigger, score, expected):
    tilt = live.conviction_tilt("0.3888", market=market, buy_score=score, trigger_type=trigger)
    assert (tilt or {}).get("tilted") == expected
    if expected:
        assert tilt["base"] == "0.3888" and tilt["reason"] == "CONVICTION_TOP_SETUP"


def test_conviction_tilt_caps_at_80_and_has_a_kill_switch(live_on, monkeypatch):
    strong = "일중 상승률 상위주"
    assert live.conviction_tilt("0.7777", market="KR", buy_score=9, trigger_type=strong)["tilted"] == "0.80"
    assert live.conviction_tilt("0.80", market="KR", buy_score=9, trigger_type=strong) is None
    for bad in (None, "", "eight", True, float("nan")):
        assert live.conviction_tilt("0.4", market="KR", buy_score=bad, trigger_type=strong) is None
    monkeypatch.setenv("MICRO_SPLIT_CONVICTION_TILT", "off")
    assert live.conviction_tilt("0.4", market="KR", buy_score=9, trigger_type=strong) is None
    _, cash, scenario = _tilted()
    assert cash == 388_800 and "conviction_tilt" not in scenario["micro_split"]


@pytest.mark.parametrize("market,trigger", [("KR", "일중 상승률 상위주"), ("US", "Gap Up Momentum Top")])
def test_conviction_tilt_reaches_every_consumer(live_on, monkeypatch, market, trigger):
    from messaging.redis_signal_publisher import SignalPublisher
    from prism_core.oneil_adaptive_policy import _validate

    monkeypatch.setenv("MICRO_SPLIT_FIRST_HALF_MARKETS", "")   # the tilt alone (first-buy half: its own test)
    raw = {"thesis_check": "intact", "scenarios": [
        {"id": "b_low", "type": "breakout", "trigger": {"price_above": 10500}, "target_allocation": 0.55},
        {"id": "b_high", "type": "breakout", "trigger": {"price_above": 10800}, "target_allocation": 0.60},
        {"id": "b_far", "type": "breakout", "trigger": {"price_above": 11000}, "target_allocation": 0.70}]}
    plan, cash, scenario = _tilted(market, trigger, add_plan=raw)
    block = scenario["micro_split"]
    # B3 plan and its hash keep the volatility initial; the tilt is explicit on the holding block.
    assert plan["initial_nominal"] == "0.3888"
    _validate(plan)
    assert block["plan_hash"] == plan["plan_hash"]
    assert block["conviction_tilt"] == {"base": "0.3888", "tilted": "0.5888", "reason": "CONVICTION_TOP_SETUP",
                                        "buy_score": 8.0, "trigger_type": trigger}
    assert cash == live.scaled_cash(1_000_000, "0.5888", market)
    assert block["allocation"] == "0.5888" and block["legs"][0]["allocation"] == "0.5888"
    assert slot_fraction(scenario) == pytest.approx(0.5888)
    assert live.used_slots([json.dumps(scenario), "{}"]) == pytest.approx(1.5888)
    assert live.display(scenario) == "비중 59%"
    assert live.dashboard_fields(scenario, buy_price=10000, current_price=10500)["allocation"] == pytest.approx(0.5888)
    assert "initial 59% (top-setup tilt from 39%)" in live.journal_position_line(scenario)
    head = live.entry_message_block(scenario, market)[0]
    assert head.startswith("🧩 분할 매수: 1슬롯의 59%로 시작 (상위 셋업 가중, 기본 39%에서 상향)")
    # The BUY targets (written for the 39% initial) are rebased by +20%p in code; the rails then
    # judge each step against the tilted first leg (0.70 -> 0.90 is a 0.31 step and stays dropped).
    stored = block["add_plan"]
    assert stored["rebased"] is True and stored["rebase_delta"] == "0.2000"
    assert [(s["id"], s["target_allocation"]) for s in stored["scenarios"]] == [("b_low", "0.75"),
                                                                             ("b_high", "0.80")]
    assert stored["dropped"] == [{"id": "b_far", "reason": "STEP_TOO_LARGE"}]
    from prism_core import add_plan
    assert add_plan.plan_intact(stored)
    assert block["add_plan"]["allocation_at_plan"] == "0.5888"
    sent = []
    publisher = SignalPublisher.__new__(SignalPublisher)
    publisher._redis = SimpleNamespace(xadd=lambda stream, mid, data: sent.append(json.loads(data["data"])) or "1-0")
    monkeypatch.setattr(publisher, "_is_connected", lambda: True, raising=False)
    monkeypatch.setattr("messaging.redis_signal_publisher.signal_publishing_disabled", lambda: False)
    asyncio.run(publisher.publish_buy_signal(ticker="005930", company_name="x", price=10000, scenario=scenario))
    assert sent[0]["position_fraction"] == pytest.approx(0.5888)


def test_no_tilt_without_a_trigger_keeps_the_entry_unchanged(live_on):
    # Re-entry v3 and other non-batch entries pass no trigger type: identical record and order.
    plan, cash, scenario = _tilted(trigger=None, score=10)
    base_plan, base_cash, base = live.prepare_entry(
        _wide_agent(), market="KR", ticker="005930", current_price=10000,
        scenario={"stop_loss": 9300, "sector": "IT", "buy_score": 10}, decision_ref="report:x.pdf",
        account={"buy_amount_krw": 1_000_000})
    assert cash == base_cash == 388_800 and scenario == base and plan == base_plan
    assert "conviction_tilt" not in scenario["micro_split"]


@pytest.mark.parametrize("path", ["stock_tracking_enhanced_agent.py", "prism-us/us_stock_tracking_agent.py"])
def test_batch_entries_pass_the_trigger_and_reentry_passes_none(path):
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parents[1] / path).read_text())
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "prepare_entry"
             and isinstance(node.func.value, ast.Name) and node.func.value.id == "micro_split_live"]
    assert len(calls) == 1
    value = next(k.value for k in calls[0].keywords if k.arg == "trigger_type")
    assert isinstance(value, ast.IfExp) and isinstance(value.body, ast.Constant) and value.body.value is None
    # 2026-11-08: micro-split pyramid rows (PYRAMID_ROWS_MICRO_SPLIT_ENABLED) get no tilt either.
    assert isinstance(value.test, ast.BoolOp) and isinstance(value.test.op, ast.Or)
    assert [n.id for n in value.test.values] == ["require_micro_plan", "pyramid_row"]


def test_buy_prompt_never_mentions_the_tilt(live_on, monkeypatch):
    # 2026-10-04 coordinator decision: no score-inflation incentive, strong-trigger prompts are byte-identical.
    from prism_core.add_plan_prompts import buy_block

    agent = _agent()
    plain = live.add_plan_buy_block(agent, market="KR", ticker="005930", language="ko")
    assert plain == buy_block("KR", "ko", expected_initial=0.7777) and "상위 셋업" not in plain
    agent.trigger_info_map = {"005930": {"trigger_type": "갭 상승 모멘텀 상위주"}}
    assert live.add_plan_buy_block(agent, market="KR", ticker="005930", language="ko") == plain
    us = _agent("US")
    us_plain = live.add_plan_buy_block(us, market="US", ticker="005930", language="en")
    us.trigger_info_map = {"005930": {"trigger_type": "Intraday Rise Top"}}
    assert live.add_plan_buy_block(us, market="US", ticker="005930", language="en") == us_plain
    assert "top-setup" not in us_plain and "buy_score >= 8" not in us_plain


def test_untilted_buy_plan_is_not_rebased(live_on):
    raw = {"scenarios": [{"id": "b1", "type": "breakout", "trigger": {"price_above": 10500}, "target_allocation": 0.55},
                         {"id": "b2", "type": "breakout", "trigger": {"price_above": 10800}, "target_allocation": 0.60}]}
    _, _, scenario = _tilted(trigger=None, add_plan=raw)
    stored = scenario["micro_split"]["add_plan"]
    assert "rebased" not in stored and [s["target_allocation"] for s in stored["scenarios"]] == ["0.55", "0.60"]


def _reentry_prepared(factor, monkeypatch, *, trigger_type=None, buy_score=None, regime=None):
    if factor is None:
        monkeypatch.delenv("REENTRY_V3_FIRST_SIZE_FACTOR", raising=False)
    else:
        monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", factor)
    scenario = {"stop_loss": 9300, "reentry": {"version": "reentry_v3"}}
    if regime is not None:
        scenario["_deterministic_market_regime"] = regime
    if buy_score is not None:
        scenario["buy_score"] = buy_score
    return live.prepare_entry(_agent(), market="KR", ticker="005930", current_price=10000, scenario=scenario,
                              decision_ref="reentry_v3:x", account={"buy_amount_krw": 1_000_000},
                              trigger_type=trigger_type)


def test_reentry_first_size_halves_the_b3_initial(live_on, monkeypatch):
    plan, cash, scenario = _reentry_prepared("0.5", monkeypatch)
    block = scenario["micro_split"]
    assert plan["initial_nominal"] == "0.7777"
    assert block["allocation"] == block["legs"][0]["allocation"] == "0.3888" and cash == 388_800
    assert block["reentry_size"] == {"base": "0.7777", "sized": "0.3888", "factor": "0.5",
                                     "reason": live.REENTRY_SIZE_REASON}
    assert "재진입 첫 비중 축소, 기본 78%에서 하향" in live.entry_message_block(scenario, "KR")[0]


@pytest.mark.parametrize("factor", [None, "1", "0", "1.5", "abc"])
def test_reentry_first_size_off_or_invalid_keeps_b3(live_on, monkeypatch, factor):
    _, cash, scenario = _reentry_prepared(factor, monkeypatch)
    assert scenario["micro_split"]["allocation"] == "0.7777" and cash == 777_700
    assert "reentry_size" not in scenario["micro_split"]


def test_regular_entry_ignores_the_reentry_factor(live_on, monkeypatch):
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    _, cash, scenario = _prepared()
    assert scenario["micro_split"]["allocation"] == "0.7777" and "reentry_size" not in scenario["micro_split"]


@pytest.mark.parametrize("regime,bucket,else0,else05", [("strong_bull", "bull", "0.7777", "0.7777"),
                                                         ("sideways", "sideways", "0", "0.3888"),
                                                         ("moderate_bear", "bear", "0", "0.3888")])
def test_regime_size_shadow_records_arms_without_changing_the_order(live_on, monkeypatch, regime, bucket, else0, else05):
    monkeypatch.setenv("REENTRY_REGIME_SIZE_SHADOW", "true")
    _, cash, scenario = _reentry_prepared("0.5", monkeypatch, regime=regime)
    block = scenario["micro_split"]
    assert block["allocation"] == "0.3888" and cash == 388_800          # the order keeps the live 0.5 factor
    shadow = block["reentry_regime_shadow"]
    assert shadow["bucket"] == bucket and shadow["applied"] == "0.3888" and shadow["applied_factor"] == "0.5"
    assert shadow["arms"]["bull1_else0"]["sized"] == else0 and shadow["arms"]["bull1_else05"]["sized"] == else05


def test_regime_size_shadow_missing_regime_and_off(live_on, monkeypatch):
    monkeypatch.setenv("REENTRY_REGIME_SIZE_SHADOW", "true")
    _, _, scenario = _reentry_prepared("0.5", monkeypatch)
    shadow = scenario["micro_split"]["reentry_regime_shadow"]
    assert shadow["bucket"] == "MISSING" and "arms" not in shadow
    monkeypatch.delenv("REENTRY_REGIME_SIZE_SHADOW")
    _, _, scenario = _reentry_prepared("0.5", monkeypatch, regime="strong_bull")
    assert "reentry_regime_shadow" not in scenario["micro_split"]


def test_regime_size_shadow_ignores_regular_entries(live_on, monkeypatch):
    monkeypatch.setenv("REENTRY_REGIME_SIZE_SHADOW", "true")
    _, _, scenario = _prepared()
    assert "reentry_regime_shadow" not in scenario["micro_split"]


def test_regime_size_shadow_failure_keeps_the_live_entry(live_on, monkeypatch):
    monkeypatch.setenv("REENTRY_REGIME_SIZE_SHADOW", "true")
    monkeypatch.setattr(live, "regime_size_shadow", lambda *a, **k: 1 / 0)
    _, cash, scenario = _reentry_prepared("0.5", monkeypatch, regime="strong_bull")
    assert scenario["micro_split"]["allocation"] == "0.3888" and cash == 388_800
    assert "reentry_regime_shadow" not in scenario["micro_split"]


@pytest.mark.parametrize("regime,cash,factor", [("strong_bull", 777_700, "1"), ("moderate_bull", 777_700, "1"),
                                                ("parabolic", 777_700, "1"), ("sideways", 388_800, "0.5"),
                                                ("strong_bear", 388_800, "0.5"), (None, 388_800, "0.5")])
def test_reentry_bull_full_size_only_in_bull(live_on, monkeypatch, regime, cash, factor):
    monkeypatch.setenv("REENTRY_V3_BULL_FULL_SIZE", "true")
    monkeypatch.setenv("REENTRY_REGIME_SIZE_SHADOW", "true")
    _, got, scenario = _reentry_prepared("0.5", monkeypatch, regime=regime)
    block = scenario["micro_split"]
    assert got == cash and block["reentry_size"]["factor"] == factor
    assert block["reentry_regime_shadow"]["applied_factor"] == factor
    msg = live.entry_message_block(scenario, "KR")[0]
    assert ("재진입 첫 비중 축소" in msg) == (factor == "0.5")
    if factor == "1":
        assert block["reentry_size"]["reason"] == live.REENTRY_BULL_SIZE_REASON and block["allocation"] == "0.7777"


@pytest.mark.parametrize("regime", ["strong_bull", "sideways", "strong_bear", None])
def test_ma20r_reentry_takes_the_full_size_in_every_regime(live_on, monkeypatch, regime):
    # H-1116 LIVE (user decision 2026-11-16): the MA20 recovery re-entry keeps the full B3 initial.
    monkeypatch.delenv("REENTRY_V3_BULL_FULL_SIZE", raising=False)
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    scenario = {"stop_loss": 9300, "reentry": {"version": "reentry_v3", "signal": "MA20R"}}
    if regime is not None:
        scenario["_deterministic_market_regime"] = regime
    _, cash, scenario = live.prepare_entry(_agent(), market="KR", ticker="005930", current_price=10000, scenario=scenario,
                                           decision_ref="reentry_v3:x", account={"buy_amount_krw": 1_000_000})
    assert cash == 777_700 and scenario["micro_split"]["reentry_size"]["factor"] == "1"
    assert scenario["micro_split"]["reentry_size"]["reason"] == live.REENTRY_MA20R_SIZE_REASON


@pytest.mark.parametrize("regime", ["strong_bull", "moderate_bull", "parabolic"])
def test_nh52_reentry_keeps_the_half_size_where_bull_reentries_take_the_full_size(live_on, monkeypatch, regime):
    # User decision 2026-12-07: the 52-week new-high re-entry only buys after a bull session and starts at the
    # default re-entry factor, not at the bull full size.
    monkeypatch.setenv("REENTRY_V3_BULL_FULL_SIZE", "KR")
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    scenario = {"stop_loss": 9300, "_deterministic_market_regime": regime,
                "reentry": {"version": "reentry_v3", "signal": "NH52"}}
    _, cash, scenario = live.prepare_entry(_agent(), market="KR", ticker="005930", current_price=10000, scenario=scenario,
                                           decision_ref="reentry_v3:x", account={"buy_amount_krw": 1_000_000})
    assert cash == 388_800 and scenario["micro_split"]["reentry_size"]["factor"] == "0.5"
    assert scenario["micro_split"]["reentry_size"]["reason"] == live.REENTRY_SIZE_REASON


def test_reentry_bull_full_size_off_keeps_half(live_on, monkeypatch):
    monkeypatch.delenv("REENTRY_V3_BULL_FULL_SIZE", raising=False)
    _, cash, scenario = _reentry_prepared("0.5", monkeypatch, regime="strong_bull")
    assert cash == 388_800 and scenario["micro_split"]["reentry_size"]["factor"] == "0.5"


def test_regular_entry_ignores_the_bull_full_size(live_on, monkeypatch):
    monkeypatch.setenv("REENTRY_V3_BULL_FULL_SIZE", "true")
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    _, cash, scenario = _prepared()
    assert cash == 777_700 and "reentry_size" not in scenario["micro_split"]


@pytest.mark.parametrize("flag,market,factor", [("KR", "KR", "1"), ("KR", "US", "0.5"), ("kr,us", "US", "1"),
                                                ("true", "US", "1"), ("false", "KR", "0.5")])
def test_reentry_bull_full_size_market_list(monkeypatch, flag, market, factor):
    # 2026-11-10 user decision: US bull re-entries back to the half size, KR keeps the full B3 initial.
    monkeypatch.setenv("REENTRY_V3_BULL_FULL_SIZE", flag)
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    scenario = {"reentry": {"version": "reentry_v3"}, "_deterministic_market_regime": "strong_bull"}
    assert live.reentry_first_size("0.7777", scenario, market)["factor"] == factor


@pytest.mark.parametrize("regime,age,early_late,late_bear", [
    ("strong_bull", 5, "0", "0"), ("moderate_bull", 20, "0", "0"), ("strong_bull", 21, "1", "0.5"),
    ("sideways", None, "0.5", "0.5"), ("strong_bear", None, "0.5", "1")])
def test_regime_size_shadow_k8b_age_arms(live_on, monkeypatch, regime, age, early_late, late_bear):
    monkeypatch.setenv("REENTRY_REGIME_SIZE_SHADOW", "true")
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    scenario = {"stop_loss": 9300, "reentry": {"version": "reentry_v3", "k8b": {"label": regime, "bull_age": age}},
                "_deterministic_market_regime": regime}
    _, cash, scenario = live.prepare_entry(_agent(), market="KR", ticker="005930", current_price=10000, scenario=scenario,
                                           decision_ref="reentry_v3:x", account={"buy_amount_krw": 1_000_000})
    arms = scenario["micro_split"]["reentry_regime_shadow"]["arms"]
    assert cash == 388_800                                            # the order keeps the live factor
    assert arms["early0_late1_else05"]["factor"] == early_late and arms["early0_late05_bear1"]["factor"] == late_bear


def test_regime_size_shadow_bull_without_k8b_age_keeps_age_arms_missing(live_on, monkeypatch):
    monkeypatch.setenv("REENTRY_REGIME_SIZE_SHADOW", "true")
    _, _, scenario = _reentry_prepared("0.5", monkeypatch, regime="strong_bull")
    shadow = scenario["micro_split"]["reentry_regime_shadow"]
    assert shadow["k8b_bull_age"] is None and "early0_late1_else05" not in shadow["arms"]
    assert shadow["arms"]["bull1_else05"]["factor"] == "1"            # the older arms are unchanged


@pytest.mark.parametrize("market,table,unit,price,holding,expected", [
    # 2026-11-14: the add fills the broker holding up to the new allocation (0.8 slot), never above.
    ("KR", "stock_holdings", 1_000_000, 10200, ("HELD", 45), 341_000),   # 800,000 - 45 x 10,200
    ("US", "us_stock_holdings", 1000, 102.0, 4, 392.0),                  # $800 - 4 x $102
    # 2026-11-15: a gap below one share orders one share while the ticker stays within one slot (user decision:
    # the 5%p steps never reached one share of AAPL/JNJ/BKH, 6/6 adds blocked in the 11/02~15 review).
    ("KR", "stock_holdings", 1_000_000, 10200, ("HELD", 79), 10200),     # at target, 80 x 10,200 fits the slot
    ("US", "us_stock_holdings", 1000, 355.0, 3, 0.0),                    # at target, a 4th share would exceed $1,000
    ("KR", "stock_holdings", 1_000_000, 10200, ("HELD", 98), 0),         # a 99th share would exceed the slot
    ("KR", "stock_holdings", 1_000_000, 10200, ("UNKNOWN", None), 300_000),  # unknown -> the delta
    ("KR", "stock_holdings", 1_000_000, 10200, ("FLAT", 0), 300_000),        # never rebuild a flat holding
    ("US", "us_stock_holdings", 1000, 102.0, 0, 300.0),                  # US 0 may be a failed query
])
def test_execute_add_fills_the_broker_holding_to_the_allocation(live_on, monkeypatch, tmp_path, market, table,
                                                                 unit, price, holding, expected):
    from observability import events
    from prism_core import execution_service

    class _Held(_FakeTrading):
        if market == "KR":
            def get_holding_quantity_checked(self, symbol):
                return holding
        else:
            def get_holding_quantity(self, symbol):
                return holding

    scenario = {"micro_split": live.entry_record(
        plan={"initial_nominal": "0.5", "policy_version": "v3", "plan_hash": "h", "entry_reference": price},
        unit_amount=unit, market=market, entered_at="t0")}
    scenario["micro_split"]["add_plan"] = {"plan_hash": "ph", "status": "ACTIVE", "valid_for": "2026-10-05"}
    meta = {"plan_hash": "ph", "scenario_id": "breakout_1", "scenario_type": "breakout", "session": "2026-10-05"}
    conn = sqlite3.connect(tmp_path / "h.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                 "account_key TEXT, scenario TEXT, buy_price REAL, stop_loss REAL)")
    conn.execute(f"INSERT INTO {table} VALUES (7, 'ABC', 'Abc', 'acc', ?, ?, ?)", (json.dumps(scenario), price, 1))
    conn.commit()
    agent = SimpleNamespace(conn=conn, cursor=conn.cursor(), db_path=str(tmp_path / "h.sqlite"),
                            account_configs=[{"account_key": "acc", "name": "primary"}],
                            _set_active_account=lambda account: None, message_queue=[], _msg_types=[])
    emitted = []
    monkeypatch.setattr(events, "emit_event", lambda name, **kw: emitted.append((name, kw)))
    monkeypatch.setattr(execution_service.ExecutionService, "domestic", _Held, raising=False)
    monkeypatch.setattr(execution_service.ExecutionService, "us", _Held, raising=False)
    _FakeTrading.calls.clear()
    campaign = {"position_id": f"legacy:{market}:7", "account_key": "acc", "symbol": "ABC", "campaign_id": "c1"}

    result = asyncio.run(live.execute_add(agent, market=market, campaign=campaign, now="t1", decision={
        "target_allocation": "0.8", "price": price, "bar_end": "add-plan:2026-10-05:breakout_1", "add_plan": meta}))

    assert result["status"] == "EXECUTED" and result["cash"] == expected
    if expected:
        assert _FakeTrading.calls[0]["buy_amount"] == expected
    else:
        assert _FakeTrading.calls == [] and result["broker"]["reason_code"] == "micro_split_add_below_one_share"
    attributes = emitted[-1][1]["attributes"]
    held = holding[1] if market == "KR" else holding
    assert attributes["cash_basis"] == (("one_share_floor" if expected == price else "fill_to_target") if held else "delta")
    stored = json.loads(conn.execute(f"SELECT scenario FROM {table} WHERE id=7").fetchone()[0])
    leg = stored["micro_split"]["legs"][-1]
    from prism_core.oneil_adaptive_policy import _hash  # the post-close fill check matches the add by it
    assert leg["decision_id"] == _hash(["micro-split-add", "c1", "add-plan:2026-10-05:breakout_1"])
    from prism_core.loop_row_split import row_ledger_quantity
    if held:  # per-row exit quantities count the shares the add actually sized
        assert leg["order_cash"] == str(expected)
        assert row_ledger_quantity(stored) == int(unit * 0.5 // price) + int(expected // price)
    else:
        assert "order_cash" not in leg


def test_one_share_floor_cash_needs_a_known_holding_inside_one_slot():
    # 2026-11-15: one share when the gap is below one share and the ticker stays within one slot.
    assert live.one_share_floor_cash(1000, 1, 355.0, "US") == 355.0        # 2 x $355 = $710 fits the $1,000 slot
    assert live.one_share_floor_cash(1000, 2, 355.0, "US") == 0            # a 3rd share ($1,065) exceeds the slot
    assert live.one_share_floor_cash(1000, None, 102.0, "US") == 0         # unknown holding stays blocked
    assert live.one_share_floor_cash(1_000_000, 79, 10200, "KR") == 10200
    assert live.one_share_floor_cash(1_000_000, 10, 10200.5, "KR") == 10201  # KR cash is whole won, rounded up


def test_a_rejected_add_leg_records_zero_shares(live_on, monkeypatch, tmp_path):
    # 2026-11-14: a rejected add bought nothing; its leg must not count toward per-row exit shares.
    from observability import events
    from prism_core import execution_service
    from prism_core.loop_row_split import row_ledger_quantity

    class _Rejecting(_FakeTrading):
        async def execute_buy(self, **kwargs):
            _FakeTrading.calls.append(kwargs)
            return {"success": False, "message": "insufficient funds", "intent_status": "FAILED"}

    scenario = {"micro_split": live.entry_record(
        plan={"initial_nominal": "0.5", "policy_version": "v3", "plan_hash": "h", "entry_reference": 10000},
        unit_amount=1_000_000, market="KR", entered_at="t0")}
    scenario["micro_split"]["add_plan"] = {"plan_hash": "ph", "status": "ACTIVE", "valid_for": "2026-10-05"}
    conn = sqlite3.connect(tmp_path / "h.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE stock_holdings (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                 "account_key TEXT, scenario TEXT, buy_price REAL, stop_loss REAL)")
    conn.execute("INSERT INTO stock_holdings VALUES (7, 'ABC', 'Abc', 'acc', ?, 10000, 9300)", (json.dumps(scenario),))
    conn.commit()
    agent = SimpleNamespace(conn=conn, cursor=conn.cursor(), db_path=str(tmp_path / "h.sqlite"),
                            account_configs=[{"account_key": "acc", "name": "primary"}],
                            _set_active_account=lambda account: None, message_queue=[], _msg_types=[])
    monkeypatch.setattr(events, "emit_event", lambda name, **kw: None)
    monkeypatch.setattr(execution_service.ExecutionService, "domestic", _Rejecting, raising=False)
    _FakeTrading.calls.clear()
    meta = {"plan_hash": "ph", "scenario_id": "breakout_1", "scenario_type": "breakout", "session": "2026-10-05"}
    asyncio.run(live.execute_add(agent, market="KR", now="t1", decision={
        "target_allocation": "0.8", "price": 10000, "bar_end": "add-plan:2026-10-05:breakout_1", "add_plan": meta},
        campaign={"position_id": "legacy:KR:7", "account_key": "acc", "symbol": "ABC", "campaign_id": "c1"}))

    stored = json.loads(conn.execute("SELECT scenario FROM stock_holdings WHERE id=7").fetchone()[0])
    assert _FakeTrading.calls and stored["micro_split"]["allocation"] == "0.8"   # strategy ledger keeps the add
    assert stored["micro_split"]["legs"][-1]["order_cash"] == "0"
    assert row_ledger_quantity(stored) == 50                                      # the entry's shares only


def _breakout_prepared(high52, regime="strong_bull", source="oneil_breakout", *, reentry=False, pyramid_row=None,
                       trigger_type=None, buy_score=None):
    agent = _wide_agent() if trigger_type else _agent()
    agent._buy_risk_inputs = {"005930": {"high52": high52}}
    scenario = {"stop_loss": 9300, "_deterministic_market_regime": regime,
                "target_provenance": {"source_type": source}}
    if reentry:
        scenario["reentry"] = {"version": "reentry_v3"}
    if buy_score is not None:
        scenario["buy_score"] = buy_score
    return live.prepare_entry(agent, market="KR", ticker="005930", current_price=10000, scenario=scenario,
                              decision_ref="report:x.pdf", account={"buy_amount_krw": 1_000_000},
                              trigger_type=trigger_type, pyramid_row=pyramid_row)


def test_extended_breakout_entry_starts_at_half(live_on):
    # The prompt drops the 2a chase limit in these regimes only; the numbers must match the facts line.
    from decimal import Decimal

    from prism_core.breakout_facts import MAX_CHASE
    assert (MAX_CHASE, live.EXTENDED_BREAKOUT_FACTOR, live.EXTENDED_BREAKOUT_REGIMES) == (
        1.05, Decimal("0.5"), {"strong_bull", "moderate_bull"})
    plan, cash, scenario = _breakout_prepared(9000)   # 11% above the confirmed 52-week high
    block = scenario["micro_split"]
    assert plan["initial_nominal"] == "0.7777" and cash == 388_800
    assert block["allocation"] == block["legs"][0]["allocation"] == "0.3888"
    assert block["breakout_size"] == {"base": "0.7777", "sized": "0.3888", "factor": "0.5", "regime": "strong_bull",
                                      "reason": "EXTENDED_BREAKOUT_HALF_SIZE", "high52": "9000"}
    assert "신고가 대비 5% 초과 진입, 기본 78%에서 하향" in live.entry_message_block(scenario, "KR")[0]


@pytest.mark.parametrize("kwargs", [
    dict(high52=9600),                        # within the chase limit
    dict(high52=9000, regime="sideways"),     # the prompt keeps the limit outside bull regimes
    dict(high52=9000, regime=None),
    dict(high52=9000, source="structural"),   # another target rule
    dict(high52=None),                        # unknown high stays unknown: size unchanged
    dict(high52="abc"),
    dict(high52=9000, pyramid_row={"entry_no": 2}),
])
def test_extended_breakout_half_needs_every_condition(live_on, kwargs):
    _, cash, scenario = _breakout_prepared(**kwargs)
    assert cash == 777_700 and "breakout_size" not in scenario["micro_split"]


def test_extended_breakout_half_leaves_reentry_and_switch_alone(live_on, monkeypatch):
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    _, _, scenario = _breakout_prepared(9000, reentry=True)
    assert "breakout_size" not in scenario["micro_split"] and scenario["micro_split"]["reentry_size"]
    monkeypatch.setenv("MICRO_SPLIT_EXTENDED_BREAKOUT_HALF", "off")
    _, cash, scenario = _breakout_prepared(9000)
    assert cash == 777_700 and "breakout_size" not in scenario["micro_split"]


def test_extended_breakout_half_replaces_the_conviction_tilt(live_on):
    _, _, scenario = _breakout_prepared(9000, trigger_type="일중 상승률 상위주", buy_score=9)
    block = scenario["micro_split"]
    assert block["allocation"] == "0.1944" and "conviction_tilt" not in block   # half of the 0.3888 base
    _, _, scenario = _breakout_prepared(9600, trigger_type="일중 상승률 상위주", buy_score=9)
    assert scenario["micro_split"]["conviction_tilt"]["tilted"] == "0.5888"


def test_us_regular_first_buy_starts_at_half_kr_unchanged(live_on, monkeypatch):
    monkeypatch.delenv("MICRO_SPLIT_FIRST_HALF_MARKETS", raising=False)   # default US
    raw = {"thesis_check": "intact", "scenarios": [
        {"id": "b_ok", "type": "breakout", "trigger": {"price_above": 10500}, "target_allocation": 0.35},
        {"id": "b_big", "type": "breakout", "trigger": {"price_above": 10800}, "target_allocation": 0.45}]}
    plan, cash, scenario = _tilted("US", None, add_plan=raw)
    block = scenario["micro_split"]
    assert plan["initial_nominal"] == "0.3888" and block["allocation"] == block["legs"][0]["allocation"] == "0.1944"
    assert cash == live.scaled_cash(1_000_000, "0.1944", "US")
    assert block["first_half_size"] == {"base": "0.3888", "sized": "0.1944", "factor": "0.5", "reason": "FIRST_HALF_SIZE"}
    assert "첫 매수 절반, 기본 39%에서 하향" in live.entry_message_block(scenario, "US")[0]
    assert "first-buy half of 39%" in live.journal_position_line(scenario)
    # Like the extended-breakout half: targets are not rebased; the rails judge steps from the halved first leg.
    assert [s["id"] for s in block["add_plan"]["scenarios"]] == ["b_ok"]
    _, cash, scenario = _tilted("KR", None)
    assert cash == 388_800 and "first_half_size" not in scenario["micro_split"]


def test_us_first_half_applies_after_the_tilt(live_on, monkeypatch):
    monkeypatch.delenv("MICRO_SPLIT_FIRST_HALF_MARKETS", raising=False)
    _, _, scenario = _tilted("US", "Gap Up Momentum Top", 8)
    block = scenario["micro_split"]
    assert block["conviction_tilt"]["tilted"] == "0.5888"
    assert block["first_half_size"]["base"] == "0.5888" and block["allocation"] == "0.2944"


def test_us_first_half_leaves_reentry_pyramid_breakout_and_switch_alone(live_on, monkeypatch):
    monkeypatch.delenv("MICRO_SPLIT_FIRST_HALF_MARKETS", raising=False)
    _, _, scenario = _tilted("US", None, reentry={"version": "reentry_v3"})
    assert scenario["micro_split"]["allocation"] == "0.3888" and "first_half_size" not in scenario["micro_split"]
    _, _, scenario = live.prepare_entry(
        _wide_agent("US"), market="US", ticker="005930", current_price=10000,
        scenario={"stop_loss": 9300, "sector": "IT"}, decision_ref="report:x.pdf",
        account={"buy_amount_usd": 1_000_000}, pyramid_row={"entry_no": 2})
    assert scenario["micro_split"]["allocation"] == "0.3888" and "first_half_size" not in scenario["micro_split"]
    agent = _agent("US")
    agent._buy_risk_inputs = {"005930": {"high52": 9000}}
    _, _, scenario = live.prepare_entry(
        agent, market="US", ticker="005930", current_price=10000,
        scenario={"stop_loss": 9300, "_deterministic_market_regime": "strong_bull",
                  "target_provenance": {"source_type": "oneil_breakout"}},
        decision_ref="report:x.pdf", account={"buy_amount_usd": 1_000_000})
    block = scenario["micro_split"]                       # the extended-breakout half is never halved again
    assert block["allocation"] == "0.3888" and block["breakout_size"] and "first_half_size" not in block
    monkeypatch.setenv("MICRO_SPLIT_FIRST_HALF_MARKETS", "")
    _, cash, scenario = _tilted("US", None)
    assert scenario["micro_split"]["allocation"] == "0.3888" and "first_half_size" not in scenario["micro_split"]
