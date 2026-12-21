"""The US tracker divides the analysis price by the splits since the analysis day."""
import importlib.util
from pathlib import Path

import pandas as pd

import prism_core.us_market_data as us_market_data

_PATH = Path(__file__).resolve().parents[1] / "us_performance_tracker_batch.py"


def _tracker(tmp_path):
    spec = importlib.util.spec_from_file_location("us_performance_tracker_batch_split_test", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.USPerformanceTrackerBatch(db_path=str(tmp_path / "t.sqlite"), dry_run=True)


def _history(splits):
    index = pd.to_datetime(["2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21"]).tz_localize("America/New_York")
    return pd.DataFrame({"Close": [1.0] * 4, "Stock Splits": splits}, index=index)


def test_split_on_or_after_the_analysis_day_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(us_market_data, "history", lambda *a, **k: _history([0.0, 0.0, 10.0, 0.0]))
    tracker = _tracker(tmp_path)
    assert tracker.split_multiple("SNDK", "2026-10-20 07:30:00") == 10.0
    monkeypatch.setattr(us_market_data, "history", lambda *a, **k: _history([0.0, 10.0, 0.0, 0.0]))
    assert tracker.split_multiple("SNDK", "2026-10-20") == 1.0   # split before the analysis day


def test_reverse_split_and_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(us_market_data, "history", lambda *a, **k: _history([0.0, 0.0, 0.0, 0.1]))
    tracker = _tracker(tmp_path)
    assert round(tracker.split_multiple("XYZ", "2026-10-20"), 6) == 0.1
    monkeypatch.setattr(us_market_data, "history", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert tracker.split_multiple("XYZ", "2026-10-20") == 1.0
