import pytest

from analysis.profitability_gate import CHECKS, evaluate


@pytest.fixture(autouse=True)
def payoff_floor(monkeypatch):
    monkeypatch.setenv("BTC_RESEARCH_PAYOFF_FLOOR", "2")


def evidence():
    return {**dict.fromkeys(CHECKS, True), "oos_closed_trades": 100,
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
