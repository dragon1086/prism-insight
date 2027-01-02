"""One advisory comparison after a provisional break. Never a thesis failure."""
import json
import sqlite3

from core.llm_scenario import _reduce_plan
from core.scenario_opposed_entry import _confirmed
from live.scenario_first_break import ERRORS, HALF, SLOT, _lost, _position
from live.scenario_runner_economics import _number

KEY = "extension_review"


def _sample(snapshot, slot, sign):
    frame = snapshot["timeframes"]["30m"]
    bar = frame["forming"]
    stamp = snapshot["as_of_ms"]
    confirmed, = _confirmed(snapshot, "30m", HALF * 1000, 1)
    field = "high" if sign > 0 else "low"
    if not (snapshot["valid"] is True and bar["is_confirmed"] is False
            and bar["open_time_ms"] == confirmed["close_time_ms"]
            and slot * SLOT * 1000 <= bar["observed_at_ms"] <= stamp < (slot + 1) * SLOT * 1000):
        raise ValueError("invalid_extension_clock")
    last = bar["ohlcv"]
    if not 0 < _number(last["low"]) <= _number(last["close"]) <= _number(last["high"]):
        raise ValueError("invalid_extension_range")
    return bar, _number(confirmed[field]), _number(last["close"]), _number(last[field])


def evidence(initial, opened, snapshot, ctx, slot, fraction):
    """Use only the opening observation and the immediately following review."""
    try:
        plan = ctx["current_plan"]
        sign = {"LONG": 1, "SHORT": -1}[plan["side"]]
        old, edge, last, extreme = _sample(initial, slot-1, sign)
        new, level, price, latest = _sample(snapshot, slot, sign)
        if not (opened["scenario_id"] is None and opened["positions"] == []
                and opened["pending_entries"] == [] and opened["input_id"] == plan["input_id"]
                and old["open_time_ms"] == new["open_time_ms"] and edge == level > 0
                and _number(opened["account_captured_at"]) // SLOT == slot-1
                and _number(opened["mark_price"]) > 0
                and sign * (last-edge) > 0 >= sign * (_number(opened["mark_price"])-edge)
                and latest == extreme and sign * (price-edge) < 0):
            return None
        fact = dict(scenario_id=plan["scenario_id"], action_id=plan["action_id"],
                    side=plan["side"], edge=float(edge), slot=slot, cap=fraction)
        fill = _position(fact, ctx, slot, require_crossed_fill=False)
        if not fill or not initial["as_of_ms"] <= fill["at"]*1000 < new["observed_at_ms"]:
            return None
        fact["fill"] = fill
        if not _lost(fact, ctx):
            return None
        _reduce_plan(fraction, ctx)
        return fact
    except ERRORS:
        return None


def present(conn, snapshot, ctx, slot, fraction):
    if not ctx.get("positions") or ctx.get("revision") != 1 or "first_break_review" in ctx:
        return
    try:
        from observability.review_storage import review_text
        row = conn.execute("SELECT snapshot,context FROM llm_scenario_decisions WHERE slot=?",
                           (slot-1,)).fetchone()
        if not row:
            return
        fact = evidence(json.loads(review_text(row[0])), json.loads(row[1]), snapshot, ctx, slot, fraction)
        if fact:
            ctx[KEY] = fact
            ctx["holding_comparison_fraction"] = fraction
    except ERRORS + (sqlite3.Error,):
        return


def confirmed(ctx, fresh, plan):
    if KEY not in ctx or plan["action"] != "REDUCE":
        return True
    try:
        fact = ctx[KEY]
        return (0 < _number(plan["reduce_fraction"]) <= _number(fact["cap"])
                and ctx["now"] <= fresh["now"]
                and _position(fact, fresh, fact["slot"], require_crossed_fill=False) == fact["fill"]
                and _lost(fact, fresh))
    except ERRORS:
        return False


def guidance(fact):
    return (
        f"\nAt entry, forming Last crossed the previous confirmed 30m boundary ({fact['edge']:g}) "
        "but sampled Mark did not. The forming extreme has not extended. Last and Mark are back "
        "inside, and Mark is adverse to the fill. This is provisional evidence, not a confirmed "
        "reversal or FAILED thesis. Separate 1h direction from the case for keeping full exposure. "
        f"Compare protected WAIT with an offered REDUCE up to fraction {fact['cap']:g}, considering "
        "costs and ordinary pullbacks. Neither is mandatory. Keep native protection and mandatory EXIT.\n"
    )
