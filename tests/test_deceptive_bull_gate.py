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

NARROW, EXTENDED, BEAR_RALLY = "narrow_bull_first_buy", "extended_bull_first_buy", "bear_rally_first_buy"
SWITCHES = ("BUY_GATE_NARROW_BULL_MARKETS", "BUY_GATE_EXTENDED_BULL_MARKETS", "BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS",
            "BUY_GATE_NARROW_BULL_MAX_BREADTH", "BUY_GATE_EXTENDED_BULL_MIN_RETURN", "BUY_GATE_BEAR_RALLY_MARKETS")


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


# ---------------------------------------------------------------- bear-rally first buy (US, 2026-12-09)

def _trend(step, n=221, start=300.0):
    """n closes moving by ``step`` a session: step < 0 makes the 200-session average lower than 20 sessions earlier."""
    return [start + step * i for i in range(n)]


@pytest.mark.parametrize("label,closes,expected", [
    ("moderate_bull", _trend(-0.5), True),            # a rally label inside a falling long-term trend
    ("strong_bull", _trend(-0.5)[:-1] + [400.0], True),  # however far the last close jumps above the average
    ("moderate_bull", _trend(+0.5), False),           # the average is rising: an ordinary bull session
    ("sideways", _trend(-0.5), False),                # not a bull label (the long-bear size rule covers the rest)
    ("moderate_bear", _trend(-0.5), False),
    (None, _trend(-0.5), None),
    ("moderate_bull", _trend(-0.5, 220), None),       # 220 closes: no average 20 sessions earlier
    ("moderate_bull", None, None),
])
def test_bear_rally(label, closes, expected):
    assert D.bear_rally(label, closes) is expected


def test_bear_rally_reads_the_same_measures_as_the_long_bear_size_rule():
    flat_then_down = [100.0] * 20 + [100.0] * 200 + [99.0]
    gap, slope = D.long_bear_measures(flat_then_down)
    assert slope < 0 and D.bear_rally("moderate_bull", flat_then_down) is True
    level = [100.0] * 221
    assert D.long_bear_measures(level)[1] == 0 and D.bear_rally("moderate_bull", level) is False   # flat is not falling


def test_bear_rally_gate_blocks_only_regular_us_first_buys(monkeypatch):
    rally = {"bear_rally": True, "index_ma200_change_20": -0.004}
    plain = _gate(market="US")
    blocked = _gate(market="US", **rally)
    assert plain["allowed"] and plain["bear_rally"] is None and plain["index_ma200_change_20"] is None
    assert not blocked["allowed"] and _codes(blocked) == {BEAR_RALLY}
    assert blocked["bear_rally"] is True and blocked["index_ma200_change_20"] == -0.004
    assert [f for f in blocked["findings"] if f["code"] != BEAR_RALLY] == plain["findings"]
    for extra in ({"is_add": True}, {"score_exempt": True, "t1_exempt": True}):
        assert _gate(market="US", **rally, **extra)["allowed"]            # adds and rule-approved re-entries
    assert _gate(market="KR", **rally)["allowed"]                         # default switch: US only
    for unknown in (False, None):
        result = _gate(market="US", bear_rally=unknown, index_ma200_change_20=None)
        assert result["allowed"] and result["bear_rally"] is unknown
    numbers = SR.gate_numbers(blocked)
    assert numbers["bear_rally"] is True and numbers["index_ma200_change_20"] == -0.004
    assert BEAR_RALLY in numbers["gate_hard_codes"]
    assert SR.decision_fields(ai_entry=True, gate=blocked)["skip_reason_codes"] == ["DETERMINISTIC_GATE"]
    # next to the 12/6 extended-bull gate both are recorded; either alone refuses
    assert _codes(_gate(market="US", extended_bull=True, index_return_120d=0.09, **rally)) == {EXTENDED, BEAR_RALLY}
    monkeypatch.setenv("BUY_GATE_BEAR_RALLY_MARKETS", "")
    off = _gate(market="US", **rally)
    assert off["allowed"] and off["bear_rally"] is True                   # switched off: recorded, never a block


def test_bear_rally_rejected_and_retained_examples():
    """A February-2023-like session (bull label, 200-session average still falling) is refused; a June-2023-like
    session (bull label, average turned up) keeps its buy."""
    falling = _trend(-0.3)
    rising = _trend(-0.3, 100) + [270.0 + 2.0 * k for k in range(1, 122)]    # the turn came months ago
    assert D.long_bear_measures(rising)[1] > 0
    refused = _gate(market="US", bear_rally=D.bear_rally("moderate_bull", falling),
                    index_ma200_change_20=D.long_bear_measures(falling)[1])
    kept = _gate(market="US", bear_rally=D.bear_rally("moderate_bull", rising),
                 index_ma200_change_20=D.long_bear_measures(rising)[1])
    assert not refused["allowed"] and _codes(refused) == {BEAR_RALLY}
    assert kept["allowed"] and kept["bear_rally"] is False


# ---------------------------------------------------------------- sustained bear (gate, 2026-12-12)

SUSTAINED = "sustained_bear_buy"


def _engine_sustained_bear(closes):
    """The research engine's own expression (full-ops BEAR151="f:40:40r"), per session."""
    import pandas as pd
    index = pd.Series(closes, dtype=float)
    average = index.rolling(200).mean()
    state = (index < average) & (average < average.shift(20))
    held = state.astype(int).groupby((~state).cumsum()).cumsum() >= 40
    return held & ((index <= index.rolling(252).min()).astype(float).rolling(40).max() == 1)


def test_sustained_bear_matches_the_engine_expression_on_every_session():
    import random
    rng = random.Random(7)
    closes, level = [], 100.0
    for day in range(1500):                     # alternating drift so long bears, short dips and rallies all occur
        level *= 1 + (0.002 if (day // 250) % 2 else -0.002) + rng.gauss(0, 0.01)
        closes.append(level)
    engine = _engine_sustained_bear(closes)
    seen = set()
    for end in range(300, len(closes) + 1):
        ours = D.sustained_bear(closes[:end])
        assert ours is bool(engine.iloc[end - 1]), end
        seen.add(ours)
    assert seen == {True, False}
    assert D.sustained_bear(closes[:250]) is None and D.sustained_bear(None) is None      # too short to decide


def test_sustained_bear_gate_rests_first_buys_and_reentries_but_not_adds(monkeypatch):
    plain = _gate(market="US")
    blocked = _gate(market="US", sustained_bear=True)
    assert plain["allowed"] and plain["sustained_bear"] is None
    assert not blocked["allowed"] and _codes(blocked) == {SUSTAINED} and blocked["sustained_bear"] is True
    assert not _gate(market="US", sustained_bear=True, score_exempt=True, t1_exempt=True)["allowed"]   # re-entry
    assert _gate(market="US", sustained_bear=True, is_add=True)["allowed"]                             # add
    assert _gate(market="KR", sustained_bear=True)["allowed"]                                          # US only
    for unknown in (False, None):
        assert _gate(market="US", sustained_bear=unknown)["allowed"]
    assert SR.gate_numbers(blocked)["sustained_bear"] is True
    monkeypatch.setenv("BUY_GATE_SUSTAINED_BEAR_MARKETS", "")
    off = _gate(market="US", sustained_bear=True)
    assert off["allowed"] and off["sustained_bear"] is True              # switched off: recorded, never a block


def test_sustained_bear_rejected_and_retained_examples():
    """A 2008-like slide (months below a falling average, fresh lows) is rested; a 2020-like crash (six weeks
    of falling) keeps its buys, which is where the bottom entries of short drops come from."""
    slide = [300.0 - 0.4 * day for day in range(400)]
    crash = [100.0 + 0.1 * day for day in range(380)] + [138.0 - 2.5 * day for day in range(1, 31)]
    assert D.long_bear(crash) is True and D.sustained_bear(crash) is False
    assert not _gate(market="US", sustained_bear=D.sustained_bear(slide))["allowed"]
    assert _gate(market="US", sustained_bear=D.sustained_bear(crash))["allowed"]


# ---------------------------------------------------------------- extended bull on the 200-session average (2026-12-12)

def test_extended_bull_ma200_measure_and_rollback_switch(monkeypatch):
    closes = [100.0] * 199 + [110.0]
    assert D.index_ma200_gap(closes) == pytest.approx(110 / 100.05 - 1)
    assert D.index_ma200_gap(closes[1:]) is None                                   # 199 closes: no average
    assert D.extended_bull_ma200("moderate_bull", closes) is True
    assert D.extended_bull_ma200("moderate_bull", [100.0] * 199 + [108.5]) is False
    assert D.extended_bull_ma200("sideways", closes) is False
    assert D.extended_bull_ma200(None, closes) is None and D.extended_bull_ma200("strong_bull", None) is None
    for name in ("BUY_GATE_EXTENDED_BULL_MEASURE", "BUY_GATE_EXTENDED_BULL_MIN_MA200_GAP"):
        monkeypatch.delenv(name, raising=False)
    assert (D.extended_bull_measure(), D.extended_bull_min_ma200_gap()) == ("ma200", 0.088)
    monkeypatch.setenv("BUY_GATE_EXTENDED_BULL_MEASURE", "return120")
    assert D.extended_bull_measure() == "return120"

