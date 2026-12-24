"""Computed chart facts behind the insight image: each state from synthetic bars, no network."""

from __future__ import annotations

from datetime import date

import pandas as pd

from cores.llm.features.chart_facts import compute_chart_facts
from cores.llm.features.insight_image import fact_rows, facts_context, state_text

NOT_TODAY = date(2000, 1, 1)   # so the last bar counts as a completed session
RISE = [60 + i * 40 / 59 for i in range(60)]   # 60 sessions climbing to 100 (high 101)


def _df(closes, volumes=None, rs=None):
    index = pd.bdate_range("2026-01-02", periods=len(closes))
    df = pd.DataFrame({"Open": closes, "High": [c * 1.01 for c in closes], "Low": [c * 0.99 for c in closes],
                       "Close": closes, "Volume": volumes or [1000.0] * len(closes)}, index=index)
    if rs is not None:
        df["RS"] = rs
    return df


def _won(v):
    return f"₩{v:,.0f}"


def _row(rows, label):
    return next((r for r in rows if r[1] == label), None)


def test_base_sits_on_the_real_pivot_day_and_low():
    f = compute_chart_facts(_df(RISE + [92.0] * 20), "KR", today=NOT_TODAY)
    assert f["state"] == "base" and f["base_bars"] == 20
    assert f["pivot_idx"] == 59 and f["base_end_idx"] == 79
    assert abs(f["pivot"] - 101.0) < 1e-6 and abs(f["base_low"] - 92 * 0.99) < 1e-6
    assert f["dist_to_pivot"] < 0 and f["buy_limit"] > f["pivot"] > f["stop_ref"]
    rows = fact_rows(f, _won)
    assert _row(rows, "매수 위치")[0] is False          # 8.9% under the pivot: not yet in the ready band
    assert "4주" in state_text(f) and "피벗" in facts_context(f, _won)


def test_breakout_inside_the_buy_limit_with_volume():
    volumes = [1000.0] * 80 + [2000.0, 1000.0]
    f = compute_chart_facts(_df(RISE + [92.0] * 20 + [103.0, 104.0], volumes), "KR", today=NOT_TODAY)
    assert f["state"] == "breakout" and f["breakout_days"] == 2 and f["breakout_idx"] == 80
    assert f["base_end_idx"] == 80 and f["base_bars"] == 20
    assert abs(f["breakout_volume"] - 2.0) < 1e-6
    rows = fact_rows(f, _won)
    assert _row(rows, "매수 위치")[0] is True and "안" in _row(rows, "매수 위치")[2]
    assert _row(rows, "거래량")[0] is True


def test_breakout_past_the_buy_limit_is_not_a_pass():
    f = compute_chart_facts(_df(RISE + [92.0] * 20 + [103.0, 108.0, 112.0]), "KR", today=NOT_TODAY)
    assert f["state"] == "breakout" and f["dist_to_pivot"] > f["buy_zone"]
    position = _row(fact_rows(f, _won), "매수 위치")
    assert position[0] is False and "초과" in position[2]


def test_breakout_on_a_still_open_session_leaves_volume_unknown():
    df = _df(RISE + [92.0] * 20 + [103.0])
    f = compute_chart_facts(df, "KR", today=df.index[-1].date())
    assert f["state"] == "breakout" and f["breakout_volume"] is None
    volume = _row(fact_rows(f, _won), "거래량")
    assert volume[0] is None and "마감" in volume[2]


def test_short_consolidation_is_a_pullback_not_a_base():
    f = compute_chart_facts(_df(RISE + [96.0] * 6), "KR", today=NOT_TODAY)
    assert f["state"] == "pullback" and f["base_bars"] == 6
    assert _row(fact_rows(f, _won), "베이스")[2].startswith("없음")


def test_deep_correction_and_uninterrupted_rise_have_no_base():
    deep = compute_chart_facts(_df(RISE + [100 - i * 2.6 for i in range(1, 21)]), "KR", today=NOT_TODAY)
    assert deep["state"] == "none" and deep["none_reason"] == "deep" and "pivot" not in deep
    rising = compute_chart_facts(_df(RISE), "KR", today=NOT_TODAY)
    assert rising["state"] == "none" and rising["none_reason"] == "trend" and rising["recent_high_age"] == 0


def test_depth_limit_differs_by_market():
    closes = RISE + [63.0] * 20                      # 38% under the pivot: inside KR 40%, outside US 35%
    assert compute_chart_facts(_df(closes), "KR", today=NOT_TODAY)["state"] == "base"
    assert compute_chart_facts(_df(closes), "us", today=NOT_TODAY)["state"] == "none"


def test_unknown_values_stay_unknown():
    f = compute_chart_facts(_df(RISE + [92.0] * 20, rs=[100.0 + i for i in range(80)]), "KR", today=NOT_TODAY)
    assert "high252" not in f and "rs_new_high" not in f     # under 200 bars: no 52-week reading
    assert f["rs_3m"] > 0
    rows = fact_rows(f, _won)
    assert _row(rows, "52주 고가") is None
    assert _row(rows, "상대강도")[0] is None and "신고가" not in _row(rows, "상대강도")[2]
    assert compute_chart_facts(_df(RISE[:8]), "KR") is None


def test_rs_new_high_needs_a_year_of_bars():
    closes = [50.0] * 150 + RISE + [92.0] * 20
    f = compute_chart_facts(_df(closes, rs=[100.0 + i * 0.1 for i in range(len(closes))]), "KR", today=NOT_TODAY)
    assert f["rs_new_high"] is True and f["high252"] == 101.0
    assert "RS선 52주 신고가" in _row(fact_rows(f, _won), "상대강도")[2]
