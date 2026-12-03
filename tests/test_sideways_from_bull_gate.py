"""Regular first buys pause while the previous session is sideways right after a bull run (KR/US, 2026-12-03)."""
from datetime import date

import pandas as pd
import pytest

from cores import data_prefetch as DP
from cores.buy_gate import evaluate_production_buy_gate
from prism_core import skip_reasons as SR
from prism_core.sideways_from_bull import sideways_from_bull, walk_back_labels

CODE = "sideways_from_bull_first_buy"


@pytest.mark.parametrize("labels,expected", [
    (["moderate_bear", "strong_bull", "sideways", "sideways"], True),
    (["moderate_bull", "sideways"], True),
    (["strong_bull", "moderate_bear", "sideways", "sideways"], False),   # sideways began after a bear label
    (["sideways", "moderate_bull"], False),                             # previous session not sideways
    (["strong_bull", "strong_bear"], False),
    (["sideways", "sideways"], None),                                   # run start not found
    ([None, "sideways"], None),                                         # label before the run unknown
    (["strong_bull", None], None),
    ([], None),
])
def test_pure_flag(labels, expected):
    assert sideways_from_bull(labels) is expected


def test_walk_back_stops_at_the_run_start_and_is_bounded():
    series = ["strong_bear"] * 5 + ["moderate_bull"] + ["sideways"] * 3
    seen = []
    labels = walk_back_labels(lambda i: seen.append(i) or series[i], len(series))
    assert labels == ["moderate_bull", "sideways", "sideways", "sideways"] and seen == [8, 7, 6, 5]
    long_run = walk_back_labels(lambda i: "sideways", 1000, lookback=10)
    assert len(long_run) == 10 and sideways_from_bull(long_run) is None


def _gate(**kw):
    scenario = {"buy_score": 8, "min_score": 5, "target_price": 115.0, "stop_loss": 95.0,
                "risk_reward_ratio": 3.0, "market_condition": "sideways"}
    return evaluate_production_buy_gate(scenario, current_price=100.0, market_regime="sideways", **kw)


def _codes(result):
    return {item["code"] for item in result["hard_findings"]}


@pytest.mark.parametrize("market", ["KR", "US"])
def test_gate_blocks_only_regular_first_buys(monkeypatch, market):
    monkeypatch.delenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", raising=False)   # default KR,US
    plain = _gate(market=market)
    blocked = _gate(market=market, sideways_from_bull=True)
    assert plain["allowed"] and plain["sideways_from_bull"] is None
    assert not blocked["allowed"] and _codes(blocked) == {CODE}
    # nothing else changes: the same findings apart from the new code
    assert [f for f in blocked["findings"] if f["code"] != CODE] == plain["findings"]
    for extra in ({"is_add": True}, {"score_exempt": True, "t1_exempt": True}):
        assert _gate(market=market, sideways_from_bull=True, **extra)["allowed"]
    for flag in (False, None):
        result = _gate(market=market, sideways_from_bull=flag)
        assert result["allowed"] and result["sideways_from_bull"] is flag
    assert SR.gate_numbers(blocked)["sideways_from_bull"] is True
    assert SR.gate_numbers(plain)["sideways_from_bull"] is None
    assert SR.decision_fields(ai_entry=True, gate=blocked)["skip_reason_codes"] == ["DETERMINISTIC_GATE"]


@pytest.mark.parametrize("switch,market,blocks", [("", "KR", False), ("", "US", False), ("KR", "US", False),
                                                  ("US", "US", True), (" kr ", "KR", True)])
def test_switch(monkeypatch, switch, market, blocks):
    monkeypatch.setenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", switch)
    assert (CODE in _codes(_gate(market=market, sideways_from_bull=True))) is blocks


def test_kr_labels_use_completed_sessions_and_production_windows(monkeypatch):
    days = pd.bdate_range("2025-01-01", "2026-12-03")
    frame = pd.DataFrame({"Close": range(1, len(days) + 1)}, index=days)
    import cores.market_data as MD
    monkeypatch.setattr(MD, "get_index_ohlcv_by_date", lambda start, end, ticker: frame[frame.index >= start])
    labels_by_last = {days[-2]: "sideways", days[-3]: "sideways", days[-4]: "moderate_bull"}
    windows = []

    def fake_regime(ohlcv):
        keys = sorted(ohlcv)
        windows.append((keys[0], keys[-1]))
        return {"market_regime": labels_by_last.get(pd.Timestamp(keys[-1]), "strong_bear")}

    monkeypatch.setattr(DP, "_compute_kr_regime", fake_regime)
    labels = DP.kr_regime_labels_before(date(2026, 12, 3))
    assert labels == ["moderate_bull", "sideways", "sideways"] and sideways_from_bull(labels) is True
    assert windows[0][1] == "2026-12-02"          # today's forming bar is excluded
    assert windows[0][0] == "2026-03-27"          # 250 calendar days ending on the session, like the live prefetch
    # a fetch that cannot cover the production window stays unknown
    monkeypatch.setattr(MD, "get_index_ohlcv_by_date", lambda start, end, ticker: frame[frame.index >= "2026-06-01"])
    assert sideways_from_bull(DP.kr_regime_labels_before(date(2026, 12, 3))) is None


_SCENARIO = {"decision": "Enter", "buy_score": 8, "min_score": 5, "entry_price": 100, "target_price": 115,
             "stop_loss": 95, "risk_reward_ratio": 3, "expected_return_pct": 15, "expected_loss_pct": 5,
             "market_condition": "sideways"}


def _kr_agent(monkeypatch, labels_fn):
    from cores import regime_policy
    from stock_tracking_agent import StockTrackingAgent

    monkeypatch.delenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", raising=False)
    monkeypatch.setattr(DP, "kr_regime_labels_before", labels_fn)
    monkeypatch.setattr(regime_policy, "get_market_pulse_state", lambda market: "UPTREND")
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent._buy_floor_regime = lambda: "sideways"
    return agent


def test_kr_wrapper_computes_the_flag_once_and_every_recheck_sees_it(monkeypatch):
    calls = []
    agent = _kr_agent(monkeypatch, lambda: calls.append(1) or ["strong_bull", "sideways"])
    first = agent._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8)
    assert not first["allowed"] and CODE in _codes(first) and first["sideways_from_bull"] is True
    with pytest.raises(ValueError, match="broker quote gate"):
        agent._buy_quote_validator(dict(_SCENARIO))(100)
    assert agent._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8, is_add=True)["allowed"]
    assert calls == [1]


def test_kr_wrapper_unknown_labels_do_not_block(monkeypatch):
    def down():
        raise RuntimeError("provider down")
    agent = _kr_agent(monkeypatch, down)
    result = agent._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8)
    assert result["allowed"] and result["sideways_from_bull"] is None
