"""Read-only review of a recovered remainder using recorded demo or replay decisions.

This module never submits orders, assumes fills at a proposed stop, or changes
the recorded decision. Supply the original OPEN slot and an inclusive cutoff.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from live.scenario_residual_protection import _check, _number, evaluate_residual, evaluate_wait, execution_rows
from live.scenario_review_storage import review_text


def _load(value):
    return json.loads(review_text(value))


def _fills(db, scenario, end):
    rows = db.execute(
        "SELECT kind,order_id,evidence FROM llm_scenario_children WHERE scenario_id=?", (scenario,)
    )
    return execution_rows(
        ((kind, order_id, _load(evidence)["executions"]) for kind, order_id, evidence in rows if evidence), end
    )


def review(path, open_slot, through_slot, *, slippage_bps, mechanical=False):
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
        if mechanical:
            result["scope"] = "MECHANICAL_LEVELS_ONLY_RECORDED_RECHECKS"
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
                if not mechanical:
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
                if mechanical:
                    item = evaluate_residual(snapshot, context, _load(body), at, fills, slippage_bps=slippage_bps)
                else:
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
    parser.add_argument("--mechanical", action="store_true",
                        help="Evaluate recorded rechecks without model approval. No orders or assumed fills.")
    args = parser.parse_args()
    print(
        json.dumps(
            review(args.db, args.open_slot, args.through_slot, slippage_bps=args.slippage_bps, mechanical=args.mechanical),
            sort_keys=True,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
