# tests/test_healthcheck.py — 운영 이상감지 watchdog (healthcheck) 단위 테스트 (오프라인).
#
# 원칙: 네트워크 0. 텔레그램 전송은 monkeypatch 로 캡처한다. 시간 기준은 now 인자
# 주입으로 결정적. 점검 항목별로 정상/이상을 각각 검증한다.
from __future__ import annotations

import sqlite3
import json
from datetime import datetime, timedelta, timezone

import pytest

from live import healthcheck, tracking
from live.tracking import PositionRow, ensure_schema


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _halted_scenario_conn():
    conn = _root_conn()
    conn.execute("CREATE TABLE llm_scenario_control(id INTEGER,body TEXT)")
    conn.execute("INSERT INTO llm_scenario_control VALUES(1,?)", (json.dumps(
        {"version": 1, "state": "active", "main_uid": "123"}),))
    conn.execute("CREATE TABLE llm_scenario_state(id INTEGER,body TEXT)")
    conn.execute("INSERT INTO llm_scenario_state VALUES(1,?)", (json.dumps({"active": None}),))
    conn.execute("CREATE TABLE llm_scenario_intents(id TEXT PRIMARY KEY,scenario_id TEXT,payload TEXT,status TEXT,evidence TEXT)")
    tracking.set_meta(conn, "scenario_input_asof_ms", int((_NOW.timestamp()-3600)*1000), "demo")
    for lane, status in (("decision", "blocked"), ("protection", "protection_checked")):
        tracking.set_meta(conn, "scenario_health_"+lane, json.dumps({
            "at": _NOW.timestamp()-60, "status": status,
            "reason": "new_risk_halted" if lane == "decision" else None,
            "verified_flat_halt": lane == "decision", "verified_flat": lane == "protection"}), "demo")
    return conn


def test_intentional_flat_halt_does_not_forge_market_freshness():
    conn = _halted_scenario_conn()
    before = tracking.get_meta(conn, "scenario_input_asof_ms", "demo")
    assert healthcheck._check_price_stale(conn, "demo", _NOW) is None
    assert tracking.get_meta(conn, "scenario_input_asof_ms", "demo") == before


def test_verified_flat_halt_warns_decision_stopped_read_only():
    conn = _halted_scenario_conn()
    conn.execute("UPDATE llm_scenario_state SET body=?", (json.dumps({
        "active": None, "recovery": {"phase": "DONE_REVIEW_REQUIRED"}}),))
    before = list(conn.iterdump())
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    issue = next(i for i in issues if i["code"] == "decision_halted")
    assert issue["level"] == "warn"
    assert "시험매매 종료 후 검토 대기" in issue["msg"]
    assert "시장 관망 판단과 다릅니다" in issue["msg"]
    assert "[판단중단]" in healthcheck._build_alert_message([issue], "demo", now=_NOW)
    assert not any(i["code"] == "price_stale" for i in issues)
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_decision_halt_warning_demo_only(mode):
    assert healthcheck._check_scenario_decision_halted(_halted_scenario_conn(), mode, _NOW) is None


def test_decision_halt_unknown_reason_stays_generic():
    issue = healthcheck._check_scenario_decision_halted(_halted_scenario_conn(), "demo", _NOW)
    assert issue["code"] == "decision_halted"
    assert "검토 대기" not in issue["msg"]


@pytest.mark.parametrize("status", ["wait", "recovery_observing"])
def test_active_recovery_not_halted_despite_historical_breaker(status):
    conn = _halted_scenario_conn()
    conn.execute("UPDATE llm_scenario_state SET body=?", (json.dumps({
        "active": None, "breaker": {"blocked": True}, "recovery": {"phase": "OBSERVING"}}),))
    tracking.set_meta(conn, "scenario_health_decision", json.dumps({
        "at": _NOW.timestamp()-30, "status": status, "verified_flat_halt": False}), "demo")
    assert healthcheck._check_scenario_decision_halted(conn, "demo", _NOW) is None


def test_operator_pause_does_not_emit_decision_halt_warning():
    conn = _halted_scenario_conn()
    conn.execute("UPDATE llm_scenario_control SET body=?", (json.dumps({
        "version": 1, "state": "paused", "main_uid": "123"}),))
    assert healthcheck._check_scenario_decision_halted(conn, "demo", _NOW) is None


@pytest.mark.parametrize("lane", ["decision", "protection"])
@pytest.mark.parametrize("fault", ["missing", "malformed", "future", "stale", "failed", "unproven"])
def test_halt_does_not_hide_missing_or_failed_loop(lane, fault):
    conn = _halted_scenario_conn()
    key = "scenario_health_"+lane
    value = json.loads(tracking.get_meta(conn, key, "demo"))
    if fault == "missing":
        conn.execute("DELETE FROM btc_meta WHERE key=?", (key,))
    else:
        if fault in {"future", "stale"}:
            value["at"] = _NOW.timestamp() + (1 if fault == "future" else -901)
        elif fault == "failed":
            value["status"] = "blocked" if lane == "protection" else "lock_busy"
        elif fault == "unproven":
            value["verified_flat_halt" if lane == "decision" else "verified_flat"] = "true"
        tracking.set_meta(conn, key, "invalid" if fault == "malformed" else json.dumps(value), "demo")
    assert healthcheck._check_price_stale(conn, "demo", _NOW)["code"] == "price_stale"
    assert healthcheck._check_scenario_decision_halted(conn, "demo", _NOW) is None


@pytest.mark.parametrize("fault", ["active", "pending", "live", "unknown_order", "null_order", "bad_state", "bad_market", "future_market", "missing_market"])
def test_flat_halt_never_masks_uncertain_exposure_or_invalid_market(fault):
    conn = _halted_scenario_conn()
    if fault in {"active", "bad_state"}:
        conn.execute("UPDATE llm_scenario_state SET body=?", (json.dumps({"active": {}}) if fault == "active" else "{}",))
    elif fault in {"pending", "live", "unknown_order", "null_order"}:
        status = {"pending": "PENDING", "live": "LIVE_RECONCILED", "unknown_order": "UNKNOWN", "null_order": None}[fault]
        conn.execute("INSERT INTO llm_scenario_intents(id,scenario_id,payload,status) VALUES('intent-1','scenario-1','{}',?)", (status,))
    elif fault == "missing_market":
        conn.execute("DELETE FROM btc_meta WHERE key='scenario_input_asof_ms'")
    else:
        tracking.set_meta(conn, "scenario_input_asof_ms", "invalid" if fault == "bad_market" else int((_NOW.timestamp()+60)*1000), "demo")
    assert healthcheck._check_price_stale(conn, "demo", _NOW)["code"] == "price_stale"


def _root_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    return conn


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _heartbeat(conn, *, minutes_ago: float, mode="demo") -> None:
    ts = _iso(_NOW - timedelta(minutes=minutes_ago))
    tracking.log_event(conn, "heartbeat", "tick", mode=mode, ts=ts)


def _set_price_ns(conn, *, minutes_ago: float, mode="demo") -> None:
    dt = _NOW - timedelta(minutes=minutes_ago)
    ns = int(dt.timestamp() * 1e9)
    tracking.set_meta(conn, "last_processed_30m_ns", ns, mode)


def _healthy_conn() -> sqlite3.Connection:
    """모든 점검을 통과하는(이슈 0) 정상 상태 conn."""
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=5)
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 10000.0, mode="demo", ts=_iso(_NOW))
    return conn


def _mk_position(entry_time: str, mode="demo") -> PositionRow:
    return PositionRow(
        side="long", entry_price=50000.0, qty=0.01, leverage=3.0,
        sl_price=49000.0, tp1_price=51000.0, tp2_price=52000.0,
        tp3_price=53000.0, liq_price=45000.0, entry_time=entry_time,
        tranche_index=0, entry_bar_idx=1, initial_risk=10.0, mode=mode,
    )


@pytest.fixture
def captured(monkeypatch):
    """healthcheck._send 호출을 캡처 (네트워크 0). 보낸 메시지 리스트."""
    sent: list[str] = []

    async def _fake_send(token, channel, message):
        sent.append(message)
        return True

    monkeypatch.setattr(healthcheck, "_send", _fake_send)
    monkeypatch.setattr(healthcheck, "_load_env", lambda: None)
    monkeypatch.setattr(healthcheck, "_fetch_key_expiry", lambda prefix: None)
    # 채널/토큰 주입되어 있다고 가정 (전송 경로 타게).
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("BTC_OPS_CHANNEL_ID", "12345")
    monkeypatch.delenv("OAUTH_ALERT_BOT_TOKEN", raising=False)
    monkeypatch.delenv("OAUTH_ALERT_CHAT_ID", raising=False)
    return sent


# ---------------------------------------------------------------------------
# 정상 — 이슈 0, 전송 0
# ---------------------------------------------------------------------------

def test_healthy_no_issues_no_send(captured):
    conn = _healthy_conn()
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    assert issues == []

    res = healthcheck.notify_health(conn, "demo", send=True, now=_NOW)
    assert res["issues"] == 0
    assert res["sent"] is False
    assert captured == []  # 정상이면 조용.


def test_health_alert_history_never_counts_as_primary_errors():
    conn = _healthy_conn()
    for _ in range(8):
        tracking.log_event(conn, "health", "[error_burst] previous alert", level="error",
                           mode="demo", ts=_iso(_NOW-timedelta(minutes=10)))
    assert healthcheck._check_error_burst(conn, "demo", _NOW) is None


_INPUT_SIZE_ERROR = ('scenario tick blocked: llm_input_preparation_failed; '
                     'failure_stage=model_input_preparation; failure_code=input_size')


def _recovered_input_size_conn():
    """13:15 check: last input error 12:15, real WAITs 13:05/13:10, protection13:14."""
    import hashlib
    conn = _healthy_conn()
    for minute in (85, 80, 75, 70, 65, 60):
        tracking.log_event(conn, 'scenario', _INPUT_SIZE_ERROR, level='error', mode='demo',
                           ts=_iso(_NOW-timedelta(minutes=minute)))
    conn.executescript('CREATE TABLE llm_scenario_model_incident(id INTEGER,active INTEGER); '
                      'INSERT INTO llm_scenario_model_incident VALUES(1,0); '
                      'CREATE TABLE llm_scenario_decisions(slot INTEGER PRIMARY KEY,context TEXT,proposal TEXT,outcome TEXT); '
                      'CREATE TABLE llm_scenario_recovery_events(event_id TEXT,slot INTEGER,kind TEXT,observed_at REAL,body TEXT);')
    for minute in (10, 5):
        stamp = _NOW.timestamp()-minute*60
        slot = int(stamp//300)
        ctx = {'now': stamp, 'input_id': f'input-{slot}'}
        proposal = {'action':'WAIT', 'input_id':ctx['input_id']}
        raw = json.dumps(proposal)
        request = dict(system_prompt='policy', user_prompt=json.dumps({'contract_context':ctx}),
                       response_schema={}, model='gpt-6-luna', effort='high', fast=True)
        request['request_hash'] = hashlib.sha256(json.dumps(request, sort_keys=True,
            ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        request['input_id'] = ctx['input_id']
        response = {'raw':raw, 'sha256':hashlib.sha256(raw.encode()).hexdigest(), 'input_id':ctx['input_id']}
        conn.execute('INSERT INTO llm_scenario_decisions VALUES(?,?,?,?)',
                     (slot,json.dumps(ctx),raw,json.dumps({'status':'wait'})))
        for kind,body,delta in (('MODEL_REQUEST',request,1),('MODEL_RAW',response,2)):
            conn.execute('INSERT INTO llm_scenario_recovery_events VALUES(?,?,?,?,?)',
                         (f'{kind}-{slot}',slot,kind,stamp+delta,json.dumps(body)))
    for lane,status,ago in (('decision','wait',298),('protection','protection_checked',60)):
        tracking.set_meta(conn, 'scenario_health_'+lane, json.dumps({'at':_NOW.timestamp()-ago,'status':status}), 'demo')
    conn.commit()
    return conn


def test_exact_recovered_input_size_history_stops_burst_without_deleting_history():
    conn = _recovered_input_size_conn()
    before = list(conn.iterdump())
    assert healthcheck._check_error_burst(conn, 'demo', _NOW) is None
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize('fault', ['one_wait', 'blocked', 'incident_active', 'incident_missing',
    'request_missing', 'raw_missing', 'request_wrong_input', 'raw_wrong_input', 'raw_hash_wrong',
    'mixed_error', 'new_error', 'future_error', 'bad_error_time', 'decision_stale', 'protection_stale',
    'decision_future', 'protection_future', 'decision_bool', 'protection_nan', 'decision_missing',
    'protection_only', 'duplicate_time', 'future_context', 'context_bool', 'db_error', 'wire_future'])
def test_recovered_burst_exception_fails_closed(fault):
    conn = _recovered_input_size_conn()
    if fault == 'one_wait':
        conn.execute('DELETE FROM llm_scenario_decisions WHERE slot=(SELECT min(slot) FROM llm_scenario_decisions)')
    elif fault == 'blocked':
        conn.execute('UPDATE llm_scenario_decisions SET outcome=? WHERE slot=(SELECT max(slot) FROM llm_scenario_decisions)', (json.dumps({'status':'blocked'}),))
    elif fault.startswith('incident_'):
        conn.execute('DELETE FROM llm_scenario_model_incident' if fault=='incident_missing' else 'UPDATE llm_scenario_model_incident SET active=1')
    elif fault in ('request_missing','raw_missing'):
        conn.execute('DELETE FROM llm_scenario_recovery_events WHERE kind=?', ('MODEL_REQUEST' if fault=='request_missing' else 'MODEL_RAW',))
    elif fault in ('request_wrong_input','raw_wrong_input','raw_hash_wrong'):
        kind = 'MODEL_REQUEST' if fault=='request_wrong_input' else 'MODEL_RAW'
        row = conn.execute('SELECT rowid,body FROM llm_scenario_recovery_events WHERE kind=? LIMIT 1',(kind,)).fetchone()
        body = json.loads(row['body'])
        body['sha256' if fault=='raw_hash_wrong' else 'input_id'] = 'wrong'
        conn.execute('UPDATE llm_scenario_recovery_events SET body=? WHERE rowid=?',(json.dumps(body),row['rowid']))
    elif fault in ('mixed_error','new_error','future_error','bad_error_time'):
        stamp = _iso(_NOW+timedelta(minutes=1)) if fault=='future_error' else 'bad-time' if fault=='bad_error_time' else _iso(_NOW-timedelta(seconds=30 if fault=='new_error' else 3600))
        tracking.log_event(conn,'scenario', 'unknown failure' if fault=='mixed_error' else _INPUT_SIZE_ERROR,
                           level='error',mode='demo',ts=stamp)
    elif fault in ('duplicate_time','future_context','context_bool'):
        rows=conn.execute('SELECT slot,context FROM llm_scenario_decisions ORDER BY slot').fetchall()
        ctx=json.loads(rows[1]['context'])
        ctx['now']=json.loads(rows[0]['context'])['now'] if fault=='duplicate_time' else True if fault=='context_bool' else _NOW.timestamp()+1
        conn.execute('UPDATE llm_scenario_decisions SET context=? WHERE slot=?',(json.dumps(ctx),rows[1]['slot']))
    elif fault=='db_error':
        conn.execute('DROP TABLE llm_scenario_recovery_events')
    elif fault=='wire_future':
        conn.execute('UPDATE llm_scenario_recovery_events SET observed_at=?',(_NOW.timestamp()+1,))
    else:
        lane='protection' if fault.startswith('protection_') and fault!='protection_only' else 'decision'
        value=json.loads(tracking.get_meta(conn,'scenario_health_'+lane,'demo'))
        if fault.endswith('_stale'):
            value['at']=_NOW.timestamp()-(181 if lane=='protection' else 601)
        elif fault.endswith('_future'):
            value['at']=_NOW.timestamp()+1
        elif fault.endswith('_bool'):
            value['at']=True
        elif fault.endswith('_nan'):
            value['at']=float('nan')
        elif fault=='decision_missing':
            value.pop('at')
        else:
            value['status']='blocked'
        tracking.set_meta(conn,'scenario_health_'+lane,json.dumps(value),'demo')
    assert healthcheck._check_error_burst(conn,'demo',_NOW)['code']=='error_burst'


@pytest.mark.parametrize('mode', ['live','shadow'])
def test_input_size_recovery_does_not_clear_other_scopes(mode):
    conn=_recovered_input_size_conn()
    conn.execute("UPDATE btc_events SET mode=? WHERE level='error'",(mode,))
    assert healthcheck._check_error_burst(conn,mode,_NOW)['code']=='error_burst'


def test_recovery_wire_lookup_is_bounded_and_missing_tail_keeps_alert():
    conn = _recovered_input_size_conn()
    for index in range(128):
        conn.execute('INSERT INTO llm_scenario_recovery_events VALUES(?,?,?,?,?)',
                     (f'unrelated-{index}',0,'OTHER',_NOW.timestamp()-10,'{}'))
    statements=[]
    conn.set_trace_callback(statements.append)
    assert healthcheck._check_error_burst(conn,'demo',_NOW)['code']=='error_burst'
    reads=[s for s in statements if 'FROM llm_scenario_recovery_events' in s]
    assert len(reads)==1 and 'ORDER BY rowid DESC LIMIT 128' in reads[0]


@pytest.mark.parametrize('age,clears', [(180,True),(180.001,False)])
def test_recovery_protection_freshness_boundary(age, clears):
    conn=_recovered_input_size_conn()
    tracking.set_meta(conn,'scenario_health_protection',json.dumps({
        'at':_NOW.timestamp()-age,'status':'protection_checked'}),'demo')
    assert (healthcheck._check_error_burst(conn,'demo',_NOW) is None) is clears


def test_ambiguous_or_missing_request_data_keeps_alert():
    conn=_recovered_input_size_conn()
    row=conn.execute("SELECT * FROM llm_scenario_recovery_events WHERE kind='MODEL_REQUEST' LIMIT 1").fetchone()
    conn.execute('INSERT INTO llm_scenario_recovery_events VALUES(?,?,?,?,?)',
                 ('duplicate',row['slot'],row['kind'],row['observed_at'],row['body']))
    assert healthcheck._check_error_burst(conn,'demo',_NOW)['code']=='error_burst'


def test_truncated_error_window_is_not_treated_as_complete_recovery():
    conn=_recovered_input_size_conn()
    for _ in range(201):
        tracking.log_event(conn,'scenario',_INPUT_SIZE_ERROR,level='error',mode='demo',
                           ts=_iso(_NOW-timedelta(minutes=60)))
    assert healthcheck._check_error_burst(conn,'demo',_NOW)['code']=='error_burst'


@pytest.mark.parametrize("state", ["completed", "skipped", "recurred", "future", "stale"])
def test_error_history_context_does_not_clear_alert_severity(state):
    conn = _healthy_conn()
    for _ in range(7):
        tracking.log_event(conn, "broker_recovery", "swing entry recovery pending", level="error",
                           mode="demo", ts=_iso(_NOW-timedelta(minutes=100 if state == "stale" else 40)))
    message = "tick skipped (broker recovery pending)" if state == "skipped" else "tick ok: protection=1x10m, strategy=0x30m; last=None"
    ago = -1 if state == "future" else (80 if state == "stale" else 5)
    tracking.log_event(conn, "heartbeat", message, mode="demo", ts=_iso(_NOW-timedelta(minutes=ago)))
    if state == "recurred":
        tracking.log_event(conn, "broker_recovery", "new failure", level="error",
                           mode="demo", ts=_iso(_NOW-timedelta(minutes=1)))
    issue = healthcheck._check_error_burst(conn, "demo", _NOW)
    assert issue["level"] == "alert" and issue["code"] == "error_burst"
    assert "누적 이력" in issue["msg"]
    assert "마지막 오류" in issue["msg"]
    assert ("오류 이후 정규 실행 완료 확인" in issue["msg"]) == (state == "completed")


def test_health_alert_includes_generation_time(captured):
    conn = _healthy_conn()
    _set_price_ns(conn, minutes_ago=105)
    healthcheck.notify_health(conn, "demo", send=True, now=_NOW)
    assert "2026-06-15 21:00:00 KST" in captured[0]
    assert "30분봉 기준시각" in captured[0]


def _scenario_error_history():
    conn = _root_conn()
    now = datetime(2026, 10, 4, 0, 15, tzinfo=timezone(timedelta(hours=9)))
    for minutes in (90, 75, 60, 45, 30, 15):
        tracking.log_event(conn, "error", "scenario tick blocked: reconciliation_or_proposal_failed",
            level="error", mode="demo", ts=_iso(now-timedelta(minutes=minutes)+timedelta(seconds=16)))
    return conn, now


def _scenario_heartbeat(conn, now, status, minutes, mode="demo"):
    tracking.log_event(conn, "heartbeat", "scenario tick: " + status,
        mode=mode, ts=_iso(now-timedelta(minutes=minutes)))


def test_actual_six_errors_separates_skipped_execution_from_protection():
    conn, now = _scenario_error_history()
    _scenario_heartbeat(conn, now, "lock_busy", 10)
    _scenario_heartbeat(conn, now, "lock_busy", 5)
    _scenario_heartbeat(conn, now, "protection_checked", 1)
    result = healthcheck._check_error_burst(conn, "demo", now)
    assert result["level"] == "alert" and "6건" in result["msg"]
    assert "00:00:16 KST" in result["msg"]
    assert "00:10:00 KST · 잠금 대기로 건너뜀" in result["msg"]
    assert "포지션 보호(demo): 2026-10-04 00:14:00 KST · 확인" in result["msg"]
    assert "매매 판단 완료 미확인" in result["msg"]


def test_wait_completion_not_hidden_by_later_protection():
    conn, now = _scenario_error_history()
    _scenario_heartbeat(conn, now, "wait", 5)
    _scenario_heartbeat(conn, now, "protection_checked", 1)
    result = healthcheck._check_error_burst(conn, "demo", now)
    assert "00:10:00 KST · 관망·기존 계획 유지(WAIT) 판단 완료" in result["msg"]
    assert "00:14:00 KST · 확인" in result["msg"]
    assert result["level"] == "alert"


@pytest.mark.parametrize("status", ["blocked", "lock_busy", "intent_pending", "unknown"])
def test_later_noncompletion_does_not_claim_recovery(status):
    conn, now = _scenario_error_history()
    _scenario_heartbeat(conn, now, "wait", 10)
    _scenario_heartbeat(conn, now, status, 5)
    _scenario_heartbeat(conn, now, "protection_checked", 1)
    result = healthcheck._check_error_burst(conn, "demo", now)
    assert result["level"] == "alert"
    assert "00:05:00 KST · 관망·기존 계획 유지(WAIT) 판단 완료" in result["msg"]
    assert "최근 시나리오 실행(demo): 2026-10-04 00:10:00 KST" in result["msg"]
    assert "모든 이상 해소를 뜻하지 않음" in result["msg"]


@pytest.mark.parametrize("minutes,mode", [(-1, "demo"), (80, "demo"), (1, "shadow")])
def test_future_stale_other_mode_scenario_completion_ignored(minutes, mode):
    conn, now = _scenario_error_history()
    _scenario_heartbeat(conn, now, "wait", minutes, mode)
    _scenario_heartbeat(conn, now, "protection_checked", 2)
    result = healthcheck._check_error_burst(conn, "demo", now)
    assert "WAIT) 판단 완료" not in result["msg"]
    assert "매매 판단 완료 미확인" in result["msg"]


def test_new_error_after_wait_does_not_count_old_wait_as_completion():
    conn, now = _scenario_error_history()
    _scenario_heartbeat(conn, now, "wait", 10)
    tracking.log_event(conn, "error", "new failure", level="error", mode="demo",
        ts=_iso(now-timedelta(minutes=5)))
    _scenario_heartbeat(conn, now, "blocked", 5)
    _scenario_heartbeat(conn, now, "protection_checked", 1)
    before = conn.total_changes
    result = healthcheck._check_error_burst(conn, "demo", now)
    assert "7건" in result["msg"] and "매매 판단 완료 미확인" in result["msg"]
    assert "WAIT) 판단 완료" not in result["msg"]
    assert "00:14:00 KST · 확인" in result["msg"]
    assert conn.total_changes == before


def test_scenario_context_uses_event_time_not_late_insertion_order():
    conn, now = _scenario_error_history()
    _scenario_heartbeat(conn, now, "wait", 5)
    _scenario_heartbeat(conn, now, "protection_checked", 1)
    _scenario_heartbeat(conn, now, "blocked", 12)
    _scenario_heartbeat(conn, now, "protection_checked", 14)
    result = healthcheck._check_error_burst(conn, "demo", now)
    assert "00:10:00 KST · 관망·기존 계획 유지(WAIT) 판단 완료" in result["msg"]
    assert "00:14:00 KST · 확인" in result["msg"]
    assert "최근 시나리오 실행" not in result["msg"]


@pytest.mark.parametrize("legacy_latest", [True, False])
@pytest.mark.parametrize("legacy_ok", [True, False])
def test_mixed_runner_transition_uses_latest_valid_event(legacy_latest, legacy_ok):
    conn, now = _scenario_error_history()
    scenario_minutes, legacy_minutes = (12, 5) if legacy_latest else (5, 12)
    _scenario_heartbeat(conn, now, "wait", scenario_minutes)
    legacy = "tick ok: protection=1x10m, strategy=0x30m; last=None" if legacy_ok else "tick skipped (broker recovery pending)"
    tracking.log_event(conn, "heartbeat", legacy, mode="demo",
        ts=_iso(now-timedelta(minutes=legacy_minutes)))
    # Neither a future nor malformed late insertion selects the active runner.
    _scenario_heartbeat(conn, now, "protection_checked", -1)
    tracking.log_event(conn, "heartbeat", "tick ok: protection=1x10m", mode="demo", ts="bad-time")
    result = healthcheck._check_error_burst(conn, "demo", now)
    assert result["level"] == "alert"
    assert ("오류 이후 정규 실행 완료 확인" in result["msg"]) == (legacy_latest and legacy_ok)
    assert ("WAIT) 판단 완료" in result["msg"]) == (not legacy_latest)


def test_six_reported_events_with_only_four_primary_errors_do_not_alert():
    conn = _healthy_conn()
    for _ in range(4):
        tracking.log_event(conn, "error", "position read failed", level="error",
                           mode="demo", ts=_iso(_NOW-timedelta(minutes=30)))
    for _ in range(2):
        tracking.log_event(conn, "health", "[error_burst] old alert", level="error",
                           mode="demo", ts=_iso(_NOW-timedelta(minutes=10)))
    assert healthcheck._check_error_burst(conn, "demo", _NOW) is None


def test_primary_errors_still_alert_and_report_real_last_event():
    conn = _healthy_conn()
    for _ in range(6):
        tracking.log_event(conn, "protection", "real protection failure", level="error",
                           mode="demo", ts=_iso(_NOW-timedelta(minutes=30)))
    for _ in range(205):
        tracking.log_event(conn, "health", "nested health alert", level="error",
                           mode="demo", ts=_iso(_NOW-timedelta(minutes=5)))
    result = healthcheck._check_error_burst(conn, "demo", _NOW)
    assert result is not None
    assert "6건" in result["msg"]
    assert "real protection failure" in result["msg"]
    assert "nested health" not in result["msg"]


# ---------------------------------------------------------------------------
# 1) 데몬 정지
# ---------------------------------------------------------------------------

def test_daemon_down_old_heartbeat(captured):
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=80)  # 70분 초과.
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 10000.0, mode="demo")

    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    codes = {i["code"] for i in issues}
    assert "daemon_down" in codes
    assert any(i["level"] == "alert" and i["code"] == "daemon_down" for i in issues)

    res = healthcheck.notify_health(conn, "demo", send=True, now=_NOW)
    assert res["sent"] is True
    assert len(captured) == 1
    assert "데몬정지" in captured[0]


def test_daemon_down_no_heartbeat(captured):
    conn = _root_conn()
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 10000.0, mode="demo")

    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    assert any(i["code"] == "daemon_down" and i["level"] == "alert" for i in issues)


# ---------------------------------------------------------------------------
# 2) 에러 폭주
# ---------------------------------------------------------------------------

def test_error_burst_detected(captured):
    conn = _healthy_conn()
    for i in range(6):  # 6건 > 5 임계.
        ts = _iso(_NOW - timedelta(minutes=10 + i))
        tracking.log_event(conn, "error", f"boom {i}", level="error",
                           mode="demo", ts=ts)

    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    burst = [i for i in issues if i["code"] == "error_burst"]
    assert len(burst) == 1
    assert burst[0]["level"] == "alert"
    # Event time, not late insertion order, determines the latest failure.
    assert "boom 0" in burst[0]["msg"]


def test_error_burst_outside_window_ignored(captured):
    conn = _healthy_conn()
    # 6건이지만 전부 3시간 전 → 2시간 창 밖.
    for i in range(6):
        ts = _iso(_NOW - timedelta(hours=3, minutes=i))
        tracking.log_event(conn, "error", f"old {i}", level="error",
                           mode="demo", ts=ts)
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    assert not any(i["code"] == "error_burst" for i in issues)


# ---------------------------------------------------------------------------
# 3) 시세 갱신 정지
# ---------------------------------------------------------------------------

def test_price_stale_detected(captured):
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=5)
    _set_price_ns(conn, minutes_ago=120)  # 90분 초과.
    tracking.record_equity(conn, 10000.0, mode="demo")

    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    stale = [i for i in issues if i["code"] == "price_stale"]
    assert len(stale) == 1
    assert stale[0]["level"] == "alert"


def test_price_stale_missing_is_warn(captured):
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=5)
    tracking.record_equity(conn, 10000.0, mode="demo")
    # last_processed_30m_ns 미설정.
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    stale = [i for i in issues if i["code"] == "price_stale"]
    assert len(stale) == 1
    assert stale[0]["level"] == "warn"


# ---------------------------------------------------------------------------
# 4) 자산 이상
# ---------------------------------------------------------------------------

def test_equity_missing_is_warn(captured):
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=5)
    _set_price_ns(conn, minutes_ago=10)
    # equity 기록 없음.
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    eq = [i for i in issues if i["code"] == "equity_missing"]
    assert len(eq) == 1
    assert eq[0]["level"] == "warn"


def test_equity_zero_demo_is_alert(captured):
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=5)
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 0.0, mode="demo")
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    eq = [i for i in issues if i["code"] == "equity_zero"]
    assert len(eq) == 1
    assert eq[0]["level"] == "alert"


# ---------------------------------------------------------------------------
# 5) 포지션 고착
# ---------------------------------------------------------------------------

def test_stale_position_detected(captured):
    conn = _healthy_conn()
    old_entry = _iso(_NOW - timedelta(days=25))  # 20일 초과.
    tracking.save_position(conn, _mk_position(old_entry, mode="demo"))

    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    stale = [i for i in issues if i["code"] == "stale_position"]
    assert len(stale) == 1
    assert stale[0]["level"] == "warn"


def test_fresh_position_not_stale(captured):
    conn = _healthy_conn()
    recent = _iso(_NOW - timedelta(days=2))
    tracking.save_position(conn, _mk_position(recent, mode="demo"))
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    assert not any(i["code"] == "stale_position" for i in issues)


# ---------------------------------------------------------------------------
# 6) 섀도우-데모 괴리
# ---------------------------------------------------------------------------

def test_old_demo_equity_is_not_an_execution_loss(captured):
    conn = _healthy_conn()
    tracking.record_equity(conn, 7900, mode="demo", ts=_iso(_NOW - timedelta(days=80)))
    tracking.record_equity(conn, 10000, mode="shadow", ts=_iso(_NOW - timedelta(minutes=45)))
    result = healthcheck.notify_health(conn, "demo", now=_NOW)
    assert result == {"issues": 1, "sent": False, "level": "info"}
    assert not captured
    msg = conn.execute("SELECT message FROM btc_events WHERE kind='health'").fetchone()[0]
    assert "shadow_unavailable" in msg and "%" not in msg and "슬리피지" not in msg


@pytest.mark.parametrize("demo,shadow", [
    (_iso(_NOW), _iso(_NOW - timedelta(minutes=30))),
    (_iso(_NOW - timedelta(days=1)), _iso(_NOW - timedelta(days=1))),
    (_iso(_NOW + timedelta(seconds=1)), _iso(_NOW + timedelta(seconds=1))),
    ("invalid", "invalid"),
])
def test_shadow_comparison_requires_same_fresh_observation(demo, shadow):
    conn = _healthy_conn()
    tracking.record_equity(conn, 8000, mode="shadow", ts=_iso(_NOW))
    tracking.record_equity(conn, 10000, mode="demo", ts=demo)
    tracking.record_equity(conn, 8000, mode="shadow", ts=shadow)
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    assert [(i["level"], i["code"]) for i in issues] == [("info", "shadow_unavailable")]


def test_unavailable_comparison_does_not_hide_account_alert(captured):
    conn = _healthy_conn()
    tracking.record_equity(conn, 0, mode="demo", ts=_iso(_NOW))
    tracking.record_equity(conn, 8000, mode="shadow", ts=_iso(_NOW - timedelta(days=1)))
    result = healthcheck.notify_health(conn, "demo", now=_NOW)
    assert result["level"] == "alert" and result["sent"]
    assert "자산이상" in captured[0] and "슬리피지" not in captured[0]


def test_shadow_divergence_detected(captured):
    conn = _healthy_conn()  # demo equity 10000.
    same_bar = _NOW.astimezone(timezone(timedelta(hours=9)))
    tracking.record_equity(conn, 8000.0, mode="shadow", ts=_iso(same_bar))

    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    div = [i for i in issues if i["code"] == "shadow_divergence"]
    assert len(div) == 1
    assert div[0]["level"] == "warn"
    assert "+25.0%" in div[0]["msg"] and "21:00:00 KST" in div[0]["msg"]


def test_shadow_divergence_within_tolerance(captured):
    conn = _healthy_conn()  # demo 10000.
    tracking.record_equity(conn, 9500.0, mode="shadow", ts=_iso(_NOW))  # 차이 ~+5.3% < 15%.
    issues = healthcheck.run_healthcheck(conn, "demo", now=_NOW)
    assert not any(i["code"] == "shadow_divergence" for i in issues)


# ---------------------------------------------------------------------------
# --daily 정상 요약 전송
# ---------------------------------------------------------------------------

def test_daily_summary_sent_when_healthy(captured):
    conn = _healthy_conn()
    res = healthcheck.notify_health(conn, "demo", send=True, daily=True, now=_NOW)
    assert res["issues"] == 0
    assert res["sent"] is True
    assert len(captured) == 1
    assert "정상 가동 중" in captured[0]


def test_daily_summary_skipped_when_issues(captured):
    """이슈 있으면 --daily 여도 정상요약 대신 경보 1건만 전송."""
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=80)  # daemon_down alert.
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 10000.0, mode="demo")

    res = healthcheck.notify_health(conn, "demo", send=True, daily=True, now=_NOW)
    assert res["issues"] >= 1
    assert len(captured) == 1
    assert "이상감지" in captured[0]
    assert "정상 가동 중" not in captured[0]


# ---------------------------------------------------------------------------
# 이력 기록 (btc_events kind='health')
# ---------------------------------------------------------------------------

def test_health_event_recorded_alert(captured):
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=80)
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 10000.0, mode="demo")

    healthcheck.notify_health(conn, "demo", send=True, now=_NOW)
    r = conn.execute(
        "SELECT level, kind FROM btc_events WHERE kind='health' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert r is not None
    assert r["kind"] == "health"
    assert r["level"] == "error"  # alert → error.


def test_health_event_recorded_ok(captured):
    conn = _healthy_conn()
    healthcheck.notify_health(conn, "demo", send=True, now=_NOW)
    r = conn.execute(
        "SELECT level, kind, message FROM btc_events WHERE kind='health' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert r is not None
    assert r["level"] == "info"
    assert "정상" in r["message"]


# ---------------------------------------------------------------------------
# 토큰 없음 → 전송 실패로 기록 (실제 private _send 사용)
# ---------------------------------------------------------------------------

def test_no_token_reports_unsent_no_crash(monkeypatch, capsys):
    monkeypatch.delenv("OAUTH_ALERT_BOT_TOKEN", raising=False)
    monkeypatch.delenv("OAUTH_ALERT_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BTC_OPS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_CHANNEL_ID", raising=False)
    monkeypatch.setattr(healthcheck, "_load_env", lambda: None)

    conn = _root_conn()
    _heartbeat(conn, minutes_ago=80)  # 이슈 발생 → 전송 시도.
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 10000.0, mode="demo")

    res = healthcheck.notify_health(conn, "demo", send=True, now=_NOW)
    assert res["sent"] is False

    out = capsys.readouterr().out
    assert out == ""  # 원문 경보를 공개 stdout 폴백으로 흘리지 않는다.


# ---------------------------------------------------------------------------
# no-send 모드 — 전송 0, 이력은 기록
# ---------------------------------------------------------------------------

def test_no_send_does_not_dispatch(captured):
    conn = _root_conn()
    _heartbeat(conn, minutes_ago=80)
    _set_price_ns(conn, minutes_ago=10)
    tracking.record_equity(conn, 10000.0, mode="demo")

    res = healthcheck.notify_health(conn, "demo", send=False, now=_NOW)
    assert res["sent"] is False
    assert captured == []  # send=False → 전송 0.
    # 이력은 기록됨.
    r = conn.execute(
        "SELECT COUNT(*) AS c FROM btc_events WHERE kind='health'"
    ).fetchone()
    assert r["c"] == 1


# ---------------------------------------------------------------------------
# API 키 만료 사전 경고 — daily 점검에서만 GET 조회 (매시간 점검은 네트워크 0)
# ---------------------------------------------------------------------------

def _expiring(monkeypatch, **days_by_prefix):
    def fetch(prefix):
        days = days_by_prefix.get(prefix)
        return None if days is None else _NOW + timedelta(days=days)
    monkeypatch.setattr(healthcheck, "_fetch_key_expiry", fetch)


def test_key_expiry_warns_within_two_weeks_on_daily(captured, monkeypatch):
    _expiring(monkeypatch, BYBIT_DEMO_=10)
    res = healthcheck.notify_health(_healthy_conn(), "demo", send=True, daily=True, now=_NOW)
    assert res["level"] == "warn"
    assert len(captured) == 1
    assert "[키만료]" in captured[0]
    assert "메인" in captured[0] and "스윙" not in captured[0]
    assert "2026-06-25" in captured[0]
    assert "정상 가동 중" not in captured[0]


def test_key_expiry_alerts_within_three_days(captured, monkeypatch):
    _expiring(monkeypatch, BYBIT_DEMO_=40, BYBIT_SWING_DEMO_=2)
    issues = healthcheck.run_healthcheck(_healthy_conn(), "demo", now=_NOW, key_expiry=True)
    assert [(i["code"], i["level"]) for i in issues] == [("key_expiry", "alert")]
    assert "스윙" in issues[0]["msg"]


def test_key_expiry_far_away_stays_quiet(captured, monkeypatch):
    _expiring(monkeypatch, BYBIT_DEMO_=60, BYBIT_SWING_DEMO_=15)
    res = healthcheck.notify_health(_healthy_conn(), "demo", send=True, daily=True, now=_NOW)
    assert res["issues"] == 0
    assert "정상 가동 중" in captured[0]


def test_hourly_check_never_queries_key_expiry(captured, monkeypatch):
    monkeypatch.setattr(healthcheck, "_fetch_key_expiry",
                        lambda prefix: pytest.fail("hourly check must stay offline"))
    res = healthcheck.notify_health(_healthy_conn(), "demo", send=True, now=_NOW)
    assert res["issues"] == 0
    assert captured == []


def test_key_expiry_lookup_failure_is_absorbed_without_payload(captured, monkeypatch):
    def fail(prefix):
        raise RuntimeError("request api_key=SECRET_VALUE")
    monkeypatch.setattr(healthcheck, "_fetch_key_expiry", fail)
    res = healthcheck.notify_health(_healthy_conn(), "demo", send=True, daily=True, now=_NOW)
    assert res["issues"] == 0
    assert "SECRET_VALUE" not in str(captured)


def test_key_expiry_only_for_demo_mode(captured, monkeypatch):
    _expiring(monkeypatch, BYBIT_DEMO_=1)
    assert healthcheck._check_api_key_expiry("shadow", _NOW) == []


def test_fetch_key_expiry_without_keys_skips_network(monkeypatch):
    monkeypatch.delenv("BYBIT_DEMO_API_KEY", raising=False)
    monkeypatch.delenv("BYBIT_DEMO_API_SECRET", raising=False)
    ut = pytest.importorskip("pybit.unified_trading")
    monkeypatch.setattr(ut, "HTTP", lambda **kw: pytest.fail("no keys → no session"))
    assert healthcheck._fetch_key_expiry("BYBIT_DEMO_") is None


@pytest.mark.parametrize("raw, expected", [
    ("2026-12-27T14:02:37Z", datetime(2026, 12, 27, 14, 2, 37, tzinfo=timezone.utc)),
    ("", None),
    # A key with no expiry reports the Unix epoch (observed on the swing demo key).
    ("1970-01-01T00:00:00Z", None),
])
def test_fetch_key_expiry_parses_get_only_response(monkeypatch, raw, expected):
    monkeypatch.setenv("BYBIT_DEMO_API_KEY", "k")
    monkeypatch.setenv("BYBIT_DEMO_API_SECRET", "s")
    ut = pytest.importorskip("pybit.unified_trading")
    calls = []

    class FakeHTTP:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def get_api_key_information(self):
            return {"retCode": 0, "result": {"expiredAt": raw}}

    monkeypatch.setattr(ut, "HTTP", FakeHTTP)
    assert healthcheck._fetch_key_expiry("BYBIT_DEMO_") == expected
    assert calls[0]["demo"] is True


@pytest.mark.parametrize('daily', [False, True])
def test_historical_information_is_audited_without_repeated_warning(monkeypatch, captured, daily):
    conn = _healthy_conn()
    notice = dict(level='info', code='historical_unsettled_excluded',
                  msg='과거 미정산 사건 2건을 보존하고 성과 통계에서 제외합니다.')
    monkeypatch.setattr(healthcheck, 'run_healthcheck', lambda *a, **k: [notice])
    result = healthcheck.notify_health(conn, 'demo', daily=daily, now=_NOW)
    assert result['level'] == 'info'
    assert result['sent'] is daily
    row = conn.execute("SELECT level,message FROM btc_events WHERE kind='health' ORDER BY id DESC LIMIT 1").fetchone()
    assert row['level'] == 'info' and 'historical_unsettled_excluded' in row['message']
    if daily:
        assert len(captured) == 1 and '점검 안내' in captured[0]
        assert '2건' in captured[0] and '확인 필요' not in captured[0]
        assert '정상 가동 중' not in captured[0]
    else:
        assert captured == []
    # The CLI uses this same renderer for --no-send.
    rendered = healthcheck._build_alert_message([notice], 'demo', now=_NOW)
    assert '점검 경고' not in rendered and '확인 필요' not in rendered


@pytest.mark.parametrize('level,code', [('warn','key_expiry'), ('alert','execution_stalled'),
                                        ('alert','incident_epoch_halted')])
def test_historical_information_never_suppresses_current_problem(monkeypatch, captured, level, code):
    notices = [dict(level='info', code='historical_unsettled_excluded', msg='과거 미정산 2건'),
               dict(level=level, code=code, msg='현재 점검 필요')]
    monkeypatch.setattr(healthcheck, 'run_healthcheck', lambda *a, **k: notices)
    result = healthcheck.notify_health(_healthy_conn(), 'demo', now=_NOW)
    assert result['level'] == level and result['sent']
    assert len(captured) == 1 and '현재 점검 필요' in captured[0]
    assert '확인 필요' in captured[0] and 'ℹ️' in captured[0]


def test_unrecognized_severity_is_not_silently_downgraded(monkeypatch, captured):
    monkeypatch.setattr(healthcheck, 'run_healthcheck', lambda *a, **k: [
        dict(level='unexpected', code='unknown_check', msg='점검 상태 불명')])
    result = healthcheck.notify_health(_healthy_conn(), 'demo', now=_NOW)
    assert result['level'] == 'warn' and result['sent']
    assert '점검 경고' in captured[0] and '확인 필요' in captured[0]

def test_recovered_burst_reads_compressed_wire_and_rejects_corruption():
    import gzip
    from live.scenario_review_storage import MAGIC
    conn = _recovered_input_size_conn()
    for row in conn.execute('SELECT rowid,body FROM llm_scenario_recovery_events').fetchall():
        conn.execute('UPDATE llm_scenario_recovery_events SET body=? WHERE rowid=?',
                     (MAGIC + gzip.compress(row['body'].encode(), mtime=0), row['rowid']))
    assert healthcheck._check_error_burst(conn, 'demo', _NOW) is None
    conn.execute('UPDATE llm_scenario_recovery_events SET body=? WHERE rowid=(SELECT min(rowid) FROM llm_scenario_recovery_events)', (MAGIC+b'bad',))
    assert healthcheck._check_error_burst(conn, 'demo', _NOW) is not None


def test_recovered_burst_reads_references_and_fails_closed_when_source_missing():
    from utils.btc_recovery_references import canonical, compact, pack

    conn = _recovered_input_size_conn()
    conn.execute('CREATE TABLE llm_scenario_review_events(slot INTEGER,sequence INTEGER,body TEXT,PRIMARY KEY(slot,sequence))')
    rows = conn.execute('SELECT rowid,slot,kind,body FROM llm_scenario_recovery_events').fetchall()
    for row in rows:
        sequence = 0 if row['kind'] == 'MODEL_REQUEST' else 1
        event = dict(json.loads(row['body']), kind=row['kind'], padding='x' * 3000)
        review = json.dumps(event, sort_keys=True)
        recovery = canonical(dict(event, calculated_review_version=1))
        candidate = compact(review, recovery, row['slot'], sequence)
        assert candidate != recovery
        conn.execute('INSERT INTO llm_scenario_review_events VALUES(?,?,?)', (row['slot'], sequence, review))
        conn.execute('UPDATE llm_scenario_recovery_events SET body=? WHERE rowid=?', (pack(candidate), row['rowid']))
    assert healthcheck._check_error_burst(conn, 'demo', _NOW) is None
    conn.execute('DELETE FROM llm_scenario_review_events WHERE rowid=(SELECT min(rowid) FROM llm_scenario_review_events)')
    assert healthcheck._check_error_burst(conn, 'demo', _NOW) is not None
