"""Recovery study must use as-of execution evidence and stay order-free."""

from copy import deepcopy
from decimal import Decimal
import json
import sqlite3

import pytest

from analysis.scenario_residual_protection import evaluate_wait, review
from live.scenario_review_storage import review_storage

T = 1800000000
SLOT = T // 300


def sample(d, second=False):
    now = T + (1800 if second else 0)
    side = "LONG" if d == 1 else "SHORT"
    ctx = dict(
        scenario_id="s",
        input_id="i",
        revision=2,
        now=now + 2,
        account_captured_at=now + 1,
        account_version="a",
        side=side,
        positions=[dict(quantity=1, price=100)],
        accounting_status="confirmed",
        legacy_fenced=False,
        protection_ok=True,
        pending_entries=[],
        unknown_intents=False,
        entry_contract_status="REGISTERED",
        price_tick=0.1,
        entry_contract_observation=dict(status="INTACT"),
        previous_hard_stop=100 - 10 * d,
        recorded_scenario_net=-2,
        mark_price=100 + 3 * d,
        observed_execution_fee_evidence=dict(
            status="AVAILABLE",
            basis="HISTORICAL_VERIFIED_EXECUTIONS",
            source_sha256="1" * 64,
            rates={
                "TAKER": dict(earliest_at=T - 60, latest_at=T - 10, minimum=0.0005, maximum=0.0005, count=1)
            },
        ),
    )
    p = dict(
        input_id="i",
        scenario_id="s",
        revision=3,
        action="WAIT",
        cancel_entry_ids=[],
        thesis_assessment={"status": "INTACT"},
        expires_at=now + 90,
    )
    recheck = dict(
        active=dict(scenario_id="s", side=side, revision=2, hard_stop=100 - 10 * d),
        breaker=dict(blocked=False),
        input_id="i",
        input_account_version="a",
        input_state_version=5,
        current_state_version=5,
        recovery_observing_requested=False,
        context=dict(deepcopy(ctx), account_captured_at=now + 8),
    )
    frames = {}
    for frame, period in [("1h", 3600), ("30m", 1800)]:
        bars = []
        for offset in [1, 0]:
            end = (now // period - offset) * period
            low, high = (95, 105) if end <= T else sorted((100 + d, 100 + 6 * d))
            bars.append(
                dict(
                    is_confirmed=True,
                    close_time_ms=end * 1000,
                    low=low,
                    high=high,
                    close=100 + d * (4 if end == T else 2),
                )
            )
        frames[frame] = {"ma_path": {"confirmed_points": bars}}
    snap = dict(valid=True, as_of_ms=now * 1000, timeframes=frames)
    fills = [
        ((T - 3000) * 1000, "entry", d, Decimal(2), Decimal(100)),
        ((T - 300) * 1000, "reduce", -d, Decimal(1), Decimal(100 - d)),
    ]
    return snap, ctx, p, recheck, now + 10, fills


@pytest.mark.parametrize("side", [-1, 1])
def test_symmetric_levels_are_outside_range(side):
    first = evaluate_wait(*sample(side), slippage_bps=5)
    second = evaluate_wait(*sample(side, True), slippage_bps=5)
    assert not first["reversal"] and second["reversal"]
    assert float(first["price"]) == 100 - side * 5.1
    assert side * (float(second["price"]) - 100) > 0
    assert side * (float(second["price"]) - float(first["price"])) > 0


@pytest.mark.parametrize(
    "kind",
    [
        "fill",
        "quantity",
        "stale",
        "identity",
        "unconfirmed",
        "future",
        "gap",
        "account",
        "changed",
        "fee",
        "unknown",
        "mismatch",
        "blocked",
        "action",
    ],
)
def test_invalid_evidence(kind):
    s, c, p, r, at, f = sample(1)
    if kind == "fill":
        f.append((T * 1000 + 1, "tp", -1, 1, 101))
    if kind == "quantity":
        f.pop()
    if kind == "stale":
        r["context"]["account_captured_at"] -= 20
    if kind == "identity":
        r["input_id"] = "other"
    if kind == "unconfirmed":
        s["timeframes"]["1h"]["ma_path"]["confirmed_points"][-1]["is_confirmed"] = False
    if kind == "future":
        s["timeframes"]["30m"]["ma_path"]["confirmed_points"][-1]["close_time_ms"] += 1800000
    if kind == "gap":
        s["timeframes"]["1h"]["ma_path"]["confirmed_points"].pop()
    if kind == "account":
        r["context"]["account_version"] = "other"
    if kind == "changed":
        r["context"]["recorded_scenario_net"] = -4
    if kind == "fee":
        c["observed_execution_fee_evidence"] = {}
    if kind == "unknown":
        r["context"]["unknown_intents"] = True
    if kind == "mismatch":
        s["timeframes"]["1h"]["ma_path"]["confirmed_points"][-1]["close"] = 102
    if kind == "blocked":
        r["breaker"]["blocked"] = True
    if kind == "action":
        p["action"] = "EXIT"
    with pytest.raises(ValueError):
        evaluate_wait(s, c, p, r, at, f, slippage_bps=5)


def test_never_widen_or_use_later_fills():
    s, c, p, r, at, f = sample(-1)
    ref = evaluate_wait(s, c, p, r, at, f, slippage_bps=5)
    f.append(((at + 1) * 1000, "exit", 1, 1, 101))
    assert evaluate_wait(s, c, p, r, at, f, slippage_bps=5) == ref
    c["previous_hard_stop"] = r["active"]["hard_stop"] = r["context"]["previous_hard_stop"] = 102
    assert evaluate_wait(s, c, p, r, at, f, slippage_bps=5) is None


def test_database_review_is_read_only_and_bounded(tmp_path):
    path = tmp_path / "test.sqlite"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE llm_scenario_decisions(slot, snapshot, context, proposal, outcome);
        CREATE TABLE llm_scenario_children(scenario_id, kind, order_id, evidence);
        CREATE TABLE llm_scenario_recovery_events(slot, scenario_id, kind, body, observed_at);
    """)
    db.execute(
        "INSERT INTO llm_scenario_decisions(slot,proposal) VALUES(?,?)",
        (SLOT - 10, json.dumps(dict(action="OPEN", scenario_id="s"))),
    )
    for second in [False, True]:
        s, c, p, r, at, f = sample(-1, second)
        slot = s["as_of_ms"] // 300000
        db.execute(
            "INSERT INTO llm_scenario_decisions VALUES(?,?,?,?,?)",
            (slot, *(review_storage(json.dumps(v)) for v in (s, c, p, dict(status="wait")))),
        )
        db.execute(
            "INSERT INTO llm_scenario_recovery_events VALUES(?,?,?,?,?)",
            (slot, "s", "RECHECK", json.dumps(r), at),
        )
    for t, kind, d, q, px in f:
        execution = dict(
            orderId=kind,
            execId=kind,
            execType="Trade",
            execTime=str(t),
            execQty=str(q),
            execPrice=str(px),
            symbol="BTCUSDT",
            side="Buy" if d == 1 else "Sell",
        )
        db.execute(
            "INSERT INTO llm_scenario_children VALUES(?,?,?,?)",
            ("s", kind, kind, json.dumps(dict(executions=[execution]))),
        )
    db.commit()
    db.close()
    original = path.read_bytes()
    early = review(path, SLOT - 10, SLOT, slippage_bps=5)
    later = review(path, SLOT - 10, SLOT + 6, slippage_bps=5)
    assert early["orders_submitted"] == 0 and later["execution_authorized"] is False
    assert not later["missing"] and len(later["steps"]) == 2
    assert early["steps"] == later["steps"][:1]
    assert path.read_bytes() == original
    with sqlite3.connect(path) as edit:
        edit.execute("UPDATE llm_scenario_decisions SET proposal=NULL, outcome=NULL WHERE slot>=?", (SLOT,))
    edit.close()
    without_model = path.read_bytes()
    offline = review(path, SLOT - 10, SLOT + 6, slippage_bps=5, mechanical=True)
    assert offline["steps"] == later["steps"]
    assert offline["orders_submitted"] == 0 and not offline["execution_authorized"]
    assert not review(path, SLOT - 10, SLOT + 6, slippage_bps=5)["steps"]
    assert path.read_bytes() == without_model


def trial(d=1):
    from types import SimpleNamespace
    from live.scenario_execution import ScenarioExecution
    from live.scenario_profit_protection import apply_residual

    snap, ctx, proposal, check, now, fills = sample(d)
    clock = [now]
    fresh = check["context"]
    for c in (ctx, fresh):
        c.update(
            quantity_step=0.1,
            new_risk_blocked=False,
            input_id="i",
            immediate_reduce_available=True,
            immediate_reduce_result=dict(status="COMPLETE"),
        )
    active = check["active"]
    active["created_at"] = T - 4000
    state = dict(version=5, active=active, breaker=check["breaker"])
    children = []
    for t, kind, direction, qty, px in fills:
        execution = dict(
            execTime=str(t),
            orderId=kind,
            symbol="BTCUSDT",
            execType="Trade",
            execId=kind,
            side="Buy" if direction == 1 else "Sell",
            execQty=str(qty),
            execPrice=str(px),
        )
        children.append(
            dict(
                kind=kind,
                scenario_id="s",
                status="TERMINAL",
                order_id=kind,
                evidence=dict(executions=[execution]),
            )
        )
    stop = active["hard_stop"]
    account = dict(
        position=dict(size=1, side="Buy" if d == 1 else "Sell", stopLoss=stop),
        account_version="a",
        legacy_fenced=False,
        captured_at=now,
        mark_price=100 + d * 3,
        open_orders=[
            dict(
                stopOrderType="StopLoss",
                triggerBy="MarkPrice",
                orderType="Market",
                reduceOnly=True,
                triggerPrice=stop,
                qty="1",
                side="Sell" if d == 1 else "Buy",
            )
        ],
    )
    writes, persisted = [], []

    class Broker(ScenarioExecution):
        execution_enabled = True
        environment = "demo"
        lane = "MAIN"

        def children(self, scenario):
            assert scenario == "s"
            return children

        def capture_account(self):
            return deepcopy(account)

        def _write(self, method, *, _before_send, _single_attempt, **params):
            assert _single_attempt and method == "set_trading_stop"
            assert params["slTriggerBy"] == "MarkPrice" and params["tpslMode"] == "Full"
            assert persisted[-1]["residual_protection_attempt"]["status"] == "ATTEMPTED"
            _before_send()
            writes.append(params)
            if self.lose_ack:
                raise TimeoutError()
            account["position"]["stopLoss"] = account["open_orders"][0]["triggerPrice"] = params["stopLoss"]

    broker = Broker()
    broker.lose_ack = False
    runtime = SimpleNamespace(
        broker=broker,
        clock=lambda: clock[0],
        _save=lambda s: persisted.append(deepcopy(s)),
        residual_window=(T - 5000, T + 5000),
        pre_target_protection=(Decimal(1), Decimal(".0005")),
    )

    def run():
        return apply_residual(runtime, state, snap, ctx, fresh, proposal, 5)

    return SimpleNamespace(**locals())


@pytest.mark.parametrize("d", [1, -1])
def test_one_tightening_in_window_even_after_restart(d):
    a = trial(d)
    assert a.run() == "pre_target_protection_confirmed"
    assert a.active["hard_stop"] == 100 - d * 5.1
    assert a.state["residual_protection_attempt"]["status"] == "CONFIRMED"
    assert len(a.writes) == 1
    a.state.clear()
    a.state.update(deepcopy(a.persisted[-1]))
    a.state["active"].pop("pre_target_protection")
    assert a.run() is None and len(a.writes) == 1


def test_unconfirmed_update_is_not_retried():
    a = trial()
    a.broker.lose_ack = True
    assert a.run() == "pre_target_protection_unconfirmed"
    assert a.persisted[-1]["residual_protection_attempt"]["status"] == "ATTEMPTED"
    assert a.run() is None and len(a.writes) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "disabled",
        "before",
        "expired",
        "wrong_lane",
        "identity",
        "active",
        "unknown",
        "fee",
        "increased",
        "partial",
        "stop",
        "quarantine",
        "unprotected",
        "failed",
        "block",
        "legacy",
        "fresh",
        "revision",
        "later",
        "duplicate",
        "unrelated",
        "bad_tick",
        "unsettled",
        "unrestored",
        "failed_reduction",
        "goal",
        "future_fill",
    ],
)
def test_trial_skips_unverified_updates(fault):
    a = trial()
    if fault == "disabled":
        a.runtime.residual_window = None
    if fault == "before":
        a.runtime.residual_window = (T - 5, T + 5000)
    if fault == "expired":
        a.runtime.residual_window = (T - 5000, T + 10)
    if fault == "wrong_lane":
        a.broker.lane = "other"
    if fault == "identity":
        a.account["account_version"] = "other"
    if fault == "active":
        a.active["scenario_id"] = "different"
    if fault == "unknown":
        a.children[1]["status"] = "UNKNOWN"
    if fault == "fee":
        a.fresh["observed_execution_fee_evidence"] = {}
    if fault == "increased":
        a.account["position"]["size"] = 2
    if fault == "partial":
        a.children[1]["kind"] = "partial_sl"
    if fault == "stop":
        a.account["position"]["stopLoss"] = 99
    if fault == "quarantine":
        a.ctx["management_quarantine_block"] = True
    if fault == "unprotected":
        a.account["open_orders"] = []
    if fault == "failed":
        a.proposal["thesis_assessment"]["status"] = "FAILED"
    if fault == "block":
        a.fresh["new_risk_blocked"] = True
    if fault == "legacy":
        a.account["legacy_fenced"] = True
    if fault == "fresh":
        a.fresh["account_captured_at"] -= 15
    if fault == "revision":
        a.state["version"] += 1
    if fault == "later":
        a.account["captured_at"] = T + 9999
    if fault == "duplicate":
        a.children.append(a.children[1])
    if fault == "unrelated":
        a.children[1]["scenario_id"] = "other"
    if fault == "bad_tick":
        a.fresh["price_tick"] = 0.2
    if fault == "unrestored":
        a.ctx["immediate_reduce_available"] = False
    if fault == "failed_reduction":
        a.fresh["immediate_reduce_result"] = {"status": "RESTORE_FAILED"}
    if fault == "goal":
        a.fresh["entry_goal_untrusted"] = True
    if fault == "future_fill":
        a.children[1]["evidence"]["executions"][0]["execTime"] = str((T + 20) * 1000)
    if fault == "unsettled":
        a.ctx["accounting_status"] = "partial"
    if fault == "active":
        a.broker.children = lambda _: a.children
    assert a.run() is None and not a.writes and not a.persisted


def test_deadline_checked_immediately_before_send():
    a = trial()

    def persist(s):
        a.persisted.append(deepcopy(s))
        a.clock[0] += 15

    a.runtime._save = persist
    assert a.run() == "pre_target_protection_unconfirmed"
    assert not a.writes
    assert a.state["residual_protection_attempt"]["status"] == "ATTEMPTED"


def test_demo_window_default_off_and_no_implicit_rearm():
    from live.scenario_demo_policy import decision_protection_options

    key = "BTC_RESIDUAL_PROTECTION_WINDOW"
    for value in (
        None,
        "",
        "0:9",
        "x:9",
        "4:2",
        "1:2:3",
        "1:1",
        "1:9999999999999999999999999999999999999999999",
    ):
        assert decision_protection_options({key: value})["residual_window"] is None
    assert decision_protection_options({key: "20:40"})["residual_window"] == (20, 40)


def test_native_wait_only_after_validation_and_durable_on_restart(tmp_path):
    from types import SimpleNamespace
    from live.scenario_runtime import ScenarioRuntime
    from live.scenario_review_adapter import make_calculated_review_proposer
    from live.scenario_demo_policy import decision_protection_options
    from tests.test_scenario_review_runtime import Broker, wire
    from tests.test_scenario_entry_contract_runtime import definition
    from tests.test_scenario_runtime import proposal, terminal

    obj = trial()
    broker = Broker(T - 4000)
    now = [T - 4000]
    path = tmp_path / "demo.sqlite"
    conn = sqlite3.connect(path)
    first = ScenarioRuntime(
        conn,
        broker,
        lambda s, c: dict(proposal(s, c), entry_contract=definition(), thesis_assessment=None),
        lambda: dict(valid=True, as_of_ms=now[0] * 1000),
        clock=lambda: now[0],
        entry_contract_enabled=True,
    )
    assert first.tick()["status"] == "intent_pending"
    now[0] = T + 10
    for child in obj.children:
        child["scenario_id"] = "scenario-1"
        child["evidence"]["executions"][0]["execQty"] = str(
            int(child["evidence"]["executions"][0]["execQty"]) / 2
        )
    broker.ctx.update(obj.ctx)
    broker.ctx.update(
        account_captured_at=now[0],
        positions=[dict(price=100, quantity=0.5)],
        entry_thesis=dict(
            status="VERIFIED", side="LONG", first_fill_at=T - 3000, observed_at=now[0], current_mark=103
        ),
    )
    broker.ctx.pop("scenario_id", None)
    broker.ctx.pop("input_id", None)
    broker.execution_enabled = True
    broker.children = lambda _: obj.children
    broker.capture_account = obj.broker.capture_account
    obj.account["position"]["size"] = 0.5
    broker._verify_protection = obj.broker._verify_protection
    broker._ensure_protection = obj.broker._ensure_protection
    broker.reconcile = lambda: dict(intents=[terminal()])
    captured = {}

    def generate(**request):
        data = dict(
            wire(captured, "WAIT"),
            entry_contract=None,
            thesis_assessment=dict(
                contract_id=captured["registered_entry_contract"]["contract_id"],
                status="INTACT",
                reason="test",
            ),
        )
        return SimpleNamespace(
            text=json.dumps(dict(wait_proposal=data, candidates=[], no_candidate_reason="observe"))
        )

    adapter = make_calculated_review_proposer(generate=generate, clock=lambda: now[0])

    def review_input(s, c, *, record):
        captured.update(deepcopy(c))
        return adapter(s, c, record=record)

    opts = decision_protection_options(
        dict(
            BTC_RESIDUAL_PROTECTION_WINDOW=f"{T - 5000}:{T + 5000}",
            BTC_PRE_TARGET_PROTECTION_TRIGGER_R="1",
            BTC_PRE_TARGET_PROTECTION_EXIT_SLIPPAGE_BPS="5",
        )
    )
    runtime = ScenarioRuntime(
        conn,
        broker,
        None,
        lambda: deepcopy(obj.snap),
        clock=lambda: now[0],
        entry_contract_enabled=True,
        convergence_entry_enabled=True,
        calculated_review_enabled=True,
        calculated_review_propose=review_input,
        **opts,
    )

    def save(s):
        obj.persisted.append(deepcopy(s))
        ScenarioRuntime._save(runtime, s)

    runtime._save = save
    outcome = runtime.tick()
    assert outcome.get("reason") == "pre_target_protection_confirmed", outcome
    assert len(obj.writes) == 1 and runtime.tick()["status"] == "duplicate_slot"
    conn.close()
    with sqlite3.connect(path) as reopened:
        state = json.loads(reopened.execute("SELECT body FROM llm_scenario_state").fetchone()[0])
        assert state["residual_protection_attempt"]["status"] == "CONFIRMED"
        assert state["active"]["hard_stop"] == 94.9


@pytest.mark.parametrize("side", [-1, 1])
def test_mechanical_residual_level_and_execution_permission_are_separate(side):
    from live.scenario_residual_protection import evaluate_residual

    snap, ctx, p, check, now, fills = sample(side)
    expected = evaluate_wait(snap, ctx, p, check, now, fills, slippage_bps=5)
    assert expected is not None
    assert evaluate_residual(snap, ctx, check, now, fills, slippage_bps=5) == expected
    with pytest.raises(ValueError, match="not_wait"):
        evaluate_wait(snap, ctx, dict(p, action="EXIT"), check, now, fills, slippage_bps=5)
    check["breaker"]["blocked"] = True
    with pytest.raises(ValueError, match="blocked"):
        evaluate_residual(snap, ctx, check, now, fills, slippage_bps=5)
