"""Read-only reconciliation of settled demo trades and their closure receipts."""
from collections import Counter
from hashlib import sha256
import json
import sqlite3

from live import tracking

META = "scenario_close_delivery"
CODE = "close_delivery"
_LABELS = {
    "notice": "청산 알림 누락",
    "outbox": "발송 기록 누락",
    "mismatch": "금액·거래 정보 불일치",
    "receipt": "발송 확인 불가",
    "pending": "발송 대기 중",
    "stalled": "발송 지연",
    "invalid": "정산 자료 확인 불가",
}


def _rows(conn, tables):
    # A single snapshot; a fresh installation may not have an outbox yet.
    notices = "llm_scenario_broker_notices" in tables
    outbox = "llm_scenario_outbox" in tables
    sql = "SELECT s.scenario_id,s.evidence,"
    sql += "n.scenario_id,n.body," if notices else "NULL,NULL,"
    sql += "o.kind,o.body,o.status,o.message_id" if outbox else "NULL,NULL,NULL,NULL"
    sql += " FROM llm_scenario_settlements s"
    if notices:
        sql += " LEFT JOIN llm_scenario_broker_notices n ON n.event_id='scenario-closed-'||s.scenario_id"
    if outbox:
        sql += " LEFT JOIN llm_scenario_outbox o ON o.event_id='scenario-closed-'||s.scenario_id"
    return conn.execute(sql)


def _issue(sid, raw, owner, body, kind, text, status, receipt):
    from live.scenario_accounting import closed_totals_match
    from live.scenario_recovery import _confirmed
    from live.scenario_notice import render_notice

    try:
        settlement = json.loads(raw)
        if not _confirmed(settlement, sid):
            return "invalid"
        if not settlement["execution_ids"]:
            return None
        if settlement.get("no_fills_confirmed") is True:
            return "invalid"
        if owner is None:
            return "notice"
        event = json.loads(body)
        if (owner != sid or event.get("event_id") != "scenario-closed-" + sid
                or event.get("kind") != "CLOSED"
                or not closed_totals_match(event, settlement)):
            return "mismatch"
        if kind is None:
            return "outbox"
        if kind != "CLOSED" or not _totals_match(render_notice(event), text):
            return "mismatch"
        if status in ("QUEUED", "SENDING") and receipt is None:
            return "pending"
        if status != "SENT" or type(receipt) is not int or receipt <= 0:
            return "receipt"
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        return "invalid"
    return None


def _totals_match(expected, sent):
    # Historical formatting of non-financial fields may differ.
    def lines(body):
        return [line for line in body.splitlines()
                if "확정 순손익" in line or ("수수료" in line and "펀딩" in line)]
    return bool(lines(expected)) and lines(expected) == lines(sent)


def check_delivery(conn, mode, now):
    if mode != "demo":
        return None
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "llm_scenario_settlements" not in tables:
            return None
        prior = (tracking.get_meta(conn, META, mode) or {}) if "btc_meta" in tables else {}
        counts = Counter()
        current = {}
        warn = False
        for row in _rows(conn, tables):
            issue = _issue(*row)
            if not issue:
                continue
            key = sha256(str(row[0]).encode()).hexdigest()
            if issue == "pending" and prior.get(key) in ("pending", "stalled"):
                issue = "stalled"
            counts[issue] += 1
            current[key] = issue
            if issue != "pending" and prior.get(key) != issue:
                warn = True
        if not counts:
            return None
        message = ", ".join(f"{label} {counts[key]}건" for key, label in _LABELS.items() if counts[key])
        return dict(level="warn" if warn else "info", code=CODE, msg=message, delivery=current)
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        return dict(level="warn", code=CODE, msg="청산 알림 발송 기록을 대조할 수 없습니다.")


def remember_delivery(conn, mode, issues, sent):
    """Only acknowledge warnings the maintenance channel actually received."""
    if mode != "demo":
        return
    issue = next((item for item in issues if item["code"] == CODE), None)
    if issue and ("delivery" not in issue or (issue["level"] == "warn" and not sent)):
        return
    state = issue["delivery"] if issue else {}
    if (tracking.get_meta(conn, META, mode) or {}) != state:
        tracking.set_meta(conn, META, state, mode)
