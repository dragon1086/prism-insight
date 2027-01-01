"""Public market observations cannot establish a private fill or order priority."""

import json
import sqlite3

import pytest

from analysis.trigger_observation import FRAMES, TICKER, review, review_slot, ticks
from backtest.scenario_exchange import ScenarioExchange

T = 1800000000000


def sample(ts, mark, kind="delta", **updates):
    data = dict(symbol="BTCUSDT", markPrice=str(mark), **updates)
    if kind == "snapshot":
        data.update(bid1Price="99", ask1Price="101", bid1Size="1", ask1Size=".01")
    return ts + 1, dict(topic=TICKER, type=kind, ts=ts, data=data)


def setup(d=1):
    side = "Buy" if d == 1 else "Sell"
    exchange = ScenarioExchange(start_ms=T + 20, price=100, latency_ms=1)
    request = dict(
        symbol="BTCUSDT",
        side=side,
        orderType="Limit",
        timeInForce="GTC",
        price=str(100 + 2 * d),
        qty="0.1",
        triggerPrice=str(100 + d),
        triggerBy="MarkPrice",
        triggerDirection=1 if d == 1 else 2,
        orderLinkId="conditional",
        reduceOnly=False,
    )
    exchange.place_order(**request)
    exchange.advance(T + 40, 100, 100, 1000)
    exchange.advance(T + 90, 100, 100 + d, 1000)
    order = exchange.get_order_history()["result"]["list"][0]
    fills = exchange.get_executions()["result"]["list"]
    assert len(fills) == 1
    frames = {}
    for tf, minutes in FRAMES.items():
        points = [
            dict(close_time_ms=T - i * minutes * 60000, close=p, is_confirmed=True)
            for i, p in [(1, 100), (0, 100 + d)]
        ]
        frames[tf] = dict(ma_path=dict(confirmed_points=points))
    snap = dict(valid=True, as_of_ms=T, timeframes=frames)
    return snap, request, order, fills


@pytest.mark.parametrize("d", [1, -1])
def test_slot_replay_matches_exchange_without_using_post_fill_depth(d):
    snap, request, order, fills = setup(d)
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE llm_scenario_decisions(slot,snapshot,proposal)")
    db.execute("CREATE TABLE llm_scenario_children(scenario_id,intent_id,kind,order_id,request,evidence)")
    db.execute(
        "INSERT INTO llm_scenario_decisions VALUES(?,?,?)",
        (1, json.dumps(snap), json.dumps(dict(scenario_id="s", action_id="a"))),
    )
    db.execute(
        "INSERT INTO llm_scenario_children VALUES('s','a','entry',?,?,?)",
        (order["orderId"], json.dumps(request), json.dumps(dict(order=order, executions=fills))),
    )
    db.execute("pragma query_only=on")
    records = [
        sample(T + 10, 100, "snapshot"),
        sample(T + 50, 100 + d),
        sample(T + 100, 100 + d, ask1Size="10"),
    ]
    result = review_slot(db, 1, records, 100)
    assert result["status"] == "sampled_cross"
    assert result["initial"] == result["observed"] == {"1h": "aligned", "30m": "aligned"}
    assert result["within_limit"] and result["sufficient_top_size"] is (d == -1)
    assert result["crossing"]["ask1Size"] == ".01"
    assert result["after"]["ask1Size"] == "10" and result["first_fill_ms"] == T + 90


@pytest.mark.parametrize(
    "case,status",
    [
        ("gap", "gap"),
        ("late", "late_observation"),
        ("past", "missing"),
        ("already", "unbracketed"),
        ("empty", "missing"),
    ],
)
def test_missing_is_not_a_cross(case, status):
    snap, _, order, fills = setup()
    first = sample(T + 10, 101 if case == "already" else 100, "snapshot")
    last = sample(T + 90 if case == "past" else T + 50, 101)
    if case == "late":
        last = (T + 100, last[1])
    result = review(
        [] if case == "empty" else [first, last], snap, order, fills, 20 if case == "gap" else 100
    )
    assert result["status"] == status and result["crossing"] is None


def test_closed_bars_only_and_no_future_repair():
    snap, _, order, fills = setup()
    snap["as_of_ms"] = T - 1
    event = dict(
        topic="kline.30.BTCUSDT", ts=T + 25, data=[dict(start=T - 1800000, end=T - 1, close=98, confirm=True)]
    )
    seq = [sample(T + 10, 100, "snapshot"), (T + 26, event), sample(T + 50, 101)]
    result = review(seq, snap, order, fills, 100)
    assert result["observed"] == {"1h": None, "30m": "opposed"}
    event["data"][0]["confirm"] = False
    assert review(seq, snap, order, fills, 100)["observed"]["30m"] is None


def test_gap_or_corrupt_input_never_reuses_book():
    first = sample(T, 100, "snapshot")
    for seq in (
        [sample(T, 100)],
        [first, first],
        [first, sample(T + 10, 100, bid1Price="102")],
        [first, sample(T + 10, 100, ask1Size="NaN")],
    ):
        with pytest.raises(ValueError):
            list(ticks(seq, {}))
    snap, _, order, fills = setup()
    with pytest.raises(ValueError, match="incomplete_fills"):
        review([], snap, order, [], 100)


def test_no_backfill_of_legacy_or_late_closes():
    snap, _, order, fills = setup()
    del snap["timeframes"]["1h"]["ma_path"]
    late = dict(
        topic="kline.60.BTCUSDT",
        ts=T + 60,
        data=[dict(start=T - 3600000, end=T - 1, close=101, confirm=True)],
    )
    seq = [sample(T + 10, 100, "snapshot"), sample(T + 50, 101), (T + 61, late), sample(T + 80, 101)]
    result = review(seq, snap, order, fills, 100)
    assert result["initial"]["1h"] is None and result["observed"]["1h"] is None


def test_clock_skew_and_duplicate_fills():
    snap, _, order, fills = setup()
    seq = [sample(T + 10, 100, "snapshot"), (T + 500, sample(T + 50, 101)[1])]
    assert review(seq, snap, order, fills, 100)["status"] == "clock_gap"
    with pytest.raises(ValueError, match="incomplete_fills"):
        review([], snap, order, fills * 2, 100)


def test_overwrite_and_late_previous_are_rejected(tmp_path):
    from analysis.trigger_observation import record

    snap, _, order, fills = setup()
    seq = [sample(T - 500, 100, "snapshot"), sample(T + 50, 101)]
    assert review(seq, snap, order, fills, 100)["status"] == "gap"
    path = tmp_path / "existing.jsonl"
    path.write_text("keep")
    with pytest.raises(FileExistsError):
        record(path, 1)
    assert path.read_text() == "keep"
