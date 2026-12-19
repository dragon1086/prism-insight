"""Optional one-shot native protection after an approved holding review."""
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
        observed = _protected_capture(broker, active, context, qty, stop)
        if observed is None:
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
    return _tighten(runtime, state, observed, stop, qty, audit)


def _protected_capture(broker, active, context, qty, stop):
    observed = broker.capture_account()
    pos = observed["position"]
    sign = 1 if active["side"] == "LONG" else -1
    if (observed.get("account_version") != context["account_version"]
            or observed.get("legacy_fenced") is not False or decimal(pos["size"]) != qty
            or decimal(pos["stopLoss"]) != decimal(active["hard_stop"])
            or sign*(decimal(observed["mark_price"])-stop) <= 0
            or not broker._verify_protection(observed, active["hard_stop"], active["side"])):
        return None
    return observed


def _tighten(runtime, state, observed, stop, qty, audit, before_send=None):
    broker, active = runtime.broker, state["active"]
    active["pre_target_protection"] = audit
    state["version"] += 1
    runtime._save(state)  # Do not retry an ambiguous native update.
    try:
        options = {} if before_send is None else {"before_send": before_send}
        fresh = broker._ensure_protection(observed, stop, active["side"], **options)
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


def apply_residual(runtime, state, snapshot, context, fresh, proposal, version):
    """One bounded demo attempt after a verified reduction and an approved WAIT."""
    from live.scenario_residual_protection import evaluate_wait, execution_rows

    broker, active = runtime.broker, state["active"]
    try:
        if (not runtime.residual_window or not active or active.get("breakout_sized")
                or "residual_protection_attempt" in state
                or active.get("pre_target_protection") or not broker.execution_enabled
                or broker.environment != "demo" or broker.lane != "MAIN"
                or context.get("new_risk_blocked") is not False or fresh.get("new_risk_blocked") is not False
                or active.get("entry_contract_failure") or active.get("entry_contract_model_failure")
                or (active.get("last_thesis_assessment") or {}).get("status") == "FAILED"):
            return None
        if any(c.get("immediate_reduce_available") is not True
               or (c.get("immediate_reduce_result") or {}).get("status") != "COMPLETE"
               or c.get("entry_goal_untrusted") for c in (context, fresh)):
            return None
        start, end = runtime.residual_window
        now = runtime.clock()
        if not start <= active["created_at"] <= context["now"] <= now < end:
            return None
        children = broker.children(active["scenario_id"])
        if not any(x["kind"] == "reduce" for x in children):
            return None
        if any(x["kind"] not in {"entry", "reduce", "tp", "native_sl"} or not x.get("evidence")
               or x["status"] not in {"TERMINAL", "LIVE"}
               or (x["kind"] in {"entry", "reduce"} and x["status"] != "TERMINAL")
               or x["scenario_id"] != active["scenario_id"] for x in children):
            return None
        if any(not x.get("order_id") or any(int(f["execTime"]) > now * 1000 or
                x["kind"] not in {"entry", "reduce"} for f in x["evidence"]["executions"])
                for x in children):
            return None
        fills = execution_rows(((x["kind"], x["order_id"], x["evidence"]["executions"])
                                for x in children), now * 1000)
        if not fills or fills[0][0] < active["created_at"] * 1000:
            return None
        recheck = dict(active=active, context=fresh, breaker=state["breaker"],
                       input_id=fresh["input_id"], input_account_version=context["account_version"],
                       input_state_version=version, current_state_version=state["version"],
                       recovery_observing_requested=bool(context.get("recovery_observing")))
        levels = evaluate_wait(snapshot, context, proposal, recheck, now, fills,
                               slippage_bps=runtime.pre_target_protection[1] * 10000)
        if levels is None:
            return None
        stop, qty = decimal(levels["price"]), decimal(levels["size"])
        if stop % decimal(fresh["price_tick"]) or qty % decimal(fresh["quantity_step"]):
            return None
        observed = _protected_capture(broker, active, fresh, qty, stop)
        if observed is None:
            return None

        def check_time():
            at = runtime.clock()
            if not (now <= at < min(end, proposal["expires_at"], (levels["close_ms"] + HALF_HOUR_MS)/1000)
                    and at // 300 == snapshot["as_of_ms"] // 300000
                    and 0 <= at - fresh["account_captured_at"] <= 10
                    and 0 <= at - observed["captured_at"] <= 10
                    and 0 <= at - snapshot["as_of_ms"]/1000 <= 120):
                raise ValueError("residual_review_expired")
            for item in (context, fresh):
                verified_taker_rate(item["observed_execution_fee_evidence"], at)

        check_time()
    except (KeyError, ValueError, TypeError, ArithmeticError, IndexError, AttributeError):
        return None

    audit = dict(basis="residual_recovery", close_ms=levels["close_ms"], requested_stop=str(stop),
                 previous_stop=levels["previous_stop"], status="ATTEMPTED", scenario_id=active["scenario_id"])
    # The account-level marker survives closing the position, restarts and window expiry.
    state["residual_protection_attempt"] = audit
    return _tighten(runtime, state, observed, stop, qty, audit, before_send=check_time)
