"""Regular first buys pause after a narrow bull session (KR) or an extended bull session (US), 2026-12-06."""
import json
from datetime import date

import pandas as pd
import pytest

from cores import data_prefetch as DP
from cores.buy_gate import evaluate_production_buy_gate
from prism_core import deceptive_bull as D
from prism_core import market_breadth as B
from prism_core import skip_reasons as SR

NARROW, EXTENDED = "narrow_bull_first_buy", "extended_bull_first_buy"
SWITCHES = ("BUY_GATE_NARROW_BULL_MARKETS", "BUY_GATE_EXTENDED_BULL_MARKETS", "BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS",
            "BUY_GATE_NARROW_BULL_MAX_BREADTH", "BUY_GATE_EXTENDED_BULL_MIN_RETURN")


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("label,breadth,expected", [
    ("strong_bull", 0.5399, True),
    ("moderate_bull", 0.5399, True),
    ("moderate_bull", 0.54, False),          # the limit itself is not narrow
    ("sideways", 0.30, False),               # not a bull label
    ("parabolic", 0.30, False),
    (None, 0.30, None),
    ("strong_bull", None, None),
    ("sideways", None, None),
])
def test_narrow_bull(label, breadth, expected):
    assert D.narrow_bull(label, breadth, 0.54) is expected


def _closes(gain, sessions=120):
    return [100.0] * sessions + [100.0 * (1 + gain)]


@pytest.mark.parametrize("label,closes,expected", [
    ("strong_bull", _closes(0.0701), True),
    ("moderate_bull", _closes(0.0701), True),
    ("moderate_bull", _closes(0.0699), False),
    ("sideways", _closes(0.20), False),
    (None, _closes(0.20), None),
    ("strong_bull", _closes(0.20)[1:], None),    # 120 closes: no close 120 sessions earlier
    ("strong_bull", None, None),
])
def test_extended_bull(label, closes, expected):
    assert D.extended_bull(label, closes, 120, 0.07) is expected


def test_extended_bull_limit_itself_is_not_extended():
    closes = [100.0] * 120 + [125.0]                 # exactly +25 % in floating point
    assert D.extended_bull("strong_bull", closes, 120, 0.25) is False
    assert D.extended_bull("strong_bull", closes, 120, 0.2499) is True


def test_index_return_uses_the_close_120_sessions_earlier():
    closes = [50.0] + [100.0] + [1.0] * 119 + [110.0]
    assert D.index_return(closes) == pytest.approx(0.10)
    assert D.index_return(closes[1:]) == pytest.approx(0.10) and D.index_return(closes[2:]) is None


def test_limits_come_from_the_environment(monkeypatch):
    assert (D.narrow_bull_max_breadth(), D.extended_bull_min_return()) == (0.54, 0.07)
    monkeypatch.setenv("BUY_GATE_NARROW_BULL_MAX_BREADTH", "0.5")
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MIN_RETURN", "not a number")
    assert (D.narrow_bull_max_breadth(), D.extended_bull_min_return()) == (0.5, 0.07)


def _gate(**kw):
    scenario = {"buy_score": 8, "min_score": 5, "target_price": 115.0, "stop_loss": 95.0,
                "risk_reward_ratio": 3.0, "market_condition": "moderate_bull"}
    return evaluate_production_buy_gate(scenario, current_price=100.0, market_regime="moderate_bull", **kw)


def _codes(result):
    return {item["code"] for item in result["hard_findings"]}


@pytest.mark.parametrize("market,other,code,inputs", [
    ("KR", "US", NARROW, {"narrow_bull": True, "market_breadth": 0.51}),
    ("US", "KR", EXTENDED, {"extended_bull": True, "index_return_120d": 0.09}),
])
def test_gate_blocks_only_regular_first_buys_of_its_market(monkeypatch, market, other, code, inputs):
    flag, value = list(inputs)
    plain = _gate(market=market)
    blocked = _gate(market=market, **inputs)
    assert plain["allowed"] and plain[flag] is None and plain[value] is None
    assert not blocked["allowed"] and _codes(blocked) == {code}
    assert blocked[flag] is True and blocked[value] == inputs[value]
    # nothing else changes: the same findings apart from the new code
    assert [f for f in blocked["findings"] if f["code"] != code] == plain["findings"]
    for extra in ({"is_add": True}, {"score_exempt": True, "t1_exempt": True}):
        assert _gate(market=market, **inputs, **extra)["allowed"]
    assert _gate(market=other, **inputs)["allowed"]                     # default switch: this market only
    for unknown in (False, None):
        result = _gate(market=market, **{flag: unknown, value: None})
        assert result["allowed"] and result[flag] is unknown and result[value] is None
    numbers = SR.gate_numbers(blocked)
    assert numbers[flag] is True and numbers[value] == inputs[value] and code in numbers["gate_hard_codes"]
    assert SR.gate_numbers(plain)[flag] is None and SR.gate_numbers(plain)[value] is None
    assert SR.decision_fields(ai_entry=True, gate=blocked)["skip_reason_codes"] == ["DETERMINISTIC_GATE"]
    monkeypatch.setenv(f"BUY_GATE_{'NARROW' if market == 'KR' else 'EXTENDED'}_BULL_MARKETS", "")
    off = _gate(market=market, **inputs)
    assert off["allowed"] and off[flag] is True                         # switched off: recorded, never a block


def test_the_sideways_gate_is_unchanged_next_to_the_new_ones(monkeypatch):
    both = _gate(market="KR", sideways_from_bull=True, narrow_bull=True, market_breadth=0.5)
    assert _codes(both) == {"sideways_from_bull_first_buy", NARROW}
    assert _codes(_gate(market="US", sideways_from_bull=True, narrow_bull=True)) == {"sideways_from_bull_first_buy"}
    monkeypatch.setenv("BUY_GATE_NARROW_BULL_MARKETS", "KR,US")
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MARKETS", "kr")
    assert _codes(_gate(market="US", narrow_bull=True)) == {NARROW}
    assert _codes(_gate(market="KR", extended_bull=True)) == {EXTENDED}


def test_kr_labels_carry_the_last_completed_session(monkeypatch):
    days = pd.bdate_range("2025-01-01", "2026-12-04")
    frame = pd.DataFrame({"Close": range(1, len(days) + 1)}, index=days)
    import cores.market_data as MD
    monkeypatch.setattr(MD, "get_index_ohlcv_by_date", lambda start, end, ticker: frame[frame.index >= start])
    monkeypatch.setattr(DP, "_compute_kr_regime", lambda ohlcv: {"market_regime": "moderate_bull"})
    labels = DP.kr_regime_labels_before(date(2026, 12, 4))
    assert labels == ["moderate_bull"] and labels.last_session == date(2026, 12, 3)   # today's bar excluded
    monkeypatch.setattr(MD, "get_index_ohlcv_by_date", lambda start, end, ticker: pd.DataFrame())
    empty = DP.kr_regime_labels_before(date(2026, 12, 4))
    assert empty == [] and empty.last_session is None


_SCENARIO = {"decision": "Enter", "buy_score": 8, "min_score": 5, "entry_price": 100, "target_price": 115,
             "stop_loss": 95, "risk_reward_ratio": 3, "expected_return_pct": 15, "expected_loss_pct": 5,
             "market_condition": "moderate_bull"}


def _kr_agent(monkeypatch, tmp_path, labels_fn, breadth):
    from cores import regime_policy
    from stock_tracking_agent import StockTrackingAgent

    path = tmp_path / "market_breadth_kr.json"
    path.write_text(json.dumps(breadth), encoding="utf-8")
    monkeypatch.setattr(B, "PATH", path)
    monkeypatch.setattr(DP, "kr_regime_labels_before", labels_fn)
    monkeypatch.setattr(regime_policy, "get_market_pulse_state", lambda market: "UPTREND")
    agent = StockTrackingAgent.__new__(StockTrackingAgent)
    agent._buy_floor_regime = lambda: "moderate_bull"
    return agent


def _labels(*labels, last_session=date(2026, 12, 3)):
    out = D.SessionLabels(labels)
    out.last_session = last_session
    return out


def test_kr_wrapper_reads_the_previous_session_breadth_once(monkeypatch, tmp_path):
    calls = []
    agent = _kr_agent(monkeypatch, tmp_path, lambda: calls.append(1) or _labels("sideways", "moderate_bull"),
                      {"2026-12-03": {"share": 0.5312, "above": 229, "total": 431}})
    first = agent._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8)
    assert not first["allowed"] and _codes(first) == {NARROW}
    assert first["narrow_bull"] is True and first["market_breadth"] == 0.5312 and first["sideways_from_bull"] is False
    with pytest.raises(ValueError, match="broker quote gate"):
        agent._buy_quote_validator(dict(_SCENARIO))(100)
    assert agent._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8, is_add=True)["allowed"]
    assert calls == [1]                                     # one label fetch serves both first-buy gates


@pytest.mark.parametrize("labels,breadth,flag,value", [
    (_labels("moderate_bull"), {"2026-12-02": {"share": 0.40}}, None, None),            # only an older day: unknown
    (_labels("moderate_bull"), {"2026-12-03": {"share": 0.60}}, False, 0.60),
    (_labels("sideways"), {"2026-12-03": {"share": 0.40}}, False, 0.40),
    (_labels(None), {"2026-12-03": {"share": 0.40}}, None, 0.40),
    (["moderate_bull"], {"2026-12-03": {"share": 0.40}}, None, None),                   # no session date
    (_labels(), {"2026-12-03": {"share": 0.40}}, None, 0.40),
])
def test_kr_wrapper_unknown_or_wide_does_not_block(monkeypatch, tmp_path, labels, breadth, flag, value):
    agent = _kr_agent(monkeypatch, tmp_path, lambda: labels, breadth)
    result = agent._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8)
    assert result["allowed"] and result["narrow_bull"] is flag and result["market_breadth"] == value


def test_kr_wrapper_failures_stay_unknown_and_the_switch_skips_the_work(monkeypatch, tmp_path):
    def down():
        raise RuntimeError("provider down")
    agent = _kr_agent(monkeypatch, tmp_path, down, {})
    result = agent._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8)
    assert result["allowed"] and result["narrow_bull"] is None and result["market_breadth"] is None

    broken = _kr_agent(monkeypatch, tmp_path, lambda: _labels("moderate_bull"), {})
    (tmp_path / "market_breadth_kr.json").write_text("{not json", encoding="utf-8")
    assert broken._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8)["narrow_bull"] is None

    monkeypatch.setenv("BUY_GATE_NARROW_BULL_MARKETS", "")
    monkeypatch.setenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", "")
    calls = []
    off = _kr_agent(monkeypatch, tmp_path, lambda: calls.append(1) or _labels("moderate_bull"),
                    {"2026-12-03": {"share": 0.40}})
    result = off._evaluate_production_buy_gate(dict(_SCENARIO), 100, score_override=8)
    assert result["allowed"] and result["narrow_bull"] is None and calls == []
