from copy import deepcopy

import pytest

from analysis.scenario_observed_replay import replay
from backtest.scenario_tape import digest


def example(sign=1):
    enter, close = ("Buy", "Sell") if sign == 1 else ("Sell", "Buy")
    events = []

    def add(kind, **kwargs):
        events.append(dict(time=len(events)+1, key="position", kind=kind, **kwargs))

    add("OPEN", direction=sign, stop=100-sign*5)
    add("FILL", role="entry", qty=3, price=100, fee="0.1", side=enter)
    add("TARGET", id="old", price=100+sign*5, qty=3)
    add("REDUCE")
    add("CANCEL", id="old")
    add("FILL", role="reduce", qty=1, price=100-sign, fee="0.1", side=close)
    add("TARGET", id="new", price=100+sign*4, qty=1)
    add("FILL", role="tp", id="new", qty=1, price=100+sign*4, fee="0.1", side=close)
    add("ADJUST")
    add("STOP", stop=100+sign)
    add("FILL", role="native_sl", trigger=100+sign, qty=1, price=100, fee="0.1", side=close)
    add("SETTLED", funding="-0.2", fees="0.4", net="2.4")
    return events


@pytest.mark.parametrize("sign", [-1, 1])
def test_reduction_replacement_and_stop(sign):
    events = example(sign)
    result = replay(events, candidate=lambda i, _: digest(events[i]))
    assert result["status"] == "MATCHED"
    assert result["trades"] == [dict(key="position", time=12, net="2.4", reductions=1,
                                     stops=1, targets=2, gaps=[])]


@pytest.mark.parametrize("index,change", [
    (1, {"side": "Sell"}), (2, {"qty": 4}), (3, {"time": 1}),
    (4, {"id": "missing"}), (5, {"qty": 3}), (6, {"id": "old"}),
    (7, {"price": 103}), (9, {"stop": 90}), (10, {"trigger": 95}),
    (11, {"net": "NaN"}), (11, {"funding": 0}), (11, {"fees": 0}),
])
def test_mismatches_fail_closed(index, change):
    events = example()
    events[index].update(change)
    with pytest.raises(ValueError):
        replay(events)


def test_no_later_fills_consumed_after_divergence():
    events = example()
    def source():
        yield from events[:4]
        pytest.fail("read beyond changed instruction")
    alternative = deepcopy(events)
    alternative[3]["kind"] = "WAIT"
    result = replay(source(), candidate=lambda i, _: digest(alternative[i]))
    assert result["status"] == "DIVERGED" and result["index"] == 3
    assert not result["trades"]


def test_reentry_requires_settlement_and_unknown_is_not_a_match():
    events = example()
    other = [dict(e, key="other", time=e["time"]+12) for e in events]
    with pytest.raises(ValueError, match="entry overlap"):
        replay(events[:-1]+other)
    with pytest.raises(ValueError, match="missing settlement"):
        replay(events[:-1])
    assert len(replay(events+other)["trades"]) == 2
    events.insert(-1, dict(kind="UNKNOWN", time=11, key="position", id="missing"))
    assert replay(events)["status"] == "INCOMPLETE"


def test_full_exit_after_target_cancellation():
    events = example()[:3] + [
        dict(key="position", time=4, kind="EXIT"),
        dict(key="position", time=5, kind="CANCEL", id="old"),
        dict(key="position", time=6, kind="FILL", role="exit", side="Sell",
             qty=3, price=98, fee="0.2"),
        dict(key="position", time=7, kind="SETTLED", net="-6.3", fees="0.3", funding=0),
    ]
    assert replay(events)["trades"][0]["net"] == "-6.3"
    del events[4]
    with pytest.raises(ValueError, match="unresolved position"):
        replay(events)
