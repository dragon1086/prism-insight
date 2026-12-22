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


def test_target_and_stop_follow_the_split(tmp_path, monkeypatch):
    # CRWD 4:1 (2026-07-02): stop 380 on the old basis is 95 after the split, so a post-split price of 101 is not a stop hit
    tracker = _tracker(tmp_path)
    row = dict(id=1, decision_id=None, ticker="CRWD", company_name="c", trigger_type="t", trigger_mode="m",
               analysis_date="2026-06-20", analysis_price=400.0, decision="skip", was_traded=0, skip_reason=None,
               buy_score=6, target_price=480.0, stop_loss=380.0, risk_reward_ratio=2.0, price_7d=None, price_14d=None,
               price_30d=None, return_7d=None, return_14d=None, return_30d=None, tracking_status="pending", sector=None)
    seen = {}
    monkeypatch.setattr(tracker, "ensure_columns_exist", lambda: None)
    monkeypatch.setattr(tracker, "get_tracking_targets", lambda: [row])
    monkeypatch.setattr(tracker, "get_current_price", lambda ticker: 101.0)
    monkeypatch.setattr(tracker, "split_multiple", lambda ticker, day: 4.0)
    monkeypatch.setattr(tracker, "apply_updates", lambda record_id, updates: seen.update(updates) or True)
    tracker.run()
    assert round(seen["return_30d"], 4) == 0.01
    assert "hit_stop_loss" not in seen and "hit_target" not in seen
    monkeypatch.setattr(tracker, "get_current_price", lambda ticker: 94.0)
    seen.clear(); tracker.run()
    assert seen["hit_stop_loss"] == 1
