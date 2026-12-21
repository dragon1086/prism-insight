"""The KR tracker puts the analysis price on today's split/merger basis before computing returns."""
import pandas as pd

import performance_tracker_batch as tracker_module
from performance_tracker_batch import PerformanceTrackerBatch


def _frame(closes):
    return pd.DataFrame({"Close": closes}, index=pd.to_datetime(["2026-04-15", "2026-04-16"]))


def _tracker(tmp_path):
    return PerformanceTrackerBatch(db_path=str(tmp_path / "t.sqlite"), dry_run=True)


def test_reverse_split_after_analysis_is_not_a_gain(tmp_path, monkeypatch):
    # 10-into-1 merger later: the adjusted history is 10x the raw price on the analysis day.
    frames = {True: _frame([9_800.0, 10_000.0]), False: _frame([980.0, 1_000.0])}
    monkeypatch.setattr(tracker_module, "get_market_ohlcv_by_date",
                        lambda start, end, ticker, adjusted=True: frames[adjusted], raising=False)
    tracker = _tracker(tmp_path)
    factor = tracker.split_factor("011930", "2026-04-16 14:50:00")
    assert factor == 10.0
    assert round(tracker.calculate_return(1_000.0 * factor, 9_300.0), 4) == -0.07


def test_no_corporate_action_or_unknown_keeps_the_raw_price(tmp_path, monkeypatch):
    same = _frame([1_000.0, 1_010.0])
    monkeypatch.setattr(tracker_module, "get_market_ohlcv_by_date",
                        lambda start, end, ticker, adjusted=True: same, raising=False)
    assert _tracker(tmp_path).split_factor("005930", "2026-04-16") == 1.0
    monkeypatch.setattr(tracker_module, "get_market_ohlcv_by_date",
                        lambda *args, **kwargs: pd.DataFrame(), raising=False)
    assert _tracker(tmp_path).split_factor("005930", "2026-04-16") == 1.0
