"""Confirmed recovery of a reduced position. Shared by demo and offline review."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from core.scenario_opposed_entry import _confirmed
from live.scenario_fee_projection import verified_taker_rate

HALF_HOUR = 1_800_000


def _number(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("missing number")
    n = Decimal(str(value))
    if not n.is_finite():
        raise ValueError("invalid number")
    return n


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _position(context, now, max_age):
    _check(
        context["accounting_status"] == "confirmed"
        and context["protection_ok"] is True
        and context["pending_entries"] == []
        and context["unknown_intents"] is False
        and context["legacy_fenced"] is False
        and context["entry_contract_status"] == "REGISTERED"
        and context["entry_contract_observation"]["status"] == "INTACT"
        and not any(
            context.get(k)
            for k in (
                "management_quarantine",
                "management_quarantine_block",
                "recovery_observing",
                "incident_epoch_blocked",
                "recovery_hard_blocked",
            )
        ),
        "ineligible_account",
    )
    (pos,) = context["positions"]
    _check(0 <= now - _number(context["account_captured_at"]) <= max_age, "stale_account")
    price, qty = _number(pos["price"]), _number(pos["quantity"])
    stop, tick = _number(context["previous_hard_stop"]), _number(context["price_tick"])
    _check(min(price, qty, stop, tick) > 0, "invalid_position")
    return price, qty, stop, tick, _number(context["recorded_scenario_net"])


def _remainder(events, side, price, quantity, asof):
    # Later executions and final order status cannot establish an earlier decision.
    known = [e for e in events if e[0] <= asof]
    _check(len(known) >= 2 and known[0][1] == "entry", "entry_missing")
    _, _, direction, initial, average = known[0]
    _check(direction == side and price == average and initial > quantity, "entry_mismatch")
    _check(
        all(kind == "reduce" and d == -side and q > 0 and px > 0 for _, kind, d, q, px in known[1:]),
        "other_fill",
    )
    _check(initial - sum(e[3] for e in known[1:]) == quantity, "quantity_mismatch")
    return known[-1][0], side * (known[1][4] - price) < 0


def evaluate_wait(snapshot, context, proposal, recheck, observed_at, fills, *, slippage_bps):
    """Evaluate a single confirmed WAIT, without submitting an order."""
    checked = _number(observed_at)
    _check(
        proposal["action"] == "WAIT"
        and proposal["cancel_entry_ids"] == []
        and not proposal.get("pending_renewal")
        and proposal["thesis_assessment"]["status"] in ("INTACT", "WEAKENING")
        and _number(proposal["expires_at"]) > checked,
        "not_wait",
    )
    _check(
        context["scenario_id"] == proposal["scenario_id"]
        and context["input_id"] == proposal["input_id"]
        and context["revision"] == proposal["revision"] - 1,
        "identity",
    )
    return evaluate_residual(snapshot, context, recheck, observed_at, fills, slippage_bps=slippage_bps)


def evaluate_residual(snapshot, context, recheck, observed_at, fills, *, slippage_bps):
    """Compute a protective level from verified evidence. Grants no execution permission."""
    now, checked = _number(context["now"]), _number(observed_at)
    fresh, active = recheck["context"], recheck["active"]
    stamp = snapshot["as_of_ms"]
    _check(
        snapshot["valid"] is True
        and type(stamp) is int
        and _number(stamp) <= now * 1000 <= checked * 1000 <= stamp + 120000,
        "clock",
    )
    _check(
        context["scenario_id"]
        and context["input_id"]
        and context["account_version"]
        and type(context["revision"]) is int
        and context["revision"] > 0
        and context["scenario_id"] == fresh["scenario_id"] == active["scenario_id"]
        and context["input_id"] == recheck["input_id"]
        and context["revision"] == fresh["revision"] == active["revision"]
        and context["account_version"] == fresh["account_version"] == recheck["input_account_version"]
        and recheck["input_state_version"] == recheck["current_state_version"]
        and context["side"] == fresh["side"] == active["side"],
        "identity",
    )
    _check(
        recheck["breaker"]["blocked"] is False
        and not active.get("pre_target_protection")
        and recheck["recovery_observing_requested"] is False,
        "blocked",
    )
    side = {"LONG": 1, "SHORT": -1}[context["side"]]
    position = _position(context, now, 120)
    price, qty, existing, tick, booked = position
    _check(
        position == _position(fresh, checked, 10)
        and existing == _number(active["hard_stop"])
        and existing == _number(active.get("desired_hard_stop", existing)),
        "position_changed",
    )
    last, adverse = _remainder(fills, side, price, qty, stamp)
    _check(
        0 < last <= _number(context["account_captured_at"]) * 1000
        and not any(stamp < e[0] <= checked * 1000 for e in fills),
        "fill_race",
    )
    hour = _confirmed(snapshot, "1h", HALF_HOUR * 2, 2)[-1]
    previous, bar = _confirmed(snapshot, "30m", HALF_HOUR, 2)
    for point in (hour, previous, bar):
        _check(0 < _number(point["low"]) <= _number(point["close"]) <= _number(point["high"]), "bar")
    close_ms = bar["close_time_ms"]
    _check(checked * 1000 < close_ms + HALF_HOUR, "expired_bar")
    if hour["close_time_ms"] == close_ms:
        _check(hour["close"] == bar["close"], "inconsistent_close")
    if not adverse or booked >= 0 or close_ms <= last:
        return None
    rate = max(
        verified_taker_rate(c["observed_execution_fee_evidence"], float(at))
        for c, at in ((context, now), (fresh, checked))
    )
    slip = _number(slippage_bps) / 10000
    _check(0 <= slip < 1, "slippage")
    # Only cover an exit of this remainder. Booked losses stay booked.
    raw = price / ((1 - side * slip) * (1 - side * rate))
    rounding = ROUND_CEILING if side == 1 else ROUND_FLOOR
    boundary = ((raw / tick).to_integral_value(rounding=rounding) + side) * tick
    marks = [_number(c["mark_price"]) for c in (context, fresh)]
    _check(min(boundary, *marks) > 0, "price")
    if any(side * (p - boundary) <= 0 for p in (*marks, _number(bar["close"]))):
        return None
    edge = _number(bar["low" if side == 1 else "high"]) - side * tick
    guard = min(edge, boundary) if side == 1 else max(edge, boundary)
    if guard <= 0 or side * (guard - existing) <= 0:
        return None
    return dict(
        close_ms=close_ms,
        price=str(guard),
        side=side,
        size=str(qty),
        last_reduction_ms=last,
        previous_stop=str(existing),
        reversal=previous["close_time_ms"] > last
        and guard == boundary
        and side * (_number(bar["close"]) - _number(previous["close"])) < 0,
    )


def execution_rows(rows, end):
    result, seen = [], set()
    for kind, order_id, executions in rows:
        for f in executions:
            ts = int(f["execTime"])
            if ts > end:
                continue
            _check(
                order_id
                and f["orderId"] == order_id
                and f["symbol"] == "BTCUSDT"
                and f["execType"] == "Trade"
                and f["execId"]
                and f["execId"] not in seen,
                "fill_identity",
            )
            seen.add(f["execId"])
            result.append(
                (ts, kind, {"Buy": 1, "Sell": -1}[f["side"]], _number(f["execQty"]), _number(f["execPrice"]))
            )
    return sorted(result)
