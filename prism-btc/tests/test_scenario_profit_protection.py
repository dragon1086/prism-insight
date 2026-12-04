from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from live.scenario_profit_protection import _plan, apply, completed_mark_bar, settings

NOW = 1800000000
BAR = (NOW*1000, Decimal("113"), Decimal("87"))
POLICY = (Decimal("1"), Decimal(".00055"))


def fixture(side="LONG"):
    sign = 1 if side == "LONG" else -1
    stop = 100-sign*10
    own = "Buy" if sign == 1 else "Sell"
    active = dict(scenario_id="scenario", side=side, hard_stop=stop,
                  stop_policy=dict(initial_action_id="open", initial_hard_stop=stop))
    fill = dict(execTime=NOW*1000-1800001,execType="Trade",orderId="entry",symbol="BTCUSDT",
                side=own,execQty="1",execPrice="100")
    kids = [
        dict(kind="entry",status="TERMINAL",intent_id="open",order_id="entry",
             evidence=dict(order=dict(orderStatus="Filled"),executions=[fill])),
        dict(kind="tp",status="LIVE",intent_id="open",
             evidence=dict(order=dict(price=str(100+sign*20)),executions=[])),
    ]
    context = dict(scenario_id="scenario",positions=[dict(price=100,quantity=1)],pending_entries=[],
        unknown_intents=False,legacy_fenced=False,protection_ok=True,accounting_status="confirmed",
        mark_price=100+sign*5,price_tick=.1,recorded_scenario_net=-.06,account_captured_at=NOW,
        account_version="capture",
        observed_execution_fee_evidence=dict(status="AVAILABLE",basis="HISTORICAL_VERIFIED_EXECUTIONS",
            source_sha256="a"*64,rates={"TAKER":dict(maximum=.000605,minimum=.000605,latest_at=NOW,
                                                  earliest_at=NOW-1,count=1)}))
    return active,kids,context


@pytest.mark.parametrize("side,expected",[("LONG","100.3"),("SHORT","99.7")])
def test_plan_only_after_complete_bar_and_before_first_profit(side,expected):
    active,kids,ctx=fixture(side)
    assert _plan(active,kids,ctx,BAR,*POLICY,NOW)==(Decimal(expected),Decimal(1))
    late=deepcopy(kids)
    late[0]["evidence"]["executions"][0]["execTime"]=NOW*1000-1799999
    assert _plan(active,late,ctx,BAR,*POLICY,NOW) is None
    filled=deepcopy(kids)
    filled[1]["evidence"]["executions"]=[{"execId":"target"}]
    assert _plan(active,filled,ctx,BAR,*POLICY,NOW) is None
    assert _plan(active,kids,dict(ctx,mark_price=100),BAR,*POLICY,NOW) is None
    assert _plan(active,kids,dict(ctx,management_quarantine={"on":True}),BAR,*POLICY,NOW) is None
    assert _plan(dict(active,hard_stop=100),kids,ctx,BAR,*POLICY,NOW) is None


def test_completed_mark_bar_requires_exact_candle():
    close=NOW*1000
    bar=[str(close-1800000),"100","113","87","106"]
    fake=SimpleNamespace(_call=lambda *a,**k:dict(result=dict(symbol="BTCUSDT",category="linear",list=[bar])))
    assert completed_mark_bar(fake,dict(as_of_ms=close+5000))==BAR
    bar[0]=str(close)
    with pytest.raises(ValueError,match="mark_candle"):
        completed_mark_bar(fake,dict(as_of_ms=close+5000))


@pytest.mark.parametrize("readback",[True,False])
def test_apply_records_attempt_before_atomic_stop_and_never_retries(readback):
    active,kids,ctx=fixture()
    state=dict(active=active,version=0)
    observed=dict(account_version="capture",legacy_fenced=False,mark_price=105,
                  position=dict(size="1",stopLoss="90"))
    saves,posts=[],[]
    def move(account, stop, side):
        assert saves[-1]["active"]["pre_target_protection"]["status"]=="ATTEMPTED"
        assert account is observed and side=="LONG"
        posts.append(stop)
        if not readback:
            raise TimeoutError("submission response unavailable")
        return dict(observed, position=dict(size="1",stopLoss=str(stop)))
    broker=SimpleNamespace(children=lambda _:kids,capture_account=lambda:observed,_ensure_protection=move,
                           _verify_protection=lambda *_:True)
    runtime=SimpleNamespace(clock=lambda:NOW,broker=broker,_save=lambda s:saves.append(deepcopy(s)))
    assert apply(runtime,state,ctx,BAR,POLICY)==(
        "pre_target_protection_confirmed" if readback else "pre_target_protection_unconfirmed")
    assert active["hard_stop"]==(100.3 if readback else 90)
    assert apply(runtime,state,ctx,BAR,POLICY) is None
    assert posts==[Decimal("100.3")]


def test_settings_remain_disabled_without_explicit_trigger():
    assert settings({}) is None
    with pytest.raises((KeyError,ValueError)):
        settings({"BTC_PRE_TARGET_PROTECTION_TRIGGER_R":"1"})


def test_new_account_observation_must_match_the_approved_wait():
    active,kids,ctx=fixture()
    state=dict(active=active,version=0)
    broker=SimpleNamespace(children=lambda _:kids,
        capture_account=lambda:dict(account_version="changed",legacy_fenced=False,mark_price=105,
                                    position=dict(size="1",stopLoss="90")),
        _ensure_protection=lambda *_:pytest.fail("native stop changed on a different capture"))
    runtime=SimpleNamespace(clock=lambda:NOW,broker=broker,_save=lambda _:pytest.fail("attempt stored"))
    assert apply(runtime,state,ctx,BAR,POLICY) is None
