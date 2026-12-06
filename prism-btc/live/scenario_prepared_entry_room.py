"""Confirmed reaction-room evidence for the price in a prepared entry plan."""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from core.scenario_opposed_entry import _confirmed
from live.scenario_entry_economics import policy
from live.scenario_fee_projection import fee_only_projection


def _price(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount <= 0:
        raise ValueError("invalid_price")
    return amount


def _before_edge(side, entry, edge, tick):
    rounding = ROUND_FLOOR if side == 1 else ROUND_CEILING
    target = (edge/tick).to_integral_value(rounding=rounding)*tick-side*tick
    if side*(target-entry) <= 0:
        return None
    return target


def prepared_reaction_evidence(snapshot, context, layouts):
    """Return bounded illustrations when confirmed continuation has little room."""
    if (snapshot.get("valid") is not True or context.get("scenario_id", True) is not None
            or context.get("positions") != [] or context.get("pending_entries") != []):
        return []
    try:
        hour = _confirmed(snapshot, "1h", 3_600_000, 2)
        half = _confirmed(snapshot, "30m", 1_800_000, 3)
        hourly_gap = [abs(_price(p["ma10"])-_price(p["ma35"])) for p in hour]
        volume = Decimal(str(snapshot["timeframes"]["30m"]["volume_4d_30m"]["latest_closed_over_overall_median"]))
        if not hourly_gap[-1] < hourly_gap[-2] or not volume.is_finite() or not 0 < volume < 1:
            return []
        tick = _price(context["price_tick"])
        changes = [_price(points[-1]["close"])-_price(points[-2]["close"]) for points in (hour, half)]
        if changes[0]*changes[1] <= 0:
            return []
        side = 1 if changes[0] > 0 else -1
        direction, edge = ("LONG", "high") if side == 1 else ("SHORT", "low")
        extremes = [_price(p[edge]) for p in half]
        rows = []
        for plan in layouts:
            if (plan["side"] != direction or plan["entry_kind"] != "CURRENT_LIMIT"
                    or not plan["sizing_examples"]):
                continue
            entry, stop = _price(plan["entry_price"]), _price(plan["hard_stop"])
            nearest = min((p for p in extremes if side*(p-entry) > 0),
                          key=lambda p: side*(p-entry), default=None)
            if nearest is None:
                continue
            first = min((_price(t["price"]) for t in plan["take_profits"]),
                        key=lambda p: side*(p-entry))
            if side*(first-nearest) <= 0 or side*(entry-stop) <= 0:
                continue
            target = _before_edge(side, entry, nearest, tick)
            if target is None:
                continue
            amounts = [fee_only_projection(side=direction, entry_price=float(entry),
                exit_price=float(value), quantity=1, evidence=context.get("observed_execution_fee_evidence"),
                now=context["now"], new_entry=True, entry_fee_reference=context.get("entry_fee_reference"))
                for value in (target, stop)]
            if any(p.get("status") != "AVAILABLE" for p in amounts):
                continue
            profit, loss = [Decimal(str(p["estimated_net_before_unmodelled_costs"])) for p in amounts]
            minimum = Decimal(str(policy()["minimum_ratio"]))
            if loss < 0 and profit/(-loss) < minimum:
                rows.append(dict(layout_id=plan["id"], side=direction, nearest_confirmed_extreme=float(nearest),
                    first_listed_target=float(first), near_target=float(target),
                    near_payoff_ratio=round(float(profit/(-loss)), 6),
                    cost_basis=amounts[0]["basis"]))
        return rows
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return []
