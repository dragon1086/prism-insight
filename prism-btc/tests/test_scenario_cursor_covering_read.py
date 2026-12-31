"""A faster access path must retain every historical cursor and its exact order."""
import json
import pytest
from live import scenario_incident_epoch as epoch
from live.scenario_management_quarantine import _events
from tests.test_scenario_execution import live
from tests.test_scenario_incident_epoch import flat_incident,transition
from tests.test_scenario_management_quarantine_runtime import incident


def test_covering_read_keeps_identical_history_and_rowid_order(live):
    broker,_=live;c=broker.conn
    kinds=[epoch.FINANCE_CURSOR,'account']
    for i in range(60):
        c.execute('INSERT INTO llm_scenario_broker_evidence VALUES(?,?,?)',
            (kinds[i%2],1000-i,json.dumps({'i':i,'padding':'x'*(300 if i%2==0 else 16000)})))
    expected=[json.loads(r[0])for r in c.execute('SELECT body FROM llm_scenario_broker_evidence WHERE kind=? ORDER BY rowid',(epoch.FINANCE_CURSOR,))]
    traced=[];c.set_trace_callback(traced.append)
    assert _events(c,epoch.FINANCE_CURSOR)==expected
    c.set_trace_callback(None)
    sql=next(q for q in traced if q.startswith('SELECT body FROM llm_scenario_broker_evidence'))
    plan=' '.join(str(r[-1])for r in c.execute('EXPLAIN QUERY PLAN '+sql))
    assert 'COVERING INDEX llm_scenario_broker_cursor_cover' in plan
    assert [r['i']for r in _events(c,'account')]==list(range(1,60,2))


@pytest.mark.parametrize('damage',['hash','epoch'])
def test_nonlatest_corrupt_cursor_still_blocks_monitor(flat_incident,damage):
    i=flat_incident;transition(i);b=i['broker']
    assert epoch.monitor(b,refresh=True)is not None
    previous=_events(b.conn,epoch.FINANCE_CURSOR)[-1]
    bad=dict(previous,sha256='0'*64)
    if damage=='epoch':
        bad=dict(previous,body=dict(previous['body'],epoch_id='unapproved-epoch'))
        bad['sha256']=epoch.digest(bad['body'])
    for value in [bad,previous]:
        b.conn.execute('INSERT INTO llm_scenario_broker_evidence VALUES(?,?,?)',(epoch.FINANCE_CURSOR,i['now'][0],json.dumps(value)))
    b.conn.commit()
    assert epoch.monitor(b,refresh=True)is None
    assert epoch.halted(b.conn)



def test_cursor_iterator_decodes_only_as_consumed_and_preserves_remaining_rows(live,monkeypatch):
    from live.scenario_management_quarantine import _iter_events
    from live import scenario_management_quarantine as policy
    broker,_=live;c=broker.conn
    for i in range(30):
        c.execute('INSERT INTO llm_scenario_broker_evidence VALUES(?,?,?)',
                  (epoch.FINANCE_CURSOR,1000-i,json.dumps({'i':i})))
    original=policy.json.loads;seen=[]
    def decode(raw):
        value=original(raw);seen.append(value['i']);return value
    monkeypatch.setattr(policy.json,'loads',decode)
    values=_iter_events(c,epoch.FINANCE_CURSOR)
    assert seen==[]
    assert next(values)=={'i':0} and seen==[0]
    assert list(values)==[{'i':i}for i in range(1,30)]
    assert seen==list(range(30))


def _stored_cursor(epoch_id, *, end=101):
    body = dict(end_ms=end, epoch_id=epoch_id, previous_end_ms=100,
                source_sha256='1'*64, start_ms=90)
    return dict(body=body, sha256=epoch.digest(body))


def test_fast_cursor_requires_canonical_bytes_and_keeps_legacy_validation():
    normal = _stored_cursor('epoch-current')
    legacy = _stored_cursor('epoch old', end=102)
    stored = json.dumps(normal, sort_keys=True)
    legacy_wire = json.dumps(legacy, separators=(',',':'))
    assert epoch._STORED_CURSOR.fullmatch(stored)
    assert not epoch._STORED_CURSOR.fullmatch(legacy_wire)
    newer = _stored_cursor('epoch-current', end=103)
    assert epoch._verified_latest_cursors(
        enumerate([stored, legacy_wire.encode(), json.dumps(newer, sort_keys=True)]), {'epoch-current','epoch old'}
    ) == {'epoch-current':newer,'epoch old':legacy}


@pytest.mark.parametrize('damage', [
    lambda v: dict(v, sha256='0'*64),
    lambda v: _stored_cursor('unapproved-epoch'),
    lambda v: dict(v, body=dict(v['body'], end_ms=102)),
])
def test_fast_cursor_still_rejects_damage_in_a_superseded_row(damage):
    good = _stored_cursor('epoch-current')
    with pytest.raises(ValueError, match='finance_cursor_corrupt'):
        epoch._verified_latest_cursors(
            [(2, json.dumps(good, sort_keys=True)), (1, json.dumps(damage(good), sort_keys=True))], {'epoch-current'})


def test_monitor_reads_every_cursor_without_sort_and_uses_last_insert_per_epoch(live):
    broker, _ = live
    conn = broker.conn
    # Deliberately reverse end times and mix noncanonical bytes with stored JSON.
    old = _stored_cursor('first', end=500)
    other = _stored_cursor('second', end=200)
    last = _stored_cursor('first', end=110)
    for row in (json.dumps(old, sort_keys=True), json.dumps(other).encode(), json.dumps(last, sort_keys=True)):
        conn.execute('INSERT INTO llm_scenario_broker_evidence VALUES(?,?,?)', (epoch.FINANCE_CURSOR, 1000, row))
    queries = []
    conn.set_trace_callback(queries.append)
    try:
        rows = list(epoch._cursor_rows(conn))
    finally:
        conn.set_trace_callback(None)
    assert len(rows) == 3
    sql, = [q for q in queries if 'FROM llm_scenario_broker_evidence' in q]
    plan = ' '.join(r[-1] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql))
    assert 'TEMP B-TREE' not in plan
    assert 'COVERING INDEX llm_scenario_broker_cursor_cover' in plan
    for order in (sorted(rows), sorted(rows, reverse=True)):
        assert epoch._verified_latest_cursors(order, {'first', 'second'}) == {'first': last, 'second': other}


def test_read_ahead_overlaps_flat_capture_without_supplying_evidence(live, monkeypatch):
    import threading
    from live import scenario_broker as adapter

    broker, _ = live
    conn = broker.conn
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute("UPDATE llm_scenario_state SET body=?", (json.dumps(dict(active=None)),))
    conn.commit()
    broker._incident_epoch_bound = "test"
    reading, finished = threading.Event(), threading.Event()
    seen = []

    def read(path, stop):
        seen.append(path)
        reading.set()
        if stop.wait(3):
            finished.set()

    def capture():
        assert reading.wait(2)
        return dict(exchange_flat=True, open_orders=[], legacy_fenced=False)

    def verify(b):
        assert finished.wait(2)
        assert b is broker
        seen.append("verified")

    monkeypatch.setattr(adapter, "_read_cursor_pages", read)
    monkeypatch.setattr(broker, "capture_account", capture)
    monkeypatch.setattr(broker, "_daily", lambda _: None)
    monkeypatch.setattr(epoch, "monitor", verify)
    assert broker.reconcile()['protection_confirmed']
    assert seen == [adapter.database_path(conn), "verified"]


def test_hint_reads_only_the_partial_index_and_never_replaces_the_scan(live, monkeypatch):
    import sqlite3
    import threading
    from live import scenario_broker as adapter

    broker, _ = live
    conn = broker.conn
    conn.execute('PRAGMA journal_mode=WAL')
    path = adapter.database_path(conn)
    valid = json.dumps(_stored_cursor("test"), sort_keys=True)
    conn.execute("INSERT INTO llm_scenario_broker_evidence VALUES(?,?,?)", (epoch.FINANCE_CURSOR, 1, valid))
    conn.commit()
    statements = []
    connect = sqlite3.connect

    def observe(database, **kwargs):
        assert database == path.as_uri() + "?mode=ro" and kwargs["uri"] and kwargs["timeout"] == 0
        reader = connect(database, **kwargs)
        reader.set_trace_callback(statements.append)
        return reader

    monkeypatch.setattr(sqlite3, 'connect', observe)
    assert adapter._read_cursor_pages(path, threading.Event()) is None
    sql, = [q for q in statements if "llm_scenario_broker_evidence" in q]
    plan = ' '.join(r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
    assert "COVERING INDEX llm_scenario_broker_cursor_cover" in plan and "TEMP B-TREE" not in plan
    # A late insert and a change to an old row must both be visible to the authoritative scan.
    conn.execute("UPDATE llm_scenario_broker_evidence SET body='{}' WHERE kind=?", (epoch.FINANCE_CURSOR,))
    conn.execute("INSERT INTO llm_scenario_broker_evidence VALUES(?,?,?)", (epoch.FINANCE_CURSOR, 2, valid))
    conn.commit()
    with pytest.raises(ValueError, match='finance_cursor_corrupt'):
        epoch._verified_latest_cursors(epoch._cursor_rows(conn), {"test"})


@pytest.mark.parametrize("case", ["active", "read_only", "no_epoch", "already_started"])
def test_read_ahead_skips_unrelated_or_active_accounts(live, monkeypatch, case):
    from live import scenario_broker as adapter

    broker, _ = live
    broker._incident_epoch_bound = "test"
    if case != "active":
        monkeypatch.setattr(broker, "_active", lambda: None)
    if case == "read_only":
        broker.execution_enabled = False
    if case == "no_epoch":
        broker._incident_epoch_bound = None
    if case == "already_started":
        broker._cursor_hint_started = True
    monkeypatch.setattr(adapter.threading, 'Thread', lambda **kw: pytest.fail('unexpected reader'))
    with adapter._flat_cursor_read_ahead(broker):
        assert not broker.conn.in_transaction


def test_no_scan_after_cancel_or_without_wal_or_index(live, monkeypatch):
    import sqlite3
    import threading
    from live import scenario_broker as adapter

    broker, _ = live
    path = adapter.database_path(broker.conn)
    seen = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        reader = connect(*args, **kwargs)
        reader.set_trace_callback(seen.append)
        return reader

    monkeypatch.setattr(sqlite3, "connect", trace)
    stop = threading.Event()
    stop.set()
    adapter._read_cursor_pages(path, stop)
    assert not seen
    adapter._read_cursor_pages(path, threading.Event())
    assert not any("broker_evidence" in sql for sql in seen)
    broker.conn.execute("PRAGMA journal_mode=WAL")
    broker.conn.execute("DROP INDEX llm_scenario_broker_cursor_cover")
    adapter._read_cursor_pages(path, threading.Event())
    assert not any("broker_evidence" in sql for sql in seen)
    missing = path.with_name("missing.sqlite")
    adapter._read_cursor_pages(missing, threading.Event())
    assert not missing.exists()


def test_thread_unavailable_does_not_change_monitor_or_capture_errors(live, monkeypatch):
    from live import scenario_broker as adapter

    broker, _ = live
    broker._incident_epoch_bound = "test"
    monkeypatch.setattr(broker, "_active", lambda: None)
    called = []

    def unavailable(*args, **kwargs):
        called.append("start")
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(adapter.threading, 'Thread', unavailable)
    with pytest.raises(LookupError, match="account"):
        with adapter._flat_cursor_read_ahead(broker):
            raise LookupError("account")
    assert called == ["start"]


def test_read_ahead_cannot_delay_a_failed_capture(live, monkeypatch):
    import threading
    from live import scenario_broker as adapter

    broker, _ = live
    broker._incident_epoch_bound = "test"
    monkeypatch.setattr(broker, "_active", lambda: None)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def worker(path, stop):
        entered.set()
        if release.wait(3) and stop.is_set():
            finished.set()

    monkeypatch.setattr(adapter, "_read_cursor_pages", worker)
    try:
        with pytest.raises(LookupError, match='capture'):
            with adapter._flat_cursor_read_ahead(broker):
                assert entered.wait(2)
                raise LookupError('capture')
    finally:
        release.set()
    assert finished.wait(2)


def test_flat_decision_preload_is_bounded_and_never_replaces_validation(live, monkeypatch):
    import threading
    from live import scenario_broker as adapter

    broker, _ = live
    db = broker.conn
    broker._incident_epoch_bound = "test"
    db.execute("UPDATE llm_scenario_state SET body=?", (json.dumps(dict(active=None)),))
    db.commit()
    done = threading.Event()
    monkeypatch.setattr(adapter, "_read_cursor_pages", lambda path, stop: done.set())
    adapter.preload_flat_decision(broker, "1")
    assert done.is_set() and not db.in_transaction
    db.execute("INSERT INTO llm_scenario_broker_evidence VALUES(?,?,?)", (epoch.FINANCE_CURSOR, 1, '{}'))
    db.commit()
    with pytest.raises(ValueError, match="finance_cursor_corrupt"):
        epoch._verified_latest_cursors(epoch._cursor_rows(db), {"test"})


@pytest.mark.parametrize("budget", [None, "0", "-1", "inf", "nan", "disabled", "3600"])
def test_preload_rejects_invalid_budget(live, monkeypatch, budget):
    from live import scenario_broker as adapter

    broker, _ = live
    broker._incident_epoch_bound = "test"
    monkeypatch.setattr(broker, "_recovery_state", lambda: pytest.fail("unexpected state read"))
    adapter.preload_flat_decision(broker, budget)


@pytest.mark.parametrize("case", ["active", "unknown", "pending", "read_only", "no_epoch"])
def test_preload_skips_nonflat_or_uncertain_state(live, monkeypatch, case):
    from live import scenario_broker as adapter

    broker, _ = live
    broker._incident_epoch_bound = None if case == "no_epoch" else "test"
    broker.execution_enabled = case != "read_only"
    state: dict = {"active": None}
    if case == "unknown":
        state = {}
    elif case == "active":
        state = {"active": {"side": "LONG"}}
    monkeypatch.setattr(broker, "_recovery_state", lambda: state)
    monkeypatch.setattr(epoch, "unresolved", lambda db: ["pending"] if case == "pending" else [])
    monkeypatch.setattr(adapter.threading, "Thread", lambda **kw: pytest.fail("unexpected read"))
    adapter.preload_flat_decision(broker, "1")


def test_preload_stops_slow_reader_without_waiting_for_completion(live, monkeypatch):
    import threading
    from live import scenario_broker as adapter

    broker, _ = live
    broker._incident_epoch_bound = "test"
    monkeypatch.setattr(broker, "_recovery_state", lambda: {"active": None})
    monkeypatch.setattr(broker, "_active", lambda: None)
    monkeypatch.setattr(epoch, "unresolved", lambda db: [])
    finished = threading.Event()

    def read(path, stop):
        if stop.wait(2):
            finished.set()

    monkeypatch.setattr(adapter, "_read_cursor_pages", read)
    adapter.preload_flat_decision(broker, "0.01")
    assert finished.wait(1)


@pytest.mark.parametrize("bad", ["z" * 64, "0" * 63 + "!", "가" * 64])
def test_invalid_recorded_digest_cannot_pass_fast_cursor_scan(bad, monkeypatch):
    good = _stored_cursor("epoch-current")
    older = json.dumps(dict(good, sha256=bad), sort_keys=True, ensure_ascii=False)
    newer = json.dumps(good, sort_keys=True)

    def unexpected_decode(*args):
        pytest.fail("fixed-width digest should be compared directly")

    monkeypatch.setattr(epoch.json, "loads", unexpected_decode)
    with pytest.raises(ValueError, match="finance_cursor_corrupt"):
        epoch._verified_latest_cursors([(1, older), (2, newer)], {"epoch-current"})
