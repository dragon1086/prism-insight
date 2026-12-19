"""Confirmed sizing across model selection, fresh validation and persisted demo intent."""
from copy import deepcopy
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace

import pytest

from live.scenario_demo_policy import decision_protection_options, CALCULATED_REVIEW_MODE
from live.scenario_model_input import restore_model_input
from live.scenario_review_adapter import make_calculated_review_proposer
from live.scenario_risk_allocation import allocate_entry_risk, bind_breakout_cap
from live.scenario_runtime import ScenarioRuntime
from tests.test_scenario_entry_contract_wire import definition
from tests.test_scenario_review_runtime import Broker, wire, model_receipt_hash

NOW = 1800000000
KEY = "BTC_BREAKOUT_SIZE_TRIAL"


def option():
    return decision_protection_options({KEY: f"{NOW-300}:{NOW+300}:0.5:0.001"})["size_trial"]


def snapshot(d=1):
    def frame(width, closes, gaps):
        points = []
        for i, (c, g) in enumerate(zip(closes, gaps, strict=True)):
            end = NOW * 1000 - (2-i)*width
            price = 100+d*(c-100)
            points.append(dict(is_confirmed=True, open_time_ms=end-width, close_time_ms=end,
                               close=price, high=price+1, low=price-1, ma10=100+d*g, ma35=100))
        return dict(status="ok", ma_path=dict(status="available", confirmed_points=points,
            confirmed_gap=dict(state="WIDENING" if gaps[-1]>gaps[-2] else "NARROWING")))
    return dict(as_of_ms=NOW*1000, valid=True, timeframes={
        "1h": frame(3600000, [90, 93, 98], [1, 2, 3]),
        "30m": frame(1800000, [93, 95, 98], [3, 2, 1])})


@pytest.mark.parametrize("bad", [None, "", "1:1:.5:.1", "1:2:NaN:.3", "2:3:.4:-1", "2:3:1:.1", "2:3:.5:0"])
def test_default_off(bad):
    assert decision_protection_options({KEY: bad})["size_trial"] is None


@pytest.mark.parametrize("d", [1, -1])
def test_symmetry_and_no_reallocation(d):
    ctx = Broker(NOW).context()
    p = dict(action="OPEN", side="LONG" if d == 1 else "SHORT", confidence=.7, hard_stop=100-10*d,
             entries=[dict(id="e", price=100, allocation_fraction=.5)],
             take_profits=[dict(id="tp", price=100+20*d, fraction=.5)])
    old = allocate_entry_risk(p, ctx)[0]["entries"][0]["quantity"]
    bind_breakout_cap(option(), {}, snapshot(d), ctx, NOW)
    plan, receipt = allocate_entry_risk(p, ctx)
    assert receipt["breakout_size"]["original"] == old
    assert Decimal(str(plan["entries"][0]["quantity"])) == Decimal(str(old)) / 2 // Decimal(".001") * Decimal(".001")
    assert "quantity" not in p["entries"][0]
    for patch in (dict(action="ADJUST"), dict(entries=[dict(p["entries"][0], trigger_price=100)]),
                  dict(entries=[dict(p["entries"][0], price=100-d)])):
        assert "breakout_size" not in allocate_entry_risk(dict(p, **patch), ctx)[1]


@pytest.mark.parametrize("case", ["future", "unconfirmed", "strong", "used", "active", "handoff", "recovery", "expired", "gap"])
def test_boundaries(case):
    snap, ctx, state = snapshot(), Broker(NOW).context(), {}
    points = snap["timeframes"]["30m"]["ma_path"]["confirmed_points"]
    if case == "future": points[-1]["close_time_ms"] += 1800000
    if case == "unconfirmed": points[-2]["is_confirmed"] = False
    if case == "strong": points[-1]["high"] = points[-1]["close"]
    if case == "used": state["breakout_size_attempt"] = {}
    if case == "active": state["active"] = {"revision": 1}
    if case == "handoff": state["pending_plan_handoff"] = {"slot": 1}
    if case == "recovery": ctx["recovery_observing"] = True
    if case == "gap": points[0]["ma10"] = 101
    bind_breakout_cap(option(), state, snap, ctx, NOW+300 if case == "expired" else NOW)
    assert "breakout_cap" not in ctx


def test_two_phase_demo_saves_only_selected_size(tmp_path):
    broker = Broker(NOW)
    conn = sqlite3.connect(tmp_path / "trial.db")
    captured, selected = {}, {}

    def generate(**request):
        body = restore_model_input(json.loads(request["user_prompt"]))
        if "selection_token" in request["response_schema"]["properties"]:
            chosen = body["calculated_candidates"]["candidates"][0]
            selected.update(chosen)
            result = dict(selection_token=f"{chosen['id']}:{model_receipt_hash(chosen)}", rationale="검산 확인")
        else:
            plan = dict(wire(captured, "OPEN"), entry_contract=definition(), thesis_assessment=None)
            plan["entry_contract"]["explicit_failure"]["price"] = 94
            plan["entries"][0].pop("quantity")
            plan["entries"][0]["allocation_fraction"] = .5
            wait = dict(wire(captured, "WAIT"), entry_contract=None, thesis_assessment=None)
            result = dict(wait_proposal=wait, candidates=[plan], no_candidate_reason="")
        return SimpleNamespace(text=json.dumps(result))

    adapter = make_calculated_review_proposer(generate=generate, clock=lambda: NOW, research_mode=CALCULATED_REVIEW_MODE)

    def propose(s, c, *, record):
        captured.update(deepcopy(c))
        return adapter(s, c, record=record)

    runtime = ScenarioRuntime(conn, broker, None, snapshot, clock=lambda: NOW,
        calculated_review_enabled=True, entry_contract_enabled=True, convergence_entry_enabled=True,
        calculated_review_propose=propose, research_review_mode=CALCULATED_REVIEW_MODE, size_trial=option())
    result = runtime.tick()
    assert result["status"] == "intent_pending", result
    assert selected and len(broker.executed) == 1
    state = runtime.state()
    attempt = state["breakout_size_attempt"]
    assert state["active"]["breakout_sized"]
    assert broker.executed[0]["entries"][0]["quantity"] == attempt["quantity"] < attempt["original"]
