"""Offline comparison of a protected WAIT and a tighter, closed-bar stop.

The caller supplies the original OPEN/WAIT tapes and archived recheck contexts.
No broker access, execution authority, or subsequent market data is involved.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR
import json
import sys

from core.llm_scenario import target_quantities
from core.scenario_convergence import entry_convergence
from core.scenario_opposed_entry import _confirmed
from engine.scenario_snapshot import TIMEFRAME_MS
from live.scenario_demo_policy import CALCULATED_REVIEW_MODE, PREPARED_REACTION_ROOM_ENABLED
from live.scenario_entry_contract import valid_record
from live.scenario_entry_goal import digest
from live.scenario_fee_projection import verified_taker_rate
from live.scenario_review_guard import guard_review
from live.scenario_runner_economics import _number

HOUR = TIMEFRAME_MS["1h"]
HALF = TIMEFRAME_MS["30m"]
SLOT = 300_000


def _validated(tape, fresh):
    inputs = tape["inputs"]
    return guard_review(
        inputs["snapshot"],
        inputs["context"],
        inputs["contract"],
        tape,
        fresh,
        bindings=inputs["bindings"],
        research_mode=CALCULATED_REVIEW_MODE,
        prepared_reaction_room_enabled=PREPARED_REACTION_ROOM_ENABLED,
    )["validated"]


def _bound_plan(ctx, plan):
    record = ctx["registered_entry_contract"]
    current = ctx["current_plan"]
    if not valid_record(record, plan["scenario_id"]) or record["version"] != 2:
        return False
    if (
        current.get("host_entry_contract_id") != record["contract_id"]
        or digest({k: v for k, v in current.items() if k != "host_entry_contract_id"})
        != record["origin"]["plan_sha256"]
    ):
        return False
    return all(record["origin"][k] == plan[k] for k in ("scenario_id", "action_id", "input_id")) and all(
        current[k] == plan[k]
        for k in ("action", "side", "entries", "take_profits", "partial_stops", "hard_stop", "revision")
    )


def _intact(ctx, plan, hour):
    (pos,) = ctx["positions"]
    thesis = ctx["entry_thesis"]
    observation = ctx["entry_contract_observation"]
    record = ctx["registered_entry_contract"]
    first, last = (_number(thesis[k]) for k in ("first_fill_at", "latest_entry_fill_at"))
    captured, now = (_number(ctx[k]) for k in ("account_captured_at", "now"))
    return (
        ctx["scenario_id"] == plan["scenario_id"]
        and ctx["revision"] == plan["revision"] == 1
        and ctx["accounting_status"] == "confirmed"
        and ctx["pending_entries"] == []
        and ctx["unknown_intents"] is False
        and ctx["legacy_fenced"] is False
        and ctx["protection_ok"] is True
        and not ctx.get("entry_goal_untrusted")
        and not ctx.get("management_quarantine")
        and not ctx.get("management_quarantine_block")
        and ctx["entry_contract_status"] == "REGISTERED"
        and observation["status"] == "INTACT"
        and observation["contract_id"] == record["contract_id"]
        and observation["slot"] * SLOT == hour
        and observation["captured_at"] == ctx["account_captured_at"]
        and (ctx.get("previous_thesis_assessment") or {}).get("status") != "FAILED"
        and ctx["previous_hard_stop"] == thesis["initial_hard_stop"] == plan["hard_stop"]
        and thesis["side"] == ctx["side"] == plan["side"]
        and thesis["status"] == "VERIFIED"
        and thesis["additional_entry_fills"] == 0
        and thesis["observed_at"] == ctx["account_captured_at"]
        and thesis["current_mark"] == ctx["mark_price"]
        and pos["price"] == thesis["initial_fill_average"]
        and pos["quantity"] == thesis["initial_filled_quantity"] == plan["entries"][0]["quantity"]
        and _number(record["origin"]["registered_at"]) <= first <= last < hour / 1000
        and hour - SLOT <= _number(record["origin"]["registered_at"]) * 1000 <= first * 1000
        and hour <= captured * 1000 <= now * 1000 < hour + SLOT
    )


def _untouched_targets(ctx, plan):
    rows = ctx["target_status"]
    if (
        not rows
        or len({r["target_id"] for r in rows}) != len(rows)
        or any(
            r["kind"] != "tp"
            or r["status"] != "LIVE"
            or r["intent_id"] != plan["action_id"]
            or _number(r["filled_quantity"]) != 0
            for r in rows
        )
    ):
        return False
    targets = plan["take_profits"]
    sizes = target_quantities(
        _number(ctx["positions"][0]["quantity"]), targets, _number(ctx["quantity_step"]), full_exit=True
    )
    expected = sorted((_number(t["price"]), q) for t, q in zip(targets, sizes, strict=True) if q)
    return expected == sorted((_number(r["price"]), _number(r["remaining_quantity"])) for r in rows)


def _candidate(entry, initial, entry_fresh, opening, snapshot, ctx, fresh, wait):
    if (
        opening["action"] != "OPEN"
        or wait["action"] != "WAIT"
        or wait.get("pending_renewal")
        or wait.get("cancel_entry_ids")
        or wait["scenario_id"] != opening["scenario_id"]
        or initial["positions"]
        or initial["pending_entries"]
        or initial["scenario_id"] is not None
        or opening["partial_stops"]
        or not _bound_plan(ctx, opening)
    ):
        return None
    (order,) = opening["entries"]
    registered = ctx["registered_entry_contract"]["origin"]["registered_at"]
    if not (
        entry["as_of_ms"] <= initial["now"] * 1000 <= entry_fresh["now"] * 1000 <= registered * 1000
        and snapshot["as_of_ms"] <= ctx["now"] * 1000 <= fresh["now"] * 1000
    ):
        return None
    goal = ctx["registered_entry_contract"]["resolved_goal"]
    if (
        goal["snapshot_sha256"] != digest(entry)
        or goal["decision_slot"] != entry["as_of_ms"] // SLOT
        or goal["snapshot_as_of_ms"] != entry["as_of_ms"]
        or entry["valid"] is not True
        or snapshot["valid"] is not True
    ):
        return None
    hour = snapshot["as_of_ms"] // HOUR * HOUR
    if (
        ctx["account_version"] != fresh["account_version"]
        or ctx["registered_entry_contract"] != fresh["registered_entry_contract"]
        or ctx["target_status"] != fresh["target_status"]
        or ctx["positions"] != fresh["positions"]
        or ctx["account_captured_at"] > fresh["account_captured_at"]
        or ctx["recorded_scenario_net"] != fresh["recorded_scenario_net"]
        or order.get("trigger_price") is not None
        or entry["as_of_ms"] // SLOT * SLOT != hour - SLOT
        or snapshot["as_of_ms"] >= hour + SLOT
        or not 0 <= fresh["now"] - fresh["account_captured_at"] <= 10
        or not ctx["now"] <= fresh["now"] < wait["expires_at"]
        or initial.get("entry_convergence") != entry_convergence(entry)
        or initial["entry_convergence"]["status"] != "ALLOWED"
        or not all(_intact(v, opening, hour) for v in (ctx, fresh))
        or not _untouched_targets(ctx, opening)
    ):
        return None
    d = {"LONG": 1, "SHORT": -1}[opening["side"]]
    edge = "high" if d == 1 else "low"
    h, m = (_confirmed(entry, f, w, 2) for f, w in [("1h", HOUR), ("30m", HALF)])
    a, b = (_confirmed(snapshot, f, w, 2) for f, w in [("1h", HOUR), ("30m", HALF)])
    if any(
        x[k] != y[k]
        for x, y in [(h[-1], a[0]), (m[-1], b[0])]
        for k in ("low", "high", "close", "close_time_ms")
    ):
        return None
    forming = entry["timeframes"]["30m"]["forming"]
    extreme = _number(forming["ohlcv"][edge])
    level, limit = _number(a[0][edge]), _number(order["price"])
    entry_rate = verified_taker_rate(initial["observed_execution_fee_evidence"], initial["now"])
    if (
        forming["observation_kind"] != "observed"
        or forming["is_confirmed"] is not False
        or forming["open_time_ms"] != hour - HALF
        or not hour - SLOT <= forming["observed_at_ms"] <= entry["as_of_ms"]
        or d * (h[-1]["close"] - h[0]["close"]) >= 0
        or d * (m[-1]["close"] - m[0]["close"]) <= 0
        or d * (limit - level) <= 0
        or not 0 <= d * (extreme - limit) <= entry_rate * (limit + extreme)
        or _number(b[-1][edge]) != extreme
    ):
        return None

    close = _number(a[-1]["close"])
    origin = _number(b[0]["close"])
    if (
        close != _number(b[-1]["close"])
        or d * (close - origin) <= 0
        or d * (a[-1]["ma10"] - a[-1]["ma35"]) <= 0
        or abs(b[-1]["ma10"] - b[-1]["ma35"]) >= abs(b[0]["ma10"] - b[0]["ma35"])
    ):
        return None
    old = _number(opening["hard_stop"])
    tick = _number(ctx["price_tick"])
    average = _number(ctx["positions"][0]["price"])
    qty = _number(ctx["positions"][0]["quantity"])
    if min(tick, average, qty, old, origin, close) <= 0 or old % tick:
        return None
    rounding = ROUND_FLOOR if d == 1 else ROUND_CEILING
    stop = ((origin / tick).to_integral_value(rounding=rounding) - d) * tick
    if stop <= 0 or d * (stop - old) <= 0 or d * (average - stop) <= 0:
        return None
    for v in (ctx, fresh):
        fee = verified_taker_rate(v["observed_execution_fee_evidence"], v["now"])
        mark = _number(v["mark_price"])
        if (
            not _number(a[0]["low"]) < mark < _number(a[0]["high"])
            or not 0 < d * (close - level) <= close * fee
            or d * (mark - stop) <= 0
            or _number(v["recorded_scenario_net"]) + qty * (d * (mark - average) - mark * fee) >= 0
        ):
            return None
    return dict(
        old_stop=float(old),
        proposed_stop=float(stop),
        quantity=float(qty),
        confirmed_at_ms=hour,
        side=opening["side"],
        execution_authorized=False,
        orders_submitted=0,
    )


def compare(entry_tape, entry_fresh, holding_tape, holding_fresh):
    """Require both original decisions to replay. Missing optional evidence gives no candidate."""
    opening = _validated(entry_tape, entry_fresh)
    wait = _validated(holding_tape, holding_fresh)
    x, y = entry_tape["inputs"], holding_tape["inputs"]
    try:
        return _candidate(
            x["snapshot"],
            x["context"],
            entry_fresh,
            opening,
            y["snapshot"],
            y["context"],
            holding_fresh,
            wait,
        )
    except (AttributeError, KeyError, IndexError, ValueError, TypeError, ArithmeticError):
        return None


if __name__ == "__main__":
    print(json.dumps(compare(**json.load(sys.stdin)), sort_keys=True, allow_nan=False))
