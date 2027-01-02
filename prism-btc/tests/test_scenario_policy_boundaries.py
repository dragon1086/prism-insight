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
