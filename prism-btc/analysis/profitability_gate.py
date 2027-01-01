"""Offline, fail-closed promotion evidence gate. Never activates a strategy.

PASS means the supplied evidence meets a predeclared review contract, not a
guarantee of future profit. Independent review must validate the evidence.
"""
from __future__ import annotations

import math
import os
import re

CHECKS = (
    "complete_market_data", "event_time_funding",
    "mark_to_market_nav", "causal_execution", "shared_capital_limits",
    "outcome_blind_selection", "future_invariance_verified",
    "fault_injection_passed", "exact_fill_linkage", "holdout_untouched",
    "all_trials_disclosed", "multiple_testing_adjusted_ci",
)
METRICS = (
    "oos_closed_trades", "forward_confirmed_trades", "oos_net_return_delta",
    "oos_net_return", "oos_net_payoff",
    "paired_return_delta_ci95_lower", "baseline_mtm_mdd", "candidate_mtm_mdd",
    "double_cost_expectancy", "positive_oos_folds", "total_oos_folds",
)


_EVENTS = ("orders", "fills", "settlements")
_HASH = re.compile(r"[0-9a-f]{64}")


def _fingerprint(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def baseline_matches(proof):
    """Compare independently captured, ordered baseline windows, never a strategy variant.

    Each digest covers the full normalized event including its identity and time.
    Source authenticity and the predeclared interval require independent review.
    """
    if not isinstance(proof, dict):
        return False
    first, last = proof.get("first_slot"), proof.get("last_slot")
    if type(first) is not int or type(last) is not int or not 0 <= first <= last:
        return False
    observed, replayed = proof.get("observed"), proof.get("replayed")
    if observed is replayed:
        return False
    for rows in (observed, replayed):
        if not isinstance(rows, list) or len(rows) != last - first + 1:
            return False
        seen: dict[str, set[str]] = {name: set() for name in _EVENTS}
        for slot, row in enumerate(rows, first):
            if (not isinstance(row, dict) or type(row.get("slot")) is not int
                    or row["slot"] != slot or not _fingerprint(row.get("inputs"))
                    or not _fingerprint(row.get("decision"))):
                return False
            for name in _EVENTS:
                events = row.get(name)
                if not isinstance(events, list):
                    return False
                for event in events:
                    if not _fingerprint(event) or event in seen[name]:
                        return False
                    seen[name].add(event)
        # A flat or entirely unfilled window cannot establish trade parity.
        if not all(seen.values()):
            return False
    return observed == replayed


def candidate_matches(baseline, proof):
    """Require complete candidate inputs and decisions against independent records.

    The caller has validated baseline parity. Decision digests include the
    request, slot and host disposition. Source authenticity still needs review.
    """
    if not isinstance(proof, dict):
        return False
    records, replay = proof.get("records"), proof.get("replayed")
    original = baseline["observed"]
    if (records is replay or not isinstance(records, list) or not isinstance(replay, list)
            or len(records) != len(original) or len(replay) != len(original)):
        return False
    prior = {row["decision"] for row in original}
    seen = set()
    for base, record, row in zip(original, records, replay):
        if not isinstance(record, dict) or not isinstance(row, dict) or record is row:
            return False
        inputs, decision = row.get("inputs"), row.get("decision")
        if (type(row.get("slot")) is not int or type(record.get("slot")) is not int
                or row["slot"] != base["slot"] or record["slot"] != base["slot"]
                or not _fingerprint(inputs) or not _fingerprint(decision)
                or record.get("inputs") != inputs or record.get("decision") != decision
                or decision in seen):
            return False
        seen.add(decision)
        source = record.get("source")
        if source == "baseline":
            if inputs != base["inputs"] or decision != base["decision"]:
                return False
        elif source not in ("fresh", "host") or decision in prior:
            return False
    return True


def evaluate(evidence):
    from analysis.scenario_twin import matches_baseline
    missing = [name for name in CHECKS if evidence.get(name) is not True]
    if not matches_baseline(evidence.get("baseline_contract")):
        missing.append("baseline_contract")
    if not baseline_matches(evidence.get("baseline_trade_parity")):
        missing.append("baseline_trade_parity")
    elif not candidate_matches(evidence["baseline_trade_parity"], evidence.get("candidate_decisions")):
        missing.append("candidate_decisions")
    # The floor belongs to the registered research environment, not the
    # candidate's own result packet. Missing configuration cannot promote.
    try:
        floor = float(os.environ.get("BTC_RESEARCH_PAYOFF_FLOOR", ""))
    except ValueError:
        floor = math.nan
    if not math.isfinite(floor) or floor <= 0:
        missing.append("payoff_floor")
    for name in METRICS:
        value = evidence.get(name)
        if isinstance(value, bool) or not isinstance(value, (int,float)) or not math.isfinite(value):
            missing.append(name)
    for name in ("oos_closed_trades", "forward_confirmed_trades", "positive_oos_folds", "total_oos_folds"):
        value = evidence.get(name)
        if name not in missing and (value < 0 or int(value) != value):
            missing.append(name)
    if missing:
        return {"status": "INSUFFICIENT", "reasons": missing, "auto_activate": False}
    if evidence["oos_closed_trades"] < 60 or evidence["forward_confirmed_trades"] < 30:
        return {"status": "INSUFFICIENT", "reasons": ["sample_size"], "auto_activate": False}
    failures = []
    if evidence["oos_net_return"] <= 0:
        failures.append("nonpositive_net_growth")
    if evidence["oos_net_payoff"] <= floor:
        failures.append("net_payoff_not_above_floor")
    if evidence["oos_net_return_delta"] <= 0 or evidence["paired_return_delta_ci95_lower"] <= 0:
        failures.append("net_improvement_not_demonstrated")
    # MDD values are positive fractions (drawdown magnitude), not signed returns.
    base, candidate = evidence["baseline_mtm_mdd"], evidence["candidate_mtm_mdd"]
    if not 0 <= candidate <= base <= 1:
        failures.append("drawdown_worse_or_invalid")
    if evidence["double_cost_expectancy"] <= 0:
        failures.append("cost_stress_failed")
    total, positive = evidence["total_oos_folds"], evidence["positive_oos_folds"]
    if total < 3 or positive > total or positive/total < 2/3:
        failures.append("subperiod_instability")
    return {"status": "REJECT" if failures else "REVIEW_READY",
            "reasons": failures, "auto_activate": False}
