import pytest

from analysis.profitability_gate import CHECKS, evaluate


@pytest.fixture(autouse=True)
def payoff_floor(monkeypatch):
    monkeypatch.setenv("BTC_RESEARCH_PAYOFF_FLOOR", "2")


def baseline():
    from copy import deepcopy
    from backtest.scenario_tape import digest
    rows = [
        dict(slot=slot, inputs=digest(["state", slot]), decision=digest(["decision", slot]),
             orders=[], fills=[], settlements=[])
        for slot in (10, 11, 12)
    ]
    rows[0]["orders"].append(digest(["order", 10]))
    rows[1]["fills"].append(digest(["entry", 11]))
    rows[2]["fills"].append(digest(["exit", 12]))
    rows[2]["settlements"].append(digest(["net", 12]))
    return dict(first_slot=10, last_slot=12, observed=rows, replayed=deepcopy(rows))


def evidence():
    from analysis.scenario_replay import contract_for
    from tests.test_scenario_operational_twin import deployment, observed_settings
    bundle = dict(start_ms=1800000000000, end_ms=1800000300000, data_hash="f"*64)
    contract = contract_for(bundle, "OHLC", 1., 10000., deployment=deployment(observed_settings()))
    parity = baseline()
    replay = [{k: r[k] for k in ("slot", "inputs", "decision")} for r in parity["observed"]]
    candidate = dict(replayed=replay, records=[dict(r, source="baseline") for r in replay])
    return {**dict.fromkeys(CHECKS, True), "baseline_contract": contract, "baseline_trade_parity": parity,
            "candidate_decisions": candidate, "oos_closed_trades": 100,
            "oos_net_return": .08, "oos_net_payoff": 3.,
            "forward_confirmed_trades": 30, "oos_net_return_delta": .05,
            "paired_return_delta_ci95_lower": .01, "baseline_mtm_mdd": .2,
            "candidate_mtm_mdd": .18, "double_cost_expectancy": .001,
            "positive_oos_folds": 3, "total_oos_folds": 3}


def test_missing_evidence_never_promotes():
    assert evaluate({})["status"] == "INSUFFICIENT"


def test_more_profit_from_more_drawdown_does_not_pass():
    assert evaluate(evidence() | {"candidate_mtm_mdd": .3})["status"] == "REJECT"


def test_no_significant_improvement_does_not_pass():
    assert evaluate(evidence() | {"paired_return_delta_ci95_lower": -.001})["status"] == "REJECT"


def test_complete_valid_evidence_only_invites_review_not_activation():
    result = evaluate(evidence())
    assert result == {"status": "REVIEW_READY", "reasons": [], "auto_activate": False}


def test_fractional_trade_count_is_invalid_evidence():
    assert evaluate(evidence() | {"forward_confirmed_trades": 30.5})["status"] == "INSUFFICIENT"


def test_hindsight_or_unverified_prefix_cannot_promote():
    for name in ("outcome_blind_selection", "future_invariance_verified"):
        assert evaluate(evidence() | {name: False})["status"] == "INSUFFICIENT"


def test_positive_growth_and_strict_net_payoff_are_required():
    assert evaluate(evidence() | {"oos_net_return": 0.})["status"] == "REJECT"
    assert evaluate(evidence() | {"oos_net_payoff": 2.})["status"] == "REJECT"
    assert evaluate(evidence() | {"oos_net_payoff": None})["status"] == "INSUFFICIENT"
    assert evaluate(evidence() | {"oos_net_payoff": 2.01})["status"] == "REVIEW_READY"


@pytest.mark.parametrize("floor", [None, "nan", "inf", "invalid", "-1", "0"])
def test_unconfigured_payoff_target_is_not_a_pass(floor, monkeypatch):
    if floor is None:
        monkeypatch.delenv("BTC_RESEARCH_PAYOFF_FLOOR")
    else:
        monkeypatch.setenv("BTC_RESEARCH_PAYOFF_FLOOR", floor)
    assert evaluate(evidence())["status"] == "INSUFFICIENT"


def test_boolean_is_not_baseline_evidence():
    assert evaluate(evidence() | {"baseline_trade_parity": True})["status"] == "INSUFFICIENT"


@pytest.mark.parametrize("field", ["inputs", "decision", "orders", "fills", "settlements"])
def test_each_replayed_event_must_match(field):
    from backtest.scenario_tape import digest
    proof = baseline()
    row = proof["replayed"][1]
    row[field] = [digest("changed")] if isinstance(row[field], list) else digest("changed")
    result = evaluate(evidence() | {"baseline_trade_parity": proof})
    assert result == {"status": "INSUFFICIENT", "reasons": ["baseline_trade_parity"],
                      "auto_activate": False}


@pytest.mark.parametrize("change", [
    lambda rows: rows.pop(0),
    lambda rows: rows.pop(),
    lambda rows: rows.reverse(),
    lambda rows: rows[1].update(slot=10),
    lambda rows: rows[1].update(slot=11.0),
    lambda rows: rows[1].update(inputs="MISSING"),
    lambda rows: rows[1].update(decision=None),
    lambda rows: rows[1].pop("fills"),
    lambda rows: rows[1].update(fills=["unknown"]),
    lambda rows: rows[2].update(fills=rows[1]["fills"]),
    lambda rows: rows[0].update(orders=[]),
    lambda rows: rows[2].update(settlements=[]),
])
def test_equal_but_incomplete_or_duplicated_windows_are_not_proof(change):
    proof = baseline()
    for key in ("observed", "replayed"):
        change(proof[key])
    assert evaluate(evidence() | {"baseline_trade_parity": proof})["status"] == "INSUFFICIENT"


def test_matching_events_in_different_order_are_not_parity():
    from backtest.scenario_tape import digest
    proof = baseline()
    proof["observed"][1]["fills"].append(digest("partial"))
    proof["replayed"][1]["fills"].insert(0, digest("partial"))
    assert evaluate(evidence() | {"baseline_trade_parity": proof})["status"] == "INSUFFICIENT"


def test_one_sided_slot_type_change_cannot_match_by_numeric_equality():
    proof = baseline()
    proof["replayed"][0]["slot"] = 10.0
    assert evaluate(evidence() | {"baseline_trade_parity": proof})["status"] == "INSUFFICIENT"


@pytest.mark.parametrize("damage", [
    {"decision_origin": "fixture"}, {"policy_profile": "current-live-v2"},
    {"decision_interval_ms": 11100000}, {"sampled_model_decision_slots_ms": [1800000000000]},
    {"source_hashes": {}}, {"deployment": None},
])
def test_synthetic_sparse_or_stale_baseline_is_insufficient(damage):
    packet = evidence()
    packet["baseline_contract"].update(damage)
    result = evaluate(packet)
    assert result["status"] == "INSUFFICIENT"
    assert "baseline_contract" in result["reasons"]


def test_baseline_only_cannot_certify_candidate_decisions():
    packet = evidence()
    packet.pop("candidate_decisions", None)
    assert evaluate(packet)["status"] == "INSUFFICIENT"


@pytest.mark.parametrize("source", ["fresh", "host"])
def test_candidate_branch_needs_its_own_matching_record(source):
    from backtest.scenario_tape import digest
    packet = evidence()
    proof = packet["candidate_decisions"]
    change = dict(inputs=digest("changed account"), decision=digest("new decision"))
    proof["replayed"][1].update(change)
    assert evaluate(packet)["status"] == "INSUFFICIENT"
    proof["records"][1].update(change, source=source)
    assert evaluate(packet)["status"] == "REVIEW_READY"


@pytest.mark.parametrize("fault", ["gap", "source", "stale", "copied", "alias", "duplicate", "order"])
def test_invalid_candidate_coverage(fault):
    from backtest.scenario_tape import digest
    packet = evidence()
    proof = packet["candidate_decisions"]
    records, replay = proof["records"], proof["replayed"]
    if fault == "gap":
        records.pop()
    elif fault == "source":
        records[0].update(source="price_only")
    elif fault in ("stale", "copied"):
        replay[1]["inputs"] = records[1]["inputs"] = digest("different balance")
        if fault == "copied":
            records[1]["source"] = "fresh"
    elif fault == "alias":
        proof["replayed"] = records
    elif fault == "duplicate":
        records[1]["decision"] = replay[1]["decision"] = records[0]["decision"]
    else:
        records.reverse()
    assert evaluate(packet)["status"] == "INSUFFICIENT"
