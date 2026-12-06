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
                 "BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS"):
        monkeypatch.delenv(name, raising=False)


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
