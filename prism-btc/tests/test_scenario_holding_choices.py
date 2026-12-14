"""Advisory holding arithmetic, DRAFT isolation and frozen review compatibility."""
from copy import deepcopy
from functools import partial
import json
from types import SimpleNamespace

import pytest

from analysis.scenario_review_tape import record_review
from backtest.scenario_tape import TapeMismatch
from live import scenario_calculated_review as review
from live.scenario_demo_policy import CALCULATED_REVIEW_MODE, decision_protection_options
from live.scenario_holding_choices import holding_choices
from live.scenario_preview import response_contract
from live.scenario_review_guard import guard_review
from tests.test_scenario_fee_projection import evidence
from tests.test_scenario_immediate_reduce_contract import holding
from tests.test_scenario_llm import wire
from tests.test_scenario_review_guard import context


def held(sign=1) -> dict:
    ctx: dict = context()
    ctx.update(holding())
    ctx.update(side='LONG' if sign > 0 else 'SHORT', now=1000, account_captured_at=1000,
               input_captured_at=1000, unknown_intents=False, holding_comparison_fraction=.5,
               mark_price=60000-sign*100, previous_hard_stop=60000-sign*1000,
               observed_execution_fee_evidence=evidence(.001), recorded_scenario_net=-2,
               target_status=[
                   dict(status='TERMINAL'),
                   dict(kind='tp', status='LIVE', intent_id='a', target_id='far',
                        remaining_quantity='.005', price=60000+sign*2000),
                   dict(kind='tp', status='LIVE', intent_id='a', target_id='near',
                        remaining_quantity='.004', price=60000+sign*500)])
    return ctx


@pytest.mark.parametrize("sign", [1, -1])
def test_compare_actual_leaves_and_rounded_reduction(sign):
    ctx = held(sign)
    original = deepcopy(ctx)
    view = holding_choices(ctx)
    assert view is not None and ctx == original and view['execution_authorized'] is False
    paths = view['paths']
    def leg(q, change):
        return q*(change-.001*(60000+sign*change))
    assert paths['WAIT']['after_first_realized'] == pytest.approx(-2+leg(.004, 500))
    assert paths['WAIT']['all_tps_then_stop'] == pytest.approx(
        -2+leg(.004, 500)+leg(.005, 2000)+leg(.004, -1000))
    assert paths['WAIT']['first_then_stop'] == pytest.approx(-2+leg(.004, 500)+leg(.009, -1000))
    assert paths['WAIT']['unassigned_qty'] == .004
    assert paths['WAIT']['at_stop'] == pytest.approx(-2+leg(.013, -1000))
    assert paths['EXIT']['at_mark'] == pytest.approx(-2+leg(.013, -100))
    assert paths['REDUCE']['cut_qty'] == .006
    assert paths['REDUCE']['residual_qty'] == .007
    assert paths['REDUCE']['at_stop'] == pytest.approx(-2+leg(.006, -100)+leg(.007, -1000))
    assert paths['REDUCE']['at_entry_recovery'] == pytest.approx(-2+leg(.006, -100)+leg(.007, 0))
    assert paths['ADJUST']['required_qty'] == .005
    assert paths['ADJUST']['residual_qty'] == .008
    boundary = paths['ADJUST']['full_exit_positive_tick']
    assert -2 + leg(.013, sign*(boundary-60000)) > 0
    assert -2 + leg(.013, sign*(boundary-60000)-ctx['price_tick']) <= 0


def available(ctx):
    result = holding_choices(ctx)
    assert result is not None
    return result['paths']


def test_unavailable_is_distinct_from_zero_or_an_order():
    c = held()
    c['recorded_scenario_net'] = -10
    a = available(c)['ADJUST']
    assert a['status'] == 'SHORTFALL' and a['all_at_first'] < 0 and 'required_qty' not in a
    c.update(recorded_scenario_net=0, immediate_reduce_available=False)
    p = available(c)
    assert p['ADJUST']['status'] == 'BOOKED_NONNEGATIVE'
    assert p['REDUCE'] == {'status':'UNAVAILABLE'}
    c.update(target_status=[], immediate_reduce_available=True,
             positions=[dict(price=60000, quantity=.001)])
    p = available(c)
    assert p['ADJUST']['status'] == 'NO_LIVE_TP'
    assert p['REDUCE']['status'] == 'UNAVAILABLE'


@pytest.mark.parametrize('change', [
    dict(holding_comparison_fraction=None), dict(holding_comparison_fraction=True),
    dict(holding_comparison_fraction=1), dict(holding_comparison_fraction=float('nan')),
    dict(pending_entries=[{}]), dict(protection_ok=False), dict(management_quarantine=True),
    dict(accounting_status='pending'), dict(unknown_intents=None), dict(legacy_fenced=True),
    dict(recorded_scenario_net=None), dict(account_captured_at=1001), dict(account_captured_at=879),
    dict(observed_execution_fee_evidence={}), dict(entry_goal_untrusted=True),
    dict(previous_thesis_assessment={'status':'FAILED'}), dict(entry_contract_observation={'status':'FAILED'}),
    dict(target_status=None), dict(mark_price=58900), dict(current_plan={'side':'SHORT'}),
])
def test_missing_inconsistent_or_unsafe_evidence(change):
    assert holding_choices(dict(held(), **change)) is None


def test_reject_duplicate_terminal_confusion_and_invalid_leaves():
    c = held()
    near = c['target_status'][-1]
    for item in [near, dict(near, target_id='x', status='UNKNOWN'),
                 dict(near, target_id='x', remaining_quantity='.01'),
                 dict(near, target_id='x', remaining_quantity='.0001'),
                 dict(near, target_id='x', price=59800)]:
        assert holding_choices(dict(c, target_status=c['target_status']+[item])) is None


def recorded(ctx):
    snapshot = dict(valid=True, as_of_ms=1000000)
    calls = []
    def generate(**req):
        calls.append(req)
        if len(calls)==1:
            wait = dict(wire(ctx), expires_at=1060, reduce_fraction=None)
            answer = dict(wait_proposal=wait, candidates=[
                dict(wait, action='REDUCE', reduce_fraction=.5), dict(wait, action='EXIT')],
                no_candidate_reason='')
        else:
            tokens = req['response_schema']['properties']['selection_token']['enum']
            answer = dict(selection_token=next(t for t in tokens if t.startswith('c0:')),
                          rationale='Fixture selection')
        return SimpleNamespace(text=json.dumps(answer))
    policy = partial(review.research_review, research_mode=CALCULATED_REVIEW_MODE)
    tape: dict = record_review(policy, snapshot, ctx, response_contract(ctx), generate=generate,
                         record=lambda _: None, clock=lambda:1000)
    assert tape['outcome']['status']=='COMPLETE', tape['outcome'].get('error')
    return snapshot, calls, tape


def test_only_draft_changes_and_guard_replays_exactly():
    c = held()
    before = deepcopy(c)
    plain = deepcopy(c)
    plain.pop('holding_comparison_fraction')
    _, baseline, _ = recorded(plain)
    snapshot, calls, tape = recorded(c)
    assert before == c and len(calls)==len(baseline)==2
    draft = json.loads(calls[0]['user_prompt'])
    assert draft.pop('holding_choices') == holding_choices(c)
    assert draft == json.loads(baseline[0]['user_prompt'])
    assert calls[0]['response_schema'] == baseline[0]['response_schema']
    assert 'holding_choices' not in json.loads(calls[1]['user_prompt'])
    assert len(tape['outcome']['result']['candidates']['candidates']) == 2
    guard_review(snapshot, c, response_contract(c), tape, c, research_mode=CALCULATED_REVIEW_MODE)
    with pytest.raises(TapeMismatch):
        guard_review(snapshot, plain, response_contract(plain), tape, plain,
                     research_mode=CALCULATED_REVIEW_MODE)


def test_oversized_comparison_keeps_original_request(monkeypatch):
    ctx = held()
    plain = deepcopy(ctx)
    plain.pop('holding_comparison_fraction')
    _, baseline, _ = recorded(plain)
    from live import scenario_holding_choices
    monkeypatch.setattr(scenario_holding_choices, 'holding_choices', lambda c: {'x':'X'*100000})
    _, calls, _ = recorded(ctx)
    assert calls[0] == baseline[0]


def test_explicit_configuration_only():
    for raw in (None,'','bad','0','1','nan','inf','-1'):
        assert decision_protection_options({'BTC_HOLDING_COMPARISON_FRACTION':raw})['holding_comparison_fraction'] is None
    assert decision_protection_options({'BTC_HOLDING_COMPARISON_FRACTION':'.4'})['holding_comparison_fraction']==.4


def test_multiple_prorated_fills_use_weighted_average():
    c = held()
    lots = [dict(price=59800, quantity=.00325),dict(price=60000, quantity=.00975)]
    assert holding_choices(dict(c, positions=lots)) == holding_choices(
        dict(c, positions=[dict(price=59950, quantity=.013)]))
    assert not available(c)['ADJUST']['current_allocation_covers']


@pytest.mark.parametrize("enabled", [False, True])
def test_runtime_owns_opt_in_and_wait_cannot_create_orders(tmp_path, enabled):
    from tests.test_scenario_review_runtime import runtime
    rt, broker, calls = runtime(tmp_path, candidate_action='EXIT', empty=True)
    now = rt.clock()
    observed: dict = evidence()
    observed['rates']['TAKER'].update(earliest_at=now, latest_at=now)
    broker.ctx.update(holding_comparison_fraction=.9, recorded_scenario_net=-1,
                      observed_execution_fee_evidence=observed, target_status=[], unknown_intents=False)
    rt.holding_comparison_fraction = .3 if enabled else None
    result = rt.tick()
    assert result['status']=='wait' and not broker.executed
    assert len(calls)==1
    request = json.loads(calls[0]['user_prompt'])
    assert ('holding_choices' in request) == enabled
    assert 'holding_comparison_fraction' not in calls[0]['user_prompt']


def test_fee_evidence_must_be_current_and_include_taker():
    ctx = held()
    rates = ctx['observed_execution_fee_evidence']['rates']
    rates['MAKER'] = rates.pop('TAKER')
    assert holding_choices(ctx) is None
    rates['TAKER'] = rates.pop('MAKER')
    ctx.update(now=90000, account_captured_at=90000)
    assert holding_choices(ctx) is None


def test_equal_price_live_leaves_combine_without_reusing_fills():
    c = held()
    c['target_status'].append(dict(c['target_status'][-1], target_id='partial',
                                   remaining_quantity='.001', filled_quantity='.007'))
    x = available(c)
    assert x['WAIT']['first_qty'] == .005
    assert x['ADJUST']['current_allocation_covers'] is True
