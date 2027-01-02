"""The optional first-close review cannot grant an order or consume a future quote."""

from copy import deepcopy
import pytest
from live import scenario_first_break as first
from live.scenario_contract import response_schema
from live.scenario_demo_policy import decision_protection_options
from tests.test_scenario_immediate_reduce_contract import holding


def test_default_and_invalid_options():
    for raw in [None, "", "true", "0:0.5", "3:0.5", "2:0", "2:1", "2:nan", "2:-1", "bad", "0.5"]:
        assert decision_protection_options({"BTC_FIRST_BREAK_REVIEW": raw})["first_break"] is None
    assert decision_protection_options({"BTC_FIRST_BREAK_REVIEW": "2:0.5"})["first_break"] == (2, 0.5)


@pytest.mark.parametrize("rounded", [False, True])
def test_prior_reduction_blocks_only_the_next_review_of_its_own_remaining_position(rounded):
    c = holding()
    c.update(
        revision=2,
        immediate_reduce_available=True,
        immediate_reduce_result=dict(status="COMPLETE", intent_id="r", restored_exit_targets_complete=True),
    )
    active = dict(
        scenario_id=c["scenario_id"],
        revision=2,
        first_break_reduction=dict(slot=61, intent_id="r", revision=2, before=0.026),
    )
    if rounded:
        c["immediate_reduce_result"].update(restored_exit_targets_complete=False,
                                            unallocated_tp_quantity_at_restore="0.001")
    original = deepcopy(c)
    first.present(active, c, 62)
    assert "REDUCE" not in response_schema(c)["properties"]["action"]["enum"]
    assert {"WAIT", "EXIT", "ADJUST"} <= set(response_schema(c)["properties"]["action"]["enum"])
    for slot in (61, 63, 66):
        other = deepcopy(original)
        first.present(active, other, slot)
        assert other == original
    for change in (
        dict(revision=3),
        dict(scenario_id="different"),
        dict(immediate_reduce_result={}),
        dict(positions=[dict(quantity=0.026, price=60000)]),
    ):
        other = dict(original, **change)
        first.present(active, other, 62)
        assert other == dict(original, **change)


def _sample(sign):
    from tests.test_first_defense import sample

    _, _, ctx = sample(sign)
    ctx.update(
        revision=1,
        new_risk_blocked=False,
        funding_paid=0.0,
        fees_paid=2.0,
        recorded_scenario_net=-2.0,
        entry_contract_status="REGISTERED",
        registered_entry_contract={"contract_id": "contract"},
        entry_contract_observation={"contract_id": "contract", "status": "INTACT"},
    )
    ctx["current_plan"].update(revision=1, host_entry_contract_id="contract")
    ctx["unknown_intents"] = False
    for rate in ctx["observed_execution_fee_evidence"]["rates"].values():
        rate.update(earliest_at=7210, latest_at=7210)
    return ctx


def _snapshot(slot, sign):
    frames = {}
    for name, width in [("30m", 1800), ("1h", 3600)]:
        end = slot * 300 // width * width
        bars = []
        for i in (2, 1, 0):
            close = 60000 + sign * (5 - i * 10) if slot >= 30 else 60000 - sign * (100 + i * 10)
            bars.append(
                dict(
                    is_confirmed=True,
                    close_time_ms=(end - i * width) * 1000,
                    high=close + 10,
                    low=close - 10,
                    close=close,
                    ma10=60000 + sign * (1 + i),
                    ma35=60000,
                )
            )
        frames[name] = {"ma_path": {"confirmed_points": bars}}
    return dict(valid=True, as_of_ms=slot * 300000 + 20000, timeframes=frames)


def _quote(ctx, slot, mark, elapsed=20):
    now = slot * 300 + elapsed
    observed = now - 1.123
    result = deepcopy(ctx)
    result.update(account_captured_at=observed, now=now, mark_price=mark)
    result["entry_thesis"].update(observed_at=observed, current_mark=mark)
    return result


def _armed(sign=1):
    import json

    ctx = _sample(sign)
    origin = first.start(_snapshot(24, sign), ctx["current_plan"], (2, 0.5))
    assert origin
    active = dict(scenario_id=ctx["scenario_id"], revision=1, first_break_review=origin)
    for slot in range(25, 31):
        start = _quote(ctx, slot, 60000 + sign * 5)
        fresh = _quote(ctx, slot, 60000 - sign * 5, 40)
        first.present(active, start, slot)
        assert first.KEY not in start
        value = first.waited(active, _snapshot(slot, sign), start, fresh, slot)
        assert value and bool(value.get("warned")) == (slot == 30)
        active[first.KEY] = value
        active = json.loads(json.dumps(active))
    return active, ctx


@pytest.mark.parametrize("sign", [1, -1])
def test_recheck_must_confirm_and_each_warning_is_consumed_once(sign):
    active, ctx = _armed(sign)
    safe = _quote(ctx, 31, 60000 + sign * 5)
    first.present(active, safe, 31)
    assert first.KEY not in safe
    active[first.KEY] = first.waited(
        active, _snapshot(31, sign), safe, _quote(ctx, 31, 60000 + sign * 4, 40), 31
    )
    adverse = _quote(ctx, 32, 60000 - sign * 120)
    fresh = _quote(ctx, 32, 60000 - sign * 140, 40)
    first.present(active, adverse, 32)
    assert first.KEY in adverse
    assert first.confirmed(adverse, fresh, dict(action="REDUCE", reduce_fraction=0.5))
    assert not first.confirmed(adverse, fresh, dict(action="REDUCE", reduce_fraction=0.6))
    assert not first.confirmed(
        adverse, _quote(ctx, 32, 60000, 40), dict(action="REDUCE", reduce_fraction=0.5)
    )
    assert first.confirmed(adverse, {}, dict(action="EXIT"))
    assert first.waited(active, _snapshot(32, sign), adverse, fresh, 32) is None
    next_context = _quote(ctx, 33, 60000 - sign * 145)
    first.present(active, next_context, 33)
    assert first.KEY not in next_context


@pytest.mark.parametrize(
    "fault",
    [
        "changed_qty",
        "filled_target",
        "other_contract",
        "stale",
        "gap",
        "other_position",
        "side",
        "protected",
        "recovery",
        "partial",
        "no_quote",
    ],
)
def test_unverified_or_changed_holding_never_gets_hint(fault):
    active, ctx = _armed()
    slot = 32 if fault == "gap" else 31
    c = _quote(ctx, slot, 59800)
    if fault == "changed_qty":
        c["positions"][0]["quantity"] = 0.012
    if fault == "filled_target":
        c["target_status"][0]["filled_quantity"] = ".001"
    if fault == "other_contract":
        c["registered_entry_contract"]["contract_id"] = "another"
    if fault == "stale":
        c["now"] += 121
    if fault == "other_position":
        c["scenario_id"] = "other"
    if fault == "side":
        c["side"] = "SHORT"
    if fault == "protected":
        c["previous_hard_stop"] += 5
    if fault == "recovery":
        c["recovery_observing"] = True
    if fault == "partial":
        c["current_plan"]["partial_stops"] = [{}]
    if fault == "no_quote":
        c["mark_price"] = None
    first.present(active, c, slot)
    assert first.KEY not in c


def test_no_first_close_warning_without_preclose_wait_or_fee_evidence():
    ctx = _sample(1)
    active = {first.KEY: first.start(_snapshot(24, 1), ctx["current_plan"], (2, 0.5))}
    for key in ("first_fill_at", "latest_entry_fill_at"):
        ctx["entry_thesis"][key] = 8900
    assert (
        first.waited(active, _snapshot(30, 1), _quote(ctx, 30, 60005), _quote(ctx, 30, 59995, 40), 30) is None
    )
    ctx = _sample(1)
    for slot in range(25, 30):
        active[first.KEY] = first.waited(
            active, _snapshot(slot, 1), _quote(ctx, slot, 60005), _quote(ctx, slot, 59995, 40), slot
        )
    fresh = _quote(ctx, 30, 59995, 40)
    fresh.pop("observed_execution_fee_evidence")
    assert first.waited(active, _snapshot(30, 1), _quote(ctx, 30, 60005), fresh, 30) is None
    assert (
        first.waited(active, _snapshot(30, 1), _quote(ctx, 30, 60300), _quote(ctx, 30, 59995, 40), 30) is None
    )


def test_draft_selection_and_replay_bind_the_same_observation():
    from tests.test_scenario_holding_choices import held, recorded
    from live.scenario_review_guard import guard_review
    from live.scenario_preview import response_contract
    from live.scenario_demo_policy import CALCULATED_REVIEW_MODE
    from live.scenario_provenance import review_policy_binding, _manifest

    ctx = held()
    _, plain, _ = recorded(ctx)
    ctx[first.KEY] = dict(edge=59980)
    snapshot, calls, tape = recorded(ctx)
    assert len(calls) == 2
    for i, phase in enumerate(("candidate", "selection")):
        assert first.guidance(ctx, phase) in calls[i]["system_prompt"]
        assert "59980" not in plain[i]["system_prompt"]
        assert first.KEY not in calls[i]["user_prompt"]
    guard_review(snapshot, ctx, response_contract(ctx), tape, ctx, research_mode=CALCULATED_REVIEW_MODE)
    key = "live/scenario_first_break.py"
    assert review_policy_binding(research_mode=CALCULATED_REVIEW_MODE)["loaded_parity"][key] == "VERIFIED"
    assert _manifest()["loaded_code_checks"][key] == "VERIFIED"


@pytest.mark.parametrize("amount,lose_ack", [(None, False), (0.02, False), (None, True)])
def test_filled_reduction_does_not_repeat_after_restart(tmp_path, amount, lose_ack):
    import json
    from live.scenario_broker import ScenarioDemoBroker, BrokerNotReady
    from tests import test_scenario_execution as execution
    from tests.test_scenario_immediate_reduce_execution import held, reduction, auto_fill, market_posts
    from live.scenario_immediate_reduce import context

    broker, exchange = held(execution.live.__wrapped__(tmp_path))
    payload = reduction(broker)
    state = broker._recovery_state()
    active = state["active"]
    active["revision"] = 2
    first.remember_reduction(active, dict(positions=[dict(quantity=0.1)]), dict(payload, revision=2), 61)
    broker.conn.execute("UPDATE llm_scenario_state SET body=? WHERE id=1", (json.dumps(state),))
    broker.conn.commit()
    auto_fill(exchange, amount=amount, lose_ack=lose_ack)
    if lose_ack:
        with pytest.raises(BrokerNotReady, match="submission_unknown"):
            broker.execute(payload, "r1")
    else:
        broker.execute(payload, "r1")
    restarted = ScenarioDemoBroker(
        broker.conn, session=exchange, expected_main_uid="123", clock=broker.clock, execution_enabled=True
    )
    restarted.reconcile()
    status = context(restarted, restarted._active())
    assert status["immediate_reduce_available"]
    assert len(market_posts(exchange)) == 1
    remaining = float(exchange.size)
    assert remaining == pytest.approx(0.1 - (amount or 0.05))
    assert sum(
        float(x["request"]["qty"])
        for x in restarted.children()
        if x["kind"] == "tp" and x["status"] == "LIVE"
    ) == pytest.approx(remaining)
    current = holding()
    current.update(scenario_id="s1", revision=2, positions=[dict(quantity=remaining, price=100)], **status)
    assert "REDUCE" in response_schema(current)["properties"]["action"]["enum"]
    first.present(restarted._active(), current, 62)
    actions = response_schema(current)["properties"]["action"]["enum"]
    assert "REDUCE" not in actions and "EXIT" in actions and "ADJUST" in actions
    assert len(market_posts(exchange)) == 1


def test_untrusted_broker_cannot_enable_advice(tmp_path):
    from tests.test_scenario_review_runtime import runtime

    rt, broker, calls = runtime(tmp_path, candidate_action="EXIT", empty=True)
    broker.ctx[first.KEY] = {"edge": 59980}
    assert rt.first_break is None
    assert rt.tick()["status"] == "wait"
    assert first.KEY not in calls[0]["user_prompt"]
    assert "59980" not in calls[0]["system_prompt"]
    assert not broker.executed


def test_confirmed_wait_consumes_earliest_signal_without_reusing_an_old_mark():
    active, ctx = _armed()
    initial = _quote(ctx, 31, 59890)
    fresh = _quote(ctx, 31, 59880, 40)
    first.present(active, initial, 31)
    assert first.KEY in initial
    assert first.waited(active, _snapshot(31, 1), initial, fresh, 31) is None
    bounced = _quote(ctx, 31, 60002, 40)
    assert first.waited(active, _snapshot(31, 1), initial, bounced, 31)["last"] == 31
    assert not first.confirmed(initial, bounced, dict(action="REDUCE", reduce_fraction=0.5))


def _split_case(sign):
    import sqlite3
    import json

    def frame(slot, price):
        snap = _snapshot(slot, sign)
        bar = snap['timeframes']['30m']
        last = bar['ma_path']['confirmed_points'][-1]
        last.update(high=60010, low=59990, close=60000)
        bar['forming'] = dict(open_time_ms=7200000, observed_at_ms=snap['as_of_ms']-500,
                              is_confirmed=False, ohlcv=dict(high=60030, low=59970, close=price))
        return snap

    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE llm_scenario_decisions(slot, snapshot, context)')
    origin = frame(24, 60000+sign*20)
    origin['as_of_ms'] -= 15000
    origin['timeframes']['30m']['forming']['observed_at_ms'] -= 15000
    opened = dict(scenario_id=None, input_id='original', positions=[], pending_entries=[],
                  account_captured_at=7204, mark_price=60000)
    conn.execute("INSERT INTO llm_scenario_decisions VALUES(24,?,?)", (json.dumps(origin), json.dumps(opened)))
    return conn, frame(25, 60000-sign*20), _quote(_sample(sign), 25, 60000-sign*20)


@pytest.mark.parametrize("sign", [1, -1])
def test_extension_review_only_narrows_reduction_and_keeps_exit(sign):
    from live import scenario_extension_review as ext
    conn, snap, ctx = _split_case(sign)
    before = deepcopy(ctx)
    ext.present(conn, snap, ctx, 25, .5)
    assert ctx[ext.KEY]['edge'] == 60000 + sign * 10
    assert ctx["holding_comparison_fraction"] == .5
    assert response_schema(ctx) == response_schema(before)
    fresh = _quote(before, 25, 60000-sign*25, 40)
    cut = dict(action="REDUCE", reduce_fraction=.5)
    assert ext.confirmed(ctx, fresh, cut)
    assert not ext.confirmed(ctx, fresh, dict(cut, reduce_fraction=.6))
    assert not ext.confirmed(ctx, _quote(before, 25, 60000+sign*20, 40), cut)
    assert not ext.confirmed(ctx, dict(fresh, positions=[]), cut)
    assert ext.confirmed(ctx, {}, dict(action="EXIT"))
    assert ext.confirmed(ctx, {}, dict(action="WAIT"))
    assert ext.confirmed(before, {}, cut)


@pytest.mark.parametrize('case', ['continued', 'next_bar', 'stale', 'changed', 'no_quota',
                                  'unverified', 'quarantine', 'unprotected', 'failed', 'other_slot'])
def test_extension_does_not_disturb_normal_or_unverified_holds(case):
    from live import scenario_extension_review as ext
    conn, snap, ctx = _split_case(-1)
    bar = snap['timeframes']['30m']['forming']
    if case == 'continued':
        bar['ohlcv']['low'] -= 10
    elif case == 'next_bar':
        bar['open_time_ms'] += 1800000
    elif case == 'stale':
        bar['observed_at_ms'] -= 300000
    elif case == 'changed':
        ctx['current_plan']['input_id'] = 'other'
    elif case == 'no_quota':
        ctx['target_status'].clear()
    elif case == 'unverified':
        ctx['entry_thesis']['status'] = 'UNKNOWN'
    elif case == 'quarantine':
        ctx['management_quarantine'] = True
    elif case == 'unprotected':
        ctx['protection_ok'] = False
    elif case == 'failed':
        ctx['entry_contract_observation']['status'] = 'FAILED'
    before = deepcopy(ctx)
    ext.present(conn, snap, ctx, 26 if case == 'other_slot' else 25, .5)
    assert ctx == before


def test_extension_review_setting_is_optional():
    for raw in (None, '', '0', '1', 'NaN', 'oops'):
        assert decision_protection_options({'BTC_EXTENSION_REVIEW_FRACTION': raw})['extension_fraction'] is None
    assert decision_protection_options({'BTC_EXTENSION_REVIEW_FRACTION': '.5'})['extension_fraction'] == .5
