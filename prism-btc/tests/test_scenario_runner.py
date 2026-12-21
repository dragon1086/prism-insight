import sqlite3
import json
import sys
import pytest
from types import SimpleNamespace

from live.scenario_runner import run_once


def _main_failure_fixture(tmp_path, monkeypatch, error, stage):
    from live import scenario_runner, scenario_control, scenario_broker, tracking
    path = tmp_path / 'runner.db'
    c = tracking.get_connection(path)
    tracking.ensure_schema(c)
    c.close()
    monkeypatch.setattr(sys, 'argv', ['scenario_runner', '--execute', '--root-db', str(path)])
    monkeypatch.setattr(scenario_control, 'read_control', lambda conn: {'main_uid': '123', 'state': 'active'})
    monkeypatch.setattr(scenario_control, 'existing_account_bindings', lambda conn: ('123', '456'))
    calls = []
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(scenario_broker, 'ScenarioDemoBroker', fail if stage == 'broker_init' else lambda *a, **k: object())
    monkeypatch.setattr(scenario_runner, 'run_once', fail if stage == 'run' else lambda *a, **k: calls.append('run'))
    if stage == 'control':
        monkeypatch.setattr(scenario_control, 'read_control', fail)
    monkeypatch.setattr(scenario_runner, 'deliver_notices', lambda conn, result: calls.append('delivery'))
    return scenario_runner, path, calls


@pytest.mark.parametrize('mode', ['--execute', '--protect-only'])
def test_main_constructor_lock_contention_is_skip_without_delivery(tmp_path, monkeypatch, capsys, mode):
    from live.entry_reservations import LockBusy
    runner, path, calls = _main_failure_fixture(tmp_path, monkeypatch, LockBusy('secret'), 'broker_init')
    monkeypatch.setattr(sys, 'argv', ['scenario_runner', mode, '--root-db', str(path)])
    health = []
    monkeypatch.setattr(runner, 'record_health', lambda conn, result, **kw: health.append(dict(result)))
    assert runner.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'lock_busy'
    assert result['failure_stage'] == 'broker_init'
    assert result['model_called'] is False
    assert health == [result]
    assert calls == []
    assert 'secret' not in json.dumps(result)


@pytest.mark.parametrize('stage', ['control', 'broker_init', 'run'])
def test_main_unexpected_failure_records_safe_stage_and_remains_blocked(tmp_path, monkeypatch, capsys, stage):
    runner, path, calls = _main_failure_fixture(tmp_path, monkeypatch, ValueError('token=secret'), stage)
    health = []
    monkeypatch.setattr(runner, 'record_health', lambda conn, result, **kw: health.append(dict(result)))
    assert runner.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'blocked'
    assert result['reason'] == 'scenario_runtime_unavailable'
    assert result['failure_stage'] == stage
    assert result['error_type'] == 'ValueError'
    assert health == [result]
    assert calls == ['delivery']
    assert 'secret' not in json.dumps(result)


def test_lock_skip_never_resolves_existing_incident(tmp_path):
    from live.scenario_runner import notify_runtime_status
    c = sqlite3.connect(tmp_path / 'state.db')
    notify_runtime_status(c, {'status': 'blocked', 'reason': 'protection_unconfirmed'})
    notify_runtime_status(c, {'status': 'lock_busy', 'failure_stage': 'broker_init'})
    assert c.execute('SELECT active FROM llm_scenario_runner_incident').fetchone()[0] == 1
    assert c.execute('SELECT kind FROM llm_scenario_outbox').fetchall() == [('PENDING',)]
    c.close()


@pytest.mark.parametrize('failure', [sqlite3.OperationalError('secret db path'), PermissionError('secret auth')])
def test_main_real_failure_health_record_is_error_not_recovery(tmp_path, monkeypatch, capsys, failure):
    runner, path, calls = _main_failure_fixture(tmp_path, monkeypatch, failure, 'broker_init')
    assert runner.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'blocked'
    c = sqlite3.connect(path)
    rows = c.execute('SELECT kind, message FROM btc_events').fetchall()
    assert rows == [
        ('error', 'scenario tick blocked: scenario_runtime_unavailable; failure_stage=broker_init; error_type=' + type(failure).__name__),
        ('heartbeat', 'scenario tick: blocked'),
    ]
    assert 'secret' not in str(rows)
    assert calls == ['delivery']
    c.close()


def test_main_unknown_exception_type_and_health_failure_are_sanitized(tmp_path, monkeypatch, capsys):
    error = type('SecretTokenInClassName', (Exception,), {})('secret payload')
    runner, _, calls = _main_failure_fixture(tmp_path, monkeypatch, error, 'broker_init')
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('secret database')
    monkeypatch.setattr(runner, 'record_health', unavailable)
    assert runner.main() == 1
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result['status'] == 'blocked'
    assert result['error_type'] == 'Exception'
    assert result['health_recording'] == 'failed'
    assert 'secret' not in output.lower()
    assert calls == ['delivery']


def test_main_lock_skip_records_only_non_success_heartbeat(tmp_path, monkeypatch, capsys):
    from live.entry_reservations import LockBusy
    runner, path, calls = _main_failure_fixture(tmp_path, monkeypatch, LockBusy('secret'), 'broker_init')
    assert runner.main() == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'lock_busy'
    c = sqlite3.connect(path)
    assert c.execute('SELECT kind, message FROM btc_events').fetchall() == [('heartbeat', 'scenario tick: lock_busy')]
    assert not c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'llm_scenario_%incident'").fetchall()
    assert calls == []
    c.close()


def test_default_does_not_construct_runtime_or_call_broker(tmp_path):
    c=sqlite3.connect(tmp_path/'state.db')
    assert run_once(c,SimpleNamespace(environment='demo',lane='MAIN'))['status']=='execution_disabled'
    assert not c.execute("select name from sqlite_master where name like 'llm_%'").fetchall()
    c.close()


def test_wrong_account_never_reconciles(tmp_path):
    c=sqlite3.connect(tmp_path/'state.db')
    b=SimpleNamespace(environment='live',lane='MAIN',reconcile=lambda:1/0)
    assert run_once(c,b,protect_only=True)['reason']=='demo_main_required'
    c.close()


def test_protection_only_never_calls_model_or_market(tmp_path):
    c=sqlite3.connect(tmp_path/'state.db')
    calls=[]
    def reconcile():
        calls.append('protect')
        return {'protection_confirmed':True}
    b=SimpleNamespace(environment='demo',lane='MAIN',reconcile=reconcile)
    r=run_once(c,b,protect_only=True,snapshot=lambda:1/0,proposal=lambda *a:1/0)
    assert r['status']=='protection_checked' and calls==['protect'] and not r['model_called']
    c.close()


def test_readonly_adapter_is_not_claimed_as_protection(tmp_path):
    c=sqlite3.connect(tmp_path/'state.db')
    b=SimpleNamespace(environment='demo',lane='MAIN',reconcile=lambda:{'protection_status':'not_managed_by_scenario_adapter'})
    assert run_once(c,b,protect_only=True)['status']=='blocked'
    c.close()


def test_failed_protection_private_incident_dedup_and_verified_recovery(tmp_path):
    from live.scenario_runner import notify_runtime_status
    c=sqlite3.connect(tmp_path/'state.db')
    failure={'status':'blocked','reason':'protection_unconfirmed'}
    notify_runtime_status(c,failure,clock=lambda:1000)
    notify_runtime_status(c,failure,clock=lambda:1010)
    assert c.execute('SELECT count(*) FROM llm_scenario_outbox').fetchone()[0]==1
    notify_runtime_status(c,{'status':'wait'},clock=lambda:1020)
    assert c.execute('SELECT active FROM llm_scenario_runner_incident').fetchone()[0]==1
    notify_runtime_status(c,{'status':'protection_checked'},clock=lambda:1030)
    assert c.execute('SELECT count(*) FROM llm_scenario_outbox').fetchone()[0]==2
    assert c.execute('SELECT active FROM llm_scenario_runner_incident').fetchone()[0]==0
    c.close()


def test_independent_protection_queues_broker_alarm_without_model(tmp_path):
    c=sqlite3.connect(tmp_path/'state.db')
    b=SimpleNamespace(environment='demo',lane='MAIN',reconcile=lambda:{
        'protection_confirmed':False,'notices':[{'event_id':'p1','kind':'PENDING','timestamp':1000}]})
    assert run_once(c,b,protect_only=True)['status']=='blocked'
    assert c.execute('SELECT event_id FROM llm_scenario_outbox').fetchone()[0]=='p1'
    c.close()


def test_replay_protection_skips_operational_notice_queue(tmp_path):
    from live.scenario_protection_cycle import reconcile_protection

    conn = sqlite3.connect(tmp_path / 'state.db')
    evidence = {
        'protection_confirmed': True,
        'notices': [{'event_id': 'p1', 'kind': 'PENDING', 'timestamp': 1000}],
    }
    broker = SimpleNamespace(environment='demo', lane='MAIN', reconcile=lambda: evidence)
    try:
        assert reconcile_protection(conn, broker) == evidence
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='llm_scenario_outbox'"
        ).fetchone() is None
        assert run_once(conn, broker, protect_only=True)['status'] == 'protection_checked'
        assert conn.execute('SELECT event_id FROM llm_scenario_outbox').fetchall() == [('p1',)]
    finally:
        conn.close()


@pytest.mark.parametrize('reason', ['llm_output_contract_failed', 'llm_call_failed', 'llm_input_preparation_failed'])
@pytest.mark.parametrize('recovery', [
    {'status':'wait'}, {'status':'intent_pending','reason':'awaiting_exact_evidence'}])
def test_model_incident_only_validated_model_outcome_recovers(tmp_path, reason, recovery):
    from live.scenario_runner import notify_runtime_status
    c=sqlite3.connect(tmp_path/'state.db')
    failure={'status':'blocked','reason':reason,'details':'secret raw response'}
    for stamp in (1000,1010):
        notify_runtime_status(c,failure,clock=lambda:stamp)
    for result in ({'status':'protection_checked'}, {'status':'intent_pending'},
                   {'status':'intent_pending','reason':'awaiting_exact_evidence','model_deferred':True},
                   {'status':'intent_pending','reason':'submission_unknown'},
                   {'status':'lock_busy'}, {'status':'blocked','reason':'new_risk_halted'}):
        notify_runtime_status(c,result,clock=lambda:1020)
    assert c.execute('SELECT active FROM llm_scenario_model_incident').fetchone()[0]==1
    assert c.execute('SELECT count(*) FROM llm_scenario_runner_incident').fetchone()[0]==0
    assert c.execute('SELECT kind FROM llm_scenario_outbox').fetchall()==[('MODEL_ERROR',)]
    assert 'secret' not in c.execute('SELECT body FROM llm_scenario_outbox').fetchone()[0]
    notify_runtime_status(c,recovery,clock=lambda:1030)
    notify_runtime_status(c,recovery,clock=lambda:1040)
    assert c.execute('SELECT active FROM llm_scenario_model_incident').fetchone()[0]==0
    assert c.execute('SELECT kind FROM llm_scenario_outbox').fetchall()==[('MODEL_ERROR',),('MODEL_RECOVERED',)]
    notify_runtime_status(c,failure,clock=lambda:1050)
    assert c.execute('SELECT count(*) FROM llm_scenario_outbox').fetchone()[0]==3
    c.close()


@pytest.mark.parametrize('code', ['review_contract_failure', 'review_tape_failure', 'review_deadline_failure'])
def test_calculated_failure_alert_is_not_cleared_by_protection(tmp_path, code):
    from live.scenario_runner import notify_runtime_status
    c = sqlite3.connect(tmp_path / 'alerts.db')
    failure = dict(status='blocked', reason='reconciliation_or_proposal_failed',
                   failure_stage='proposal_call', failure_code=code, details='SECRET_RAW')
    notify_runtime_status(c, failure, clock=lambda: 1000)
    notify_runtime_status(c, failure, clock=lambda: 1005)
    notify_runtime_status(c, dict(status='protection_checked'), clock=lambda: 1015)
    rows = c.execute('SELECT kind,body FROM llm_scenario_outbox').fetchall()
    assert [r[0] for r in rows] == ['MODEL_ERROR']
    assert '판단 처리 오류' in rows[0][1]
    assert 'SECRET_RAW' not in rows[0][1]
    assert c.execute('SELECT active FROM llm_scenario_model_incident').fetchone()[0] == 1
    assert c.execute('SELECT count(*) FROM llm_scenario_runner_incident').fetchone()[0] == 0
    notify_runtime_status(c, dict(status='wait'), clock=lambda: 1030)
    notify_runtime_status(c, dict(status='wait'), clock=lambda: 1035)
    assert c.execute('SELECT kind FROM llm_scenario_outbox').fetchall() == [('MODEL_ERROR',), ('MODEL_RECOVERED',)]
    notify_runtime_status(c, failure, clock=lambda: 1040)
    assert c.execute('SELECT count(*) FROM llm_scenario_outbox').fetchone()[0] == 3
    c.close()


def test_concurrent_protection_and_model_incidents_recover_independently(tmp_path):
    from live.scenario_runner import notify_runtime_status
    c=sqlite3.connect(tmp_path/'state.db')
    for reason in ('protection_unconfirmed','llm_output_contract_failed'):
        notify_runtime_status(c,{'status':'blocked','reason':reason},clock=lambda:1000)
    notify_runtime_status(c,{'status':'protection_checked'},clock=lambda:1010)
    assert c.execute('SELECT active FROM llm_scenario_runner_incident').fetchone()[0]==0
    assert c.execute('SELECT active FROM llm_scenario_model_incident').fetchone()[0]==1
    notify_runtime_status(c,{'status':'wait'},clock=lambda:1020)
    assert c.execute('SELECT kind FROM llm_scenario_outbox').fetchall()==[
        ('PENDING',),('MODEL_ERROR',),('RESOLVED',),('MODEL_RECOVERED',)]


@pytest.mark.parametrize('code', ['fresh_safety_rejection', 'scenario_risk_budget_exceeded', 'unknown_review_failure'])
def test_non_model_safety_rejection_is_not_misclassified_as_model_failure(tmp_path, code):
    from live.scenario_runner import notify_runtime_status
    c = sqlite3.connect(tmp_path / 'non_model.db')
    notify_runtime_status(c, dict(status='blocked', reason='reconciliation_or_proposal_failed',
                                 failure_code=code), clock=lambda: 1000)
    assert c.execute('SELECT count(*) FROM llm_scenario_model_incident').fetchone()[0] == 0
    assert c.execute('SELECT kind FROM llm_scenario_outbox').fetchall() == [('PENDING',)]
    c.close()


def test_health_uses_scenario_observation_not_stale_legacy_cursor(tmp_path):
    from datetime import datetime,timezone
    from live import tracking,healthcheck
    from live.scenario_control import begin_transition,activate
    from live.scenario_runner import record_health
    c=tracking.get_connection(tmp_path/'state.db');tracking.ensure_schema(c)
    begin_transition(c,'123',clock=lambda:1000)
    activate(c,proof=lambda:dict(captured_at=1000,main_uid='123',main_flat=True,
        swing_flat=True,all_orders_terminal=True,legacy_clear=True,broker_ready=True),clock=lambda:1000)
    record_health(c,{'status':'wait'},snapshot={'valid':True,'as_of_ms':1000000})
    assert healthcheck._check_price_stale(c,'demo',datetime.fromtimestamp(1010,timezone.utc)) is None
    assert healthcheck._check_price_stale(c,'demo',datetime.fromtimestamp(2000,timezone.utc))['code']=='price_stale'
    c.close()


@pytest.mark.parametrize('fault', [None, 'held', 'orders', 'fenced', 'missing', 'status'])
def test_protection_health_flat_proof_requires_exchange_observation(tmp_path, fault):
    c = sqlite3.connect(tmp_path/'health.db')
    observation = {'exchange_flat': True, 'open_orders': [], 'legacy_fenced': False}
    evidence = {'protection_confirmed': True, 'protection_status': 'verified_flat_no_exposure',
                'observation': observation}
    if fault == 'held':
        observation['exchange_flat'] = False
    elif fault == 'orders':
        observation['open_orders'] = [{'id': 'unknown'}]
    elif fault == 'fenced':
        observation['legacy_fenced'] = True
    elif fault == 'missing':
        evidence.pop('observation')
    elif fault == 'status':
        evidence['protection_status'] = 'protected_position'
    broker = SimpleNamespace(environment='demo', lane='MAIN', reconcile=lambda: evidence)
    result = run_once(c, broker, protect_only=True)
    assert result['verified_flat'] is (fault is None)
    c.close()


def test_health_lanes_overwrite_failures_without_changing_market_timestamp(tmp_path):
    from live import tracking
    from live.scenario_runner import record_health
    c = tracking.get_connection(tmp_path/'health.db')
    tracking.ensure_schema(c)
    tracking.set_meta(c, 'scenario_input_asof_ms', 1000, 'demo')
    record_health(c, {'status': 'blocked', 'reason': 'new_risk_halted', 'verified_flat_halt': True},
                  loop='decision', clock=lambda: 2000)
    record_health(c, {'status': 'protection_checked', 'verified_flat': True},
                  loop='protection', clock=lambda: 2001)
    record_health(c, {'status': 'blocked', 'reason': 'protection_unconfirmed'},
                  loop='protection', clock=lambda: 2002)
    decision = json.loads(tracking.get_meta(c, 'scenario_health_decision', 'demo'))
    protection = json.loads(tracking.get_meta(c, 'scenario_health_protection', 'demo'))
    assert decision['verified_flat_halt'] is True and decision['at'] == 2000
    assert protection['status'] == 'blocked' and protection['verified_flat'] is False
    assert tracking.get_meta(c, 'scenario_input_asof_ms', 'demo') == 1000
    record_health(c, {'status': 'lock_busy'}, loop='decision', clock=lambda: 2003)
    assert json.loads(tracking.get_meta(c, 'scenario_health_decision', 'demo'))['verified_flat_halt'] is False
    c.close()


@pytest.mark.parametrize('fault', [None, 'held', 'orders', 'accounting', 'fenced'])
def test_runtime_halt_proof_is_conservative_without_market_call(tmp_path, fault):
    from tests.test_scenario_runtime import Broker
    from live.scenario_runtime import ScenarioRuntime
    c = sqlite3.connect(tmp_path/'health.db')
    b = Broker()
    b.ctx.update(new_risk_blocked=True, accounting_status='confirmed')
    if fault == 'held':
        b.ctx['positions'] = [{'price': 100, 'quantity': 1}]
    elif fault == 'orders':
        b.ctx['pending_entries'] = [{'id': 'entry', 'price': 100, 'quantity': 1}]
    elif fault == 'accounting':
        b.ctx['accounting_status'] = 'pending'
    elif fault == 'fenced':
        b.ctx['legacy_fenced'] = True
    runtime = ScenarioRuntime(c, b, lambda *a: 1/0, lambda: 1/0, clock=lambda: 1800000000)
    result = runtime.tick()
    assert (result.get('verified_flat_halt') is True) is (fault is None)
    assert not b.executed
    c.close()


def test_submission_unknown_is_preserved_as_error_even_without_decision_slot(tmp_path):
    from live import tracking
    from live.scenario_runner import record_health
    c = tracking.get_connection(tmp_path/'unknown.db')
    tracking.ensure_schema(c)
    record_health(c, {'status': 'intent_pending', 'reason': 'submission_unknown'}, loop='decision')
    record_health(c, {'status': 'intent_pending', 'reason': 'awaiting_cancellation'}, loop='decision')
    record_health(c, {'status': 'wait'}, loop='decision')
    errors = c.execute("SELECT message FROM btc_events WHERE mode='demo' AND level='error'").fetchall()
    assert [row[0] for row in errors] == ['scenario tick: submission_unknown']
    c.close()


@pytest.mark.parametrize('flags,enabled',[(['--execute','--calculated-review'],True),(['--execute','--calculated-review','--demo-fee-reference'],True),(['--execute','--calculated-review','--prepared-entry-plans'],True),(['--protect-only'],False)])
def test_cli_enables_economics_only_for_decision_broker(tmp_path,monkeypatch,capsys,flags,enabled):
    import inspect
    from live import scenario_broker
    runner,path,_=_main_failure_fixture(tmp_path,monkeypatch,ValueError('unused'),'none')
    monkeypatch.setattr(sys,'argv',['runner',*flags,'--root-db',str(path)])
    configured={}
    def broker(*a,**kw):
        configured.update(kw);return object()
    def checked(conn,adapter,**kw):
        inspect.signature(run_once).bind(conn,adapter,**kw)
        return {'status':'wait','model_called':False}
    monkeypatch.setattr(scenario_broker,'ScenarioDemoBroker',broker)
    monkeypatch.setattr(runner,'run_once',checked)
    assert runner.main()==0
    assert configured['entry_economics_enabled'] is enabled
    assert configured['entry_fee_reference_enabled'] is ('--demo-fee-reference' in flags)
    assert configured.get('prepared_entry_plans_enabled',False) is ('--prepared-entry-plans' in flags)
    assert json.loads(capsys.readouterr().out)['status']=='wait'


@pytest.mark.parametrize('flags',[[],['--execute'],['--execute','--calculated-review','--protect-only'],['--execute','--calculated-review','--activate']])
def test_fee_reference_cannot_activate_or_run_protection(monkeypatch,flags):
    from live import scenario_runner
    monkeypatch.setattr(sys,'argv',['runner','--demo-fee-reference',*flags])
    with pytest.raises(SystemExit) as e:scenario_runner.main()
    assert e.value.code==2


@pytest.mark.parametrize('flags',[[],['--execute'],['--execute','--calculated-review','--protect-only'],['--execute','--calculated-review','--activate']])
def test_prepared_plans_cannot_activate_or_run_protection(monkeypatch,flags):
    from live import scenario_runner
    monkeypatch.setattr(sys,'argv',['runner','--prepared-entry-plans',*flags])
    with pytest.raises(SystemExit)as e:scenario_runner.main()
    assert e.value.code==2


def _overload_db():
    c=sqlite3.connect(':memory:')
    c.execute('CREATE TABLE llm_scenario_decisions(slot INTEGER,outcome TEXT)')
    c.execute('CREATE TABLE llm_scenario_review_events(slot INTEGER,sequence INTEGER,body TEXT)')
    c.execute('INSERT INTO llm_scenario_decisions VALUES(1,?)',(json.dumps(dict(status='blocked',reason='llm_call_failed',failure_detail='overloaded')),))
    c.execute('INSERT INTO llm_scenario_review_events VALUES(1,0,?)',(json.dumps(dict(kind='MODEL_ERROR',failure_detail='overloaded',retry_after_seconds=321,failed_at=100)),))
    c.commit();return c


def test_provider_wait_preserves_protection_and_skips_model_until_boundary(monkeypatch):
    from live import scenario_runner as r
    c=_overload_db();calls=[]
    broker=SimpleNamespace(environment='demo',lane='MAIN',reconcile=lambda:(calls.append('protect')or dict(protection_confirmed=True)))
    monkeypatch.setattr(r,'ScenarioRuntime',lambda *a,**k:SimpleNamespace(tick=lambda:(calls.append('model')or dict(status='wait'))))
    monkeypatch.setattr(r.time,'time',lambda:420.)
    value=r._run_once(c,broker,execute=True,calculated_review=True)
    assert value['status']=='model_cooldown'and value['retry_at']==421 and value['model_deferred']is True
    assert calls==['protect']
    monkeypatch.setattr(r.time,'time',lambda:421.)
    assert r._run_once(c,broker,execute=True,calculated_review=True)['status']=='wait'
    assert calls==['protect','model']


def test_provider_wait_never_masks_unverified_protection(monkeypatch):
    from live import scenario_runner as r
    c=_overload_db();broker=SimpleNamespace(environment='demo',lane='MAIN',reconcile=lambda:dict(protection_confirmed=False))
    monkeypatch.setattr(r.time,'time',lambda:420.)
    monkeypatch.setattr(r,'ScenarioRuntime',lambda *a,**k:pytest.fail('no model during provider wait'))
    value=r._run_once(c,broker,execute=True,calculated_review=True)
    assert value['status']=='blocked'and value['reason']=='protection_not_verified_by_scenario_adapter'
    assert value['model_deferred']is True


def test_legacy_error_without_retry_after_does_not_invent_a_deadline():
    from live import scenario_runner as r
    c=_overload_db();c.execute('UPDATE llm_scenario_review_events SET body=?',(json.dumps(dict(kind='MODEL_ERROR',failure_detail='overloaded')),));c.commit()
    assert r._provider_retry_at(c,420)is None


def test_invalid_retry_evidence_still_runs_protection_and_never_model(monkeypatch):
    from live import scenario_runner as r
    c=_overload_db();c.execute('UPDATE llm_scenario_review_events SET body=?',(json.dumps(dict(kind='MODEL_ERROR',retry_after_seconds=True,failed_at=100)),));c.commit();calls=[]
    b=SimpleNamespace(environment='demo',lane='MAIN',reconcile=lambda:(calls.append('protect')or dict(protection_confirmed=True)))
    monkeypatch.setattr(r.time,'time',lambda:420.)
    monkeypatch.setattr(r,'ScenarioRuntime',lambda *a,**k:pytest.fail('invalid cooldown evidence must not reach model'))
    result=r._run_once(c,b,execute=True,calculated_review=True)
    assert result['status']=='blocked'and result['reason']=='provider_retry_evidence_invalid'
    assert calls==['protect']


@pytest.mark.parametrize("flags", [["--protect-only"], ["--execute"], ["--execute", "--calculated-review"]])
def test_preload_only_before_calculated_decisions(tmp_path, monkeypatch, flags):
    from live import scenario_broker, shared_entry_coordinator
    runner, path, calls = _main_failure_fixture(tmp_path, monkeypatch, ValueError(), "run")
    monkeypatch.setattr(sys, "argv", ["scenario_runner", *flags, "--root-db", str(path)])
    monkeypatch.setattr(shared_entry_coordinator, "configuration_environment",
                        lambda: {"BTC_DEMO_CURSOR_PRELOAD_SECONDS": "1"})
    monkeypatch.setattr(scenario_broker, "preload_flat_decision", lambda broker, value: calls.append(value))
    def run(*args, **kwargs):
        calls.append("run")
        return {"status": "wait"}

    monkeypatch.setattr(runner, "run_once", run)
    monkeypatch.setattr(runner, "record_health", lambda *a, **k: None)
    monkeypatch.setattr(runner, "forward_run", lambda *a, **k: None)
    assert runner.main() == 0
    assert calls == (["1"] if "--calculated-review" in flags else []) + ["run", "delivery"]
