"""Optional, per-position evidence about the first close after a breakout.

Only a committed OPEN and completed WAITs advance the observation. The model
never sees a mark from its own future recheck. No broker or database access.
"""

from core.llm_scenario import immediate_reduce_allowed, target_quantities
from core.scenario_opposed_entry import _confirmed
from live.scenario_fee_projection import verified_taker_rate
from live.scenario_runner_economics import _number

SLOT = 300
HALF = 1800
ERRORS = (KeyError, TypeError, ValueError, IndexError, ArithmeticError, AttributeError)
KEY = "first_break_review"


def start(snapshot, plan, options):
    try:
        (entry,) = plan["entries"]
        sign = {"LONG": 1, "SHORT": -1}[plan["side"]]
        if (
            snapshot["valid"] is not True
            or plan["action"] != "OPEN"
            or plan["revision"] != 1
            or entry.get("trigger_price") is not None
            or plan["partial_stops"]
        ):
            return None
        bars = _confirmed(snapshot, "30m", HALF * 1000, 3)
        edge = bars[-1]["high" if sign > 0 else "low"]
        gaps = [sign * (_number(x["ma10"]) - _number(x["ma35"])) for x in bars]
        if (
            not gaps[0] > gaps[1] > gaps[2]
            or _number(edge) <= 0
            or sign * (_number(entry["price"]) - _number(edge)) <= 0
        ):
            return None
        return dict(
            scenario_id=plan["scenario_id"],
            action_id=plan["action_id"],
            side=plan["side"],
            edge=edge,
            close=bars[-1]["close_time_ms"] // 1000 + HALF,
            slots=options[0],
            cap=options[1],
        )
    except ERRORS:
        return None


def _position(origin, ctx, slot, *, require_crossed_fill=True):
    """Require the untouched OPEN, full original fill and untouched exit quotas."""
    p, thesis = ctx["current_plan"], ctx["entry_thesis"]
    (entry,) = p["entries"]
    (anchor,) = thesis["initial_order_anchors"]
    (lot,) = ctx["positions"]
    contract = ctx["registered_entry_contract"]
    qty, fill = _number(lot["quantity"]), _number(lot["price"])
    sign = {"LONG": 1, "SHORT": -1}[origin["side"]]
    stamp = _number(ctx["account_captured_at"])
    if not (
        immediate_reduce_allowed(ctx)
        and ctx["revision"] == p["revision"] == 1
        and ctx["entry_contract_status"] == "REGISTERED"
        and ctx["entry_contract_observation"]["status"] == "INTACT"
        and p["host_entry_contract_id"]
        == contract["contract_id"]
        == ctx["entry_contract_observation"]["contract_id"]
        and ctx["scenario_id"] == origin["scenario_id"] == p["scenario_id"]
        and p["action"] == "OPEN"
        and p["action_id"] == origin["action_id"]
        and p["side"] == ctx["side"] == thesis["side"] == origin["side"]
        and not p["partial_stops"]
        and entry.get("trigger_price") is None
        and anchor["activation_trigger"] is None
        and entry["id"] == anchor["entry_id"]
        and entry["price"] == anchor["limit_price"]
        and thesis["status"] == "VERIFIED"
        and thesis["additional_entry_fills"] == 0
        and thesis["current_mark"] == ctx["mark_price"]
        and thesis["first_fill_at"] == thesis["latest_entry_fill_at"] <= ctx["account_captured_at"]
        and _number(thesis["observed_at"]) == stamp
        and 0 <= _number(ctx["now"]) - stamp <= 120
        and int(stamp // SLOT) == slot == int(_number(ctx["now"]) // SLOT)
        and 0 < qty == _number(entry["quantity"]) == _number(thesis["initial_filled_quantity"])
        and qty == _number(anchor["confirmed_filled_quantity"])
        and 0 < fill == _number(thesis["initial_fill_average"])
        and (not require_crossed_fill or sign * (fill - _number(origin["edge"])) > 0)
        and p["hard_stop"] == ctx["previous_hard_stop"] == thesis["initial_hard_stop"]
        and not any(
            ctx.get(k)
            for k in (
                "recovery_observing",
                "recovery_hard_blocked",
                "management_quarantine",
                "management_quarantine_block",
                "entry_goal_untrusted",
                "incident_epoch_blocked",
                "new_risk_blocked",
            )
        )
    ):
        return None
    sizes = target_quantities(qty, p["take_profits"], ctx["quantity_step"], full_exit=True)
    expected = {tp["id"]: (_number(tp["price"]), size) for tp, size in zip(p["take_profits"], sizes)}
    if not expected or len(expected) != len(p["take_profits"]) or sum(sizes) != qty:
        return None
    for r in ctx["target_status"]:
        if (
            r["kind"] != "tp"
            or r["status"] != "LIVE"
            or r["intent_id"] != p["action_id"]
            or _number(r["filled_quantity"]) != 0
            or expected.pop(r["logical_target_id"]) != (_number(r["price"]), _number(r["remaining_quantity"]))
        ):
            return None
    if expected:
        return None
    return dict(
        price=lot["price"],
        quantity=lot["quantity"],
        at=thesis["first_fill_at"],
        contract=contract["contract_id"],
        stop=p["hard_stop"],
    )


def _lost(origin, ctx):
    sign = 1 if origin["side"] == "LONG" else -1
    mark = _number(ctx["mark_price"])
    return mark > 0 and all(
        sign * (mark - _number(level)) < 0 for level in (origin["edge"], origin["fill"]["price"])
    )


def _warning(origin, snap, ctx, fresh):
    sign = 1 if origin["side"] == "LONG" else -1
    h0, h = _confirmed(snap, "1h", 2 * HALF * 1000, 2)
    close = _number(_confirmed(snap, "30m", HALF * 1000, 1)[0]["close"])
    if (
        min(
            sign * (_number(h["close"]) - _number(h0["close"])),
            sign * (_number(h["ma10"]) - _number(h["ma35"])),
        )
        <= 0
    ):
        return False
    fee = _number(ctx["fees_paid"])
    if not (
        fee > 0
        and fee == _number(fresh["fees_paid"])
        and all(
            _number(x["funding_paid"]) == 0 and _number(x["recorded_scenario_net"]) == -fee
            for x in (ctx, fresh)
        )
    ):
        return False
    rate = verified_taker_rate(fresh["observed_execution_fee_evidence"], fresh["now"])
    fill = _number(origin["fill"]["price"])
    paid = fee / _number(origin["fill"]["quantity"])
    price = _number(ctx["mark_price"])
    later = _number(fresh["mark_price"])
    return (
        min(sign * (p - fill) for p in (close, price)) > 0 > sign * (later - fill)
        and later > 0
        and all(sign * (p - fill) < paid + p * rate for p in (close, price, later))
    )


def waited(active, snap, ctx, fresh, slot):
    """Return the next checkpoint, or expire on a gap or a consumed observation."""
    try:
        origin = active[KEY]
        if snap["valid"] is not True or snap["as_of_ms"] // (1000 * SLOT) != slot:
            return None
        end = origin["close"] // SLOT
        if slot >= end + origin["slots"]:
            return None
        if not ctx["positions"] and not fresh["positions"] and slot < end and "fill" not in origin:
            return origin
        fill = _position(origin, ctx, slot)
        if (
            not fill
            or fill != _position(origin, fresh, slot)
            or not ctx["now"] <= fresh["now"]
            or not origin["close"] - HALF <= fill["at"] < origin["close"] - SLOT
            or origin.get("last", int(fill["at"] // SLOT)) != slot - 1
            or origin.get("fill", fill) != fill
        ):
            return None
        new = dict(origin, fill=fill, last=slot)
        if slot == end:
            if "last" not in origin or not _warning(new, snap, ctx, fresh):
                return None
            new["warned"] = True
        if slot > end and _lost(origin, ctx) and _lost(origin, fresh):
            return None
        return new
    except ERRORS:
        return None


def present(active, ctx, slot):
    """Called only on the host, before the DRAFT and response schema are built."""
    try:
        if not active or active["scenario_id"] != ctx["scenario_id"]:
            return
        prior = active.get("first_break_reduction")
        if prior:
            result = ctx.get("immediate_reduce_result") or {}
            (lot,) = ctx["positions"]
            if (
                slot == prior["slot"] + 1
                and slot * SLOT // HALF == prior["slot"] * SLOT // HALF
                and active["revision"] == ctx["revision"] == prior["revision"]
                and result.get("intent_id") == prior["intent_id"]
                and result.get("status") == "COMPLETE"
                # A rounded residual must not permit another reduction in the same review window.
                and (result.get("restored_exit_targets_complete") is True
                     or "unallocated_tp_quantity_at_restore" in result)
                and 0 < _number(lot["quantity"]) < _number(prior["before"])
            ):
                ctx["immediate_reduce_available"] = False
            return
        origin = active[KEY]
        if (
            origin.get("warned") is True
            and origin["last"] == slot - 1
            and 0 < slot - origin["close"] // SLOT <= origin["slots"]
            and _position(origin, ctx, slot) == origin["fill"]
            and _lost(origin, ctx)
        ):
            ctx[KEY] = dict(origin)
    except ERRORS:
        return


def remember_reduction(active, ctx, validated, slot):
    # Bind the holdoff to this exact intent in the same commit as the order.
    active["first_break_reduction"] = dict(
        slot=slot,
        intent_id=validated["action_id"],
        revision=validated["revision"],
        before=ctx["positions"][0]["quantity"],
    )


def confirmed(ctx, fresh, validated):
    if KEY not in ctx or validated["action"] != "REDUCE":
        return True
    try:
        origin = ctx[KEY]
        return (
            0 < _number(validated["reduce_fraction"]) <= _number(origin["cap"])
            and ctx["now"] <= fresh["now"]
            and _position(origin, fresh, origin["last"] + 1) == origin["fill"]
            and _lost(origin, fresh)
        )
    except ERRORS:
        return False


def guidance(ctx, phase):
    if KEY not in ctx:
        return ""
    edge = ctx[KEY]["edge"]
    if phase == "candidate":
        return f"\nFor this protected position, the first confirmed 30m close and initial mark were favorable but did not cover estimated round-trip fees. The later mark at that prior review lost the fill price. The current initial mark is back through the fill and the original confirmed 30m breakout level ({edge:g}). These are separate observations, not continuous breaches or a formal contract failure. Compare the stronger 1h thesis with the loss of 30m follow-through. If supported, offer a legal REDUCE alternative to WAIT and state the case for holding the remainder. Preserve ordinary pullbacks. Do not assume a later quote, a future fill or another reduction. Keep mandatory exits and all host restrictions.\n"
    return f"\nThe first confirmed 30m review lost its initial favorable move on its subsequent mark. The present initial mark is back through both the original confirmed breakout level ({edge:g}) and the fill. This is sampled evidence, not a confirmed reversal or formal failure. Distinguish whether the 1h thesis supports the remaining position from whether the full current exposure is still justified. Compare the supplied WAIT and REDUCE paths using these facts and the contrary evidence. Neither action is compelled. Do not assume an unseen quote or later adjustment.\n"
