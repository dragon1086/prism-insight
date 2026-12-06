from copy import deepcopy

import pytest

from live.scenario_prepared_entry_room import prepared_reaction_evidence
from tests.test_scenario_entry_plans import sample


def case(sign):
    _, ctx, _ = sample()
    now = 7_200_000
    snapshot = {"valid": True, "as_of_ms": now, "timeframes": {}}
    side = "LONG" if sign > 0 else "SHORT"
    for frame, width in (("1h", 3_600_000), ("30m", 1_800_000)):
        points = [
            dict(is_confirmed=True, close_time_ms=now-(2-i)*width, close=100+sign*(i-2),
                 ma10=100+sign*(4-i), ma35=100,
                 high=100.2+i*.4, low=99.8-i*.4)
            for i in range(3)
        ]
        snapshot["timeframes"][frame] = dict(ma_path=dict(confirmed_points=points))
    snapshot["timeframes"]["30m"]["volume_4d_30m"] = dict(latest_closed_over_overall_median=.54)
    layout = dict(id="plan-a", side=side, entry_kind="CURRENT_LIMIT", entry_price=100,
        hard_stop=100-4*sign, take_profits=[{"price":100+7*sign}], sizing_examples=[{"quantity":.01}])
    return snapshot, ctx, layout


@pytest.mark.parametrize("sign", [1,-1])
def test_room_is_costed_on_both_sides_as_advice(sign):
    snapshot, context, layout = case(sign)
    before = deepcopy((snapshot, context, layout))
    [row] = prepared_reaction_evidence(snapshot, context, [layout])
    assert row["side"] == layout["side"] and row["layout_id"] == "plan-a"
    assert row["near_payoff_ratio"] < 1
    assert (snapshot, context, layout) == before


@pytest.mark.parametrize("variant", ["volume", "stale", "opposing", "holding", "old_stop", "conditional"])
def test_missing_or_unrelated_evidence_keeps_original_menu(variant):
    snapshot, context, layout = case(-1)
    frames = snapshot["timeframes"]
    if variant == "volume":
        frames["30m"]["volume_4d_30m"]["latest_closed_over_overall_median"] = 1
    elif variant == "stale":
        frames["1h"]["ma_path"]["confirmed_points"][-1]["is_confirmed"] = False
    elif variant == "opposing":
        frames["30m"]["ma_path"]["confirmed_points"][-1]["close"] = 110
    elif variant == "holding":
        context["positions"] = [{"quantity":.01}]
    elif variant == "old_stop":
        layout["hard_stop"] = 99
    else:
        layout["entry_kind"] = "BREAKOUT_TRIGGER"
    assert not prepared_reaction_evidence(snapshot, context, [layout])


def test_live_adapter_enables_room_evidence_without_a_new_review_mode(monkeypatch):
    from live import scenario_review_adapter, scenario_runner

    observed = {}
    def adapter(**kwargs):
        observed.update(kwargs)
        return lambda *args, **options: "review"

    monkeypatch.setattr(scenario_review_adapter, "make_calculated_review_proposer", adapter)
    assert scenario_runner.operational_calculated_propose({}, {}, record=lambda _: None) == "review"
    assert observed["prepared_reaction_room_enabled"] is True
    assert observed["research_mode"] == scenario_runner.CALCULATED_REVIEW_MODE


def test_native_replay_pins_explicit_room_evidence():
    from analysis.scenario_replay import contract_for
    from tests.test_scenario_replay import inputs

    bundle, _ = inputs()
    keys = (bundle, "OHLC", 1., 10000.)
    with pytest.raises(ValueError, match="reaction_room_requires_prepared_entry_plan_profile"):
        contract_for(*keys, prepared_reaction_room=True)
    baseline = contract_for(*keys, policy_profile="deployed-entry-plans-v5")
    candidate = contract_for(*keys, policy_profile="deployed-entry-plans-v5", prepared_reaction_room=True)
    assert candidate.pop("prepared_reaction_room") is True
    assert baseline == candidate
