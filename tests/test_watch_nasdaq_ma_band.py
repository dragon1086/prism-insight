import pandas as pd
import pytest

from tools import ops_watchdog, watch_nasdaq_ma_band as W


@pytest.mark.parametrize("close,zone", [
    (120, "switch"),    # above +15% band
    (114.9, "qqq"),     # just under the +15% band
    (100, "qqq"),       # on the 200-day line
    (99, "qld"),
    (85, "qld"),        # on the -15% band is not below it
    (84.9, "tqqq"),
])
def test_zone_by_200_day_band(close, zone):
    assert W.zone(close, ma200=100, ma1000=50) == zone


def test_below_1000_day_line_is_tqqq_even_inside_the_band():
    assert W.zone(95, ma200=100, ma1000=96) == "tqqq"


def test_levels_need_1000_closes():
    with pytest.raises(ValueError):
        W.levels(pd.Series([1.0] * 999))
    close, ma200, ma1000 = W.levels(pd.Series([1.0] * 800 + [2.0] * 200))
    assert (close, ma200, ma1000) == (2.0, 2.0, 1.2)


def test_message_names_both_zones_on_a_change():
    text = W.message("2026-12-17", "qld", "qqq", 99, 100, 80)
    assert "구간 바뀜" in text and W.LABELS["qld"] in text and W.LABELS["qqq"] in text
    assert "현재 구간" in W.message("2026-12-17", "qld", None, 99, 100, 80)


def test_watchdog_reads_the_summary_line():
    job = next(j for j in ops_watchdog.JOBS if j.key == "nasdaq_ma_band_us")
    assert job.heartbeat in open(W.__file__, encoding="utf-8").read()
