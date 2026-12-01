import fcntl
import json
import sqlite3
from pathlib import Path

import pytest

from live import scenario_approved_rearm as rearm
from live.scenario_broker import BrokerConditionalEntryPreflightRejected, BrokerNotReady
from live.scenario_runtime import ScenarioRuntime
from live.shared_entry_coordinator import mutation_lock
from tests.test_scenario_execution import live, persist, reply


def point(at, fast, slow, high, low, close):
    return dict(is_confirmed=True, close_time_ms=at*1000, ma10=fast, ma35=slow,
                high=high, low=low, close=close)


def snapshot(now):
    def frame(*points):
        return {"ma_path": {"confirmed_points": points}}
    return dict(as_of_ms=now*1000, timeframes={
        "1h":frame(point(now-3600,99,100,100,97,99), point(now,100,99,101,98,100.5)),
        "1d":frame(point(now-3600,100,99,120,80,100)),
        "1w":frame(point(now-3600,100,99,125,79,100)),
    })


def stage(live, monkeypatch):
    b,e=live
    monkeypatch.setenv("PRISM_BTC_APPROVED_REARM_WAIT_SECONDS", "20")
    monkeypatch.setenv("PRISM_BTC_APPROVED_REARM_FRACTION", "0.5")
    now=[1800000000]
    b.clock=lambda:now[0]
    p=persist(b,entries=[dict(id='one',price=102,quantity=.1,trigger_price=101)],
              chase=dict(max_bps=0,max_reprices=0))
    active_state=json.loads(b.conn.execute("SELECT body FROM llm_scenario_state WHERE id=1").fetchone()[0])
    active_state['active'].update(current_plan=p,stop_policy={'initial_action_id':'a1'})
    b.conn.execute("UPDATE llm_scenario_state SET body=? WHERE id=1",(json.dumps(active_state),))
    b.conn.commit()
    def quote(value):
        monkeypatch.setattr(e,"get_tickers",lambda **_:reply([dict(
            symbol="BTCUSDT",markPrice=str(value),lastPrice=str(value),nextFundingTime="1800003600000")]))
    quote(102)
    with pytest.raises(BrokerConditionalEntryPreflightRejected):
        b.execute(p,'a1')
    assert not e.writes and not b.children()
    with mutation_lock(b.conn):
        assert rearm.park(b,p,'a1',snapshot(now[0]),now[0]//300)
    return b,e,p,now,quote


@pytest.mark.parametrize("factory", [None, sqlite3.Row])
def test_approval_is_preserved_and_rearmed_once_outside_protection(live, monkeypatch, factory):
    live[0].conn.row_factory = factory
    b,e,p,now,quote=stage(live,monkeypatch)
    evidence=b.reconcile()
    assert not evidence['intents'] and not e.writes
    raw=b.conn.execute("SELECT payload FROM llm_scenario_intents WHERE id='a1'").fetchone()[0]
    def wake(delay):
        assert delay == 20
        db=next(r[2] for r in b.conn.execute('PRAGMA database_list') if r[1]=='main')
        with open(str(Path(db).resolve())+'.btc-execution.lock','a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        now[0]+=int(delay)
        quote(100)
    assert rearm.attempt(b,'a1',sleeper=wake)=='conditional_entry_rearm_submitted'
    command=b.children()[0]['request']
    assert (command['qty'],command['triggerPrice'],command['price'],command['stopLoss'])==('0.05','101','102','98')
    assert json.loads(raw)==p
    assert b.conn.execute("SELECT payload FROM llm_scenario_intents WHERE id='a1'").fetchone()[0]==raw
    assert rearm.attempt(b,'a1',sleeper=wake)=='conditional_entry_rearm_retired'
    assert len([w for w in e.writes if w[0]=='place'])==1


@pytest.mark.parametrize('failure', ['expiry','halt','price','last','settings','ack'])
def test_rearm_never_retries_unknown_or_bypasses_current_guards(live,monkeypatch,failure):
    b,e,p,now,quote=stage(live,monkeypatch)
    now[0] += 300 if failure=='expiry' else 20
    quote(102 if failure=='price' else 100)
    if failure=='last':
        monkeypatch.setattr(e,"get_tickers",lambda **_:reply([dict(
            symbol="BTCUSDT", markPrice="100", lastPrice="102", nextFundingTime="1800003600000")]))
    if failure=='halt':
        monkeypatch.setattr(b,'_new_risk_enabled',lambda:False)
    if failure=='settings':
        monkeypatch.delenv('PRISM_BTC_APPROVED_REARM_FRACTION')
    if failure=='ack':
        e.lose_ack=True
    if failure=='ack':
        with pytest.raises(BrokerNotReady):
            rearm.attempt(b,'a1')
    else:
        assert rearm.attempt(b,'a1')=='conditional_entry_rearm_retired'
    assert rearm.attempt(b,'a1')=='conditional_entry_rearm_retired'
    assert len([w for w in e.writes if w[0]=='place'])==(failure=='ack')


def test_runtime_resumes_its_own_approved_wait_and_hides_private_token(live, monkeypatch):
    b,e,p,now,quote=stage(live,monkeypatch)
    runtime=ScenarioRuntime(b.conn,b,lambda *_: None,lambda: {},clock=lambda:now[0])
    monkeypatch.setattr(runtime, '_tick', lambda claimed: dict(
        status='intent_pending',reason='conditional_entry_wait_reset',_approved_rearm_intent='a1'))
    real=rearm.attempt
    def resume(broker, ident):
        now[0]+=20
        quote(100)
        return real(broker,ident)
    monkeypatch.setattr(rearm,"attempt",resume)
    result=runtime.tick()
    assert result['reason']=='awaiting_exact_evidence'
    assert result['conditional_rearm']=='conditional_entry_rearm_submitted'
    assert '_approved_rearm_intent' not in result
    assert len([w for w in e.writes if w[0]=='place'])==1


def test_existing_protection_reconcile_retires_wait_when_control_turns_off(live, monkeypatch):
    b,e,p,now,_=stage(live,monkeypatch)
    monkeypatch.setattr(b, '_new_risk_enabled',lambda:False)
    result=b.reconcile()
    assert result['intents'][0]['terminal'] and result['settlement']['no_fills_confirmed']
    assert not e.writes


def test_snapshot_gates_retest_only_after_confirmed_hourly_break():
    from decimal import Decimal as D

    now=1800000000
    value=snapshot(now)
    assert rearm._eligible_episode(value,1,D('101'),D('98'),now*1000)==now
    latest=value['timeframes']['1h']['ma_path']['confirmed_points'][-1]
    latest['close']=100
    assert rearm._eligible_episode(value,1,D('101'),D('98'),now*1000) is None
    latest['close']=100.5
    day=value['timeframes']['1d']['ma_path']['confirmed_points'][0]
    week=value['timeframes']['1w']['ma_path']['confirmed_points'][0]
    day.update(high=102,ma10=95)
    assert rearm._eligible_episode(value,1,D('101'),D('98'),now*1000)==now
    week.update(ma10=95)
    assert rearm._eligible_episode(value,1,D('101'),D('98'),now*1000) is None


def test_settings_fail_closed_when_missing_or_malformed(monkeypatch):
    import live.shared_entry_coordinator as configuration
    monkeypatch.setattr(configuration,'ENV_PATH',None)
    monkeypatch.setattr(rearm,'configuration_environment',lambda: {})
    assert rearm._settings() is None
    monkeypatch.setattr(rearm,'configuration_environment',lambda: {
        'PRISM_BTC_APPROVED_REARM_WAIT_SECONDS':None,
        'PRISM_BTC_APPROVED_REARM_FRACTION':'NaN',
    })
    assert rearm._settings() is None
