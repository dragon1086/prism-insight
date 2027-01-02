"""Verify policy meaning at the model boundary, not just prompt hashes."""
import json

import pytest

from live.scenario_llm import system_instructions
from live.scenario_preview import response_contract
from tests.test_scenario_calculated_review import context, run


@pytest.mark.parametrize('restriction', [
    {'entry_convergence': {'status': 'BLOCKED'}},
    {'entry_convergence': {'status': 'UNKNOWN'}},
    {'new_risk_blocked': True},
])
def test_flat_restriction_reaches_both_wire_and_actual_model_request(restriction):
    ctx = dict(context(), **restriction)
    _, _, calls = run(ctx, [])
    request, = calls
    data = json.loads(request['user_prompt'])
    assert data['contract_context']['current_decision_state']['wire_action_choices'] == ['WAIT']
    assert request['response_schema']['properties']['candidates']['maxItems'] == 0
    assert 'Flat WAIT only' in request['system_prompt']
    assert 'Flat-entry comparison' not in request['system_prompt']


@pytest.mark.parametrize('stage,authorized', [(0, False), (1, False), (2, False), (2, True)])
def test_recovery_guidance_tracks_current_permission(stage, authorized):
    ctx = dict(context(), scenario_id='active', positions=[{'quantity': .01}], side='LONG',
               recovery_contract_version=2, recovery_normal_permission=authorized,
               recovery=dict(phase='CONSUMED', current_stage=stage, offered_stage=stage))
    text = system_instructions(ctx)
    assert ('zero chase, no later adds' in text) == (not authorized)
    assert ('Only host-permitted NORMAL' in text) == authorized
    assert 'Flat-entry comparison' not in text
    assert 'current_primary_frame_facts contains' not in text or 'When supplied' in text


def test_preview_describes_last_lot_as_conditional():
    rules = ' '.join(response_contract(context())['rules'])
    assert 'last TP absorbs remaining lots' in rules
    assert 'Partial stops never absorb rounding dust' in rules


@pytest.mark.parametrize('sign', [1, -1])
@pytest.mark.parametrize('case,expected', [
    ('trend', 'CONTINUATION_CHECK'), ('break', 'BREAKOUT_CHECK'),
    ('range', 'CORRIDOR'), ('reversal', 'MIXED'), ('stale', 'UNKNOWN'),
])
def test_confirmed_focus_is_symmetric_and_ignores_forming_bars(sign, case, expected):
    from core.scenario_review_focus import market_focus
    from copy import deepcopy
    end = 7200000
    frames = {}
    for tf, step in [('1h', 3600000), ('30m', 1800000)]:
        last = 100 + sign * (4 if case == 'break' else 2)
        first = 100
        if tf == '30m' and case == 'reversal':
            first = last + sign
        points = [dict(is_confirmed=True, close_time_ms=end-step, close=first, high=103, low=97),
                  dict(is_confirmed=True, close_time_ms=end, close=last,
                       ma10=100+sign*(3 if case=='range' else 1), ma35=100)]
        if case == 'stale' and tf == '30m':
            points[-1]['close_time_ms'] -= step
        frames[tf] = dict(ma_path=dict(confirmed_points=points))
    snapshot = dict(valid=True, as_of_ms=end, timeframes=frames)
    original = deepcopy(snapshot)
    assert market_focus(snapshot) == expected
    assert original == snapshot
    frames['1h']['forming'] = {'close': 999}
    assert market_focus(snapshot) == expected


def test_framing_is_advisory_through_both_review_phases():
    from live.scenario_demo_policy import decision_protection_options
    assert not decision_protection_options({})['regime_framing']
    assert decision_protection_options({'BTC_REGIME_FRAMING':'true'})['regime_framing']
    ctx = context()
    _, _, ordinary = run(ctx)
    ctx['review_focus'] = 'CONTINUATION_CHECK'
    _, _, framed = run(ctx)
    assert len(ordinary) == len(framed) == 2
    for before, after in zip(ordinary, framed):
        assert 'cost of waiting' not in before['system_prompt']
        assert 'cost of waiting' in after['system_prompt']
        assert before['response_schema']['properties'].keys() == after['response_schema']['properties'].keys()
    for change in ({'scenario_id':'active'}, {'pending_entries':[{'id':'p'}]},
                   {'new_risk_blocked':True}, {'review_focus':'arbitrary input'}):
        text = system_instructions(dict(ctx, **change))
        assert 'cost of waiting' not in text and 'arbitrary input' not in text


def test_twin_detects_changed_shared_review_tape(tmp_path):
    from analysis.scenario_twin import source_digest
    path = tmp_path / 'prism-btc/analysis/scenario_review_tape.py'
    path.parent.mkdir(parents=True)
    path.write_text('version = 1')
    before = source_digest(tmp_path)
    path.write_text('version = 2')
    assert source_digest(tmp_path) != before


@pytest.mark.parametrize('name', ['_prepare_review_context', '_restricted_observation', '_recorded_proposal', '_reconcile_children'])
def test_extracted_steps_remain_bound_to_execution_manifest(monkeypatch, name):
    from live import scenario_provenance
    from live.scenario_runtime import ScenarioRuntime
    from live.scenario_broker import ScenarioDemoBroker
    cls = ScenarioDemoBroker if name == '_reconcile_children' else ScenarioRuntime

    def changed(*args, **kwargs):
        return None

    changed.__name__ = name
    changed.__qualname__ = f'{cls.__name__}.{name}'
    changed.__module__ = cls.__module__
    monkeypatch.setattr(cls, name, changed)
    key = cls.__module__.replace('.', '/') + '.py'
    assert scenario_provenance._manifest()['execution_loaded_code_checks'][key] == 'MIXED'
