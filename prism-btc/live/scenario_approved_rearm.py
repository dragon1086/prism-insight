"""One model-approved conditional OPEN can wait for one in-slot price reset."""
import json
import time
from decimal import Decimal, InvalidOperation

from live.shared_entry_coordinator import configuration_environment, mutation_lock

def _decimal(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("nonfinite_rearm_input")
    return result


def _settings():
    try:
        values = configuration_environment()
        wait = int(values["PRISM_BTC_APPROVED_REARM_WAIT_SECONDS"])
        fraction = _decimal(values["PRISM_BTC_APPROVED_REARM_FRACTION"])
        return (wait, fraction) if 0 < wait <= 50 and 0 < fraction <= 1 else None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None


def _rows(conn, ident):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_scenario_approved_rearm'").fetchone():
        return conn.execute("SELECT payload, slot, expires, due, fraction, state FROM llm_scenario_approved_rearm WHERE intent_id=?",
                            (ident,)).fetchone()
    return None


def spent(conn, ident):
    row = _rows(conn, ident)
    return bool(row and row[-1] == "CLAIMED")


def waiting(conn, ident, now):
    row = _rows(conn, ident)
    settings = _settings() if row and row[-1] == "WAIT_RESET" else None
    return bool(settings and settings[1] == _decimal(row[4]) and int(now // 300) == row[1] and now < row[2])


def _point_market(snapshot, frame, before_ms):
    points = snapshot["timeframes"][frame]["ma_path"]["confirmed_points"]
    if not points or any(p["is_confirmed"] is not True or
                         type(p["close_time_ms"]) is not int or p["close_time_ms"] > before_ms for p in points):
        raise ValueError("unconfirmed_rearm_market")
    if any(a["close_time_ms"] >= b["close_time_ms"] for a, b in zip(points, points[1:])):
        raise ValueError("unordered_rearm_market")
    return points


def _direction(point, side):
    return side * (_decimal(point["ma10"]) - _decimal(point["ma35"]))


def _eligible_episode(snapshot, side, entry, stop, captured_ms):
    hourly = _point_market(snapshot, "1h", captured_ms)
    if len(hourly) < 2 or _direction(hourly[-1], side) <= 0:
        return None
    prev, latest = hourly[-2:]
    edge = "high" if side == 1 else "low"
    if side * (_decimal(latest["close"]) - _decimal(prev[edge])) <= 0:
        return None
    risk = side * (entry - stop)
    if risk <= 0:
        return None
    day, week = (_point_market(snapshot, frame, captured_ms)[-1] for frame in ("1d", "1w"))
    day_room = side * (_decimal(day[edge]) - entry)
    week_room = side * (_decimal(week[edge]) - entry)
    if 0 < day_room < risk and ((0 < week_room < risk and week_room != day_room)
                               or (_direction(day, side) < 0 and _direction(week, side) < 0)):
        return None
    for older, newer in reversed(list(zip(hourly, hourly[1:]))):
        if _direction(older, side) <= 0:
            return newer["close_time_ms"] / 1000
    # Cannot establish the start of the current alignment from the decision snapshot.
    return None


def _intent(broker, ident):
    return broker.conn.execute(
        "SELECT status,payload FROM llm_scenario_intents WHERE id=?", (ident,)).fetchone()


def _exact(broker, payload, ident):
    row = _intent(broker, ident)
    active = broker._active()
    return (row is not None and row[0] == "PENDING" and json.loads(row[1]) == payload
            and active and active["scenario_id"] == payload["scenario_id"]
            and active["side"] == payload["side"] and active["hard_stop"] == payload["hard_stop"]
            and active.get("current_plan") == payload
            and (active.get("stop_policy") or {}).get("initial_action_id") == ident
            and not broker.children(payload["scenario_id"]))


def park(broker, payload, ident, snapshot, slot):
    """Called under the lock only following a classified pretransport rejection."""
    settings = _settings()
    if not settings or getattr(broker, "lane", None) != "MAIN" or getattr(broker, "environment", None) != "demo":
        return False
    now = broker.clock()
    wait, fraction = settings
    entries = payload.get("entries") or ()
    if (payload.get("action") != "OPEN" or payload.get("action_id") != ident
            or payload.get("side") not in ("LONG", "SHORT") or len(entries) != 1
            or "trigger_price" not in entries[0] or int(now // 300) != slot
            or not now + wait < payload["expires_at"] <= (slot + 1)*300
            or not _exact(broker, payload, ident) or not broker._new_risk_enabled()):
        return False
    from live.scenario_incident_epoch import new_risk_blocked
    if new_risk_blocked(broker):
        return False
    batch = broker.conn.execute("SELECT status FROM llm_scenario_execution_batches WHERE intent_id=?",
                                (ident,)).fetchone()
    if not batch or batch[0] != "ABORTED":
        return False
    side = 1 if payload["side"] == "LONG" else -1
    try:
        captured_ms = snapshot["as_of_ms"]
        if type(captured_ms) is not int or not 0 <= now-captured_ms/1000 <= 120:
            return False
        trigger, limit = (_decimal(entries[0][name]) for name in ("trigger_price", "price"))
        if side * (limit - trigger) < 0:
            return False
        episode = _eligible_episode(snapshot, side, limit, _decimal(payload["hard_stop"]), captured_ms)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False
    if episode is None:
        return False
    # This limited route is deliberately unavailable if any other OPEN overlaps
    # the bounded observable episode. Do not infer prior outcome or attribution.
    previous = broker.conn.execute("""SELECT 1 FROM llm_scenario_intents WHERE id!=?
        AND json_extract(payload, '$.action')='OPEN'
        AND json_extract(payload, '$.expires_at')>? LIMIT 1""", (ident, episode)).fetchone()
    if previous:
        return False
    broker.conn.execute("""CREATE TABLE IF NOT EXISTS llm_scenario_approved_rearm (
        intent_id TEXT PRIMARY KEY, payload TEXT NOT NULL, slot INTEGER NOT NULL,
        expires REAL NOT NULL, due REAL NOT NULL, fraction TEXT NOT NULL, state TEXT NOT NULL)""")
    inserted = broker.conn.execute("INSERT OR IGNORE INTO llm_scenario_approved_rearm VALUES (?,?,?,?,?,?, 'WAIT_RESET')",
                                  (ident, _intent(broker, ident)[1], slot, payload["expires_at"],
                                   now + wait, str(fraction))).rowcount
    broker.conn.commit()
    return inserted == 1


def attempt(broker, ident, *, sleeper=time.sleep):
    """One bounded wake outside the mutation lock; no new scheduler or model use."""
    row = _rows(broker.conn, ident)
    if not row or row[-1] != "WAIT_RESET":
        return "conditional_entry_rearm_retired"
    delay = row[3] - broker.clock()
    if 0 < delay <= 50:
        sleeper(delay)
    with mutation_lock(broker.conn):
        row = _rows(broker.conn, ident)
        if not row or row[-1] != "WAIT_RESET":
            return "conditional_entry_rearm_retired"
        payload = json.loads(row[0])
        now = broker.clock()
        settings = _settings()
        if (not settings or settings[1] != _decimal(row[4]) or now < row[3]
                or not waiting(broker.conn, ident, now) or not _exact(broker, payload, ident)):
            _retire(broker, ident)
            return "conditional_entry_rearm_retired"
        # Once claimed, even process death or an ambiguous transport result
        # cannot cause a second invocation.
        changed = broker.conn.execute("UPDATE llm_scenario_approved_rearm SET state='CLAIMED' WHERE intent_id=? AND state='WAIT_RESET'",
                                     (ident,)).rowcount
        batch = broker.conn.execute("""UPDATE llm_scenario_execution_batches SET status='EXECUTING'
                                       WHERE intent_id=? AND status='ABORTED'""", (ident,)).rowcount
        if changed != 1 or batch != 1:
            broker.conn.rollback()
            _retire(broker, ident)
            return "conditional_entry_rearm_retired"
        broker.conn.commit()
        from live.scenario_broker import BrokerNotReady
        try:
            broker.resume_approved_entry(payload, ident, fraction=_decimal(row[4]))
        except BrokerNotReady:
            batch_state = broker.conn.execute(
                "SELECT status FROM llm_scenario_execution_batches WHERE intent_id=?", (ident,)).fetchone()
            if batch_state and batch_state[0] == "ABORTED" and not broker.children(payload["scenario_id"]):
                return "conditional_entry_rearm_retired"
            raise
        return "conditional_entry_rearm_submitted"


def _retire(broker, ident):
    broker.conn.execute("UPDATE llm_scenario_approved_rearm SET state='RETIRED' WHERE intent_id=? AND state='WAIT_RESET'", (ident,))
    broker.conn.commit()


def claimed_fraction(conn, ident):
    row = _rows(conn, ident)
    if row and row[-1] == "CLAIMED":
        return _decimal(row[4])
    return None


def reset_price_ok(payload, observed, now):
    if (observed.get("exchange_flat") is not True or observed.get("open_orders") != []
            or observed.get("legacy_fenced") is not False):
        return False
    try:
        at = observed["ticker_timing"]["response_received_at"]
        if type(at) not in (float, int) or not 0 <= now-at <= 10:
            return False
        side = 1 if payload["side"] == "LONG" else -1
        trigger = _decimal(payload["entries"][0]["trigger_price"])
        stop = _decimal(payload["hard_stop"])
        mark = _decimal(observed["mark_price"])
        last = _decimal(observed["ticker"]["lastPrice"])
        return all(side*(trigger-price)>0 and side*(price-stop)>0 for price in (mark,last))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False
