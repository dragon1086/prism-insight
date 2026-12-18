"""tools/warm_kr_history.py: pre-open warm-up of the KR previous-session cache."""
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import warm_kr_history as W  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
MONDAY = datetime(2026, 12, 7, 8, 40, tzinfo=KST)


def test_session_day_warms_once_and_reports_the_count(capsys):
    calls = []
    assert W.main(now=MONDAY, warm=lambda: calls.append(1) or 2671) == 0
    assert calls == [1] and "2671 tickers" in capsys.readouterr().out


def test_non_session_day_calls_nothing(capsys):
    def warm():
        raise AssertionError("no KIS call on a non-session day")

    assert W.main(now=MONDAY.replace(day=6), warm=warm) == 0      # Sunday
    assert capsys.readouterr().out == ""


def test_failure_is_reported_and_leaves_the_batch_to_fetch(capsys):
    def warm():
        raise RuntimeError("KIS history deadline; coverage=2573/2671")

    assert W.main(now=MONDAY, warm=warm) == 1
    out = capsys.readouterr().out
    assert "failed" in out and "RuntimeError" in out and "coverage=2573/2671" in out
