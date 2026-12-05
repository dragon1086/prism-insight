from copy import deepcopy
from functools import partial
import json
from types import SimpleNamespace

import pytest

from analysis.scenario_review_tape import record_review, replay_review
from live.scenario_calculated_review import research_review
from live.scenario_goal_layout_evidence import examples_for_layouts
from live.scenario_preview import response_contract
from tests.test_scenario_entry_plans import sample
from tests.test_scenario_review_guard import wire


def source(context, prices):
    return dict(input_id=context["input_id"], decision_slot=10, as_of_ms=3000000,
                snapshot_sha256="a"*64, levels={
                    key:dict(price=value, open_time_ms=0, observed_at_ms=3000000)
                    for key,value in prices.items()})


@pytest.mark.parametrize("side,sign", [("LONG", 1), ("SHORT", -1)])
def test_goal_examples_use_same_prices_and_require_correct_boundary(side, sign):
    ctx = dict(entry_contract_version=2, input_id="input", minimum_quantity=.001, quantity_step=.001,
               prepared_entry_plans_version=1)
    ctx["entry_goal_source"] = source(ctx, {
        "1w.forming.ma10":100+21*sign, "1h.confirmed.ma10":100+19*sign,
        "30m.confirmed.ma35":100+20*sign, "15m.confirmed.ma10":100+20*sign})
    menu = {"layouts": [dict(id="plan-a", side=side, entry_price=100,
        take_profits=[dict(id="near",price=100+10*sign), dict(id="far",price=100+20*sign)],
        sizing_examples=[dict(target_indices=[0,1], target_fractions=[.2,.8], quantity=.01)])]}
    original = deepcopy((menu, ctx))
    [row] = examples_for_layouts(menu, ctx)
    assert row["layout_id"] == "plan-a"
    assert row["examples"]["BOUNDED_BEFORE"]["reference"] == dict(frame="1w",phase="forming",ma="ma10")
    assert row["examples"]["REFERENCE_EXTENSION"]["reference"] == dict(frame="1h",phase="confirmed",ma="ma10")
    assert row["examples"]["REFERENCE_EXTENSION"]["target_ids"] == ["near","far"]
    assert (menu, ctx) == original


def test_goal_examples_only_change_draft_input_and_original_wait_remains_valid(monkeypatch):
    snapshot, common, structure = sample()
    common.update(entry_contract_version=2, discretionary_wait_at_ms=9_000_000)
    monkeypatch.setattr("live.scenario_wait_followup.confirmed_changes",
                        lambda *_: {"wait_as_of_ms": 9_000_000})
    common["entry_goal_source"] = source(common, {"1w.forming.ma10":80., "1h.confirmed.ma10":95.})
    monkeypatch.setattr("live.scenario_calculated_review.build_ma_structure_context", lambda *_: structure)
    monkeypatch.setattr("live.scenario_calculated_review.prepare_goal_source", lambda *_: None)
    review = partial(research_review, research_mode="economic-reject-calculated-v1")

    def record(enabled):
        ctx = dict(common, prepared_entry_goal_examples=enabled)
        requests = []
        def generate(**request):
            requests.append(request)
            p = wire(ctx, "WAIT")
            p.update(expires_at=ctx["now"]+60, entry_contract=None, thesis_assessment=None)
            return SimpleNamespace(text=json.dumps(dict(
                wait_proposal=p, candidates=[], no_candidate_reason="No supported trade.")))
        contract = response_contract(ctx)
        tape = record_review(review, snapshot, ctx, contract, generate=generate,
                             record=lambda _:None, clock=lambda:ctx["now"])
        outcome = tape["outcome"]
        assert outcome["status"] == "COMPLETE", outcome
        assert outcome["result"]["selected"]["raw_proposal"]["action"] == "WAIT"
        assert replay_review(tape, review, snapshot, ctx, contract) == outcome
        [req] = requests
        return req

    old, new = record(False), record(True)
    old_payload, new_payload = (json.loads(req.pop("user_prompt")) for req in (old,new))
    assert new_payload.pop("prepared_entry_goal_examples")["layouts"]
    assert new_payload == old_payload
    assert old == new



def test_goal_examples_are_pinned_in_native_replay_contract():
    from analysis.scenario_replay import contract_for
    from tests.test_scenario_replay import inputs

    bundle, _ = inputs()
    args = (bundle, "OHLC", 1., 10000.)
    with pytest.raises(ValueError, match="goal_examples_require_prepared_entry_plan_profile"):
        contract_for(*args, prepared_entry_goal_examples=True)
    old = contract_for(*args, policy_profile="deployed-entry-plans-v5")
    new = contract_for(*args, policy_profile="deployed-entry-plans-v5", prepared_entry_goal_examples=True)
    assert new["broker_flags"].pop("prepared_entry_goal_examples") is True
    assert old["broker_flags"] == new["broker_flags"]
