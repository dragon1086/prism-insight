"""Replay normalized, settled single-entry scenarios, not hypothetical fills.

Input is a chronological JSONL stream from verified intent, exchange and
settlement records. Times are milliseconds. Keep the original source order
for simultaneous events. Funding is posted only at settlement.

Each event has key, time and kind. OPEN carries direction (+1/-1) and stop.
REDUCE and EXIT precede single fills. ADJUST is an intent, STOP a confirmed
change. TARGET registers id/qty/price, CANCEL retires id. FILL supplies role,
side, qty, price, fee and for tp its target id or for native_sl its trigger.
UNKNOWN marks an unresolved order id. SETTLED supplies funding, fees and net.
This validates a supplied stream; it cannot prove source completeness or
predict the result after a changed instruction.
"""
import json
from decimal import Decimal

from backtest.scenario_tape import digest


def number(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("nonfinite amount")
    return result


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def replay(events, *, candidate=None):
    """Compare proposed event fingerprints before consuming each observed event.

    candidate receives only the event index and prior history digest. A mismatch
    ends the comparison, including all subsequent entry opportunities.
    """
    history = digest([])
    completed = []
    active = None
    last = -1
    seen = set()
    for index, event in enumerate(events):
        fingerprint = digest(event)
        if candidate is not None and candidate(index, history) != fingerprint:
            return dict(status="DIVERGED", index=index, history=history, trades=completed)
        key, time, kind = event["key"], event["time"], event["kind"]
        require(type(time) is int and time >= last and time > 0, "event order")
        last = time
        if kind == "OPEN":
            require(active is None and key and key not in seen, "entry overlap")
            active = key
            seen.add(key)
            sign = event["direction"]
            require(type(sign) is int and sign in (-1, 1), "direction")
            stop = number(event["stop"])
            require(stop > 0, "stop")
            pending = "entry"
            qty = gross = fees = Decimal(0)
            targets = {}
            prices = {}
            ids = set()
            gaps = []
            revisions = reductions = registrations = 0
        else:
            require(active is not None and active == key, "inactive scenario")
            if kind == "UNKNOWN":
                require(event["id"] not in gaps, "duplicate gap")
                gaps.append(event["id"])
            elif kind == "SETTLED":
                require(not qty and not pending and not targets, "unresolved position")
                net = gross - fees + number(event["funding"])
                require(fees == number(event["fees"]) and net == number(event["net"]),
                        "settlement mismatch")
                completed.append(dict(key=key, time=time, net=str(net), reductions=reductions,
                                      stops=revisions, targets=registrations, gaps=gaps))
                active = None
            elif kind in ("REDUCE", "EXIT", "ADJUST"):
                require(qty > 0 and not pending, "invalid intent")
                if kind != "ADJUST":
                    pending = kind.lower()
            elif kind == "STOP":
                updated = number(event["stop"])
                require(qty > 0 and updated > 0 and sign * (updated - stop) >= 0,
                        "invalid stop change")
                stop = updated
                revisions += 1
            elif kind == "TARGET":
                ident = event["id"]
                amount, price = number(event["qty"]), number(event["price"])
                require(ident and ident not in ids and amount > 0 and price > 0
                        and amount + sum(targets.values()) <= qty, "invalid target")
                ids.add(ident)
                targets[ident] = amount
                prices[ident] = price
                registrations += 1
            elif kind == "CANCEL":
                require(event["id"] in targets, "unknown target")
                del targets[event["id"]]
            elif kind == "FILL":
                role = event["role"]
                amount, price = number(event["qty"]), number(event["price"])
                require(amount > 0 and price > 0, "invalid fill")
                buy = sign == 1 if role == "entry" else sign == -1
                require(event["side"] == ("Buy" if buy else "Sell"), "fill side")
                fees += number(event["fee"])
                if role == "entry":
                    require(pending == role and not qty, "unexpected entry")
                    qty, entry, pending = amount, price, None
                else:
                    require(qty >= amount, "position underflow")
                    if role == "tp":
                        ident = event["id"]
                        require(targets.get(ident, 0) >= amount, "target quantity")
                        require(sign * (price - prices[ident]) >= 0, "target limit")
                        targets[ident] -= amount
                        if not targets[ident]:
                            del targets[ident]
                    elif role == "native_sl":
                        require(number(event["trigger"]) == stop, "stop mismatch")
                    else:
                        require(role in ("reduce", "exit") and role == pending, "unmatched fill")
                        require((role == "exit") == (amount == qty), "exit quantity")
                        reductions += role == "reduce"
                        pending = None
                    gross += sign * (price - entry) * amount
                    qty -= amount
            else:
                raise ValueError("unsupported event")
        history = digest([history, fingerprint])
    require(active is None and completed, "missing settlement")
    return dict(status="INCOMPLETE" if any(t["gaps"] for t in completed) else "MATCHED",
                history=history, trades=completed)


if __name__ == "__main__":
    import sys
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=argparse.FileType("r"),
                        help="Alternative normalized JSONL; compare up to first change")
    args = parser.parse_args()
    recorded = (json.loads(line) for line in sys.stdin)
    if args.candidate:
        with args.candidate as alternative:
            proposed = (digest(json.loads(line)) for line in alternative)
            result = replay(recorded, candidate=lambda i, history: next(proposed, None))
            if result["status"] != "DIVERGED" and next(proposed, None) is not None:
                result.update(status="DIVERGED", reason="extra candidate events")
    else:
        result = replay(recorded)
    print(json.dumps(result))
