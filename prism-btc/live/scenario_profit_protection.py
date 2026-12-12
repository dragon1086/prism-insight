"""Optional one-shot native protection for untouched positions before the first TP."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from core.scenario_opposed_entry import _confirmed
from live.scenario_execution import decimal
from live.scenario_fee_projection import verified_taker_rate
from live.scenario_entry_goal import digest

HALF_HOUR_MS = 1800000


def settings(values):
    raw = values.get("BTC_PRE_TARGET_PROTECTION_TRIGGER_R")
    if not raw:
        return None
    trigger = decimal(raw)
    slippage = decimal(values["BTC_PRE_TARGET_PROTECTION_EXIT_SLIPPAGE_BPS"]) / 10000
    if not trigger.is_finite() or not slippage.is_finite() or trigger <= 0 or not 0 <= slippage < 1:
        raise ValueError("invalid_pre_target_protection_setting")
    return trigger, slippage


@dataclass(frozen=True)
class FirstClose:
    close_ms: int
    price: Decimal


def _turned(points):
    a, b, c = (decimal(point["close"]) for point in points)
    return (b-a)*(c-b) < 0


def first_close_anchor(snapshot, plan):
    """Bind a fresh ordinary entry to its last confirmed range, never the forming bar."""
    try:
        if (snapshot.get("valid") is not True or plan["action"] != "OPEN"
                or len(plan["entries"]) != 1 or plan["entries"][0].get("trigger_price") is not None
                or plan.get("partial_stops")):
            return None
        hour = _confirmed(snapshot, "1h", 2*HALF_HOUR_MS, 3)
        half = _confirmed(snapshot, "30m", HALF_HOUR_MS, 3)
        side = {"LONG": 1, "SHORT": -1}[plan["side"]]
        prev, last = hour[-2:]
        if (not _turned(hour) or not _turned(half)
                or max(decimal(p["low"]) for p in hour[-2:]) > min(decimal(p["high"]) for p in hour[-2:])
                or side*(decimal(last["close"])-decimal(last["ma10"])) <= 0
                or side*(decimal(last["ma10"])-decimal(prev["ma10"])) <= 0):
            return None
        edge = decimal(half[-1]["high" if side == 1 else "low"])
        if edge > 0:
            return dict(edge=str(edge), start_ms=half[-1]["close_time_ms"], side=plan["side"],
                        action_id=plan["action_id"], revision=plan["revision"])
        return None
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None


def first_close_bar(active, snapshot, slots, slot):
    """Use only a post-fill close. A later WAIT cannot extend the evidence window."""
    try:
        anchor = active.get("first_close_anchor")
        if (not slots or not anchor or active.get("pre_target_protection")
                or snapshot.get("valid") is not True or active["side"] != anchor["side"]
                or active["revision"] != anchor["revision"]
                or active["stop_policy"]["initial_action_id"] != anchor["action_id"]):
            return None
        close_ms = anchor["start_ms"] + HALF_HOUR_MS
        if (snapshot["as_of_ms"] // 300000 != slot
                or not close_ms <= slot*300000 < close_ms + slots*300000):
            return None
        hour = _confirmed(snapshot, "1h", 2*HALF_HOUR_MS, 2)
        half = _confirmed(snapshot, "30m", HALF_HOUR_MS, 2)
        sign = {"LONG": 1, "SHORT": -1}[active["side"]]
        price = decimal(half[-1]["close"])
        if (half[-1]["close_time_ms"] == close_ms and sign*(price-decimal(anchor["edge"])) > 0
                and all(sign*(decimal(b["close"])-decimal(a["close"])) > 0 for a, b in (hour, half))):
            return FirstClose(close_ms, price)
        return None
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None


def bind_entry_fees(anchor, broker, reviewed, fresh, now):
    """Keep only the identity of the fee evidence seen at both OPEN checks."""
    prior = reviewed.get("observed_execution_fee_evidence")
    if prior is None or prior != fresh.get("observed_execution_fee_evidence"):
        return
    try:
        verified_taker_rate(prior, now)
        anchor["entry_fee_digest"] = digest([broker.expected_main_uid, prior])
    except (AttributeError, ValueError, TypeError, ArithmeticError):
        return  # Missing optional evidence cannot block an entry.


def retained_fees(active, broker, context, bar, now):
    """Never substitute a maker rate or refresh the original execution times."""
    if not isinstance(bar, FirstClose) or context.get("accounting_status") != "confirmed":
        return None
    binding = active.get("first_close_anchor", {}).get("entry_fee_digest")
    held = context.get("observed_execution_fee_evidence") or {}
    if (not binding or not isinstance(held, dict) or held.get("status") != "AVAILABLE"
            or held.get("basis") != "HISTORICAL_VERIFIED_EXECUTIONS"
            or not isinstance(held.get("rates"), dict) or set(held["rates"]) != {"MAKER"}):
        return None
    maker = held["rates"]["MAKER"]
    if (not isinstance(maker, dict) or maker.get("count") != 1
            or not 0 < decimal(maker["minimum"]) == decimal(maker["maximum"]) < 1):
        return None
    # Same demo account, control record, symbol, endpoint and original age checks as OPEN.
    cached = broker._flat_fee_evidence(now)
    if digest([broker.expected_main_uid, cached]) != binding:
        return None
    verified_taker_rate(cached, now)
    return cached


def completed_mark_bar(broker, snapshot):
    close_ms = snapshot["as_of_ms"] // HALF_HOUR_MS * HALF_HOUR_MS
    bars = broker._call("get_mark_price_kline", category="linear", symbol="BTCUSDT",
                        interval="30", end=close_ms-1, limit=1)["result"]
    if bars["symbol"] != "BTCUSDT" or bars["category"] != "linear":
        raise ValueError("pre_target_mark_identity")
    bar, = bars["list"]
    if int(bar[0]) != close_ms - HALF_HOUR_MS:
        raise ValueError("pre_target_mark_candle")
    high, low = map(decimal, (bar[2], bar[3]))
    if not 0 < low <= high:
        raise ValueError("pre_target_mark_range")
    return close_ms, high, low


def _plan(active, children, context, bar, threshold, slippage, now, *, entry_fees=None):
    if (active.get("pre_target_protection") or context.get("scenario_id") != active["scenario_id"]
            or context.get("pending_entries") != [] or context.get("unknown_intents") is not False
            or context.get("legacy_fenced") is not False or context.get("protection_ok") is not True
            or context.get("accounting_status") != "confirmed"
            or context.get("management_quarantine") or context.get("management_quarantine_block")
            or (context.get("entry_contract_observation") or {}).get("status") == "FAILED"
            or (active.get("last_thesis_assessment") or {}).get("status") == "FAILED"):
        return None
    if any(c["kind"] not in {"entry", "tp", "native_sl"} or c["status"] == "UNKNOWN"
           or not c.get("evidence") for c in children):
        return None
    entries = [c for c in children if c["kind"] == "entry"]
    targets = [c for c in children if c["kind"] == "tp"]
    if len(entries) != 1 or not targets or any(c["evidence"]["executions"]
                                             for c in children if c["kind"] != "entry"):
        return None
    entry = entries[0]
    initial = active["stop_policy"]
    stop = decimal(active["hard_stop"])
    if (entry["intent_id"] != initial["initial_action_id"] or stop != decimal(initial["initial_hard_stop"])
            or decimal(active.get("desired_hard_stop", stop)) != stop
            or entry["status"] != "TERMINAL" or entry["evidence"]["order"]["orderStatus"] != "Filled"
            or any(t["status"] != "LIVE" or t["intent_id"] != entry["intent_id"] for t in targets)):
        return None
    fill, = entry["evidence"]["executions"]
    early = isinstance(bar, FirstClose)
    if early:
        close_ms = bar.close_ms
        if not close_ms-HALF_HOUR_MS <= int(fill["execTime"]) < close_ms:
            return None
    else:
        close_ms, high, low = bar
        if int(fill["execTime"]) > close_ms-HALF_HOUR_MS:
            return None
    if (fill["execType"] != "Trade" or fill["orderId"] != entry["order_id"]
            or fill["symbol"] != "BTCUSDT"
            or not close_ms <= int(now*1000) < close_ms+HALF_HOUR_MS):
        return None
    pos, = context["positions"]
    side = {"LONG": 1, "SHORT": -1}[active["side"]]
    if fill["side"] != ("Buy" if side == 1 else "Sell"):
        return None
    price, qty = decimal(fill["execPrice"]), decimal(fill["execQty"])
    if qty <= 0 or decimal(pos["quantity"]) != qty or decimal(pos["price"]) != price:
        return None
    risk = side * (price-stop)
    room = min(side * (decimal(t["evidence"]["order"]["price"])-price) for t in targets)
    if risk <= 0 or room < risk or (room == risk and not early):
        return None
    if early:
        if side*(bar.price-price) <= 0:
            return None
    elif side*((high if side == 1 else low)-price) < risk*threshold:
        return None
    fees = context["observed_execution_fee_evidence"]
    if entry_fees is not None:
        if not early or fill.get("isMaker") is not True or set(fees["rates"]) != {"MAKER"}:
            return None
        fees = entry_fees
    taker = verified_taker_rate(fees, now)
    recorded = decimal(context["recorded_scenario_net"])
    tick = decimal(context["price_tick"])
    raw = (price-side*recorded/qty)/((1-side*slippage)*(1-side*taker))
    rounded = (raw/tick).to_integral_value(rounding=ROUND_CEILING if side == 1 else ROUND_FLOOR)*tick+side*tick
    if rounded <= 0 or side*(rounded-stop) <= 0 or side*(decimal(context["mark_price"])-rounded) <= 0:
        return None
    return rounded, qty


def apply(runtime, state, context, bar, policy):
    """Called under the existing mutation lock on an approved WAIT."""
    broker = runtime.broker
    active = state["active"]
    current = runtime.clock()
    from live.scenario_broker import BrokerNotReady
    try:
        if not 0 <= current - context["account_captured_at"] <= 10:
            return None
        entry_fees = retained_fees(active, broker, context, bar, current)
        wanted = _plan(active, broker.children(active["scenario_id"]), context, bar, *policy, current,
                       entry_fees=entry_fees)
        if wanted is None:
            return None
        stop, qty = wanted
        observed = broker.capture_account()
        pos = observed["position"]
        sign = 1 if active["side"] == "LONG" else -1
        if (observed.get("account_version") != context["account_version"]
                or observed.get("legacy_fenced") is not False or decimal(pos["size"]) != qty
                or decimal(pos["stopLoss"]) != decimal(active["hard_stop"])
                or sign*(decimal(observed["mark_price"])-stop) <= 0
                or not broker._verify_protection(observed, active["hard_stop"], active["side"])):
            return None
        if entry_fees is not None:
            verified_taker_rate(entry_fees, runtime.clock())
    except (BrokerNotReady, KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
        return None

    audit = dict(close_ms=bar.close_ms if isinstance(bar, FirstClose) else bar[0],
                 requested_stop=str(stop), status="ATTEMPTED")
    if isinstance(bar, FirstClose):
        audit["basis"] = "confirmed_entry_close"
        if entry_fees is not None:
            audit["fee_basis"] = "verified_at_open_and_hold"
    active["pre_target_protection"] = audit
    state["version"] += 1
    runtime._save(state)  # Do not retry an ambiguous native update.
    try:
        fresh = broker._ensure_protection(observed, stop, active["side"])
        position = fresh["position"]
        if (decimal(position["size"]) == qty and decimal(position["stopLoss"]) == stop
                and broker._verify_protection(fresh, stop, active["side"])):
            active["hard_stop"] = active["desired_hard_stop"] = float(stop)
            audit["status"] = "CONFIRMED"
    except Exception:
        # The existing reconcile path owns all exchange uncertainty.
        return "pre_target_protection_unconfirmed"
    runtime._save(state)
    return ("pre_target_protection_confirmed" if audit["status"] == "CONFIRMED"
            else "pre_target_protection_unconfirmed")
