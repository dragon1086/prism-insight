"""Research-only counterexamples for the pre-target DRAFT."""
from copy import deepcopy
from functools import partial
import json
from types import SimpleNamespace

import pytest

from analysis.scenario_review_tape import record_review, replay_review
from live.scenario_calculated_review import research_review
from live.scenario_demo_policy import CALCULATED_REVIEW_MODE
from live.scenario_holding_choices import holding_choices
from live.scenario_preview import response_contract
from tests.test_scenario_holding_choices import held
from tests.test_scenario_llm import wire

HOUR = 3_600_000


def sample(d=1):
    def snapshot(t, change):
        frames = {}
        for name, width in [('1h', HOUR), ('30m', HOUR//2)]:
            candles = [dict(close_time_ms=t-width, high=60200, low=59800, close=60000, is_confirmed=True),
                       dict(close_time_ms=t, high=60300, low=59700, close=60000+d*change, is_confirmed=True)]
            frames[name] = dict(ma_path=dict(confirmed_points=candles))
        return dict(valid=True, as_of_ms=t, timeframes=frames)

    ctx = held(d)
    ctx.update(now=10800, input_captured_at=10800, account_captured_at=10800,
               recovery_hard_blocked=False)
    for rate in ctx['observed_execution_fee_evidence']['rates'].values():
        rate.update(earliest_at=10000, latest_at=10000)
    ctx['target_status'] = ctx['target_status'][1:]
    for target in ctx['target_status']:
        target.update(logical_target_id=target['target_id'], filled_quantity='0')
    ctx['target_status'][0]['remaining_quantity'] = '.009'
    ctx['current_plan'] = dict(action='OPEN', action_id='a', input_id='original', side=ctx['side'],
        scenario_id=ctx['scenario_id'], hard_stop=ctx['previous_hard_stop'], partial_stops=[],
        entries=[dict(id='e', price=60000, quantity=.013)],
        take_profits=[dict(id='near', price=60000+d*500, fraction=.31),
                      dict(id='far', price=60000+d*2000, fraction=.69)])
    ctx['entry_thesis'] = dict(status='VERIFIED', side=ctx['side'], additional_entry_fills=0,
        initial_filled_quantity=.013, initial_fill_average=60000, first_fill_at=7210,
        latest_entry_fill_at=7210, observed_at=10800, current_mark=ctx['mark_price'],
        initial_hard_stop=ctx['previous_hard_stop'], favorable_price_change_from_initial_average=-100,
        initial_order_anchors=[dict(entry_id='e', limit_price=60000, activation_trigger=None,
                                    confirmed_filled_quantity=.013)])
    origin = dict(snapshot=snapshot(2*HOUR, 10),
                  context=dict(input_id='original', scenario_id=None, positions=[], pending_entries=[],
                               recovery_hard_blocked=False))
    return origin, snapshot(3*HOUR, -100), ctx


def compare(origin, snap, ctx):
    return holding_choices(ctx, first_defense_origin=origin, snapshot=snap)


@pytest.mark.parametrize('d', [-1, 1])
def test_signed_path_uses_restored_quota_and_booked_net_once(d):
    origin, snap, ctx = sample(d)
    original = deepcopy((origin, snap, ctx))
    view = compare(origin, snap, ctx)
    fact = view.pop('first_defense')
    assert view == holding_choices(ctx)
    assert (origin, snap, ctx) == original
    assert fact['boundary_price'] == 60000+d*200
    assert fact['close_time_ms'] == 3*HOUR
    # After a rounded cut, 0.004 * 0.007 / 0.013 restores only 0.002 BTC.
    assert fact['restored_first_qty'] == .002
    def net(px, size):
        return size*(d*(px-60000) - .001*px)
    booked = -2 + net(ctx['mark_price'], .006)
    expected = booked + net(60000+d*500, .002) + net(60000-d*1000, .005)
    assert fact['first_then_stop'] == pytest.approx(expected)
    tick = ctx['price_tick']
    p = fact['all_remaining_positive_tick']
    assert booked + net(p, .007) > 0 >= booked + net(p-d*tick, .007)


@pytest.mark.parametrize('change', ['future', 'no_touch', 'favorable', 'no_hour', 'post_tp',
    'additional', 'stale', 'partial', 'recovery', 'unknown', 'old_plan', 'bad_target',
    'unconfirmed', 'no_new_bar', 'unlinked', 'same_hour', 'origin_missing', 'other_scenario'])
def test_invalid_or_ineligible_keeps_original_comparison(change):
    origin, snap, ctx = sample()
    half = snap['timeframes']['30m']['ma_path']['confirmed_points'][-1]
    hour = snap['timeframes']['1h']['ma_path']['confirmed_points'][-1]
    if change == 'future': half['close_time_ms'] += 1
    if change == 'no_touch': half['high'] = 60199
    if change == 'favorable':
        ctx['mark_price'] = 60100
        ctx['entry_thesis'].update(current_mark=60100, favorable_price_change_from_initial_average=100)
    if change == 'no_hour': del origin['snapshot']['timeframes']['1h']
    if change == 'post_tp': ctx['target_status'][0]['filled_quantity'] = '.001'
    if change == 'additional': ctx['entry_thesis']['additional_entry_fills'] = 1
    if change == 'stale': ctx['entry_thesis']['observed_at'] = 1
    if change == 'partial': ctx['positions'][0]['quantity'] = .012
    if change == 'recovery': origin['context']['recovery_observing'] = True
    if change == 'unknown': ctx['unknown_intents'] = True
    if change == 'old_plan': ctx['current_plan']['action'] = 'ADJUST'
    if change == 'bad_target': ctx['target_status'][0]['intent_id'] = 'other'
    if change == 'unconfirmed': half['is_confirmed'] = False
    if change == 'no_new_bar': ctx['entry_thesis']['latest_entry_fill_at'] = 9001
    if change == 'unlinked': origin['context']['input_id'] = 'mismatch'
    if change == 'same_hour': hour['close'] = 60000
    if change == 'origin_missing': origin.clear()
    if change == 'other_scenario': ctx['current_plan']['scenario_id'] = 'mismatch'
    assert compare(origin, snap, ctx) == holding_choices(ctx)


def review_fixture(ctx, snap, origin):
    calls = []

    def generate(**request):
        calls.append(request)
        if len(calls) == 1:
            wait = dict(wire(ctx), expires_at=10860, reduce_fraction=None)
            answer = dict(wait_proposal=wait, candidates=[
                dict(wait, action='REDUCE', reduce_fraction=.5),
                dict(wait, action='EXIT')], no_candidate_reason='')
        else:
            tokens = request['response_schema']['properties']['selection_token']['enum']
            answer = dict(selection_token=next(t for t in tokens if t.startswith('c0:')),
                          rationale='Fixture selection')
        return SimpleNamespace(text=json.dumps(answer))

    contract = response_contract(ctx)
    policy = partial(research_review, research_mode=CALCULATED_REVIEW_MODE,
                     first_defense_origin=origin)
    bindings = {'first_defense_origin': origin}
    tape = record_review(policy, snap, ctx, contract, generate=generate,
                         record=lambda _: None, clock=lambda: 10800, bindings=bindings)
    assert tape['outcome']['status'] == 'COMPLETE', tape['outcome'].get('error')
    assert replay_review(tape, policy, snap, ctx, contract, bindings=bindings) == tape['outcome']
    return calls, tape


def test_draft_only_and_exact_replay():
    origin, snap, ctx = sample()
    a, _ = review_fixture(ctx, snap, None)
    b, tape = review_fixture(ctx, snap, origin)
    assert len(a) == len(b) == 2
    draft = json.loads(b[0]['user_prompt'])
    assert draft['holding_choices'].pop('first_defense')
    assert draft == json.loads(a[0]['user_prompt'])
    assert a[0]['response_schema'] == b[0]['response_schema']
    assert a[1] == b[1]
    assert tape['outcome']['result']['executable'] is False


def test_no_new_offer_after_tp_or_when_fee_missing():
    origin, snap, ctx = sample()
    for c in [dict(ctx, observed_execution_fee_evidence=None),
              dict(ctx, holding_comparison_fraction=None),
              dict(ctx, target_status=[dict(z, filled_quantity='.001') for z in ctx['target_status']])]:
        assert review_fixture(c, snap, None)[0] == review_fixture(c, snap, origin)[0]


@pytest.mark.parametrize("field,value", [
    ("holding_comparison_fraction", None), ("immediate_reduce_available", False),
    ("recovery_hard_blocked", True), ("observed_execution_fee_evidence", None),
    ("protection_ok", False), ("legacy_fenced", True), ("pending_entries", [{}]),
])
def test_skip_when_provenance_or_permissions_missing(field, value):
    origin, snap, ctx = sample()
    ctx[field] = value
    assert compare(origin, snap, ctx) == holding_choices(ctx)


def test_observed_wick_needs_rejection_and_new_closed_hour_evidence():
    origin, snap, ctx = sample()
    half = snap['timeframes']['30m']['ma_path']['confirmed_points'][-1]
    half['close'] = 60200
    assert compare(origin, snap, ctx) == holding_choices(ctx)
    half['close'] = 59900
    origin['snapshot']['timeframes']['1h']['ma_path']['confirmed_points'][0]['high'] = 60350
    assert compare(origin, snap, ctx)['first_defense']['boundary_price'] == 60300
    origin['outcome'] = {'future': True}
    assert compare(origin, snap, ctx) == holding_choices(ctx)


def test_oversize_annotation_preserves_existing_comparison(monkeypatch):
    from live import scenario_holding_choices
    origin, snap, ctx = sample()
    standard = review_fixture(ctx, snap, None)[0]

    def oversized(*args, **kwargs):
        view = holding_choices(*args, **kwargs)
        view['first_defense']['meaning'] = 'a'*100000
        return view

    monkeypatch.setattr(scenario_holding_choices, 'holding_choices', oversized)
    assert review_fixture(ctx, snap, origin)[0] == standard
