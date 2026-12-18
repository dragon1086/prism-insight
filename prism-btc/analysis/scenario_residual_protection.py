"""Read-only review of a recovered remainder using recorded demo or replay decisions.

This module never submits orders, assumes fills at a proposed stop, or changes
the recorded decision. Supply the original OPEN slot and an inclusive cutoff.
"""

import argparse
from contextlib import closing
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
from pathlib import Path
import sqlite3

from core.scenario_opposed_entry import _confirmed
from live.scenario_fee_projection import verified_taker_rate
from live.scenario_review_storage import review_text

HALF_HOUR = 1_800_000


def _number(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("missing number")
    n = Decimal(str(value))
    if not n.is_finite():
        raise ValueError("invalid number")
    return n


def _load(value):
    return json.loads(review_text(value))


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
    """Evaluate a single saved WAIT. The caller sequences the two possible steps."""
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
        proposal["action"] == "WAIT"
        and proposal["cancel_entry_ids"] == []
        and not proposal.get("pending_renewal")
        and proposal["thesis_assessment"]["status"] in ("INTACT", "WEAKENING")
        and _number(proposal["expires_at"]) > checked,
        "not_wait",
    )
    _check(
        context["scenario_id"]
        and context["input_id"]
        and context["account_version"]
        and type(context["revision"]) is int
        and context["revision"] > 0
        and context["scenario_id"] == proposal["scenario_id"] == fresh["scenario_id"] == active["scenario_id"]
        and context["input_id"] == recheck["input_id"] == proposal["input_id"]
        and context["revision"] == fresh["revision"] == active["revision"] == proposal["revision"] - 1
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


def _fills(db, scenario, end):
    result, seen = [], set()
    for kind, order_id, evidence in db.execute(
        "SELECT kind,order_id,evidence FROM llm_scenario_children WHERE scenario_id=?", (scenario,)
    ):
        if not evidence:
            continue
        for f in _load(evidence)["executions"]:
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


def review(path, open_slot, through_slot, *, slippage_bps):
    """Read one scenario in a consistent SQLite snapshot. No post-cutoff outcomes."""
    _check(0 < open_slot < through_slot and 0 <= _number(slippage_bps) < 10000, "invalid_window")
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        row = db.execute("SELECT proposal FROM llm_scenario_decisions WHERE slot=?", (open_slot,)).fetchone()
        _check(row is not None, "missing_open")
        origin = _load(row[0])
        scenario = origin["scenario_id"]
        _check(origin["action"] == "OPEN" and scenario, "not_open")
        fills = _fills(db, scenario, (through_slot + 1) * 300000 - 1)
        result = dict(
            open_slot=open_slot,
            through_slot=through_slot,
            orders_submitted=0,
            execution_authorized=False,
            checked=0,
            missing=[],
            steps=[],
        )
        steps = result["steps"]
        for slot, snap, ctx, proposal, outcome in db.execute(
            "SELECT slot,snapshot,context,proposal,outcome FROM llm_scenario_decisions "
            "WHERE slot>? AND slot<=? ORDER BY slot",
            (open_slot, through_slot),
        ):
            try:
                context = _load(ctx)
                if context.get("scenario_id") != scenario:
                    continue
                if not any(t < (slot + 1) * 300000 and kind == "reduce" for t, kind, *_ in fills):
                    continue
                p, outcome = _load(proposal), _load(outcome)
                if p["action"] != "WAIT":
                    if steps:
                        break
                    continue
                if outcome.get("reason", "").startswith("pre_target_protection_"):
                    break
                if outcome["status"] != "wait":
                    continue
                ((body, at),) = db.execute(
                    "SELECT body,observed_at FROM llm_scenario_recovery_events "
                    "WHERE slot=? AND scenario_id=? AND kind='RECHECK'",
                    (slot, scenario),
                ).fetchall()
                snapshot = _load(snap)
                _check(snapshot["as_of_ms"] // 300000 == slot, "slot")
                item = evaluate_wait(snapshot, context, p, _load(body), at, fills, slippage_bps=slippage_bps)
                result["checked"] += 1
                if item is None:
                    continue
                if steps:
                    first = steps[0]
                    if any(
                        item[k] != first[k] for k in ("side", "size", "last_reduction_ms", "previous_stop")
                    ):
                        break
                    if (
                        not item["reversal"]
                        or item["close_ms"] <= first["close_ms"]
                        or item["side"] * (_number(item["price"]) - _number(first["price"])) <= 0
                    ):
                        continue
                steps.append(dict(slot=slot, **item))
                if len(steps) == 2:
                    break
            except (TypeError, ValueError, KeyError, ArithmeticError, AttributeError, IndexError):
                result["missing"].append(slot)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--open-slot", required=True, type=int)
    parser.add_argument("--through-slot", required=True, type=int)
    parser.add_argument("--slippage-bps", required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            review(args.db, args.open_slot, args.through_slot, slippage_bps=args.slippage_bps),
            sort_keys=True,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
