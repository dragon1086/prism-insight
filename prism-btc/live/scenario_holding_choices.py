"""Optional DRAFT comparisons. Conditional price paths carry no order authority."""
from decimal import Decimal, ROUND_CEILING
import math

from core.llm_scenario import _reduce_plan, ScenarioValidationError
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


def holding_choices(context) -> dict | None:
    """Value the same remaining position under alternative actions, without making proposals."""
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
        adjust = dict(status="NO_LIVE_TP")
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
            reduce = dict(status="UNAVAILABLE")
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
        result = dict(WAIT=wait, REDUCE=reduce, ADJUST=adjust, EXIT=dict(at_mark=exit_now))
        if any(isinstance(n, float) and not math.isfinite(n) for row in result.values() for n in row.values()):
            return None
        return dict(paths=result, execution_authorized=False,
            meaning="If distinct responses fit the thesis, compare them within the allowed candidate slots. "
                    "Keep REDUCE and target changes separate. "
                    "USDT totals include booked net once and historical taker fees on future exits. "
                    "BTC quantities. Mark proxies immediate execution. Full stop assumes no interim fills. "
                    "ADJUST shows arithmetic recovery thresholds only, without testing feasibility or changing the goal. "
                    "Future funding, slippage and fill probabilities unknown. No preference or required candidate.")
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return None
