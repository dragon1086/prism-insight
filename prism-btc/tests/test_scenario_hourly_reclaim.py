"""The research evaluator must never authorize a mutation."""

from copy import deepcopy

import pytest

from analysis.scenario_hourly_reclaim import _candidate, HOUR, HALF, SLOT
from core.scenario_convergence import entry_convergence
from live.scenario_entry_contract import bind_contract
from live.scenario_entry_goal import canonical_goal, digest
from tests.test_scenario_fee_projection import evidence


def case(d=1) -> tuple[dict, dict, dict, dict, dict, dict, dict, dict]:
    side = "LONG" if d == 1 else "SHORT"
    hour = 3 * HOUR

    def point(x):
        return round(1000 + d * x, 2)

    def bar(end, width, close, gap, high=0.0):
        lo, hi = sorted((point(-15), point(high)))
        return dict(
            low=lo,
            high=hi,
            close=point(close),
            open_time_ms=end - width,
            close_time_ms=end,
            ma10=point(-1),
            ma35=point(-1 - gap),
            is_confirmed=True,
        )

    def frame(points, state):
        return dict(
            status="ok",
            ma_path=dict(status="available", confirmed_points=points, confirmed_gap=dict(state=state)),
        )

    h = [bar(hour - 2 * HOUR, HOUR, -3, 2), bar(hour - HOUR, HOUR, -5, 4)]
    m = [bar(hour - 2 * HALF, HALF, -5, 4), bar(hour - HALF, HALF, -1, 3)]
    entry: dict = dict(
        as_of_ms=hour - SLOT + 1000,
        valid=True,
        timeframes={"1h": frame(h, "WIDENING"), "30m": frame(m, "NARROWING")},
    )
    entry["timeframes"]["30m"]["forming"] = dict(
        observation_kind="observed",
        is_confirmed=False,
        open_time_ms=hour - HALF,
        observed_at_ms=hour - SLOT + 500,
        ohlcv=dict(high=point(0.8), low=point(0.8)),
    )
    snapshot: dict = dict(
        valid=True,
        as_of_ms=hour + 2000,
        timeframes={
            "1h": frame([h[-1], bar(hour, HOUR, 0.3, 5, 0.8)], "WIDENING"),
            "30m": frame([m[-1], bar(hour, HALF, 0.3, 2, 0.8)], "NARROWING"),
        },
    )
    initial = dict(
        scenario_id=None,
        positions=[],
        pending_entries=[],
        now=hour / 1000 - 290,
        entry_convergence=entry_convergence(entry),
        observed_execution_fee_evidence=evidence(),
    )
    plan = dict(
        action="OPEN",
        side=side,
        action_id="open",
        input_id="input",
        scenario_id="case",
        revision=1,
        hard_stop=point(-10),
        partial_stops=[],
        entries=[dict(id="e", price=point(0.5), quantity=0.1)],
        take_profits=[dict(id="tp", price=point(15), fraction=1)],
    )
    goal = dict(mode="NO_MA_BOUND", reference=None)
    resolved = dict(
        goal=goal,
        price=None,
        observed_at_ms=None,
        open_time_ms=None,
        input_id="input",
        decision_slot=entry["as_of_ms"] // SLOT,
        snapshot_sha256=digest(entry),
        snapshot_as_of_ms=entry["as_of_ms"],
        canonical=canonical_goal(goal, None),
    )
    definition = dict(
        version=2,
        regime="TREND",
        premise="fixture",
        goal=goal,
        explicit_failure=dict(
            source="MARK_PRICE", operator="le" if d == 1 else "ge", price=point(-10), minimum_observations=2
        ),
    )
    registered = bind_contract(definition, plan, hour / 1000 - 270, resolved_goal=resolved)
    now = hour / 1000 + 2
    mark = point(-0.5)
    ctx = dict(
        scenario_id="case",
        revision=1,
        side=side,
        entry_contract_status="REGISTERED",
        registered_entry_contract=registered,
        account_version="original",
        pending_entries=[],
        protection_ok=True,
        legacy_fenced=False,
        unknown_intents=False,
        previous_hard_stop=point(-10),
        current_plan=dict(plan, host_entry_contract_id=registered["contract_id"]),
        accounting_status="confirmed",
        recorded_scenario_net=-0.05,
        mark_price=mark,
        price_tick=0.1,
        quantity_step=0.001,
        account_captured_at=now,
        now=now,
        observed_execution_fee_evidence=evidence(),
        positions=[dict(price=point(0.5), quantity=0.1)],
        target_status=[
            dict(
                kind="tp",
                status="LIVE",
                intent_id="open",
                target_id="tp",
                price=point(15),
                remaining_quantity="0.1",
                filled_quantity="0",
            )
        ],
        entry_contract_observation=dict(
            slot=hour // SLOT, status="INTACT", captured_at=now, contract_id=registered["contract_id"]
        ),
        entry_thesis=dict(
            status="VERIFIED",
            side=side,
            additional_entry_fills=0,
            initial_hard_stop=point(-10),
            initial_fill_average=point(0.5),
            initial_filled_quantity=0.1,
            observed_at=now,
            current_mark=mark,
            first_fill_at=hour / 1000 - 250,
            latest_entry_fill_at=hour / 1000 - 250,
        ),
    )
    wait = dict(action="WAIT", scenario_id="case", expires_at=now + 60)
    return entry, initial, dict(now=hour / 1000 - 280), plan, snapshot, ctx, deepcopy(ctx), wait


@pytest.mark.parametrize("d", [1, -1])
def test_mirrored_boundary_has_no_authority(d):
    values = case(d)
    before = deepcopy(values)
    result = _candidate(*values)
    assert values == before
    assert result is not None and result["proposed_stop"] == pytest.approx(1000 - d * 1.1)
    assert result["quantity"] == 0.1 and result["orders_submitted"] == 0
    assert result["execution_authorized"] is False


@pytest.mark.parametrize(
    "idx,field,value",
    [
        (0, "valid", False),
        (2, "now", 10800),
        (5, "now", 10801),
        (1, "entry_convergence", None),
        (3, "action_id", "other"),
        (5, "entry_goal_untrusted", True),
        (5, "management_quarantine", True),
        (6, "account_version", "other"),
        (6, "recorded_scenario_net", 1),
        (6, "unknown_intents", True),
        (6, "legacy_fenced", True),
        (6, "protection_ok", False),
        (6, "accounting_status", "pending"),
        (6, "pending_entries", [{}]),
        (6, "previous_hard_stop", 980),
        (6, "now", 10900),
        (7, "action", "REDUCE"),
        (7, "action", "ADJUST"),
        (7, "action", "EXIT"),
        (7, "cancel_entry_ids", ["entry"]),
    ],
)
def test_ineligible_context_is_not_rewritten(idx, field, value):
    values = case()
    values[idx][field] = value
    assert _candidate(*values) is None


def test_follow_through_reentry_and_fee_boundary():
    values = case()
    current = values[4]["timeframes"]
    current["30m"]["ma_path"]["confirmed_points"][-1]["high"] = 1002
    assert _candidate(*values) is None
    values = case()
    for ctx in values[5:7]:
        ctx["mark_price"] = ctx["entry_thesis"]["current_mark"] = 1000
    assert _candidate(*values) is None
    values = case()
    for ctx in values[5:7]:
        ctx["observed_execution_fee_evidence"] = evidence(0.0001)
    assert _candidate(*values) is None
    values = case()
    for ctx in values[5:7]:
        ctx["target_status"][0]["remaining_quantity"] = ".09"
    assert _candidate(*values) is None
