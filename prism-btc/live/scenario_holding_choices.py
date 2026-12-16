"""Optional DRAFT comparisons. Conditional price paths carry no order authority."""
from decimal import Decimal, ROUND_CEILING
import math

from core.llm_scenario import _reduce_plan, immediate_reduce_allowed, ScenarioValidationError, target_quantities
from core.scenario_opposed_entry import _confirmed
from live.scenario_fee_projection import verified_taker_rate
from live.scenario_runner_economics import _cost_positive_stop, _number


def _positive(value):
    n = _number(value)
    if n <= 0:
        raise ValueError("invalid_holding_amount")
    return n


def _targets(context, sign, mark, quantity, step):
    seen, targets = set(), []
    totals = {"tp": Decimal(0), "partial_sl": Decimal(0)}
    for row in context["target_status"]:
        if row["status"] == "TERMINAL":
            continue
        key = row["intent_id"], row["target_id"]
        if (row["status"] != "LIVE" or key in seen
                or not all(isinstance(x, str) and x for x in key)):
            raise ValueError("unverified_live_target")
        seen.add(key)
        price = _positive(row["price"])
        qty = _positive(row["remaining_quantity"])
        kind = row["kind"]
        totals[kind] += qty
        if totals[kind] > quantity or qty % step:
            raise ValueError("inconsistent_live_quantity")
        if kind == "tp":
            if sign * (price - mark) <= 0:
                raise ValueError("crossed_target")
            targets.append((price, qty))
        elif sign * (price - mark) >= 0:
            raise ValueError("crossed_partial_stop")
    return sorted(targets, key=lambda t: sign * t[0])


def _failed_boundary(origin, snapshot, context, sign, avg, qty, step, mark, stop):
    """Only an untouched, fully filled initial order can supply a boundary."""
    initial, opened = origin["snapshot"], origin["context"]
    plan, thesis = context["current_plan"], context["entry_thesis"]
    if (not immediate_reduce_allowed(context)
            or initial["valid"] is not True or snapshot["valid"] is not True
            or type(initial["as_of_ms"]) is not int or type(snapshot["as_of_ms"]) is not int
            or initial["as_of_ms"] <= 0 or origin.get("outcome") is not None
            or any(c.get("recovery") or c.get("recovery_observing")
                   or c.get("recovery_hard_blocked") is not False for c in (opened, context))
            or opened["scenario_id"] is not None or opened["positions"] != [] or opened["pending_entries"] != []
            or plan["action"] != "OPEN" or plan["scenario_id"] != context["scenario_id"]
            or plan["side"] != context["side"] or not plan["input_id"]
            or plan["input_id"] != opened["input_id"] or plan["partial_stops"]
            or _positive(plan["hard_stop"]) != stop or thesis["status"] != "VERIFIED"
            or thesis["side"] != context["side"] or thesis["additional_entry_fills"] != 0
            or _positive(thesis["initial_fill_average"]) != avg
            or _positive(thesis["initial_filled_quantity"]) != qty
            or _positive(thesis["initial_hard_stop"]) != stop
            or _positive(thesis["current_mark"]) != mark or sign*(mark-avg) >= 0):
        return None
    entry, = plan["entries"]
    anchor, = thesis["initial_order_anchors"]
    price = _positive(entry["price"])
    if (entry.get("trigger_price") is not None or anchor["activation_trigger"] is not None
            or entry["id"] != anchor["entry_id"] or _positive(anchor["limit_price"]) != price
            or _positive(entry["quantity"]) != qty or _positive(anchor["confirmed_filled_quantity"]) != qty):
        return None
    first, last, observed = (_positive(thesis[k]) for k in
                             ("first_fill_at", "latest_entry_fill_at", "observed_at"))
    if (not initial["as_of_ms"] <= first*1000 <= last*1000 <= observed*1000
            or abs(observed-_positive(context["account_captured_at"])) > Decimal(".001")
            or not 0 <= _positive(context["now"])*1000-snapshot["as_of_ms"] <= 120000):
        return None

    tps = plan["take_profits"]
    sizes = target_quantities(qty, tps, step, full_exit=True)
    expected = {t["id"]: (_positive(t["price"]), size) for t, size in zip(tps, sizes)}
    if (not expected or len(expected) != len(tps) or not plan["action_id"]
            or any(sign*(px-price) <= 0 or size <= 0 for px, size in expected.values())):
        return None
    nearest = min((price for price, _ in expected.values()), key=lambda x: sign*x)
    for t in context["target_status"]:
        if (t["status"] != "LIVE" or t["kind"] != "tp" or t["intent_id"] != plan["action_id"]
                or _number(t["filled_quantity"]) != 0
                or expected.pop(t["logical_target_id"]) != (_positive(t["price"]), _positive(t["remaining_quantity"]))):
            return None
    if expected:
        return None

    def candles(s, name, width):
        pair = _confirmed(s, name, width, 2)
        for bar in pair:
            if not _positive(bar["low"]) <= _positive(bar["close"]) <= _positive(bar["high"]):
                raise ValueError("invalid_confirmed_range")
        return pair

    edges = [_positive(b["high" if sign == 1 else "low"])
             for b in candles(initial, "1h", 3600000)]
    candles(initial, "30m", 1800000)
    boundary = min((x for x in edges if sign*(nearest-x) > 0 and sign*(x-price) > 0),
                   key=lambda x: sign*x, default=None)
    if boundary is None:
        return None
    previous_hour, hour = candles(snapshot, "1h", 3600000)
    previous_half, bar = candles(snapshot, "30m", 1800000)
    if (sign*(_positive(hour["close"])-_positive(previous_hour["close"])) >= 0
            or sign*(_positive(bar["close"])-_positive(previous_half["close"])) >= 0):
        return None
    # A wick in the entry candle may have occurred before the fill.
    if (bar["close_time_ms"]-1800000 < last*1000 or sign*(_positive(bar["close"])-boundary) >= 0
            or sign*(_positive(bar["high" if sign == 1 else "low"])-boundary) < 0):
        return None
    return float(boundary), bar["close_time_ms"]


def holding_choices(context, *, first_defense_origin=None, snapshot=None) -> dict | None:
    try:
        fraction = context.get("holding_comparison_fraction")
        if (type(fraction) not in (float, int) or not 0 < fraction < 1
                or not context.get("scenario_id") or context.get("pending_entries") != []
                or context.get("accounting_status") != "confirmed"
                or context.get("unknown_intents") is not False or context.get("legacy_fenced") is not False
                or context.get("protection_ok") is not True or context.get("management_quarantine")
                or context.get("management_quarantine_block") or context.get("entry_goal_untrusted")
                or any((context.get(k) or {}).get("status") == "FAILED"
                       for k in ("entry_contract_observation", "previous_thesis_assessment"))
                or not isinstance(context.get("target_status"), list)):
            return None
        now = _positive(context["now"])
        if not 0 <= now - _positive(context["account_captured_at"]) <= 120:
            return None
        side = context["side"]
        sign = {"LONG": 1, "SHORT": -1}[side]
        if (context.get("current_plan") or {}).get("side", side) != side:
            return None
        positions = context["positions"]
        if not isinstance(positions, list) or not positions:
            return None
        # Partial exits leave pro-rata lots. Only the total must align to the lot step.
        qty = sum((_positive(lot["quantity"]) for lot in positions), Decimal(0))
        notional = sum((_positive(lot["price"]) * _positive(lot["quantity"]) for lot in positions), Decimal(0))
        avg = notional / qty
        step = _positive(context["quantity_step"])
        stop, mark = (_positive(context[k]) for k in ("previous_hard_stop", "mark_price"))
        if qty % step or sign * (mark - stop) <= 0:
            return None
        booked = _number(context["recorded_scenario_net"])
        fee = verified_taker_rate(context["observed_execution_fee_evidence"], now)
        targets = _targets(context, sign, mark, qty, step)

        def leg(price, size):
            return size * (sign * (price - avg) - fee * price)

        wait = dict(at_stop=float(booked + leg(stop, qty)))
        adjust: dict = dict(status="NO_LIVE_TP")
        if targets:
            nearest = targets[0][0]
            first = sum(size for px, size in targets if px == nearest)
            residual = qty - sum(size for _, size in targets)
            subtotal = booked + leg(nearest, first)
            wait.update(first_price=float(nearest), first_qty=float(first),
                        after_first_realized=float(subtotal),
                        first_then_stop=float(subtotal + leg(stop, qty - first)),
                        all_tps_then_stop=float(booked + sum(leg(p, q) for p, q in targets)
                                                + leg(stop, residual)),
                        unassigned_qty=float(residual))
            at_first = leg(nearest, qty)
            adjust = dict(status="BOOKED_NONNEGATIVE" if booked >= 0 else "SHORTFALL",
                          all_at_first=float(booked + at_first))
            if booked < 0 and booked + at_first >= 0:
                need = (-booked / leg(nearest, step)).to_integral_value(rounding=ROUND_CEILING) * step
                adjust.update(status="COVERABLE_AT_FIRST_PRICE", required_qty=float(need),
                              residual_qty=float(qty - need), current_allocation_covers=first >= need)

        boundary = _cost_positive_stop(net=booked, quantity=qty, entry_value=notional,
            sign=sign, cost_rate=fee, tick=_positive(context["price_tick"]), mark=mark, stop=stop)
        if boundary["status"] != "available":
            return None
        adjust["full_exit_positive_tick"] = boundary["minimum_positive_stop_price"]
        try:
            plan = _reduce_plan(fraction, context)
        except ScenarioValidationError:
            reduce: dict = dict(status="UNAVAILABLE")
        else:
            cut = _positive(plan["requested_quantity"])
            left = _positive(plan["target_remainder"])
            if cut + left != qty:
                return None
            subtotal = booked + leg(mark, cut)
            reduce = dict(status="ILLUSTRATION", fraction=fraction, cut_qty=float(cut),
                          residual_qty=float(left), at_stop=float(subtotal + leg(stop, left)),
                          at_entry_recovery=float(subtotal + leg(avg, left)))
        exit_now = float(booked + leg(mark, qty))
        result: dict[str, dict] = dict(WAIT=wait, REDUCE=reduce, ADJUST=adjust, EXIT=dict(at_mark=exit_now))
        if any(isinstance(n, float) and not math.isfinite(n) for row in result.values() for n in row.values()):
            return None
        view = dict(paths=result, execution_authorized=False,
            meaning="If distinct responses fit the thesis, compare them within the allowed candidate slots. "
                    "Keep REDUCE and target changes separate. "
                    "USDT totals include booked net once and historical taker fees on future exits. "
                    "BTC quantities. Mark proxies immediate execution. Full stop assumes no interim fills. "
                    "ADJUST shows arithmetic recovery thresholds only, without testing feasibility or changing the goal. "
                    "Future funding, slippage and fill probabilities unknown. No preference or required candidate.")
        if first_defense_origin is None or reduce["status"] != "ILLUSTRATION" or not targets:
            return view
        # This optional research annotation must never displace the original comparison.
        try:
            failed = _failed_boundary(first_defense_origin, snapshot, context, sign, avg, qty, step, mark, stop)
            if failed is None:
                return view
            # Same per-order rounding as immediate reduction, assuming no racing fills.
            minimum = _positive(context["minimum_quantity"])
            restored = [(px, (size*left/qty//step)*step) for px, size in targets]
            first_px = targets[0][0]
            first_size = sum(size for px, size in restored if px == first_px and size >= minimum)
            if not 0 < first_size <= left:
                return view
            recovery = _cost_positive_stop(net=subtotal, quantity=left, entry_value=avg*left,
                sign=sign, cost_rate=fee, tick=_positive(context["price_tick"]), mark=mark, stop=stop)
            if recovery["status"] != "available":
                return view
            path = float(subtotal + leg(first_px, first_size) + leg(stop, left-first_size))
            if not math.isfinite(path):
                return view
            view["first_defense"] = dict(boundary_price=failed[0], close_time_ms=failed[1],
                restored_first_qty=float(first_size), first_then_stop=path,
                all_remaining_positive_tick=recovery["minimum_positive_stop_price"],
                meaning="Confirmed hourly level touched and rejected on a closed 30m bar. "
                        "Consider REDUCE and EXIT if justified. Other actions remain available. "
                        "Illustrative reduction only, then first restored TP and stop on the rest, "
                        "assuming no competing fills. Positive tick assumes all residual lots exit together. "
                        "No execution authority or guarantee of reversal.")
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
            pass
        return view
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return None
