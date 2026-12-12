"""US extended-bull first-buy gate: the label fetch also carries the S&P 500 closes; unknown stays unknown."""
import os
import sys
import types
from datetime import date

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cores.data_prefetch as dp  # noqa: E402
import test_us_stock_tracking_agent_process_reports as base  # noqa: E402
from prism_core import deceptive_bull as D  # noqa: E402

DAYS = pd.bdate_range("2024-06-01", "2026-12-03", tz="America/New_York")
CODE = "extended_bull_first_buy"
SCENARIO = {"decision": "entry", "buy_score": 8, "min_score": 5, "entry_price": 100, "target_price": 115,
            "stop_loss": 95, "risk_reward_ratio": 3, "expected_return_pct": 15, "expected_loss_pct": 5,
            "market_condition": "moderate_bull"}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    for name in ("BUY_GATE_EXTENDED_BULL_MARKETS", "BUY_GATE_EXTENDED_BULL_MIN_RETURN",
                 "BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", "BUY_GATE_BEAR_RALLY_MARKETS"):
        monkeypatch.delenv(name, raising=False)
    # The 120-session-return tests below are the rollback path; the default measure has its own test at the end.
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MEASURE", "return120")


def _client(frames):
    def get_ohlcv(symbol, start, end, interval):
        df = frames.get(symbol)
        return pd.DataFrame() if df is None else df[(df.index >= pd.Timestamp(start, tz=df.index.tz))
                                                    & (df.index < pd.Timestamp(end, tz=df.index.tz))]
    return types.SimpleNamespace(get_ohlcv=get_ohlcv)


def _frame(closes=None):
    return pd.DataFrame({"close": np.linspace(100, 200, len(DAYS)) if closes is None else closes, "volume": 1e9},
                        index=DAYS)


def test_us_labels_carry_the_completed_sp500_closes(monkeypatch):
    sp = _frame()
    monkeypatch.setattr(dp, "_get_us_data_client", lambda: _client({"^GSPC": sp, "^IXIC": _frame()}))
    monkeypatch.setattr(dp, "_compute_us_regime", lambda *a: {"market_regime": "strong_bull"})
    labels = dp.us_regime_labels_before(date(2026, 12, 3))
    assert labels == ["strong_bull"] and labels.last_session == DAYS[-2].date()       # today's bar excluded
    assert labels.index_closes[-1] == pytest.approx(sp["close"].iloc[-2])
    assert D.index_return(labels.index_closes) == pytest.approx(sp["close"].iloc[-2] / sp["close"].iloc[-122] - 1)
    # the same fetch (900 calendar days) fills both 200-session averages of the long-bear first buy
    assert len(labels.index_closes) >= 600 and D.long_bear(labels.index_closes) is False
    # a missing last close leaves the return unknown instead of using an older close
    holed = sp.copy()
    holed.loc[DAYS[-2], "close"] = np.nan
    monkeypatch.setattr(dp, "_get_us_data_client", lambda: _client({"^GSPC": holed, "^IXIC": _frame()}))
    assert dp.us_regime_labels_before(date(2026, 12, 3)).index_closes is None
    monkeypatch.setattr(dp, "_get_us_data_client", lambda: _client({"^GSPC": sp}))    # no NASDAQ: no labels
    empty = dp.us_regime_labels_before(date(2026, 12, 3))
    assert empty == [] and empty.index_closes is None


def _agent(monkeypatch, labels_fn, regime="moderate_bull"):
    monkeypatch.setattr(dp, "us_regime_labels_before", labels_fn)
    agent = base.USStockTrackingAgent.__new__(base.USStockTrackingAgent)
    agent._buy_floor_regime = lambda: regime
    monkeypatch.setattr(agent._regime_policy_mod(), "get_market_pulse_state", lambda market: "UPTREND")
    return agent


def _labels(*labels, gain=None):
    out = D.SessionLabels(labels)
    out.last_session = DAYS[-2].date()
    out.index_closes = None if gain is None else [100.0] * 120 + [100.0 * (1 + gain)]
    return out


def test_us_wrapper_blocks_regular_first_buys_from_one_label_fetch(monkeypatch):
    calls = []
    agent = _agent(monkeypatch, lambda: calls.append(1) or _labels("sideways", "moderate_bull", gain=0.09))
    blocked = agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert not blocked["allowed"] and {f["code"] for f in blocked["hard_findings"]} == {CODE}
    assert blocked["extended_bull"] is True and blocked["index_return_120d"] == pytest.approx(0.09)
    assert blocked["sideways_from_bull"] is False and blocked["narrow_bull"] is None
    with pytest.raises(ValueError, match="broker quote gate"):
        agent._buy_quote_validator(SCENARIO, score_override=8)(100)
    assert agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8, is_add=True)["allowed"]
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MARKETS", "")
    assert agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)["allowed"]
    assert calls == [1]


@pytest.mark.parametrize("labels,flag,value", [
    (_labels("moderate_bull", gain=0.0699), False, 0.0699),
    (_labels("sideways", gain=0.20), False, 0.20),
    (_labels(None, gain=0.20), None, 0.20),
    (_labels("strong_bull"), None, None),                          # no closes
    (["strong_bull"], None, None),                                 # a plain label list carries no closes
    (_labels(gain=0.20), None, 0.20),
])
def test_us_wrapper_unknown_or_not_extended_does_not_block(monkeypatch, labels, flag, value):
    agent = _agent(monkeypatch, lambda: labels)
    result = agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert result["allowed"] and result["extended_bull"] is flag
    assert result["index_return_120d"] == (None if value is None else pytest.approx(value))


def test_us_wrapper_failure_stays_unknown_and_the_limit_is_configurable(monkeypatch):
    def down():
        raise RuntimeError("provider down")
    result = _agent(monkeypatch, down)._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert result["allowed"] and result["extended_bull"] is None and result["index_return_120d"] is None
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MIN_RETURN", "0.10")
    result = _agent(monkeypatch, lambda: _labels("strong_bull", gain=0.09))._evaluate_production_buy_gate(
        SCENARIO, 100, score_override=8)
    assert result["allowed"] and result["extended_bull"] is False


# ---------------------------------------------------------------- bear-rally first buy (gate, 2026-12-09)

def test_us_wrapper_bear_rally_shares_the_label_fetch(monkeypatch):
    calls = []
    falling = [300 - 0.5 * i for i in range(221)]          # 200-session average lower than 20 sessions earlier

    def labels():
        calls.append(1)
        out = D.SessionLabels(["sideways", "moderate_bull"])
        out.last_session, out.index_closes = DAYS[-2].date(), falling
        return out
    agent = _agent(monkeypatch, labels)
    blocked = agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert not blocked["allowed"] and {f["code"] for f in blocked["hard_findings"]} == {"bear_rally_first_buy"}
    assert blocked["bear_rally"] is True and blocked["index_ma200_change_20"] < 0
    assert blocked["extended_bull"] is False                # the same closes are down over 120 sessions
    assert agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8, is_add=True)["allowed"]
    monkeypatch.setenv("BUY_GATE_BEAR_RALLY_MARKETS", "")
    off = agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert off["allowed"] and off["bear_rally"] is True     # switched off: still recorded
    assert calls == [1]                                     # one fetch for every first-buy gate


def _with_closes(closes, label):
    out = D.SessionLabels([label])
    out.last_session, out.index_closes = DAYS[-2].date(), closes
    return out


@pytest.mark.parametrize("labels,flag", [
    (_labels("moderate_bull", gain=0.20), None),           # 121 closes: no 200-session average yet
    (_with_closes([200 + 0.5 * i for i in range(221)], "moderate_bull"), False),   # the average is rising
    (_with_closes([300 - 0.5 * i for i in range(221)], "sideways"), False),        # not a bull label
    (["moderate_bull"], None),                             # a plain label list carries no closes
])
def test_us_wrapper_bear_rally_unknown_or_rising_does_not_block(monkeypatch, labels, flag):
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MARKETS", "")    # these rising closes are also 'extended' (12/6 gate)
    result = _agent(monkeypatch, lambda: labels)._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert result["allowed"] and result["bear_rally"] is flag


# ---------------------------------------------------------------- long-bear first buy (size rule, not a gate)

FALLING = [300 - 0.5 * i for i in range(221)]
NO_READING = {"long_bear": None, "index_vs_ma200": None, "ma200_change_20": None}


def _index(closes, *labels):
    out = D.SessionLabels(labels or ("moderate_bear",))
    out.last_session, out.index_closes = DAYS[-2].date(), closes
    return out


@pytest.fixture
def long_bear_on(monkeypatch):
    for name in ("LONG_BEAR_FIRST_BUY_HALF_MARKETS", "LONG_BEAR_FIRST_BUY_FACTOR", "MICRO_SPLIT_LIVE_MARKETS"):
        monkeypatch.delenv(name, raising=False)     # the root conftest turns the rule off for other tests
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")


def test_us_long_bear_reading_shares_the_label_fetch_and_never_gates(monkeypatch, long_bear_on):
    calls = []
    agent = _agent(monkeypatch, lambda: calls.append(1) or _index(FALLING), regime="moderate_bear")
    gate = agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    state = agent._long_bear_first_buy_input()
    assert state == {"long_bear": True, "index_vs_ma200": pytest.approx(FALLING[-1] / (sum(FALLING[-200:]) / 200) - 1),
                     "ma200_change_20": pytest.approx(sum(FALLING[-200:]) / sum(FALLING[-220:-20]) - 1)}
    assert agent._long_bear_first_buy_input() is state and calls == [1]
    # the gate result is the one of the same session without the rule
    monkeypatch.setenv("LONG_BEAR_FIRST_BUY_HALF_MARKETS", "")
    plain = _agent(monkeypatch, lambda: _index(FALLING), regime="moderate_bear")
    assert plain._long_bear_first_buy_input() is None
    assert gate == plain._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert gate["extended_bull"] is False and not any("long_bear" in key for key in gate)


@pytest.mark.parametrize("closes", [FALLING[1:], None])            # 220 closes, or the last close missing
def test_us_long_bear_reading_unknown_history_stays_none(monkeypatch, long_bear_on, closes):
    assert _agent(monkeypatch, lambda: _index(closes))._long_bear_first_buy_input() == NO_READING


def test_us_long_bear_reading_failure_is_unknown_and_off_reads_nothing(monkeypatch, long_bear_on):
    calls = []

    def down():
        calls.append(1)
        raise RuntimeError("provider down")
    assert _agent(monkeypatch, down)._long_bear_first_buy_input() == NO_READING and calls == [1]
    rising = _index([100.0 + i for i in range(221)])
    assert _agent(monkeypatch, lambda: rising)._long_bear_first_buy_input()["long_bear"] is False
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "false")         # legacy full-slot entries are not resized
    assert _agent(monkeypatch, down)._long_bear_first_buy_input() is None
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    monkeypatch.setenv("LONG_BEAR_FIRST_BUY_HALF_MARKETS", "KR")    # the switch does not list US
    assert _agent(monkeypatch, down)._long_bear_first_buy_input() is None and calls == [1]


def test_us_wrapper_sustained_bear_rests_reentries_too(monkeypatch):
    slide = [300 - 0.4 * i for i in range(400)]             # months below a falling average, fresh lows

    def labels():
        out = D.SessionLabels(["moderate_bear", "moderate_bear"])
        out.last_session, out.index_closes = DAYS[-2].date(), slide
        return out
    agent = _agent(monkeypatch, labels)
    blocked = agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert not blocked["allowed"] and {f["code"] for f in blocked["hard_findings"]} == {"sustained_bear_buy"}
    assert blocked["sustained_bear"] is True and blocked["bear_rally"] is False
    assert agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8, is_add=True)["allowed"]
    monkeypatch.setenv("BUY_GATE_SUSTAINED_BEAR_MARKETS", "")
    assert agent._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)["allowed"]


def test_us_wrapper_default_measure_is_the_200_session_average(monkeypatch):
    monkeypatch.delenv("BUY_GATE_EXTENDED_BULL_MEASURE", raising=False)
    monkeypatch.delenv("BUY_GATE_EXTENDED_BULL_MIN_MA200_GAP", raising=False)

    def labels(last):
        out = D.SessionLabels(["sideways", "moderate_bull"])
        out.last_session, out.index_closes = DAYS[-2].date(), [100.0] * 199 + [last]
        return out
    blocked = _agent(monkeypatch, lambda: labels(110.0))._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert not blocked["allowed"] and {f["code"] for f in blocked["hard_findings"]} == {CODE}
    assert blocked["index_vs_ma200"] == pytest.approx(110 / 100.05 - 1)            # 9.95 % above the average
    kept = _agent(monkeypatch, lambda: labels(108.5))._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)
    assert kept["allowed"] and kept["extended_bull"] is False                       # 8.45 %: under the 8.8 % limit
    assert kept["index_return_120d"] == pytest.approx(0.085)                        # the old measure would have rested it
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MIN_MA200_GAP", "0.12")
    assert _agent(monkeypatch, lambda: labels(110.0))._evaluate_production_buy_gate(SCENARIO, 100, score_override=8)["allowed"]

