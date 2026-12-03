"""US labels for the sideways-from-bull first-buy gate: completed sessions, the production window, unknown stays unknown."""
import os
import sys
import types
from datetime import date

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cores.data_prefetch as dp  # noqa: E402
from prism_core.sideways_from_bull import sideways_from_bull  # noqa: E402

DAYS = pd.bdate_range("2024-06-01", "2026-12-03", tz="America/New_York")


def _client(frames):
    def get_ohlcv(symbol, start, end, interval):
        df = frames.get(symbol)
        return pd.DataFrame() if df is None else df[(df.index >= pd.Timestamp(start, tz=df.index.tz))
                                                    & (df.index < pd.Timestamp(end, tz=df.index.tz))]
    return types.SimpleNamespace(get_ohlcv=get_ohlcv)


def _frame(start=None):
    df = pd.DataFrame({"close": np.linspace(100, 200, len(DAYS)), "volume": 1e9}, index=DAYS)
    return df if start is None else df[df.index >= pd.Timestamp(start, tz="America/New_York")]


def test_us_labels_walk_back_over_completed_sessions(monkeypatch):
    frames = {"^GSPC": _frame(), "^IXIC": _frame(), "^VIX": _frame()}
    monkeypatch.setattr(dp, "_get_us_data_client", lambda: _client(frames))
    by_last = {DAYS[-2]: "sideways", DAYS[-3]: "strong_bull"}
    windows = []

    def fake(sp, nd, vix):
        windows.append((sp.index[0], sp.index[-1], nd.index[-1], vix.index[-1]))
        return {"market_regime": by_last.get(sp.index[-1], "moderate_bear")}

    monkeypatch.setattr(dp, "_compute_us_regime", fake)
    labels = dp.us_regime_labels_before(date(2026, 12, 3))
    assert labels == ["strong_bull", "sideways"] and sideways_from_bull(labels) is True
    first, last, nd_last, vix_last = windows[0]
    assert last == nd_last == vix_last == DAYS[-2]                       # today's bar excluded
    assert first >= DAYS[-2] - pd.Timedelta(days=dp.US_REGIME_WINDOW_DAYS)  # the live prefetch window


def test_us_labels_unknown_without_nasdaq_or_full_window(monkeypatch):
    monkeypatch.setattr(dp, "_compute_us_regime", lambda *a: {"market_regime": "sideways"})
    monkeypatch.setattr(dp, "_get_us_data_client", lambda: _client({"^GSPC": _frame()}))
    assert dp.us_regime_labels_before(date(2026, 12, 3)) == []
    short = {"^GSPC": _frame("2026-06-01"), "^IXIC": _frame("2026-06-01")}
    monkeypatch.setattr(dp, "_get_us_data_client", lambda: _client(short))
    assert sideways_from_bull(dp.us_regime_labels_before(date(2026, 12, 3))) is None


def test_us_labels_run_the_real_regime_function(monkeypatch):
    frames = {"^GSPC": _frame(), "^IXIC": _frame()}
    monkeypatch.setattr(dp, "_get_us_data_client", lambda: _client(frames))
    labels = dp.us_regime_labels_before(date(2026, 12, 3))
    assert labels and labels[-1] in {"strong_bull", "moderate_bull", "sideways", "moderate_bear", "strong_bear"}


def test_us_wrapper_blocks_regular_first_buys_once_computed(monkeypatch):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import test_us_stock_tracking_agent_process_reports as base

    calls = []
    monkeypatch.delenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", raising=False)
    monkeypatch.setattr(dp, "us_regime_labels_before", lambda: calls.append(1) or ["moderate_bull", "sideways"])
    agent = base.USStockTrackingAgent.__new__(base.USStockTrackingAgent)
    agent._buy_floor_regime = lambda: "sideways"
    monkeypatch.setattr(agent._regime_policy_mod(), "get_market_pulse_state", lambda market: "UPTREND")
    scenario = {"decision": "entry", "buy_score": 8, "min_score": 5, "entry_price": 100, "target_price": 115,
                "stop_loss": 95, "risk_reward_ratio": 3, "expected_return_pct": 15, "expected_loss_pct": 5,
                "market_condition": "sideways"}
    blocked = agent._evaluate_production_buy_gate(scenario, 100, score_override=8)
    assert not blocked["allowed"] and blocked["sideways_from_bull"] is True
    assert "sideways_from_bull_first_buy" in {f["code"] for f in blocked["hard_findings"]}
    with pytest.raises(ValueError, match="broker quote gate"):
        agent._buy_quote_validator(scenario, score_override=8)(100)
    assert agent._evaluate_production_buy_gate(scenario, 100, score_override=8, is_add=True)["allowed"]
    monkeypatch.setenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", "KR")
    assert agent._evaluate_production_buy_gate(scenario, 100, score_override=8)["allowed"]
    assert calls == [1]
