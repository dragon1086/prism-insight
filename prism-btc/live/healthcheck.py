# live/healthcheck.py — 운영 이상감지 watchdog (정상이면 조용, 문제만 경보)
#
# 시스템이 스스로 자기 건강을 점검하고, 문제가 있을 때만 텔레그램으로 운영자에게
# 경보한다. 정상이면 아무것도 보내지 않는다(조용). --daily 플래그면 하루 1회
# "정상 가동 중" 한 줄 요약만 보내 안심시킨다.
#
# 점검 항목 (run_healthcheck):
#   1) 데몬 정지     — 최신 heartbeat 이벤트 ts 나이 > 70분 (또는 기록 없음) → alert
#   2) 에러 폭주     — 최근 2시간 error 이벤트 > 5건 → alert (최근 1건 메시지 첨부)
#   3) 시세 갱신 정지 — last_processed_30m_ns 나이 > 90분 → alert (없으면 warn)
#   4) 자산 이상     — latest_equity 기록 없음 → warn / demo & equity<=0 → alert
#   5) 포지션 고착   — entry_time 20일+ 경과 포지션 → warn
#   6) 섀도우-데모 괴리 — 동일 시점의 최근 평가액이 있고 |차이|>15% → warn
#   7) 데모 청산 정산과 알림 발송 기록 대조
#   8) API 키 만료 예정 — --daily 에서만 Bybit GET 조회. 14일 이내 warn / 3일 이내 alert
#
# 안전 원칙: 모든 SQL/전송 실패를 흡수한다. 어떤 예외도 밖으로 던지지 않는다.
# 토큰/운영 채널 미설정 시 미전송으로 기록 (크래시 금지). 시간 기준은 now 인자 주입으로
# 결정적 테스트가 가능하다.
from __future__ import annotations

import argparse
import asyncio
import logging
import json
import sqlite3
import hashlib
import math
import os
from datetime import datetime, timedelta, timezone

from live import tracking, scenario_notice_health
from live.scenario_review_storage import review_text
from utils.btc_recovery_references import read_recovery
from live.telegram_reporter import _load_env
from live.ops_alerts import _resolve_ops_destination, _send

log = logging.getLogger("live.healthcheck")

# --- 임계값 (운영 경험으로 조정 가능) ---
_HEARTBEAT_MAX_MIN = 70       # 데몬 정지 의심 (틱 누락) 임계 (분)
_ERROR_WINDOW_HOURS = 2       # 에러 폭주 관측 창 (시간)
_ERROR_MAX_COUNT = 5          # 이 개수 초과면 폭주
_PRICE_MAX_MIN = 90           # 시세/처리 정지 임계 (분)
_KEY_EXPIRY_WARN_DAYS = 14    # API 키 만료 사전 경고 (일)
_KEY_EXPIRY_ALERT_DAYS = 3    # API 키 만료 임박 경보 (일)
_API_KEY_LANES = (("메인", "BYBIT_DEMO_"), ("스윙", "BYBIT_SWING_DEMO_"))
_POSITION_STALE_DAYS = 20     # 장기 미청산 포지션 임계 (일)
_SHADOW_DIVERGENCE_PCT = 15.0 # 섀도우-데모 괴리 경보 임계 (%)


# ---------------------------------------------------------------------------
# 시간 helpers — 전부 실패 흡수, 파싱 불가 시 None.
# ---------------------------------------------------------------------------

def _now(now: datetime | None) -> datetime:
    """기준 시각. 주입 없으면 현재 UTC. tz-naive 는 UTC 로 간주."""
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _parse_ts(ts) -> datetime | None:
    """ISO 문자열을 tz-aware datetime 으로. 실패 시 None."""
    if ts is None:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:  # noqa: BLE001 — 파싱 실패는 무해, 호출측이 처리
        return None


def _age_minutes(ts, now: datetime) -> float | None:
    """ts(ISO) 와 now 사이 경과 분. 파싱 불가 시 None."""
    dt = _parse_ts(ts)
    if dt is None:
        return None
    return (now - dt).total_seconds() / 60.0


def _kst_time(dt: datetime) -> str:
    return dt.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S KST")


def _completion_context(conn, mode: str, last_error: datetime, now: datetime) -> str:
    """Corroborate a recent completed tick, not that every issue is resolved."""
    try:
        rows = conn.execute(
            "SELECT ts,message FROM btc_events WHERE mode=? AND kind='heartbeat' "
            "ORDER BY id DESC LIMIT 200", (mode,),
        ).fetchall()
        recent = []
        for row in rows:
            stamp = _parse_ts(row["ts"])
            message = str(row["message"])
            if stamp is not None and 0 <= (now-stamp).total_seconds() <= _HEARTBEAT_MAX_MIN*60:
                recent.append((stamp, message))
        recent.sort(key=lambda item: item[0], reverse=True)
        if recent and recent[0][1].startswith("scenario tick: "):
            scenario = [(stamp, message.removeprefix("scenario tick: "))
                        for stamp, message in recent if message.startswith("scenario tick: ")]
            wait = next((stamp for stamp, status in scenario if status == "wait" and stamp > last_error), None)
            protection = next((stamp for stamp, status in scenario if status == "protection_checked"), None)
            execution = next(((stamp, status) for stamp, status in scenario if status != "protection_checked"), None)
            lines = [f"매매 판단({mode}): " + (
                f"{_kst_time(wait)} · 관망·기존 계획 유지(WAIT) 판단 완료"
                if wait else "마지막 오류 이후 최근 매매 판단 완료 미확인")]
            if execution and execution[1] != "wait":
                stamp, status = execution
                # These heartbeats do not identify which loop failed/skipped.
                # In particular intent_pending is not proof of a fill or even
                # of validation: submission_unknown shares the same status.
                label = {"lock_busy": "잠금 대기로 건너뜀", "blocked": "차단됨",
                         "intent_pending": "주문 처리 미확정",
                         "rejected_no_action": "진입 경제성·위험·주문 조건 미달 · 주문 변경 없음"}.get(status, "완료 미확인")
                lines.append(f"최근 시나리오 실행({mode}): {_kst_time(stamp)} · {label}")
            lines.append(f"포지션 보호({mode}): " + (
                f"{_kst_time(protection)} · 확인" if protection else "최근 확인 기록 없음"))
            lines.append("최근 70분 내 기록 기준 · 누적 오류 경보 유지(모든 이상 해소를 뜻하지 않음)")
            return "\n".join(lines)
        # Preserve the legacy runner's latest-heartbeat completion contract.
        completed, message = recent[0] if recent else (None, "")
        if (message.startswith("tick ok: protection=")
                and completed is not None and last_error < completed <= now
                and (now-completed).total_seconds() <= _HEARTBEAT_MAX_MIN * 60):
            return f"오류 이후 정규 실행 완료 확인: {_kst_time(completed)} (모든 이상 해소를 뜻하지 않음)"
    except Exception:  # noqa: BLE001 - unavailable context must not hide an alert
        return "마지막 오류 이후 최근 정규 실행 완료 미확인"
    return "마지막 오류 이후 최근 정규 실행 완료 미확인"


def _ns_age_minutes(ns, now: datetime) -> float | None:
    """epoch 나노초 정수와 now 사이 경과 분. 변환 불가 시 None."""
    try:
        secs = int(ns) / 1e9
    except Exception:  # noqa: BLE001
        return None
    dt = datetime.fromtimestamp(secs, tz=timezone.utc)
    return (now - dt).total_seconds() / 60.0


# ---------------------------------------------------------------------------
# 개별 점검 — 각 함수는 이슈 dict 를 0/1개 반환 (없으면 None). 전부 실패 흡수.
# ---------------------------------------------------------------------------

def _check_daemon(conn, mode: str, now: datetime) -> dict | None:
    """1) 데몬 정지: 최신 heartbeat ts 나이 > 70분 (또는 기록 없음) → alert."""
    try:
        r = conn.execute(
            "SELECT ts FROM btc_events WHERE mode=? AND kind='heartbeat' "
            "ORDER BY id DESC LIMIT 1",
            (mode,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if r is None:
        return {"level": "alert", "code": "daemon_down",
                "msg": "데몬 정지 의심(틱 누락) — 하트비트 기록 없음"}
    age = _age_minutes(r["ts"], now)
    if age is None:
        return None
    if age > _HEARTBEAT_MAX_MIN:
        return {"level": "alert", "code": "daemon_down",
                "msg": f"데몬 정지 의심(틱 누락) — 마지막 하트비트 {age:.0f}분 전"}
    return None


def _check_error_burst(conn, mode: str, now: datetime) -> dict | None:
    """Count primary failures only; health reports must not recursively alert."""
    try:
        rows = conn.execute(
            "SELECT ts, message FROM btc_events WHERE mode=? AND level='error' AND kind!='health' "
            "ORDER BY id DESC LIMIT 200",
            (mode,),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return None
    recent = []
    for row in rows:
        age = _age_minutes(row["ts"], now)
        if age is not None and 0 <= age <= _ERROR_WINDOW_HOURS * 60:
            recent.append(row)
    if len(recent) > _ERROR_MAX_COUNT:
        latest = max(recent, key=lambda row: _parse_ts(row["ts"]))
        last_error = _parse_ts(latest["ts"])
        # Only this known repaired input failure can age out early. Unknown/future
        # timestamps or a truncated error window cannot prove complete recovery.
        timestamps_known = all(_parse_ts(row['ts']) is not None and
                               _parse_ts(row['ts']) <= now for row in rows)
        oldest_age = _age_minutes(rows[-1]['ts'], now)
        complete_window = len(rows) < 200 or (oldest_age is not None and oldest_age > _ERROR_WINDOW_HOURS*60)
        if (mode == 'demo' and timestamps_known and complete_window
                and _recovered_input_size_burst(conn, recent, last_error, now)):
            return None
        last_msg = str(latest["message"])[:120]
        action = ""
        if "api_key_expired" in last_msg:
            action = ("\nAPI 키 만료 이력이 있습니다. 복구 완료 미확인 시 해당 계정의 "
                      "키를 재발급·교체하고 복구 완료를 확인하세요. 만료 키는 기다려도 자동 갱신되지 않습니다. "
                      "거래소에서 실제 포지션·보호주문을 직접 확인하세요.")
        age = (now-last_error).total_seconds() / 60
        return {"level": "alert", "code": "error_burst",
                "msg": (f"에러 폭주 — 최근 {_ERROR_WINDOW_HOURS}시간 {len(recent)}건 (누적 이력)\n"
                        f"마지막 오류: {_kst_time(last_error)} ({age:.0f}분 전; {last_msg})\n"
                        f"{_completion_context(conn, mode, last_error, now)}{action}")}
    return None


def _recovered_input_size_burst(conn, errors, last_error: datetime, now: datetime) -> bool:
    """Read-only proof of two actual post-error WAITs, not protection-only recovery."""
    expected = ('scenario tick blocked: llm_input_preparation_failed; '
                'failure_stage=model_input_preparation; failure_code=input_size')
    if not errors or any(row['message'] != expected for row in errors):
        return False
    current, failed_at = now.timestamp(), last_error.timestamp()

    def valid_time(value):
        return type(value) in (int, float) and math.isfinite(value) and failed_at < value <= current

    try:
        incident = conn.execute('SELECT active FROM llm_scenario_model_incident WHERE id=1').fetchall()
        if len(incident) != 1 or type(incident[0][0]) is not int or incident[0][0] != 0:
            return False
        health = {}
        for lane, status, maximum_age in (('decision', 'wait', 600), ('protection', 'protection_checked', 180)):
            item = json.loads(tracking.get_meta(conn, 'scenario_health_'+lane, 'demo'))
            if item.get('status') != status or not valid_time(item.get('at')) or current-item['at'] > maximum_age:
                return False
            health[lane] = item
        decisions = conn.execute('SELECT slot,context,proposal,outcome FROM llm_scenario_decisions ORDER BY slot DESC LIMIT 2').fetchall()
        if len(decisions) != 2 or decisions[0]['slot'] == decisions[1]['slot']:
            return False
        # No slot/kind index exists: bound the rowid tail before joining in memory.
        wire = conn.execute('SELECT slot,kind,observed_at,body FROM llm_scenario_recovery_events ORDER BY rowid DESC LIMIT 128').fetchall()
        observed, input_ids = [], []
        for decision in decisions:
            ctx, proposal, outcome = (json.loads(decision[key]) for key in ('context', 'proposal', 'outcome'))
            stamp, input_id = ctx.get('now'), ctx.get('input_id')
            if (not valid_time(stamp) or stamp > health['decision']['at']
                    or type(decision['slot']) is not int or int(stamp//300) != decision['slot']
                    or not isinstance(input_id, str) or not input_id
                    or proposal.get('action') != 'WAIT' or proposal.get('input_id') != input_id
                    or outcome.get('status') != 'wait'):
                return False
            observed.append(stamp)
            input_ids.append(input_id)
            records = {}
            for kind in ('MODEL_REQUEST', 'MODEL_RAW'):
                matches = [row for row in wire if row['slot'] == decision['slot'] and row['kind'] == kind]
                if len(matches) != 1:
                    return False
                row = matches[0]
                if (not valid_time(row['observed_at']) or not stamp <= row['observed_at'] <= health['decision']['at']):
                    return False
                body = json.loads(read_recovery(row['body'], conn, row['slot'], decode_legacy=review_text,
                                                expected_kind=row['kind']))
                if body.get('input_id') != input_id:
                    return False
                records[kind] = (row['observed_at'], body)
            request_at, request = records['MODEL_REQUEST']
            raw_at, response = records['MODEL_RAW']
            fields = ('system_prompt', 'user_prompt', 'response_schema', 'model', 'effort', 'fast')
            request_data = {key: request[key] for key in fields}
            if 'input_projection' in request:
                request_data['input_projection'] = request['input_projection']
            request_hash = hashlib.sha256(json.dumps(request_data, sort_keys=True, ensure_ascii=False,
                                                     allow_nan=False).encode()).hexdigest()
            raw = response['raw']
            raw_proposal = json.loads(raw)
            if (raw_at < request_at or request.get('request_hash') != request_hash
                    or json.loads(request['user_prompt'])['contract_context']['input_id'] != input_id
                    or hashlib.sha256(raw.encode()).hexdigest() != response.get('sha256')
                    or raw_proposal.get('action') != 'WAIT' or raw_proposal.get('input_id') != input_id):
                return False
        return current-observed[0] <= 600 and observed[0] > observed[1] and len(set(input_ids)) == 2
    except Exception:  # Missing/ambiguous evidence keeps the existing alert; never repairs DB.
        return False


def _intentional_flat_halt(conn, now: datetime) -> bool:
    """Recent independent loops prove an intentional skip, not a market refresh."""
    try:
        from live.scenario_control import read_control
        control = read_control(conn)
        if not control or control["state"] not in {"active", "paused"}:
            return False
        state = json.loads(conn.execute("SELECT body FROM llm_scenario_state WHERE id=1").fetchone()[0])
        if "active" not in state or state["active"] is not None:
            return False
        from live.scenario_incident_epoch import unresolved
        if unresolved(conn):
            return False
        values = {}
        for lane, max_age in (("decision", 600), ("protection", 180)):
            value = json.loads(tracking.get_meta(conn,"scenario_health_"+lane,"demo"))
            stamp = value["at"]
            if (type(stamp) not in {int, float} or not math.isfinite(stamp)
                    or not 0 <= now.timestamp()-stamp <= max_age):
                return False
            values[lane] = value
        decision, protection = values["decision"], values["protection"]
        return (decision.get("status") == "blocked" and decision.get("reason") == "new_risk_halted"
                and decision.get("verified_flat_halt") is True
                and protection.get("status") == "protection_checked"
                and protection.get("verified_flat") is True)
    except Exception:
        return False


def _check_scenario_decision_halted(conn, mode: str, now: datetime) -> dict | None:
    """Distinguish a proven pre-model halt from an actual market WAIT decision."""
    if mode != "demo" or not _intentional_flat_halt(conn, now):
        return None
    try:
        from live.scenario_control import read_control
        if read_control(conn)["state"] == "paused":
            return None  # An explicit operator pause is not an unexpected halt.
        state = json.loads(conn.execute(
            "SELECT body FROM llm_scenario_state WHERE id=1").fetchone()[0])
        recovery = state.get("recovery")
        reason = ("시험매매 종료 후 검토 대기 · "
                  if isinstance(recovery, dict) and recovery.get("phase") == "DONE_REVIEW_REQUIRED"
                  else "")
        return {"level": "warn", "code": "decision_halted",
                "msg": (reason + "보호 점검은 정상이나 LLM 시장 판단 호출 전 신규 진입이 차단되어 있습니다. "
                        "시장 관망 판단과 다릅니다.")}
    except Exception:  # noqa: BLE001 — unavailable evidence must not invent a halt
        return None


def _check_price_stale(conn, mode: str, now: datetime) -> dict | None:
    """3) 시세 갱신 정지: last_processed_30m_ns 나이 > 90분 → alert (없으면 warn)."""
    try:
        if mode == "demo":
            from live.scenario_control import legacy_management_allowed
            if not legacy_management_allowed(conn):
                ms = tracking.get_meta(conn,"scenario_market_observed_ms",mode)
                if ms is None:
                    ms = tracking.get_meta(conn,"scenario_input_asof_ms",mode)
                if ms is None:
                    return {"level":"warn","code":"price_stale","msg":"LLM 시나리오의 시세 관측 기록이 아직 없습니다."}
                try:
                    age = _ns_age_minutes(int(ms)*1_000_000,now)
                except (ValueError, TypeError, OverflowError, OSError):
                    age = None
                if age is None or not math.isfinite(age) or age < 0:
                    return {"level":"warn","code":"price_stale","msg":"LLM 시나리오의 시세 관측 시각을 확인할 수 없습니다."}
                if age > 15:
                    if _intentional_flat_halt(conn, now):
                        return None
                    return {"level":"alert","code":"price_stale","msg":"LLM 시나리오의 시세 관측이 15분 이상 지연됐습니다."}
                return None
        ns = tracking.get_meta(conn, "last_processed_30m_ns", mode)
    except Exception:  # noqa: BLE001
        return None
    if ns is None:
        return {"level": "warn", "code": "price_stale",
                "msg": "시세/처리 정지 — 처리된 30m 봉 기록 없음"}
    age = _ns_age_minutes(ns, now)
    if age is None:
        return None
    if age > _PRICE_MAX_MIN:
        return {"level": "alert", "code": "price_stale",
                "msg": f"시세/처리 정지 — 마지막 처리된 30분봉 기준시각 {age:.0f}분 전"}
    return None


def _pending_execution_detail(conn, current_pending, current):
    """Use only recent audit evidence for an unresolved, nonhistorical intent."""
    fallback = ''
    try:
        rows = conn.execute(
            "SELECT intent_id,observed_at,body FROM llm_scenario_audit_events "
            "WHERE kind='child_lookup_gap' ORDER BY rowid DESC LIMIT 1")
        row = rows.fetchone()
        if row and row[0] in current_pending and 0 <= current - row[1] <= 180:
            event = json.loads(row[2])
            if event.get('child_kind') == 'reduce' and event.get('lookup_issue') == 'executions_empty':
                return '감축 주문의 체결 상세가 조회되지 않습니다. 잔량과 익절 주문 복원 여부를 확인하세요.'
            if event.get('child_kind') == 'native_sl' and event.get('lookup_issue') == 'executions_empty':
                return '거래소 손절 주문의 체결 상세가 조회되지 않아 정산을 확인할 수 없습니다.'
    except (sqlite3.Error, TypeError, ValueError, AttributeError):
        pass
    return fallback


def _check_execution_stalled(conn, mode: str, now: datetime) -> dict | None:
    """Fresh market/protection observations cannot clear unresolved execution."""
    if mode != 'demo':
        return None
    try:
        from live.scenario_control import legacy_management_allowed
        if legacy_management_allowed(conn):
            return None
        current = now.timestamp()
        try:
            decision = json.loads(tracking.get_meta(conn,'scenario_health_decision',mode) or '{}')
            if not isinstance(decision, dict):
                decision = {}
        except Exception:
            decision = {}
        stamp = decision.get('at')
        if (decision.get('status') == 'blocked' and decision.get('reason') == 'quarantine_release_required'
                and type(stamp) in (int,float) and math.isfinite(stamp) and 0 <= current-stamp <= 360):
            return dict(level='alert',code='management_release_required',msg=(
                '관리 승인 해제 검토가 필요하여 새 판단이 보류되어 있습니다. '
                '거래소 근거·정산·보호 상태를 대조한 뒤 별도 해제해야 하며, 정상 매매 재개를 뜻하지 않습니다.'))
        from live.scenario_incident_epoch import pending, historical, halted
        excluded = historical(conn)
        if excluded and halted(conn):
            return dict(level='alert', code='incident_epoch_halted', msg=(
                '과거 미정산 사건의 새 증거나 계좌 조회 공백으로 신규 진입을 중단했습니다. 현재 포지션 보호는 유지합니다.'))
        current_pending = set(pending(conn, ('PENDING',)))
        if not current_pending:
            if excluded:
                return dict(level='info', code='historical_unsettled_excluded', msg=(
                    f'과거 미정산 사건 {len(excluded)}건을 별도 보존하고 성과 통계에서 제외합니다. 새 관측 구간과 정산 완료를 혼동하지 않습니다.'))
            return None
        unknown_rows = conn.execute("SELECT c.intent_id,c.created_at FROM llm_scenario_children c JOIN llm_scenario_intents i "
            "ON i.id=c.intent_id WHERE i.status='PENDING' AND c.status='UNKNOWN'").fetchall()
        unknown = [(stamp,) for ident, stamp in unknown_rows if ident in current_pending]
        stamps = [r[0] for r in unknown]
        if not stamps:
            row = conn.execute('SELECT slot FROM llm_scenario_decisions ORDER BY slot DESC LIMIT 1').fetchone()
            if not row:
                return None
            stamps = [row[0]*300]
        if any(type(s) not in (int,float) or not math.isfinite(s) or not 0 < s <= current for s in stamps):
            age_text = '대기 시각 확인 불가'
        else:
            age = (current-min(stamps))/60
            if age <= 15:
                return None
            age_text = f'{age:.0f}분째 대기'
        try:
            protection = json.loads(tracking.get_meta(conn,'scenario_health_protection',mode) or '{}')
            if not isinstance(protection, dict):
                protection = {}
        except Exception:
            protection = {}  # Missing protection metadata cannot hide a proven stall.
        stamp = protection.get('at')
        protected = (protection.get('status') == 'protection_checked' and type(stamp) in (int,float)
                     and math.isfinite(stamp) and 0 <= current-stamp <= 180)
        detail = '최근 보호 점검은 정상이나 판단 재개와는 별개입니다.' if protected else '최근 보호 상태도 별도 확인이 필요합니다.'
        reason = _pending_execution_detail(conn, current_pending, current)
        prefix = f'{reason} ' if reason else ''
        at, until = decision.get('at'), decision.get('management_expires_at')
        if (len(unknown) == 1 and decision.get('status') == 'wait' and decision.get('management_only') is True
                and type(at) in (int,float) and math.isfinite(at) and 0 <= current-at <= 360
                and type(until) in (int,float) and math.isfinite(until) and current < until):
            return dict(level='alert',code='execution_stalled',msg=(
                f'{prefix}주문 결과 미확정 {len(unknown)}건을 보존하고 있습니다 — {age_text}. '
                '최근 보유 관망 판단은 제한 관리 범위에서 완료됐지만 신규 진입은 차단되어 있습니다. '
                f'원 주문과 전체 정산이 확인된 것은 아닙니다. {detail}'))
        if not unknown:
            reason = reason or '주문 처리 또는 정산 확인이 끝나지 않았습니다.'
            return dict(level='alert', code='execution_stalled', msg=(
                f'{reason} 새 매매 판단 보류 중입니다. 마지막 판단 기준 {age_text}. {detail}'))
        return dict(level='alert',code='execution_stalled',msg=(
            f'{prefix}주문 결과 미확정으로 새 매매 판단이 보류되어 있습니다 — {age_text}, 미확정 주문 {len(unknown)}건. '
            f'시세 관측이 갱신되어도 해결된 상태가 아닙니다. {detail}'))
    except Exception:
        return None  # Other price/daemon/protection checks remain independent.


def _check_equity(conn, mode: str, now: datetime) -> dict | None:
    """4) 자산 이상: 기록 없음 → warn / demo & equity<=0 → alert."""
    if mode == "demo":
        from live.scenario_control import read_control
        from live.scenario_daily_report import account_point, number
        try:
            control = read_control(conn)
            if control and control["version"] == 2:
                _, _, equity = account_point(conn, number(now.timestamp()), control)
                if equity <= 0:
                    return {"level": "alert", "code": "equity_zero",
                            "msg": "데모 계좌의 최근 평가액이 0 이하입니다."}
                return None
        except Exception:
            return {"level": "warn", "code": "equity_missing",
                    "msg": "현재 데모 계좌의 최신 평가 기록을 확인할 수 없습니다."}
    try:
        eq = tracking.latest_equity(conn, mode)
    except Exception:  # noqa: BLE001
        return None
    if eq is None:
        return {"level": "warn", "code": "equity_missing",
                "msg": "자산 기록 없음 — 자산 곡선 미집계(6시간+ 의심)"}
    if mode == "demo" and eq <= 0:
        return {"level": "alert", "code": "equity_zero",
                "msg": f"자산 이상 — 평가금액 {eq:,.0f} (0 이하)"}
    return None


def _check_stale_positions(conn, mode: str, now: datetime) -> dict | None:
    """5) 포지션 고착: entry_time 20일+ 경과 포지션 → warn."""
    try:
        positions = tracking.load_open_positions(conn, mode)
    except Exception:  # noqa: BLE001
        return None
    stale = 0
    for p in positions:
        dt = _parse_ts(p.entry_time)
        if dt is None:
            continue
        age_days = (now - dt).total_seconds() / 86400.0
        if age_days > _POSITION_STALE_DAYS:
            stale += 1
    if stale > 0:
        return {"level": "warn", "code": "stale_position",
                "msg": f"장기 미청산 포지션 {stale}건 ({_POSITION_STALE_DAYS}일+ 경과)"}
    return None


def _check_shadow_divergence(conn, mode: str, now: datetime) -> dict | None:
    """Compare only matching, recent bar observations from the two equity curves."""
    if mode != "demo":
        return None
    from live.scenario_control import read_control
    control = read_control(conn)
    if control and control["version"] == 2:
        # The old bar curve belongs to the retired strategy. A broker wallet
        # observation is not a corresponding shadow portfolio valuation.
        return None
    demo = tracking.latest_equity_point(conn, "demo")
    shadow = tracking.latest_equity_point(conn, "shadow")
    if demo is None or shadow is None:
        return None
    demo_at, shadow_at = _parse_ts(demo[0]), _parse_ts(shadow[0])
    demo_eq, shadow_eq = demo[1], shadow[1]
    if (demo_at is None or demo_at != shadow_at
            or not timedelta(0) <= now - demo_at <= timedelta(minutes=_PRICE_MAX_MIN)
            or not math.isfinite(demo_eq) or not math.isfinite(shadow_eq) or shadow_eq <= 0):
        return {"level": "info", "code": "shadow_unavailable",
                "msg": "같은 시점의 유효한 최근 평가액이 없어 데모와 섀도우의 차이를 계산하지 않았습니다."}
    diff_pct = 100.0 * (demo_eq - shadow_eq) / abs(shadow_eq)
    if abs(diff_pct) > _SHADOW_DIVERGENCE_PCT:
        return {"level": "warn", "code": "shadow_divergence",
                "msg": (f"{_kst_time(demo_at)} 섀도우 대비 평가액 차이 {diff_pct:+.1f}% — "
                        f"체결/슬리피지 점검")}
    return None


def _fetch_key_expiry(prefix: str) -> datetime | None:
    """GET-only lookup of a Bybit demo key's expiry. None = no key or no expiry."""
    key = os.environ.get(prefix + "API_KEY")
    secret = os.environ.get(prefix + "API_SECRET")
    if not key or not secret:
        return None
    from pybit.unified_trading import HTTP
    info = HTTP(demo=True, api_key=key, api_secret=secret, timeout=10).get_api_key_information()
    raw = ((info or {}).get("result") or {}).get("expiredAt")
    expires = _parse_ts(raw) if raw else None
    # A key with no expiry reports the Unix epoch (observed on the swing demo key).
    return expires if expires is not None and expires.timestamp() > 0 else None


def _check_api_key_expiry(mode: str, now: datetime) -> list[dict]:
    """7) API 키 만료 예정: 만료는 자동 갱신되지 않으므로 만료 전에 교체를 알린다."""
    if mode != "demo":
        return []
    _load_env()  # best-effort; absorbs its own failures
    issues = []
    for label, prefix in _API_KEY_LANES:
        try:
            expires = _fetch_key_expiry(prefix)
        except Exception as exc:  # noqa: BLE001 — 조회 실패는 에러 폭주 점검이 따로 다룬다
            # Exception text may carry the signed request; log the type only.
            log.warning("key expiry lookup (%s) failed (absorbed): %s", label, type(exc).__name__)
            continue
        if expires is None:
            continue
        days = (expires - now).total_seconds() / 86400
        if days > _KEY_EXPIRY_WARN_DAYS:
            continue
        remaining = "이미 만료" if days <= 0 else f"D-{math.ceil(days)}"
        issues.append({
            "level": "alert" if days <= _KEY_EXPIRY_ALERT_DAYS else "warn",
            "code": "key_expiry",
            "msg": (f"{label} Bybit 데모 API 키 만료 예정 — {_kst_time(expires)} ({remaining})\n"
                    "만료 전에 같은 계정에서 키를 재발급해 db-server .env 를 교체하세요. "
                    "만료 키는 자동 갱신되지 않습니다."),
        })
    return issues


_CHECKS = (
    scenario_notice_health.check_delivery,
    _check_daemon,
    _check_error_burst,
    _check_price_stale,
    _check_execution_stalled,
    _check_scenario_decision_halted,
    _check_equity,
    _check_stale_positions,
    _check_shadow_divergence,
)


# ---------------------------------------------------------------------------
# 핵심 점검 — 이슈 리스트 반환 (빈 리스트 = 정상).
# ---------------------------------------------------------------------------

def run_healthcheck(conn, mode: str = "demo", now: datetime | None = None,
                    *, key_expiry: bool = False) -> list[dict]:
    """모든 점검을 실행해 이슈 리스트를 반환한다. 빈 리스트 = 정상.

    각 이슈는 {level: "warn"|"alert", code, msg}. 시간 기준은 now 주입으로 결정적.
    개별 점검의 예외는 흡수되어 다른 점검을 막지 않는다.
    key_expiry=True 일 때만 거래소 GET 조회로 API 키 만료를 점검한다 (daily 전용).
    """
    ref = _now(now)
    issues: list[dict] = []
    for check in _CHECKS:
        try:
            issue = check(conn, mode, ref)
        except Exception as exc:  # noqa: BLE001 — 1개 점검 실패가 전체를 못 막음
            log.warning("healthcheck %s 실패 (흡수): %s", check.__name__, exc)
            continue
        if issue:
            issues.append(issue)
    if key_expiry:
        try:
            issues.extend(_check_api_key_expiry(mode, ref))
        except Exception as exc:  # noqa: BLE001
            log.warning("healthcheck key expiry 실패 (흡수): %s", type(exc).__name__)
    return issues


# ---------------------------------------------------------------------------
# 메시지 빌드 — 한국어, 운영자용, 명확.
# ---------------------------------------------------------------------------

_CODE_TAG = {
    scenario_notice_health.CODE: "청산 알림",
    "daemon_down": "데몬정지",
    "error_burst": "에러폭주",
    "price_stale": "시세정지",
    "execution_stalled": "주문확인정체",
    "management_release_required": "관리해제대기",
    "decision_halted": "판단중단",
    "equity_missing": "자산없음",
    "equity_zero": "자산이상",
    "stale_position": "포지션고착",
    "shadow_divergence": "괴리",
    "shadow_unavailable": "비교불가",
    "historical_unsettled_excluded": "과거 미정산",
    "key_expiry": "키만료",
}


def _build_alert_message(issues: list[dict], mode: str, now: datetime | None = None) -> str:
    """Render severity faithfully, including retained informational notices."""
    has_alert = any(i["level"] == "alert" for i in issues)
    has_warning = any(i["level"] not in ("alert", "info") for i in issues)
    head = ("🚨 *BTC 자동매매 이상감지*" if has_alert else
            "⚠️ *BTC 자동매매 점검 경고*" if has_warning else "ℹ️ *BTC 자동매매 점검 안내*")
    lines = [head, f"_모드: {mode}_", f"점검 시각: {_kst_time(_now(now))}", ""]
    for i in issues:
        mark = {"alert": "🔴", "info": "ℹ️"}.get(i["level"], "🟡")
        tag = _CODE_TAG.get(i["code"], i["code"])
        lines.append(f"{mark} [{tag}] {i['msg']}")
    lines.append("")
    if has_alert or has_warning:
        lines.append("_확인 필요_")
    return "\n".join(lines)


def _build_daily_message(mode: str) -> str:
    """--daily 정상 요약 — 안심용 1줄."""
    return f"✅ BTC 자동매매 정상 가동 중 (모드: {mode})"


# ---------------------------------------------------------------------------
# 채널/전송 — 기존 모니터링 방/봇 우선, 공개 채널 폴백 금지.
# ---------------------------------------------------------------------------

def _dispatch(message: str) -> bool:
    """운영 채널에만 전송하며 실제 전송 확인 여부를 반환한다."""
    try:
        _load_env()
    except Exception:  # noqa: BLE001 — env 로드 실패해도 환경에 이미 있을 수 있음
        pass
    token, channel = _resolve_ops_destination()
    try:
        return bool(asyncio.run(_send(token, channel, message)))
    except Exception as exc:  # noqa: BLE001 — 전송 실패 절대 비전파
        log.warning("healthcheck 전송 실패 (흡수): %s", exc)
        return False


# ---------------------------------------------------------------------------
# 핵심 진입점 — 점검 + (이슈 있을 때만) 경보 + 이력 기록.
# ---------------------------------------------------------------------------

def notify_health(conn, mode: str = "demo", send: bool = True,
                  daily: bool = False, now: datetime | None = None) -> dict:
    """건강 점검 후 이슈가 있으면 텔레그램 경보(정상이면 조용).

    - 이슈 있음 → 운영자용 경보 메시지 전송 (send=True 일 때).
    - 정보만 있음 → 이력 보존, daily=True일 때만 안내 전송.
    - 이슈 없음 → 전송 안 함. 단 daily=True 면 "정상 가동 중" 1줄 전송.
    - 점검 결과는 btc_events(kind='health') 로도 기록 (alert→error, 아니면 info).
    - 모든 전송 실패 흡수, 예외 비전파. 반환은 {"issues", "sent", "level"} (디버그용).
    """
    now = _now(now)
    issues = run_healthcheck(conn, mode, now=now, key_expiry=daily)
    has_alert = any(i["level"] == "alert" for i in issues)
    has_warning = any(i["level"] not in ("alert", "info") for i in issues)
    result = {"issues": len(issues), "sent": False,
              "level": "alert" if has_alert else "warn" if has_warning else "info" if issues else "ok"}

    # 이력 기록 (감사용) — 실패 흡수.
    try:
        ev_level = "error" if has_alert else "info"
        if issues:
            summary = "; ".join(f"[{i['code']}] {i['msg']}" for i in issues)
        else:
            summary = "정상 (이슈 0)"
        tracking.log_event(conn, "health", summary[:500], level=ev_level, mode=mode)
    except Exception as exc:  # noqa: BLE001 — 기록 실패가 경보를 막지 않음
        log.warning("health 이벤트 기록 실패 (흡수): %s", exc)

    if not send:
        return result

    if has_alert or has_warning or (daily and issues):
        message = _build_alert_message(issues, mode, now=now)
        result["sent"] = _dispatch(message)
    elif daily:
        result["sent"] = _dispatch(_build_daily_message(mode))

    try:
        scenario_notice_health.remember_delivery(conn, mode, issues, result["sent"])
    except Exception as exc:
        log.warning("청산 알림 점검 상태 기록 실패 (%s)", type(exc).__name__)
    return result


# ---------------------------------------------------------------------------
# CLI — python -m live.healthcheck [--mode demo] [--daily] [--no-send]
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="prism-btc 운영 이상감지 watchdog")
    parser.add_argument("--mode", default="demo",
                        choices=["shadow", "demo", "live"])
    parser.add_argument("--daily", action="store_true",
                        help="이슈 없어도 '정상 가동 중' 1줄 전송 (매일 1회 안심용)")
    parser.add_argument("--no-send", action="store_true",
                        help="전송하지 않고 stdout 출력만")
    parser.add_argument("--root-db", default=None, help="root tracking db 경로")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx INFO includes the full Telegram request URL (and therefore the bot
    # token).  Trading logs must never persist credentials.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    conn = tracking.get_connection(args.root_db)
    try:
        tracking.ensure_schema(conn)
        if args.no_send:
            issues = run_healthcheck(conn, args.mode, key_expiry=args.daily)
            # 이력은 남기되 전송은 안 함.
            notify_health(conn, args.mode, send=False, daily=args.daily)
            if issues:
                print(_build_alert_message(issues, args.mode))
            else:
                print(_build_daily_message(args.mode) + " (이슈 0)")
        else:
            res = notify_health(conn, args.mode, send=True, daily=args.daily)
            log.info("healthcheck: %s", res)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
