import json

import pytest

from live import scenario_pending_handoff as handoff
from live.scenario_pending_renewal import load
from live.scenario_runtime import ScenarioRuntime
from tests.test_scenario_pending_renewal_runtime import renewal_runtime


def plan(*, price=102, stop=98, target=105, side='LONG', risk=2):
    return dict(action='OPEN', side=side, hard_stop=stop,
        entries=[dict(id='original', price=price, trigger_price=price, quantity=.1)],
        take_profits=[dict(price=target, fraction=1)], risk=dict(total_risk=risk), expires_at=500)


def test_replacement_geometry_includes_costs_sizing_and_stop():
    base = plan()
    assert handoff.improves(base, plan(price=101, target=107))
    assert not handoff.improves(base, plan(price=103, target=110))
    assert not handoff.improves(base, plan(stop=97, target=110))
    reduced = plan(target=110)
    reduced['entries'][0]['quantity'] = .09
    assert not handoff.improves(base, reduced)
    worse = plan(target=110)
    worse['take_profits'][0]['fraction'] = .1
    assert not handoff.improves(base, worse)
    assert handoff.improves(plan(price=98, stop=102, target=95, side='SHORT'),
                            plan(price=99, stop=102, target=93, side='SHORT'))


@pytest.mark.parametrize('status', ['confirmed', 'unknown', 'racing_fill', 'wrong_side'])
def test_fresh_open_requires_terminal_cancel_and_zero_fill_settlement(tmp_path, status):
    r, _, _, _, _ = renewal_runtime(tmp_path)
    old = plan()
    r.conn.execute("INSERT INTO llm_scenario_intents VALUES('open','original',?,'TERMINAL',NULL)",
                   (json.dumps(old),))
    r.conn.execute("INSERT INTO llm_scenario_intents VALUES('cancel','original',?,?,NULL)",
        (json.dumps(dict(action="WAIT", cancel_entry_ids=["original"])),
         'PENDING' if status == 'unknown' else 'TERMINAL'))
    proof = dict.fromkeys(('flat_confirmed','orders_terminal','no_fills_confirmed',
                          'executions_complete','fees_complete','funding_complete'),True)
    proof['execution_ids'] = ['late-fill'] if status == 'racing_fill' else []
    r.conn.execute("INSERT INTO llm_scenario_settlements VALUES('original',?)",(json.dumps(proof),))
    bound = dict(original_action_id='open',scenario_id='original',cancel_action_id='cancel',expires_at=600)
    proposed = plan(target=110) if status!='wrong_side' else plan(price=98,stop=102,target=90,side='SHORT')
    assert handoff.replacement_allowed(r.conn,bound,proposed,400) is (status=='confirmed')
    proposed['expires_at']=601
    assert not handoff.replacement_allowed(r.conn,bound,proposed,400)


@pytest.mark.parametrize('improved', [True, False])
def test_runtime_cancels_before_fresh_selected_replacement(tmp_path, monkeypatch, improved):
    def after_open(raw):
        if improved:
            raw['take_profits'][0]['price'] = 108
    r, b, e, calls, _ = renewal_runtime(tmp_path, after_open=after_open)
    assert r.tick()['status']=='intent_pending'
    active=r.state()['active']
    original = load(r.conn,active)['anchor']
    writes=[kind for kind, _ in e.writes]

    def nominate(conn,state,ctx,snapshot,children,slot):
        return ('better_pending_plan',dict(original_action_id=original['original_action_id'],
                  scenario_id=active['scenario_id'],expires_at=e.now+550))
    monkeypatch.setattr(handoff,'arbitrate',nominate)
    e.now += 301
    cancelled=r.tick()
    assert cancelled['status']=='intent_pending',cancelled
    assert len(calls)==2
    assert [kind for kind, _ in e.writes]==writes+['cancel']
    assert r.state()['pending_plan_handoff']['scenario_id']==active['scenario_id']
    restarted = ScenarioRuntime(r.conn, b, r.propose, r.snapshot, clock=r.clock,
        calculated_review_enabled=True, calculated_review_propose=r.calculated_review_propose,
        research_review_mode=r.research_review_mode, entry_contract_enabled=True, pending_renewal_enabled=True)
    assert restarted.state()['pending_plan_handoff'] == r.state()['pending_plan_handoff']
    e.now += 300
    outcome=restarted.tick()
    assert len(calls)==4
    if improved:
        assert outcome['status']=='intent_pending',outcome
        assert [kind for kind, _ in e.writes]==writes+['cancel','place']
        assert r.state()['active']['scenario_id']!=active['scenario_id']
        assert not r.state()['active'].get('pending_wait_anchor')
        assert 'pending_plan_handoff' not in r.state()
    else:
        assert outcome=={'status':'blocked','reason':'pending_plan_replacement_unverified'}
        assert [kind for kind, _ in e.writes]==writes+['cancel']


def test_expiry_prunes_only_handoff(tmp_path):
    r, _, e, _, _ = renewal_runtime(tmp_path)
    state=r.state()
    state['pending_plan_handoff']=dict(scenario_id='old',expires_at=e.now)
    r._save(state)
    before=r.state()['version']
    r._reconcile(r.state())
    assert 'pending_plan_handoff' not in r.state()
    assert r.state()['version']==before+1


@pytest.mark.parametrize('mode', ['keep', 'replace', 'invalidate', 'stale'])
def test_arbitration_uses_confirmed_frames_and_exact_pending_order(tmp_path, mode):
    r, broker, exchange, _, _ = renewal_runtime(tmp_path)
    exchange.now -= 300
    assert r.tick()['status'] == 'intent_pending'
    exchange.now += 301
    state = r.state()
    context = r._context(state)
    context['now'] = exchange.now
    context['entry_convergence'] = {'status': 'ALLOWED'}
    at = int(exchange.now*1000)//1800000*1800000
    point = dict(is_confirmed=True, close_time_ms=at, close=100, ma10=97, ma35=96,
                 high=101, low=99)
    prior = dict(point, close_time_ms=at-1800000, close=99, low=98.6)
    snapshot = dict(as_of_ms=exchange.now*1000, timeframes={
        '1h': {'ma_path': {'confirmed_points': [point]}},
        '30m': {'ma_path': {'confirmed_points': [prior, point]}},
    })
    if mode == 'keep':
        point['high'] = 103
    elif mode == 'invalidate':
        context['mark_price'] = 97
    elif mode == 'stale':
        point['is_confirmed'] = False
    output = handoff.arbitrate(r.conn,state,context,snapshot,broker.children(),
                               int(exchange.now//300))
    if mode == 'replace':
        assert output and output[0] == 'better_pending_plan'
    elif mode == 'invalidate':
        assert output == ('original_plan_invalidated', None)
    else:
        assert output is None
