from decimal import Decimal

import pytest

from core.scenario_opposed_entry import configured_room_ratio, should_wait


@pytest.mark.parametrize("side, closes, extreme, stop, boundary", [
    ("LONG", (102, 101, 100), ("high",105), 90, 110),
    ("SHORT", (98, 99, 100), ("low",95), 110, 90),
])
def test_requires_two_confirmed_frames_and_strict_room(side,closes,extreme,stop,boundary):
    now = 7200000
    field, value = extreme
    frames = {}
    for tf, duration in (("1h",3600000),("30m",1800000)):
        frames[tf] = {"ma_path": {"confirmed_points":[
            dict(close_time_ms=now-i*duration,close=close,is_confirmed=True,**{field:value})
            for i,close in zip((2,1,0),closes)
        ]}}
    snapshot = dict(as_of_ms=now, valid=True, timeframes=frames)
    plan = dict(action="OPEN",side=side,hard_stop=stop,entries=[dict(price=100)])
    flat = dict(positions=[],pending_entries=[])
    limit = Decimal(1)
    assert should_wait(snapshot,plan,flat,limit)
    assert not should_wait(snapshot,plan,dict(flat,scenario_id="existing"),limit)
    assert not should_wait(snapshot,dict(plan,entries=[dict(price=100,trigger_price=99)]),flat,limit)
    assert not should_wait(snapshot,dict(plan,action="ADJUST"),flat,limit)
    half = frames["30m"]["ma_path"]["confirmed_points"]
    for point in half:
        point[field] = boundary
    assert not should_wait(snapshot,plan,flat,limit)
    half[-1].update({field:value,"is_confirmed":False})
    assert not should_wait(snapshot,plan,flat,limit)


@pytest.mark.parametrize("invalid", ["0","-1","NaN","Infinity","unknown"])
def test_opt_in_setting_rejects_invalid_values(invalid):
    assert configured_room_ratio(None) is None
    with pytest.raises(ValueError,match="invalid_opposed_entry_room_ratio"):
        configured_room_ratio(invalid)
