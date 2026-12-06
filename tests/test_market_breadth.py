"""KR market breadth for the narrow-bull buy gate: calculation, storage and the daily job (no network here)."""
import ast
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from prism_core import market_breadth as B

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import run_market_breadth as R  # noqa: E402

DAYS = [d.date() for d in pd.bdate_range("2025-10-01", "2026-12-03")]


def test_above_average_uses_200_sessions_and_needs_150():
    assert B.above_average([100.0] * 149) is None
    assert B.above_average([100.0] * 149 + [101.0]) is True
    assert B.above_average([100.0] * 149 + [99.0]) is False
    assert B.above_average([100.0] * 200) is False                       # equal is not above
    # only the last 200 closes enter the average: 1000s older than that are ignored
    assert B.above_average([1000.0] * 50 + [100.0] * 199 + [100.5]) is True
    assert B.above_average([1000.0] * 50 + [100.0] * 198 + [100.5]) is False


def test_summarize_drops_short_histories_and_needs_90_percent_coverage():
    flags = [True] * 5 + [False] * 3 + [None]                            # 9 of 10 answered, 1 too short
    assert B.summarize(flags, 10) == {"share": 0.625, "above": 5, "total": 8}
    assert B.summarize(flags[:8], 10) is None                            # 80 % answered: unknown
    assert B.summarize([None] * 10, 10) is None                          # nobody has an average
    assert B.summarize([], 0) is None


def test_store_reads_only_the_exact_day_and_writes_atomically(tmp_path, monkeypatch):
    path = tmp_path / "runtime" / "market_breadth_kr.json"
    assert B.breadth_on(date(2026, 12, 3), path) is None                 # no file yet
    B.save({"2026-12-02": {"share": 0.5512, "above": 237, "total": 430, "computed_at": "t"}}, path)
    assert B.breadth_on(date(2026, 12, 2), path) == 0.5512
    assert B.breadth_on(date(2026, 12, 3), path) is None                 # yesterday's value is never reused
    assert B.breadth_on(None, path) is None
    # a backfill fills gaps but never replaces a value computed at the time
    B.save({"2026-12-02": {"share": 0.1, "backfill": True}, "2026-12-01": {"share": 0.2, "backfill": True}}, path)
    assert (B.breadth_on(date(2026, 12, 2), path), B.breadth_on(date(2026, 12, 1), path)) == (0.5512, 0.2)
    B.save({"2026-12-01": {"share": 0.3}}, path)
    assert B.breadth_on(date(2026, 12, 1), path) == 0.3
    # a failed write leaves the previous file and no temporary file behind
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(B.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        B.save({"2026-12-03": {"share": 0.9}}, path)
    assert path.read_text(encoding="utf-8") == before and [p.name for p in path.parent.iterdir()] == [path.name]
    with pytest.raises(ValueError):
        B.save({"2026-12-03": {"share": float("nan")}}, path)            # unknown is never stored as a number
    assert path.read_text(encoding="utf-8") == before


def test_store_keeps_the_newest_400_days(tmp_path):
    path = tmp_path / "b.json"
    start = date(2025, 1, 1)
    B.save({(start + timedelta(days=i)).isoformat(): {"share": 0.5} for i in range(450)}, path)
    kept = sorted(json.loads(path.read_text(encoding="utf-8")))
    assert len(kept) == B.KEEP_DAYS == 400 and kept[0] == (start + timedelta(days=50)).isoformat()


def _series(last, n=len(DAYS)):
    """n closes ending on DAYS[-1]: flat 100 then ``last``."""
    return {day: 100.0 for day in DAYS[-n:-1]} | {DAYS[-1]: last}


def test_compute_counts_above_below_short_and_missing(monkeypatch):
    data = {"A": _series(110.0), "B": _series(90.0), "C": _series(120.0), "D": _series(130.0, n=100),   # D: too short
            **{f"X{i:02d}": _series(105.0) for i in range(16)},
            "NOBAR": {day: 100.0 for day in DAYS[:-1]}}                                                # no bar that day
    seen = []

    def fetch(code, start, end):
        seen.append((code, start, end))
        if code == "FAIL":
            raise RuntimeError("provider")
        return data.get(code, {})

    codes = sorted(set(data) - {"NOBAR"})                                # 20 names, all answer the last session
    expected = {DAYS[-1]: {"share": round(18 / 19, 4), "above": 18, "total": 19}}
    assert R.compute(codes, [DAYS[-1]], fetch, pause=0) == expected
    assert seen[0][1:] == (DAYS[-1] - timedelta(days=R.HISTORY_DAYS), DAYS[-1])
    # a failed stock and a stock without that day's bar are skipped: 20 of 22 answering is still enough
    assert R.compute(codes + ["FAIL", "NOBAR"], [DAYS[-1]], fetch, pause=0) == expected
    # 20 of 23 is below 90 %: the day stays unknown
    assert R.compute(codes + ["FAIL", "NOBAR", "GONE"], [DAYS[-1]], fetch, pause=0) == {DAYS[-1]: None}
    # each session is judged on closes up to that session only
    two = R.compute(["A", "B"], DAYS[-2:], fetch, pause=0)
    assert two[DAYS[-2]] == {"share": 0.0, "above": 0, "total": 2} and two[DAYS[-1]]["above"] == 1


def test_compute_stops_on_a_provider_outage():
    calls = []
    result = R.compute([f"{i:06d}" for i in range(100)], [DAYS[-1]], lambda *a: calls.append(a) or {}, pause=0)
    assert result == {DAYS[-1]: None} and len(calls) == R.MAX_CONSECUTIVE_FAILURES


def test_sessions_and_adjusted_closes_come_from_the_kis_chain(monkeypatch):
    import cores.market_data as MD
    index = pd.DatetimeIndex(DAYS[-30:])
    monkeypatch.setattr(MD, "get_index_ohlcv_by_date", lambda start, end, ticker: pd.DataFrame({"Close": 1.0}, index=index))
    assert R.completed_sessions(DAYS[-2], 3) == DAYS[-4:-1]
    calls = []
    frame = pd.DataFrame({"Close": [1.0, float("nan"), 3.0]}, index=index[:3])
    monkeypatch.setattr(MD, "get_market_ohlcv_by_date",
                        lambda start, end, ticker, adjusted=None: calls.append((start, end, ticker, adjusted)) or frame)
    assert R.fetch_closes("005930", date(2026, 1, 2), date(2026, 12, 3)) == {DAYS[-30]: 1.0, DAYS[-28]: 3.0}
    assert calls == [("20260102", "20261203", "005930", True)]           # adjusted, like the MA200 trend facts
    monkeypatch.setattr(MD, "get_market_ohlcv_by_date", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(MD, "get_index_ohlcv_by_date", lambda *a, **k: pd.DataFrame())
    assert R.fetch_closes("005930", date(2026, 1, 2), date(2026, 12, 3)) == {} and R.completed_sessions(DAYS[-1], 1) == []


def test_universe_is_the_screening_master_and_floor(monkeypatch):
    import cores.kis_market_snapshot as KS
    import trigger_batch as TB
    caps = pd.DataFrame({"시가총액": [TB.STEADY_LEADER_MIN_MARKET_CAP, TB.STEADY_LEADER_MIN_MARKET_CAP - 1, 9e12, 0.0]},
                        index=["000020", "000030", "000010", "000040"])
    monkeypatch.setattr(KS, "fetch_kis_master_data", lambda: SimpleNamespace(cap_df=caps))
    assert R.universe() == ["000010", "000020"]
    assert TB.STEADY_LEADER_MIN_MARKET_CAP == TB.POCKET_PIVOT_MIN_MARKET_CAP == 500_000_000_000


def _run_main(monkeypatch, tmp_path, argv, *, today=date(2026, 12, 4), data=None):
    path = tmp_path / "market_breadth_kr.json"
    monkeypatch.setattr(B, "PATH", path)
    monkeypatch.setattr(R, "datetime", SimpleNamespace(now=lambda tz=None: pd.Timestamp(today).tz_localize(tz) +
                                                       pd.Timedelta(hours=7, minutes=30)))
    monkeypatch.setattr(R.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(R, "universe", lambda: sorted(data))
    monkeypatch.setattr(R, "fetch_closes", lambda code, start, end: {d: v for d, v in data[code].items() if d <= end})
    monkeypatch.setattr(R, "completed_sessions", lambda end, count: [d for d in DAYS if d <= end][-count:])
    return R.main(argv), path


def test_main_writes_the_previous_session_and_marks_backfills(monkeypatch, tmp_path, capsys):
    data = {**{f"U{i}": _series(110.0) for i in range(3)}, "D0": _series(90.0)}
    code, path = _run_main(monkeypatch, tmp_path, [], data=data)
    out = capsys.readouterr().out
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert code == 0 and list(saved) == ["2026-12-03"]
    assert {k: saved["2026-12-03"][k] for k in ("share", "above", "total")} == {"share": 0.75, "above": 3, "total": 4}
    assert "backfill" not in saved["2026-12-03"] and saved["2026-12-03"]["computed_at"].startswith("2026-12-04T07:30")
    assert "Market-breadth KR summary: session=2026-12-03 share=0.75 above=3 total=4 universe=4 written=1" in out

    code, _ = _run_main(monkeypatch, tmp_path, ["--backfill-days", "2"], data=data)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert code == 0 and sorted(saved) == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert [saved[d].get("backfill") for d in sorted(saved)] == [True, True, None]
    assert saved["2026-12-01"]["share"] == 0.0                           # flat closes: nothing above the average

    code, _ = _run_main(monkeypatch, tmp_path, ["--date", "2026-11-30"], data=data)
    assert code == 0 and json.loads(path.read_text(encoding="utf-8"))["2026-11-30"]["backfill"] is True


def test_main_dry_run_unknown_day_and_non_session(monkeypatch, tmp_path, capsys):
    data = {**{f"U{i}": _series(110.0) for i in range(3)}, "D0": _series(90.0)}
    code, path = _run_main(monkeypatch, tmp_path, ["--dry-run"], data=data)
    assert code == 0 and not path.exists() and "written=0 (dry run)" in capsys.readouterr().out

    gappy = {**data, "G1": {}, "G2": {}}                                 # 4 of 6 answer: below 90 %
    code, path = _run_main(monkeypatch, tmp_path, [], data=gappy)
    out = capsys.readouterr().out
    assert code == 1 and not path.exists()
    assert "Market-breadth KR failed" in out and "Market-breadth KR summary" not in out   # no watchdog heartbeat

    code, path = _run_main(monkeypatch, tmp_path, [], today=date(2026, 12, 5), data=data)   # Saturday
    assert code == 0 and not path.exists() and "summary: no session 2026-12-05" in capsys.readouterr().out
    code, _ = _run_main(monkeypatch, tmp_path, ["--date", "2026-11-29"], data=data)          # Sunday: not a session
    assert code == 1 and "failed: no completed session" in capsys.readouterr().out


def test_job_reads_quotes_only_and_has_no_order_code():
    source = (ROOT / "tools" / "run_market_breadth.py").read_text(encoding="utf-8")
    names = {node.id for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Name)} | {
        node.attr for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Attribute)} | {
        alias.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert not {name for name in names if re.search(r"buy|sell|order|post|trading", name, re.I)}
    assert "get_market_ohlcv_by_date" in names and "fetch_kis_master_data" in names
