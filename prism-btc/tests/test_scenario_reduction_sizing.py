"""Size-only review must not replace the selected action or resize an order."""
from copy import deepcopy
from functools import partial
import json
from types import SimpleNamespace

import pytest

from analysis.scenario_reduction_sizing import compare, recommend, size_request
from analysis.scenario_review_tape import record_review
from backtest.scenario_tape import TapeMismatch
from live.scenario_calculated_review import research_review
from live.scenario_demo_policy import CALCULATED_REVIEW_MODE, PREPARED_REACTION_ROOM_ENABLED
from live.scenario_preview import response_contract
from tests.test_scenario_immediate_reduce_contract import holding
from tests.test_scenario_llm import wire
from tests.test_scenario_review_guard import context

SETTINGS = dict(original_fraction=.5, larger_fraction=.75, exit_cost_rate=.001)
NOW = 1800000000


def review(side='LONG', *, action='REDUCE', crossed=False, recovered=False, quantity=.013):
    sign = 1 if side == 'LONG' else -1
    ctx = context()
    ctx.update(holding())
    ctx.update(now=NOW, input_captured_at=NOW, account_captured_at=NOW, revision=1,
               side=side, previous_hard_stop=60000-sign*1000, mark_price=60000-sign*400,
               recorded_scenario_net=-.3, unknown_intents=False,
               positions=[dict(price=60000, quantity=quantity)],
               entry_thesis=dict(status='VERIFIED', side=side, additional_entry_fills=0,
                                 first_fill_at=NOW-2700, latest_entry_fill_at=NOW-2700,
                                 initial_filled_quantity=quantity, initial_fill_average=60000,
                                 initial_hard_stop=60000-sign*1000))
    frames = {}
    for frame, width in [('1h', 3600000), ('30m', 1800000)]:
        moves = [0, 600 if crossed else 0, 200 if recovered else -300]
        frames[frame] = dict(ma_path=dict(confirmed_points=[
            dict(close_time_ms=NOW*1000-i*width, is_confirmed=True, close=60000+sign*move,
                 high=60000+max(500, sign*move), low=60000+min(-500, sign*move))
            for i, move in zip((2, 1, 0), moves)]))
    snapshot = dict(valid=True, as_of_ms=NOW*1000, timeframes=frames)

    def generate(**req):
        schema = req['response_schema']['properties']
        if 'selection_token' in schema:
            token = next(t for t in schema['selection_token']['enum'] if t.startswith('c0:'))
            result = dict(selection_token=token, rationale='Original choice')
        else:
            wait = dict(wire(ctx), expires_at=NOW+60, reduce_fraction=None)
            proposal = dict(wait, action=action, reduce_fraction=.5 if action=='REDUCE' else None)
            result = dict(wait_proposal=wait, candidates=[] if action=='WAIT' else [proposal],
                          no_candidate_reason='No change.' if action=='WAIT' else '')
        return SimpleNamespace(text=json.dumps(result))

    policy = partial(research_review, research_mode=CALCULATED_REVIEW_MODE,
                     prepared_reaction_room_enabled=PREPARED_REACTION_ROOM_ENABLED)
    tape = record_review(policy, snapshot, ctx, response_contract(ctx), generate=generate,
                         record=lambda _: None, clock=lambda: NOW, bindings={'source':'test'})
    assert tape['outcome']['status'] == 'COMPLETE', tape['outcome']
    return tape, dict(ctx, now=NOW+1, account_captured_at=NOW+1)


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
@pytest.mark.parametrize('crossed', [True, False])
def test_protected_choice_requires_bound_token_without_order_authority(side, crossed):
    tape, fresh = review(side, crossed=crossed)
    original = deepcopy((tape, fresh))
    comparison = compare(tape, fresh, **SETTINGS)
    assert comparison['facts']['path']['phase'] == ('returned_inside' if crossed else 'no_close_beyond')
    base, extra = comparison['options']
    assert base['requested_quantity'] == .006 and extra['requested_quantity'] == .009
    assert base['target_remainder'] == .007 and extra['target_remainder'] == .004
    assert extra['at_stop'] > base['at_stop']
    assert extra['at_entry_recovery'] < base['at_entry_recovery']
    schema = size_request(comparison)['response_schema']
    assert schema['properties']['size_token']['enum'] == [base['token'], extra['token']]
    assert not schema['additionalProperties']
    answer = dict(size_token=extra['token'], reason='Reduced downside outweighs rebound risk.')
    result = recommend(tape, fresh, selection=answer, **SETTINGS)
    assert result['action'] == 'REDUCE' and result['proposed_fraction'] == .75
    assert result['orders_submitted'] == 0 and result['execution_authorized'] is False
    assert original == (tape, fresh)
    for invalid in (None, {}, dict(answer, action='WAIT'), dict(answer, reason=' '),
                    dict(answer, size_token='unknown'), dict(answer, size_token=base['token'])):
        assert recommend(tape, fresh, selection=invalid, **SETTINGS)['proposed_fraction'] == .5
    changed = dict(fresh, mark_price=fresh['mark_price']+1)
    assert recommend(tape, changed, selection=answer, **SETTINGS)['proposed_fraction'] == .5


@pytest.mark.parametrize('action', ['WAIT','EXIT'])
def test_other_actions_never_enter_comparison(action):
    assert compare(*review(action=action), **SETTINGS) is None


def test_no_alternate_for_recovery_or_rounding_collision():
    assert compare(*review(recovered=True), **SETTINGS) is None
    assert compare(*review(quantity=.002), **SETTINGS) is None
    assert compare(*review(), **dict(SETTINGS, original_fraction=.3)) is None


def test_invalid_input_and_damaged_transcript():
    tape, fresh = review()
    for value in (-1, .5, 1, float('nan')):
        with pytest.raises(ValueError):
            compare(tape, fresh, **dict(SETTINGS, larger_fraction=value))
    with pytest.raises(ValueError):
        compare(tape, dict(fresh, account_version='changed'), **SETTINGS)
    assert compare(tape, dict(fresh, entry_thesis={}), **SETTINGS) is None
    assert compare(tape, dict(fresh, recorded_scenario_net=-9), **SETTINGS) is None
    tape['outcome']['result']['selected']['raw_proposal']['reduce_fraction'] = .75
    with pytest.raises(TapeMismatch):
        compare(tape, fresh, **SETTINGS)


def test_order_free_cli_roundtrip(monkeypatch, capsys):
    from io import StringIO
    from analysis.scenario_reduction_sizing import main

    tape, fresh = review()
    packet = dict(envelope=tape, fresh=fresh, settings=SETTINGS)
    monkeypatch.setattr('sys.stdin', StringIO(json.dumps(packet)))
    main()
    request = json.loads(capsys.readouterr().out)
    options = json.loads(request['user_prompt'])['options']
    packet['selection'] = dict(size_token=options[1]['token'], reason='Risk comparison')
    monkeypatch.setattr('sys.stdin', StringIO(json.dumps(packet)))
    main()
    result = json.loads(capsys.readouterr().out)
    assert result['proposed_fraction'] == .75
    assert result['orders_submitted'] == 0 and not result['execution_authorized']
