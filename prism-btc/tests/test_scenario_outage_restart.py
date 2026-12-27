"""An accepted order survives the client, including a crash before the ACK."""
import json
from decimal import Decimal
import multiprocessing
import os
import sqlite3

import pytest

from live.scenario_broker import BrokerNotReady, ScenarioDemoBroker
from tests.test_scenario_execution import persist
from tests.test_scenario_immediate_reduce_execution import offline_position_broker, reduction


def _crash_at_ack(path, pipe, side, stop, phase):
    broker, venue = offline_position_broker(path, side, stop)
    target = 105 if side == "LONG" else 95
    targets = [dict(id="tp", price=target, fraction=1)] if phase in ("partial_entry", "restore") else []
    plan = persist(broker, side=side, hard_stop=stop, take_profits=targets,
                   chase=dict(max_bps=0, max_reprices=0))
    state = json.loads(broker.conn.execute("SELECT body FROM llm_scenario_state").fetchone()[0])
    state.update(version=1, breaker={})
    broker.conn.execute("UPDATE llm_scenario_state SET body=?", (json.dumps(state),))
    broker.conn.commit()
    if phase in ("reduce", "restore"):
        broker.execute(plan, "a1")
        venue.advance(venue.ts_ms + 100, 100, 100, 100)
        broker.reconcile()
        plan = reduction(broker)
    if phase == "restore":
        with pytest.raises(BrokerNotReady, match="cancel_not_confirmed"):
            broker.execute(plan, "r1")
        venue.elapse(venue.ts_ms + 100)
        broker.reconcile()
        venue.advance(venue.ts_ms + 100, 100, 100, 40)
        assert abs(venue.position) == Decimal(".06")
    place = venue.place_order

    def lost(**request):
        place(**request)
        del venue.place_order
        pipe.send(venue)
        pipe.close()
        os._exit(27)  # simulate loss of the client without running cleanup

    venue.place_order = lost
    if phase == "restore":
        broker.reconcile()
    else:
        broker.execute(plan, plan["action_id"])


def _accepted(path, side, stop, phase):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_crash_at_ack, args=(path, child, side, stop, phase))
    worker.start()
    child.close()
    try:
        assert parent.poll(20)
        venue = parent.recv()
        worker.join(10)
        assert worker.exitcode == 27
        return venue
    finally:
        parent.close()
        if worker.is_alive():
            worker.terminate()
        worker.join(10)


def _restart(path, venue):
    return ScenarioDemoBroker(sqlite3.connect(path / "real-offline.db"), session=venue,
                              expected_main_uid=venue.uid, clock=venue.now, execution_enabled=True)


def _offline(**_kwargs):
    raise TimeoutError("offline")


def _settle_once(path, venue, broker, settlement):
    from live.scenario_runtime import ScenarioRuntime
    from live.shared_entry_coordinator import mutation_lock

    def unexpected(*_args, **_kwargs):
        pytest.fail("reconciliation should not call a model")

    writes = list(venue.writes)
    for _ in range(2):
        runtime = ScenarioRuntime(broker.conn, broker, unexpected, unexpected, clock=venue.now)
        with mutation_lock(broker.conn):
            runtime._reconcile(runtime.state())
        state = runtime.state()
        assert state["active"] is None and state["breaker"]["completed_ids"] == ["s1"]
        rows = broker.conn.execute("SELECT evidence FROM llm_scenario_settlements").fetchall()
        assert [json.loads(row[0]) for row in rows] == [settlement]
        assert broker.conn.execute("SELECT COUNT(*) FROM llm_scenario_outbox WHERE kind='CLOSED'").fetchone()[0] == 1
        assert venue.writes == writes
        broker.conn.close()
        broker = _restart(path, venue)
    broker.conn.close()


@pytest.mark.parametrize("side, stop", [("LONG", 98), ("SHORT", 102)])
@pytest.mark.parametrize("phase", ["entry", "reduce"])
def test_outage_during_partial_fill_and_stop(tmp_path, monkeypatch, side, stop, phase):
    venue = _accepted(tmp_path, side, stop, phase)
    venue.advance(venue.ts_ms + 100, 100, 100, 40)
    left = Decimal(".04" if phase == "entry" else ".06")
    assert abs(venue.position) == left
    assert venue.stop == stop and Decimal(venue.orders[venue._native_id]["leavesQty"]) == left
    broker = _restart(tmp_path, venue)
    before = list(venue.writes)
    with monkeypatch.context() as patch:
        patch.setattr(venue, "get_positions", _offline)
        with pytest.raises(BrokerNotReady):
            broker.reconcile()
    assert venue.writes == before
    broker.conn.close()

    # Stop trades on the exchange before the account endpoint recovers.
    price = 101 if side == "LONG" else 99
    venue.advance(venue.ts_ms + 100, price, stop, 100)
    assert not venue.position
    broker = _restart(tmp_path, venue)
    with monkeypatch.context() as patch:
        patch.setattr(venue, "get_executions", _offline)
        gap = broker.reconcile()
        assert not gap["settlement"]
    assert not any(k == "place_order" for _, k, _ in venue.writes[len(before):])
    broker.conn.close()
    venue.elapse(venue.ts_ms + 301000)
    broker = _restart(tmp_path, venue)
    for _ in range(3):
        result = broker.reconcile()
        if result["settlement"]:
            break
        venue.elapse(venue.ts_ms + 100)
    settlement = result["settlement"]
    assert settlement and settlement["flat_confirmed"]
    assert sorted(settlement["execution_ids"]) == sorted(e["execId"] for e in venue.executions)
    assert settlement["net_pnl"] == pytest.approx(float(venue.cash - venue.initial_equity))
    assert not any(k == "place_order" for _, k, _ in venue.writes[len(before):])
    _settle_once(tmp_path, venue, broker, settlement)


@pytest.mark.parametrize("side, stop, target", [("LONG", 98, 105), ("SHORT", 102, 95)])
@pytest.mark.parametrize("phase", ["partial_entry", "restore"])
def test_recovered_position_uses_actual_remaining_size_and_waits_for_fees(
        tmp_path, monkeypatch, side, stop, target, phase):
    venue = _accepted(tmp_path, side, stop, phase)
    if phase == "partial_entry":
        venue.advance(venue.ts_ms + 100, 100, 100, 40)
    left = Decimal(".04" if phase == "partial_entry" else ".06")
    assert abs(venue.position) == left and venue.stop == stop
    broker = _restart(tmp_path, venue)
    with monkeypatch.context() as patch:
        patch.setattr(venue, "get_executions", _offline)
        assert not broker.reconcile()["settlement"]
    broker.conn.close()
    venue.elapse(venue.ts_ms + 301000)
    broker = _restart(tmp_path, venue)
    for _ in range(3):
        assert not broker.reconcile()["settlement"]
        venue.elapse(venue.ts_ms + 100)
    live = [c for c in broker.children() if c["kind"] == "tp" and c["status"] == "LIVE"]
    assert len(live) == 1 and Decimal(live[0]["request"]["qty"]) == left
    assert abs(venue.position) == left and venue.stop == stop
    before = list(venue.writes)
    venue.advance(venue.ts_ms + 100, target, target, 100)
    assert not venue.position
    with monkeypatch.context() as patch:
        patch.setattr(venue, "get_transaction_log", _offline)
        assert not broker.reconcile()["settlement"]
    broker.conn.close()
    broker = _restart(tmp_path, venue)
    settlement = broker.reconcile()["settlement"]
    assert settlement["flat_confirmed"]
    assert sorted(settlement["execution_ids"]) == sorted(e["execId"] for e in venue.executions)
    assert settlement["net_pnl"] == pytest.approx(float(venue.cash - venue.initial_equity))
    assert venue.writes == before
    _settle_once(tmp_path, venue, broker, settlement)


def test_protection_cycle_does_not_publish_a_conflicting_closure(tmp_path):
    from live.scenario_protection_cycle import run_protection_cycle
    from live.scenario_runtime import ScenarioRuntime

    venue = _accepted(tmp_path, "LONG", 98, "reduce")
    venue.advance(venue.ts_ms + 100, 100, 100, 40)
    broker = _restart(tmp_path, venue)
    runtime = ScenarioRuntime(broker.conn, broker, None, None, clock=venue.now)
    broker.reconcile()
    venue.advance(venue.ts_ms + 100, 98, 98, 100)
    assert not venue.position
    db = broker.conn
    old = db.execute("SELECT status,evidence FROM llm_scenario_intents WHERE id='a1'").fetchone()
    db.execute("UPDATE llm_scenario_intents SET status='TERMINAL', evidence=? WHERE id='a1'",
               (json.dumps(dict(execution_ids=['not-in-settlement'])),))
    db.commit()
    run_protection_cycle(db, broker)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='llm_scenario_outbox'").fetchone():
        assert not db.execute("SELECT 1 FROM llm_scenario_outbox WHERE kind='CLOSED'").fetchone()
    assert runtime.state()["active"]
    db.execute("UPDATE llm_scenario_intents SET status=?, evidence=? WHERE id='a1'", old)
    db.commit()
    run_protection_cycle(db, broker)
    assert db.execute("SELECT COUNT(*) FROM llm_scenario_outbox WHERE kind='CLOSED'").fetchone()[0] == 1
    db.close()
