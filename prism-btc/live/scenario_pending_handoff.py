"""Pending-plan arbitration; only the regular flat review can approve a successor."""
import json
from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_FLOOR

from live.scenario_pending_renewal import fingerprint, load, retention_allowed


def _price(value):
    value = Decimal(str(value))
    if not value.is_finite() or value <= 0:
        raise ValueError("invalid pending-plan price")
    return value


def terms(plan):
    """The initial policy covers one conditional entry with no partial stops."""
    [entry] = plan["entries"]
    if plan.get("partial_stops"):
        raise ValueError("partial protection outside handoff scope")
    sign = {"LONG": 1, "SHORT": -1}[plan["side"]]
    limit, trigger, stop, quantity = map(_price, (entry["price"], entry["trigger_price"],
                                                plan["hard_stop"], entry["quantity"]))
    targets = [(_price(row["price"]), _price(row["fraction"])) for row in plan["take_profits"]]
    allocation = sum(fraction for _, fraction in targets)
    if (not targets or allocation > 1 or min(sign*(limit-stop), sign*(trigger-stop)) <= 0
            or any(sign*(target-limit) <= 0 for target, _ in targets)):
        raise ValueError("invalid pending-plan geometry")
    stressed_stop = stop*(1-sign*Decimal(".0011"))
    taker, maker = Decimal(".0011"), Decimal(".0004")
    risk = sign*(limit-stressed_stop)+taker*(limit+stressed_stop)
    reward = sum(f*(sign*(target-limit)-taker*limit-maker*target) for target, f in targets)
    reward -= (1-allocation)*risk
    return sign, limit, stop, quantity, risk, reward


def improves(original, candidate):
    try:
        sign, od, os, oq, risk, reward = terms(original)
        ns, nd, stop, qty, new_risk, new_reward = terms(candidate)
        return (sign == ns and qty == oq and sign*(nd-od) <= 0 and sign*(stop-os) >= 0
                and new_risk <= risk and new_reward > max(0, reward))
    except (KeyError, TypeError, ValueError, DecimalException):
        return False


def _points(snapshot, frame, width, count, as_of):
    points = snapshot["timeframes"][frame]["ma_path"]["confirmed_points"][-count:]
    if (len(points) != count or not all(p["is_confirmed"] is True for p in points)
            or [p["close_time_ms"] for p in points] !=
            list(range(as_of//width*width-(count-1)*width, as_of//width*width+1, width))):
        raise ValueError("unverified confirmed path")
    return points


def arbitrate(conn, state, ctx, snapshot, children, slot):
    """Return a cancellation reason and optional handoff, never an order."""
    active = state.get("active")
    lease = load(conn, active)
    now = ctx["now"]
    if (slot % 6 or not lease or now >= lease["until"] or ctx["positions"] != []
            or ctx.get("management_quarantine") or ctx.get("entry_goal_untrusted")
            or ctx.get("entry_contract_status") != "REGISTERED"
            or not retention_allowed(state, active, ctx) or ctx.get("new_risk_blocked") is not False
            or not 0 <= now-ctx["account_captured_at"] <= 10
            or not fingerprint(children, lease["anchor"])):
        return None
    anchor = lease["anchor"]
    original = json.loads(conn.execute("SELECT payload FROM llm_scenario_intents WHERE id=?",
                                      (anchor["original_action_id"],)).fetchone()[0])
    try:
        if ({row["id"] for row in ctx["pending_entries"]} !=
                {row["id"] for row in original["entries"]}):
            return None
        sign, entry, stop, qty, _, _ = terms(original)
        at = snapshot["as_of_ms"]
        if at // 300000 != slot:
            return None
        hour, = _points(snapshot, "1h", 3600000, 1, at)
        prior, half = _points(snapshot, "30m", 1800000, 2, at)
        mark = _price(ctx["mark_price"])
        target = min((_price(p["price"]) for p in original["take_profits"]), key=lambda p: sign*p)
        if sign*(mark-stop) <= 0 or (half["close_time_ms"]-1800000 >= anchor["created_at"]*1000
                and sign*(_price(half["high" if sign == 1 else "low"])-target) >= 0):
            return "original_plan_invalidated", None
        if (ctx.get("entry_convergence", {}).get("status") != "ALLOWED"
                or sign*(_price(hour["close"])-_price(hour["ma10"])) <= 0
                or sign*(_price(hour["ma10"])-_price(hour["ma35"])) <= 0
                or sign*(_price(half["close"])-_price(prior["close"])) <= 0):
            return None
        tick = _price(ctx["price_tick"])
        edge = _price(half["high" if sign == 1 else "low"])
        new_entry = (edge/tick).to_integral_value(rounding=ROUND_CEILING if sign == 1 else ROUND_FLOOR)*tick+sign*tick
        new_stop = (min(_price(p["low"]) for p in (prior, half)) if sign == 1 else
                    max(_price(p["high"]) for p in (prior, half)))-sign*tick
        new_target = new_entry+2*(new_entry-new_stop)
        planned = dict(side=original["side"], hard_stop=str(new_stop),
            entries=[dict(price=str(new_entry), trigger_price=str(new_entry), quantity=str(qty))],
            take_profits=[dict(price=str(new_target), fraction=1)])
        deadline = min(anchor["hard_deadline"], (slot+2)*300)
        if (deadline <= (slot+1)*300 or sign*(new_entry-mark) <= 0 or sign*(mark-new_stop) <= 0
                or not improves(original, planned)):
            return None
        return "better_pending_plan", dict(original_action_id=anchor["original_action_id"],
                                           scenario_id=anchor["scenario_id"], expires_at=deadline)
    except (KeyError, TypeError, ValueError, DecimalException):
        return None


def replacement_allowed(conn, handoff, validated, now):
    """Check a newly selected OPEN against the prior settled zero-fill contract."""
    old = conn.execute("SELECT status,payload FROM llm_scenario_intents WHERE id=? AND scenario_id=?",
                       (handoff["original_action_id"], handoff["scenario_id"])).fetchone()
    proof = conn.execute("SELECT evidence FROM llm_scenario_settlements WHERE scenario_id=?",
                         (handoff["scenario_id"],)).fetchone()
    cancel = conn.execute("SELECT status,payload FROM llm_scenario_intents WHERE id=? AND scenario_id=?",
                          (handoff["cancel_action_id"], handoff["scenario_id"])).fetchone()
    if not old or old[0] != "TERMINAL" or not proof or not cancel or cancel[0] != "TERMINAL":
        return False
    proof, original, cancel = json.loads(proof[0]), json.loads(old[1]), json.loads(cancel[1])
    pending_ids = {entry["id"] for entry in original["entries"]}
    return (cancel["action"] == "WAIT" and bool(pending_ids)
            and set(cancel.get("cancel_entry_ids") or []) == pending_ids
            and all(proof.get(k) is True for k in ("flat_confirmed", "orders_terminal", "no_fills_confirmed",
                    "executions_complete", "fees_complete", "funding_complete"))
            and proof.get("execution_ids") == []
            and now < validated["expires_at"] <= handoff["expires_at"]
            and validated["risk"]["total_risk"] <= original["risk"]["total_risk"]
            and improves(original, validated))
