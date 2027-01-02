"""Strict model wire protocol; economic validation remains in core.llm_scenario.

Responses requires every property to be required. WAIT/EXIT therefore carry
explicit null side/stop/chase placeholders. Only those validated nulls are
removed when converting to the existing economic-validator protocol.
"""
from __future__ import annotations

import hashlib
import math
from core.llm_scenario import immediate_reduce_allowed
from live.scenario_analysis_frames import allowed_evidence_path
from live.scenario_explanation import enabled as explanation_enabled, rationale_schema, interpretation_text


def identity_fields(context):
    input_id = context["input_id"]
    if not isinstance(input_id, str) or not input_id.strip():
        raise ValueError("invalid_contract_input_id")
    revision = context["revision"]
    if type(revision) is not int or revision < 0:
        raise ValueError("invalid_contract_revision")
    suffix = hashlib.sha256(input_id.encode()).hexdigest()[:24]
    scenario_id = context.get("scenario_id")
    if scenario_id is not None and (not isinstance(scenario_id, str) or not scenario_id.strip()):
        raise ValueError("invalid_contract_scenario_id")
    return dict(schema_version=1, input_id=input_id, revision=revision + 1,
                scenario_id=scenario_id if scenario_id is not None else "s_" + suffix,
                action_id="a_" + suffix)


def _object(properties):
    return dict(type="object", properties=properties, required=list(properties),
                additionalProperties=False)


def flat_wait_only(context):
    """Narrow the flat review only. Execution still checks fresh state independently."""
    if (context.get('scenario_id') is not None or context.get('positions') != []
            or context.get('pending_entries') != []):
        return False
    convergence = context.get('entry_convergence')
    return (context.get('new_risk_blocked') is True
            or (context.get('recovery') or {}).get('first_observation') is True
            or ('entry_convergence' in context and
                (not isinstance(convergence, dict) or convergence.get('status') != 'ALLOWED')))


def response_schema(context):
    properties = {key: {"type": "integer" if type(value) is int else "string",
                        "enum": [value]} for key, value in identity_fields(context).items()}
    row = lambda quantity: _object({"id": {"type": "string"},
                                    "price": {"type": "number"},
                                    quantity: {"type": "number"}})
    cancellation_id = {"type": "string"}
    entry_row = row("quantity")
    if context.get("conditional_entry_version") == 1:
        entry_row["properties"]["trigger_price"] = {"type": ["number", "null"]}
        entry_row["required"].append("trigger_price")
    pending_ids = [row["id"] for row in context.get("pending_entries", [])]
    if pending_ids:
        cancellation_id["enum"] = pending_ids
    properties.update(action={"type": "string", "enum": ["WAIT", "ADJUST", "EXIT"]
                      if context.get("scenario_id") is not None else ["WAIT", "OPEN"]},
                      side={"type": ["string", "null"], "enum": ["LONG", "SHORT", None]},
                      confidence={"type": "number"}, expires_at={"type": "number"},
                      hard_stop={"type": ["number", "null"]},
                      entries={"type": "array", "items": entry_row},
                      take_profits={"type": "array", "items": row("fraction")},
                      partial_stops={"type": "array", "items": row("fraction")},
                      cancel_entry_ids={"type": "array", "items": cancellation_id,
                                        "maxItems": min(20, len(pending_ids))},
                      chase={"anyOf": [_object({"max_bps": {"type": "number"},
                                               "max_reprices": {"type": "integer"}}),
                                       {"type": "null"}]},
                      rationale={"type": "string"}, leverage={"type": "integer", "enum": [10]})
    if explanation_enabled(context):
        properties['rationale'] = rationale_schema()
    if (context.get("stop_policy") or {}).get("version") == 1:
        properties["stop_revision"] = {"anyOf": [_object({
            "reason": {"type": "string"}, "structure_reference": {"type": "string"},
            "input_id": {"type": "string", "enum": [context["input_id"]]}}), {"type": "null"}]}
    if type(context.get('immediate_reduce_version')) is int and context['immediate_reduce_version'] == 1:
        properties['reduce_fraction'] = {'type': ['number','null']}
        if immediate_reduce_allowed(context):
            properties['action']['enum'].append('REDUCE')
    if context.get("review_contract_version") == 1:
        properties["review"] = {"anyOf": [_object({
            "conditions": {"type": "array", "maxItems": 3, "items": _object({
                "source": {"type": "string", "enum": ["MARK_PRICE"]},
                "operator": {"type": "string", "enum": ["ge", "le"]},
                "price": {"type": "number"}})},
            "acknowledgements": {"type": "array", "maxItems": 3, "items": _object({
                "id": {"type": "string"},
                "disposition": {"type": "string", "enum": ["hold", "replace"]},
                "reason": {"type": "string"}})}}), {"type": "null"}]}
    if context.get("recovery_contract_version") in (1, 2):
        recovery = context.get("recovery") or {}
        changes = recovery.get("changed_evidence") or {}
        paths = sorted(k for k in changes if allowed_evidence_path(k)) if isinstance(changes, dict) else []
        evidence_item = {"type": "string"}
        if paths:
            evidence_item["enum"] = paths
        properties["recovery"] = {"anyOf": [_object({
            "decision": {"type": "string", "enum": ["OBSERVE", "PROBE"]},
            "reason": {"type": "string"},
            "changed_evidence": {"type": "array", "maxItems": 8 if paths else 0,
                                 "items": evidence_item},
            "counterevidence": {"type": "string"},
            "invalidation": {"type": "string"}}), {"type": "null"}]}
        if recovery.get("phase") == "OBSERVING" and recovery.get("first_observation") is True:
            properties["action"]["enum"] = ["WAIT"]
    if flat_wait_only(context):
        properties["action"]["enum"] = ["WAIT"]
    if context.get("entry_contract_version") in (1, 2):
        from live.scenario_entry_contract import assessment_schema, entry_contract_schema
        properties["entry_contract"] = {"anyOf": [entry_contract_schema(context['entry_contract_version']), {"type": "null"}]}
        properties["thesis_assessment"] = assessment_schema(context)
    if context.get('pending_renewal_version') == 1:
        properties['pending_renewal'] = {'anyOf': [_object({'offer_id': {
            'type': 'string', 'enum': [context['pending_renewal_offer']['offer_id']]}}), {'type': 'null'}]}
    if context.get('management_quarantine'):
        properties['action']['enum'] = ['WAIT', 'EXIT']
        properties['cancel_entry_ids']['maxItems'] = 0
        if 'pending_renewal' in properties:
            properties['pending_renewal'] = {'type': 'null'}
    return _object(properties)


def _matches(value, schema):
    """Validate exactly the small JSON-schema subset emitted above, fail closed."""
    if "anyOf" in schema:
        return any(_matches(value, candidate) for candidate in schema["anyOf"])
    kind = schema["type"]
    kinds = kind if isinstance(kind, list) else [kind]
    actual = ("null" if value is None else "boolean" if type(value) is bool else
              "integer" if type(value) is int else "number" if type(value) is float else
              "string" if isinstance(value, str) else "object" if isinstance(value, dict) else
              "array" if isinstance(value, list) else "invalid")
    if actual not in kinds and not (actual == "integer" and "number" in kinds):
        return False
    if actual in ("integer", "number"):
        try:
            if not math.isfinite(value):
                return False
        except OverflowError:
            return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if actual == "object":
        return (set(value) == set(schema["required"]) and
                all(_matches(value[key], child) for key, child in schema["properties"].items()))
    if actual == "array":
        return schema.get("minItems", 0) <= len(value) <= min(20, schema.get("maxItems",20)) and all(_matches(item, schema["items"]) for item in value)
    if actual == "string":
        return schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value))
    return True


def validate_wire_proposal(payload, context, *, _allow_failed_wait_template=False):
    schema = response_schema(context)
    if not isinstance(payload, dict):
        raise ValueError("response_contract_mismatch")
    from live.scenario_management_quarantine import validate_action
    validate_action(payload, context)
    if explanation_enabled(context):
        # Keep original model objects in the caller's raw receipt. Only this
        # economic wire copy receives text; missing explanation is not a veto.
        schema['properties']['rationale'] = {'type': 'string'}
        raw = payload.get('rationale')
        payload = dict(payload, rationale=raw if isinstance(raw, str) and raw else interpretation_text(raw))
    if context.get("conditional_entry_version") == 1 and isinstance(payload.get("entries"), list):
        # Legacy regular-entry proposals are replayable; new wire schemas still
        # require an explicit nullable trigger field.
        payload = dict(payload, entries=[dict(row, trigger_price=row.get("trigger_price"))
                       if isinstance(row, dict) else row for row in payload["entries"]])
    # Stop restoration authority is checked by the economic validator only for
    # an actual widening. Bad unused metadata must not veto EXIT or tightening.
    has_stop_policy = (context.get("stop_policy") or {}).get("version") == 1
    stop_revision = payload.get("stop_revision") if has_stop_policy else None
    if has_stop_policy:
        payload = {key: value for key, value in payload.items() if key != "stop_revision"}
        schema = dict(schema, properties={key: value for key, value in schema["properties"].items() if key != "stop_revision"},
                      required=[key for key in schema["required"] if key != "stop_revision"])
    # Advisory metadata must never veto otherwise valid protective actions.
    # Keep its original value for the decision audit; the runtime ignores invalid
    # metadata and strips it before all economic validation / execution.
    has_review = context.get("review_contract_version") == 1
    review = payload.get("review") if has_review else None
    if has_review:
        payload = {key: value for key, value in payload.items() if key != "review"}
        schema = dict(schema, properties={key: value for key, value in schema["properties"].items() if key != "review"},
                      required=[key for key in schema["required"] if key != "review"])
    has_recovery = context.get("recovery_contract_version") in (1, 2)
    recovery = payload.get("recovery") if has_recovery else None
    if has_recovery:
        payload = {key: value for key, value in payload.items() if key != "recovery"}
        schema = dict(schema, properties={key: value for key, value in schema["properties"].items() if key != "recovery"},
                      required=[key for key in schema["required"] if key != "recovery"])
    if set(payload) - set(schema["properties"]):
        raise ValueError("response_unknown_fields")
    if payload.get("scenario_id") is None:
        raise ValueError("response_missing_scenario_id")
    expected = identity_fields(context)
    if type(payload.get("revision")) is not int or payload["revision"] != expected["revision"]:
        raise ValueError("response_revision_mismatch")
    if any(payload.get(key) != expected[key] for key in ("input_id", "scenario_id", "action_id")):
        raise ValueError("response_identity_mismatch")
    if not _matches(payload, schema):
        raise ValueError("response_contract_mismatch")
    if context.get("entry_contract_version") in (1, 2):
        from live.scenario_entry_contract import validate_metadata
        validate_metadata(payload, context, allow_failed_wait_template=_allow_failed_wait_template)
    if payload.get('pending_renewal') is not None:
        if context.get('entry_goal_untrusted') is True:
            raise ValueError('pending_renewal_goal_source_untrusted')
        assessment = payload.get('thesis_assessment') or {}
        if (payload['action'] != 'WAIT' or payload['cancel_entry_ids']
                or context.get('entry_contract_version') not in (1, 2)
                or assessment.get('status') != 'INTACT'
                or assessment.get('contract_id') != context['pending_renewal_offer']['contract_id']):
            raise ValueError('pending_renewal_requires_intact_original_thesis')
    normalized = dict(payload)
    normalized["entries"] = [{key: value for key, value in row.items()
                              if key != "trigger_price" or value is not None}
                             for row in payload["entries"]]
    if payload["action"] in ("WAIT", "EXIT", "REDUCE"):
        if any(payload[key] is not None for key in ("side", "hard_stop", "chase")):
            raise ValueError("response_contract_inactive_protection")
        if any(payload[key] for key in ("entries", "take_profits", "partial_stops")):
            raise ValueError("response_contract_inactive_orders")
        for key in ("side", "hard_stop", "chase"):
            del normalized[key]
    elif any(payload[key] is None for key in ("side", "hard_stop", "chase")):
        raise ValueError("response_contract_missing_protection")
    if payload['action'] == 'REDUCE':
        fraction = payload.get('reduce_fraction')
        if type(fraction) not in (int,float) or not 0 < fraction < 1 or payload['cancel_entry_ids']:
            raise ValueError('response_reduce_fraction_or_cancellation')
    elif normalized.pop('reduce_fraction', None) is not None:
        raise ValueError('response_reduce_fraction_requires_reduce')
    if has_stop_policy and payload["action"] == "ADJUST" and stop_revision is not None:
        normalized["stop_revision"] = stop_revision
    if has_review:
        normalized["review"] = review
    if has_recovery:
        normalized["recovery"] = recovery
    return normalized
