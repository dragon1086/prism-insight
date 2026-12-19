"""Fresh-state check of a completely replayed review, never order authorization."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
import math

from analysis.scenario_review_tape import replay_review
from core.scenario_limit_prices import validate_execution_prices
from core.scenario_stop_policy import is_widening
from live.scenario_calculated_review import (
    ECONOMIC_REJECT_MODES, _supplied_instrument_filters, receipt_hash, research_review,
)
from live.scenario_contract import validate_wire_proposal
from live.scenario_entry_contract import strip_metadata, validate_metadata
from live.scenario_entry_goal import prepare_goal_source, validate_goal_pair
from live.scenario_runtime import snapshot_input_time


_REQUIRED_STABLE = (
    "input_id", "input_captured_at", "max_input_age_seconds", "scenario_id", "revision",
    "account_version", "positions", "pending_entries", "previous_hard_stop",
    "initial_equity", "realized_loss", "fees_paid", "funding_paid",
    "estimated_cost_rate", "slippage_bps", "price_tick", "quantity_step",
    "minimum_quantity", "minimum_notional", "target_status", "new_risk_blocked",
    "accounting_status", "protection_ok", "legacy_fenced",
)
_OPTIONAL_STABLE = (
    'breakout_cap', 'entry_convergence', 'entry_economics', 'management_quarantine',
    'management_quarantine_block',
    "side", "scenario_risk_fraction", "seen_action_ids", "current_plan", "stop_policy",
    "execution_price_policy", "conditional_entry_version",
    "review_contract_version", "recovery_hard_blocked", "unknown_intents",
    "entry_contract_version", "registered_entry_contract", "entry_contract_status", "entry_contract_failure_rule",
    "entry_goal_untrusted",
    'pending_wait_policy_version', 'pending_renewal_version', 'pending_renewal_offer', 'pending_wait',
    'immediate_reduce_version', 'market_maximum_quantity', 'immediate_reduce_available',
)


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("review_guard_invalid_time")
    return value


def _meaningful(plan):
    # Pricing receipt quote times/reasons are evidence, not executable fields.
    return {key: value for key, value in plan.items()
            if key not in {"risk", "execution_pricing", "rationale"}}


def guard_rejected_review(snapshot, context, response_contract, envelope, *, bindings, research_mode,
                          prepared_reaction_room_enabled=False):
    """Verify the full rejection tape. This path never exposes an executable wire."""
    if research_mode not in ECONOMIC_REJECT_MODES:
        raise ValueError("review_rejection_mode")
    review = partial(research_review, research_mode=research_mode,
                     prepared_reaction_room_enabled=prepared_reaction_room_enabled)
    outcome = replay_review(envelope, review, snapshot, context, response_contract, bindings=bindings)
    result = outcome.get("result", {})
    if outcome.get("status") != "COMPLETE" or result.get("disposition") != "REJECTED_NO_ACTION":
        raise ValueError("review_rejection_incomplete")
    events = [op["event"] for op in envelope["operations"] if op["kind"] == "record"]
    required = dict(kind="RESEARCH_REJECTION", body=result, sha256=receipt_hash(result))
    if sum(event == required for event in events) != 1:
        raise ValueError("review_rejection_audit_missing")
    receipts = result["candidates"]["candidates"]
    if not receipts or any(r.get("eligible") is not False or
                          r.get("rejection_type") != "PREAUTHORITY_ECONOMIC" for r in receipts):
        raise ValueError("review_rejection_invalid")
    return dict(disposition="REJECTED_NO_ACTION", rejection_codes=[r["rejection"] for r in receipts],
                envelope_sha256=envelope["sha256"], bundle_sha256=result["bundle_sha256"],
                execution_authorized=False)


def failed_model_call(outcome):
    """Classify a failed transcript without changing its no-order disposition."""
    from live.scenario_oauth import safe_failure_reason
    error = outcome.get('error')
    message = error.get('message') if isinstance(error, dict) else None
    if outcome.get('status') != 'FAILED' or not isinstance(message, str):
        return None
    if message == 'research_model_call_failed':
        return 'review_model_call_failed'
    if message.startswith('research_model_call_failed:'):
        detail = safe_failure_reason(message[len('research_model_call_failed:'):])
        if detail is not None:
            return 'review_model_call_failed:' + detail
    return None


_review_replay_scope = ContextVar("scenario_review_replay", default=None)


@contextmanager
def _reuse_guard_replay():
    """Reuse immutable review evidence within one post-model validation section."""
    token = _review_replay_scope.set([])
    try:
        yield
    finally:
        _review_replay_scope.reset(token)


def _replay_guard_evidence(envelope, review, snapshot, context, contract, bindings, mode):
    cache = _review_replay_scope.get()
    if cache is None:
        return replay_review(envelope, review, snapshot, context, contract, bindings=bindings)

    # Preserve insertion order as well as values: model projection can depend on both.
    key = sha256(json.dumps((envelope, snapshot, context, contract, bindings, mode),
                            allow_nan=False, separators=(",", ":")).encode()).digest()
    if cache and cache[0][0] == key:
        return deepcopy(cache[0][1])
    outcome = replay_review(envelope, review, snapshot, context, contract, bindings=bindings)
    cache[:] = [(key, deepcopy(outcome))]
    return outcome


def guard_review(snapshot, original_context, response_contract, envelope, fresh_context,
                 *, bindings=None, research_mode="legacy", prepared_reaction_room_enabled=False):
    """Replay exact evidence, then reprice the original wire once on fresh facts.

    The caller still owns locking, recovery authorization and broker preflight.
    A receipt here does not assert any order was submitted or protection exists.
    """
    if research_mode not in {"legacy", "allocation-single", "allocation-calculated",
                             "action-allocation-single-v1", "action-allocation-calculated-v1"} | ECONOMIC_REJECT_MODES:
        raise ValueError("research_review_mode")
    review = partial(research_review, research_mode=research_mode,
                     prepared_reaction_room_enabled=prepared_reaction_room_enabled)
    outcome = _replay_guard_evidence(envelope, review, snapshot, original_context,
                                     response_contract, bindings, (research_mode, prepared_reaction_room_enabled))
    if outcome.get("status") != "COMPLETE":
        model_failure = failed_model_call(outcome)
        if model_failure is not None:
            raise ValueError(model_failure)
        raise ValueError("review_guard_incomplete_review")
    result = outcome["result"]
    selected = result["selected"]
    renewal = bool(selected['raw_proposal'].get('pending_renewal'))
    actionable = selected["raw_proposal"]["action"] in {"OPEN", "ADJUST", "REDUCE"} or renewal
    original, fresh = deepcopy(original_context), deepcopy(fresh_context)
    selected_plan = selected['raw_proposal']
    plan = selected.get("effective_plan") or {}
    previous_plan = original.get("current_plan")
    # Reuse the replayed core plan: no new exposure and a strictly stronger stop.
    tightening_adjust = (selected_plan["action"] == "ADJUST" and not renewal
        and bool(original.get("positions")) and not original.get("pending_entries")
        and (original.get("unknown_intents") is False or original.get("unknown_intents") == [])
        and isinstance(previous_plan, dict) and previous_plan.get("partial_stops") == []
        and not plan.get("entries") and not plan.get("cancel_entry_ids")
        and not plan.get("partial_stops") and original.get("side") in {"LONG", "SHORT"}
        and plan.get("side") == original["side"]
        and plan["hard_stop"] != original["previous_hard_stop"]
        and not is_widening(original["side"], plan["hard_stop"], original["previous_hard_stop"]))
    risk_reducing = selected_plan["action"] == "REDUCE" or tightening_adjust
    entry_gate_sensitive = actionable and not risk_reducing
    goal_independent = (original.get('entry_contract_version') == 2 and not renewal
        and (selected_plan['action'] in {'WAIT', 'EXIT', 'REDUCE'}
             or (selected_plan['action'] == 'ADJUST' and not selected_plan.get('entries')
                 and not selected_plan.get('take_profits'))))
    goal_context = original
    if original.get('entry_contract_version') == 2:
        goal_context = deepcopy(original)
        prepare_goal_source(snapshot, goal_context)
    if 'entry_convergence' in original:
        from core.scenario_convergence import entry_convergence
        if original['entry_convergence'] != entry_convergence(snapshot):
            raise ValueError('review_convergence_context_changed')
    now = _number(fresh.get("now"))
    last_review_time = max(operation["value"] for operation in envelope["operations"]
                           if operation["kind"] == "clock")
    if now < last_review_time:
        raise ValueError("review_guard_stale_review_clock")
    max_age = min(120, _number(original.get("max_input_age_seconds")))
    if max_age <= 0:
        raise ValueError("review_guard_invalid_time")
    for stamp in (snapshot_input_time(snapshot), original.get("input_captured_at")):
        if not 0 <= now - _number(stamp) <= max_age:
            raise ValueError("review_guard_stale_input")
    if not 0 <= now - _number(fresh.get("account_captured_at")) <= 120:
        raise ValueError("review_guard_stale_account")
    for key in _REQUIRED_STABLE:
        if (key not in original or key not in fresh
                or (original[key] != fresh[key] and (entry_gate_sensitive or key != "new_risk_blocked"))):
            raise ValueError("review_guard_context_changed:" + key)
    for key in _OPTIONAL_STABLE:
        if key == 'immediate_reduce_available' and selected_plan['action'] != 'REDUCE':
            continue
        if goal_independent and key == 'entry_goal_untrusted':
            continue
        if (goal_independent and fresh.get('entry_goal_untrusted') is True
                and key in {'pending_renewal_version', 'pending_renewal_offer'} and key not in fresh):
            continue  # A disappearing unused offer grants no new authority.
        # Entry/widening permissions do not authorize or veto verified de-risking.
        if (not actionable or risk_reducing) and key in {"recovery_hard_blocked", "stop_policy"}:
            continue
        if (key in original) != (key in fresh) or original.get(key) != fresh.get(key):
            raise ValueError("review_guard_context_changed:" + key)
    from live.scenario_management_quarantine import entry_aggregate_context
    limited_entry_management = entry_aggregate_context(fresh, selected_plan['action'])
    if ((actionable and fresh["accounting_status"] != "confirmed")
            or fresh["accounting_status"] not in {"confirmed", "pending"}
            or fresh["protection_ok"] is not True
            or (fresh["legacy_fenced"] is not False and not limited_entry_management)
            or type(fresh["new_risk_blocked"]) is not bool
            or ("recovery_hard_blocked" in fresh and type(fresh["recovery_hard_blocked"]) is not bool)):
        raise ValueError("review_guard_unsafe_lifecycle")
    if fresh["scenario_id"] is not None and fresh.get("side") not in ("LONG", "SHORT"):
        raise ValueError("review_guard_missing_side")
    # Recovery observations may advance their market facts; authority is separately
    # checked by the runtime. Never equate full recovery-object equality to permission.
    # prepare_input adds the wire protocol version; a fresh broker observation
    # need not repeat it. Decode only against the original trusted contract;
    # fresh facts below still decide economic validity, never the model metadata.
    payload = validate_wire_proposal(selected["raw_proposal"], original)
    if original.get("entry_contract_version") in (1, 2):
        # Samples may advance without replacing the original premise. A newly
        # confirmed failure still invalidates any non-EXIT reviewed action.
        validate_metadata(payload, fresh)
    # Keep the selected candidate's rationale; selection prose remains separate audit evidence.
    core = {key: value for key, value in strip_metadata(payload).items() if key not in {"review", "recovery"}}
    if core.get('pending_renewal') is None:
        core.pop('pending_renewal', None)
    if core['action'] in {'OPEN', 'ADJUST'}:
        _supplied_instrument_filters(core, fresh)
    validate_goal_pair(payload, None, goal_context)
    validated = validate_execution_prices(core, fresh)
    validate_goal_pair(payload, validated, goal_context)
    from live.scenario_explanation import enabled as explanation_enabled, compile_explanation
    if explanation_enabled(original):
        explanation = compile_explanation(selected['raw_proposal'].get('rationale'), original,
                                          validated, scope=selected['id'], snapshot=snapshot)
        expected_explanation = selected.get('explanation')
        if expected_explanation != explanation:
            raise ValueError('review_guard_explanation_receipt_changed')
        payload = dict(payload, rationale=explanation['text'])
        validated = dict(validated, rationale=explanation['text'])
    if research_mode != "legacy" and selected["id"] != "WAIT" and not renewal:
        from live.scenario_risk_allocation import validate_allocation_prices
        validate_allocation_prices(validated, selected["allocation_receipt"], fresh)
    if core['action'] in {'OPEN', 'ADJUST'}:
        _supplied_instrument_filters(validated, fresh)
    if core["action"] != "WAIT" or renewal:
        expected = selected["effective_plan"]
        if _meaningful(validated) != _meaningful(expected):
            raise ValueError("review_guard_effective_plan_changed")
        if validated.get("risk") != expected.get("risk"):
            raise ValueError("review_guard_risk_changed")
    if core['action'] == 'OPEN' and fresh.get('entry_economics') is not None:
        from live.scenario_entry_economics import assess
        from live.scenario_calculated_review import _gross_projection
        economics = assess(validated, fresh, _gross_projection(validated, fresh))
        if economics is None or economics['status'] != 'PASS':
            raise ValueError('review_guard_entry_economics_changed')
    receipt = dict(status="FRESH_VALIDATED_NOT_AUTHORIZED", checked_at=now,
        envelope_sha256=envelope["sha256"], bundle_sha256=result["bundle_sha256"],
        selected_receipt_sha256=selected["receipt_sha256"],
        original_context_sha256=receipt_hash(original), fresh_context_sha256=receipt_hash(fresh),
        payload_sha256=receipt_hash(payload), validated_sha256=receipt_hash(validated),
        execution_authorized=False, orders_submitted=0)
    if risk_reducing:
        changed_entry_state = [key for key in ("new_risk_blocked", "recovery_hard_blocked", "stop_policy")
            if (key in original) != (key in fresh) or original.get(key) != fresh.get(key)]
        if changed_entry_state:
            receipt["entry_only_state_changes"] = changed_entry_state
    receipt["sha256"] = receipt_hash(receipt)
    return dict(payload=deepcopy(payload), validated=deepcopy(validated), receipt=receipt)
