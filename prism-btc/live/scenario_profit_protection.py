"""Optional one-shot native protection for untouched positions before the first TP."""
from decimal import ROUND_CEILING, ROUND_FLOOR

from live.scenario_execution import decimal
from live.scenario_fee_projection import verified_taker_rate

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


def _plan(active, children, context, bar, threshold, slippage, now):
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
    close_ms, high, low = bar
    if (fill["execType"] != "Trade" or fill["orderId"] != entry["order_id"]
            or fill["symbol"] != "BTCUSDT" or int(fill["execTime"]) > close_ms-HALF_HOUR_MS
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
    progress = side * ((high if side == 1 else low)-price)
    if risk <= 0 or room <= risk or progress < risk*threshold:
        return None
    taker = verified_taker_rate(context["observed_execution_fee_evidence"], now)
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
        wanted = _plan(active, broker.children(active["scenario_id"]), context, bar, *policy, current)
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
    except (BrokerNotReady, KeyError, ValueError, TypeError, ArithmeticError):
        return None

    audit = dict(close_ms=bar[0], requested_stop=str(stop), status="ATTEMPTED")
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
