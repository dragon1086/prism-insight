from copy import deepcopy
from functools import partial
import json
from types import SimpleNamespace

import pytest

from analysis.scenario_review_tape import record_review, replay_review
from live.scenario_calculated_review import research_review
from live.scenario_contract import _matches
from live.scenario_preview import response_contract
from live.scenario_wait_followup import BAR_MS, confirmed_changes
from tests.test_scenario_entry_plans import sample
from tests.test_scenario_review_guard import wire


def inputs():
    snapshot, context, _ = sample()
    as_of = snapshot["as_of_ms"]
    half = BAR_MS["30m"]
    context["entry_convergence"] = {"status": "ALLOWED"}
    context["discretionary_wait_at_ms"] = as_of // half * half - 1_000
    for frame, width in BAR_MS.items():
        end = as_of // width * width
        snapshot.setdefault("timeframes", {}).setdefault(frame, {})["ma_path"] = {"confirmed_points": [
            dict(close_time_ms=end-width, is_confirmed=True, close=99., ma10=100., ma35=101.),
            dict(close_time_ms=end, is_confirmed=True, close=97., ma10=99., ma35=101.),
        ]}
    return snapshot, context


def test_followup_compares_latest_closed_primary_bars_since_wait():
    snapshot, context = inputs()
    now = snapshot["as_of_ms"]
    before = deepcopy((snapshot, context))
    hint = confirmed_changes(snapshot, context)
    assert hint["frame_priority"] == ["1h", "30m"]
    assert hint["confirmed"]["30m"] == dict(
        before_close_ms=now//BAR_MS["30m"]*BAR_MS["30m"]-BAR_MS["30m"],
        latest_close_ms=now//BAR_MS["30m"]*BAR_MS["30m"],
        close_change=-2., ma10_minus_ma35_before=-1., ma10_minus_ma35_latest=-2.,
        price_position=None)
    assert (snapshot, context) == before


@pytest.mark.parametrize("damage", ["stale", "same_bar", "first_observation",
    "ineligible_recovery", "pending", "holding", "unverified", "duplicate"])
def test_unsafe_or_unverified_followup_is_absent(damage):
    snapshot, context = inputs()
    now = snapshot["as_of_ms"]
    points = snapshot["timeframes"]["30m"]["ma_path"]["confirmed_points"]
    if damage == "stale":
        context["discretionary_wait_at_ms"] = now-BAR_MS["30m"]-1
    elif damage == "same_bar":
        snapshot["as_of_ms"] = context["discretionary_wait_at_ms"]+1
    elif damage == "first_observation":
        context["recovery"] = dict(first_observation=True, eligible=False)
    elif damage == "ineligible_recovery":
        context["recovery"] = dict(first_observation=False, eligible=False)
    elif damage == "pending":
        context["pending_entries"] = [{"id": "unsettled"}]
    elif damage == "holding":
        context["positions"] = [{"quantity": 1}]
    elif damage == "unverified":
        points[-1]["is_confirmed"] = False
    elif damage == "duplicate":
        points.append(points[-1].copy())
    assert confirmed_changes(snapshot, context) is None


def test_draft_only_followup_has_identical_schema_and_can_still_wait():
    snapshot, candidate = inputs()
    baseline = dict(candidate)
    baseline.pop("discretionary_wait_at_ms")

    def record(context):
        calls = []

        def generate(**request):
            schema = request["response_schema"]
            calls.append((json.loads(request["user_prompt"]), schema))
            proposal = wire(context, "WAIT")
            proposal["expires_at"] = context["now"] + 60
            payload = dict(wait_proposal=proposal, candidates=[], no_candidate_reason="No qualified new setup.")
            assert _matches(payload, schema)
            return SimpleNamespace(text=json.dumps(payload))

        review = partial(research_review, research_mode="economic-reject-calculated-v1")
        contract = response_contract(context)
        tape = record_review(review, snapshot, context, contract, generate=generate,
                             record=lambda event: None, clock=lambda: context["now"])
        result = tape["outcome"]
        assert result["status"] == "COMPLETE", result
        assert result["result"]["selected"]["raw_proposal"]["action"] == "WAIT"
        assert replay_review(tape, review, snapshot, context, contract) == result
        [call] = calls
        return call

    base_input, base_schema = record(baseline)
    candidate_input, candidate_schema = record(candidate)
    assert candidate_input.pop("wait_followup") == confirmed_changes(snapshot, candidate)
    assert candidate_input == base_input
    assert candidate_schema == base_schema
