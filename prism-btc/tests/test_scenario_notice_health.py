"""Read-only delivery audit and maintenance notification state transitions."""
import json

import pytest

from live import healthcheck, scenario_notice_health as audit, tracking
from live.scenario_outbox import enqueue
from tests.test_healthcheck import _NOW, _healthy_conn


@pytest.fixture
def db():
    conn = _healthy_conn()
    conn.executescript("""
        CREATE TABLE llm_scenario_settlements(scenario_id TEXT PRIMARY KEY, evidence TEXT NOT NULL);
        CREATE TABLE llm_scenario_broker_notices(event_id TEXT PRIMARY KEY,scenario_id TEXT NOT NULL,body TEXT NOT NULL);
    """)
    yield conn
    conn.close()


def add(conn, sid="private-scenario", *, filled=True, status="SENT", receipt=123):
    money = dict(gross_pnl=9, fees=1, funding_net=-1, net_pnl=7) if filled else dict(
        gross_pnl=0, fees=0, funding_net=0, net_pnl=0)
    record = dict(scenario_id=sid, flat_confirmed=True, orders_terminal=True,
                  executions_complete=True, fees_complete=True, funding_complete=True,
                  execution_ids=["fill"] if filled else [], no_fills_confirmed=not filled, **money)
    conn.execute("INSERT INTO llm_scenario_settlements VALUES (?,?)", (sid, json.dumps(record)))
    if not filled or status == "MISSING":
        return
    eid = "scenario-closed-" + sid
    event = dict(event_id=eid, kind="CLOSED", timestamp=1000, settlement_confirmed=True,
                 flat_confirmed=True, orders_terminal=True, net_pnl=7, fees=1, funding=-1)
    conn.execute("INSERT INTO llm_scenario_broker_notices VALUES (?,?,?)", (eid,sid,json.dumps(event)))
    if status != "NO_OUTBOX":
        enqueue(conn, eid, event)
        conn.execute("UPDATE llm_scenario_outbox SET status=?,message_id=? WHERE event_id=?",
                     (status, receipt, eid))
    conn.commit()


def check(db):
    return audit.check_delivery(db, "demo", _NOW)


def notify(db):
    return healthcheck.notify_health(db, "demo", now=_NOW)


def test_sent_and_unfilled_are_quiet_even_with_legacy_format(db):
    add(db)
    add(db, "cancel", filled=False)
    db.execute("UPDATE llm_scenario_outbox SET body='old header'||char(10)||body")
    before = db.total_changes
    assert not healthcheck.run_healthcheck(db, "demo", now=_NOW)
    assert db.total_changes == before


@pytest.mark.parametrize("status,receipt,expected", [
    ("MISSING", None, "알림 누락"), ("NO_OUTBOX", None, "발송 기록 누락"),
    ("UNKNOWN", None, "발송 확인 불가"), ("SENT", None, "발송 확인 불가"),
    ("SENT", 0, "발송 확인 불가"), ("QUEUED", 12, "발송 확인 불가")])
def test_missing_or_unverified_is_reported_without_resending(db, status, receipt, expected):
    add(db, status=status, receipt=receipt)
    before = db.total_changes
    issue = check(db)
    assert issue["level"] == "warn" and expected in issue["msg"]
    assert "private-scenario" not in str(issue)
    assert check(db) == issue and db.total_changes == before
    for mode in ("shadow", "live"):
        assert audit.check_delivery(db, mode, _NOW) is None


@pytest.mark.parametrize("mutation", [
    "UPDATE llm_scenario_broker_notices SET scenario_id='other'",
    "UPDATE llm_scenario_broker_notices SET body=json_set(body,'$.fees',2)",
    "UPDATE llm_scenario_broker_notices SET body=json_set(body,'$.funding',0)",
    "UPDATE llm_scenario_broker_notices SET body=json_set(body,'$.net_pnl',8)",
    "UPDATE llm_scenario_outbox SET kind='PENDING'",
    "UPDATE llm_scenario_outbox SET body=replace(body,'7.00','8.00')",
])
def test_mismatch_cannot_be_hidden_by_sent_receipt(db, mutation):
    add(db)
    db.execute(mutation)
    assert "불일치" in check(db)["msg"]


@pytest.mark.parametrize("status", ["QUEUED", "SENDING"])
def test_pending_warns_on_persistence_and_resets_after_receipt(db, monkeypatch, status):
    add(db, status=status, receipt=None)
    calls = []
    monkeypatch.setattr(healthcheck, "_dispatch", lambda message: calls.append(message) or True)
    assert notify(db)["level"] == "info" and not calls
    assert notify(db)["sent"] and "발송 지연" in calls[0]
    assert not notify(db)["sent"] and len(calls) == 1
    db.execute("UPDATE llm_scenario_outbox SET status='SENT',message_id=1")
    assert notify(db)["level"] == "ok"
    assert not tracking.get_meta(db, audit.META, "demo")
    db.execute("UPDATE llm_scenario_outbox SET status='UNKNOWN',message_id=NULL")
    assert notify(db)["sent"] and len(calls) == 2


def test_failed_maintenance_delivery_and_dry_run_do_not_acknowledge(db, monkeypatch):
    add(db, status="MISSING")
    calls = []
    monkeypatch.setattr(healthcheck, "_dispatch", lambda msg: calls.append(msg) or len(calls)>1)
    assert not healthcheck.notify_health(db, send=False, now=_NOW)["sent"]
    assert not calls and not notify(db)["sent"]
    assert notify(db)["sent"] and not notify(db)["sent"]
    add(db, "second", status="MISSING")
    assert notify(db)["sent"] and "누락 2건" in calls[-1]
    assert len(calls) == 3 and "private-scenario" not in str(calls)


def test_bad_record_does_not_hide_other_missing_notices(db):
    add(db, status="MISSING")
    db.execute("INSERT INTO llm_scenario_settlements VALUES('broken','{')")
    msg = check(db)["msg"]
    assert "정산 자료 확인 불가 1건" in msg and "알림 누락 1건" in msg


def test_sql_failure_is_not_normal_health(db):
    db.execute("ALTER TABLE llm_scenario_settlements RENAME COLUMN evidence TO broken")
    assert check(db)["level"] == "warn"
