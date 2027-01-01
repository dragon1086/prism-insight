"""Scenario-only public GET backoff; no model, broker, or real network."""
from types import SimpleNamespace

import pytest
import requests

from collector import bybit_public as public
from live.scenario_preview import collect_snapshot


def response(code=0, rows=None, *, reset=None, server_ms=1800000000000):
    return SimpleNamespace(raise_for_status=lambda: None,
        headers={"X-Bapi-Limit-Reset-Timestamp": reset} if reset is not None else {},
        json=lambda: {"retCode": code, "time": server_ms, "result": {"list": rows or [["ok"]]}})


@pytest.fixture
def transport(monkeypatch):
    calls = []
    sleeps: list[float] = []
    replies: list[SimpleNamespace | Exception] = []
    def get(url, **kwargs):
        calls.append((url, kwargs))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(public.requests, "get", get)
    monkeypatch.setattr(public, "time", SimpleNamespace(sleep=sleeps.append))
    return calls, sleeps, replies


def test_scenario_recovers_only_transient_public_rate_limit(transport):
    calls, sleeps, replies = transport
    replies.extend([response(10006), response()])
    assert public._get_klines("30", retries=3, retry_rate_limit_only=True) == [["ok"]]
    assert len(calls) == 2 and sleeps == [1]


def test_scenario_respects_server_reset_within_original_budget(transport, caplog):
    calls, sleeps, replies = transport
    replies.extend([response(10006, reset="1800000001500"), response(10006), response()])
    assert public._get_klines("60", retries=3, retry_rate_limit_only=True) == [["ok"]]
    assert sleeps == [1.5, 1.5] and len(calls) == 3
    assert "interval=60 attempt=1 reset_ms=1500" in caplog.text


@pytest.mark.parametrize("reset,server_ms", [
    (None, 1800000000000), ("bad", 1800000000000), ("1800000001000", None),
    ("1800000001500", True), ("1800000000", 1800000000000),
    ("1799999999999", 1800000000000), ("1800000000050", 1800000000000),
])
def test_unknown_past_or_early_reset_keeps_backoff(transport, reset, server_ms):
    calls, sleeps, replies = transport
    replies.extend([response(10006, reset=reset, server_ms=server_ms), response()])
    assert public._get_klines("30", retry_rate_limit_only=True) == [["ok"]]
    assert sleeps == [1] and len(calls) == 2


@pytest.mark.parametrize("retries,reset", [(2, "1800000001001"), (5, "1800000003001")])
def test_scenario_does_not_retry_before_reset_or_exceed_budget(transport, retries, reset):
    calls, sleeps, replies = transport
    replies.extend([response(10006, reset=reset), response()])
    with pytest.raises(ValueError, match="^public_rate_limited$"):
        public._get_klines("60", retries=retries, retry_rate_limit_only=True)
    assert len(calls) == 1 and not sleeps


def test_scenario_can_use_entire_budget_once(transport):
    calls, sleeps, replies = transport
    replies.extend([response(10006, reset="1800000003000"), response(10006), response()])
    with pytest.raises(ValueError, match="^public_rate_limited$"):
        public._get_klines("D", retry_rate_limit_only=True)
    assert len(calls) == 2 and sleeps == [3]


def test_persistent_rate_limit_has_three_attempt_cap_and_no_final_sleep(transport):
    calls, sleeps, replies = transport
    replies.extend([response(10006)] * 3)
    with pytest.raises(ValueError, match="^public_rate_limited$"):
        public._get_klines("30", retries=10, retry_rate_limit_only=True)
    assert len(calls) == 3 and sleeps == [1, 2]


@pytest.mark.parametrize("error", [requests.HTTPError("403 Forbidden"),
    requests.HTTPError("429"), requests.ConnectionError("connection"), requests.Timeout("timeout")])
def test_transport_errors_never_retry_in_scenario_mode(transport, error):
    calls, sleeps, replies = transport
    replies.append(error)
    with pytest.raises(type(error)):
        public._get_klines("30", retries=3, retry_rate_limit_only=True)
    assert len(calls) == 1 and not sleeps


@pytest.mark.parametrize("code", [10001, 10009, 10003, "10006", None])
def test_other_api_errors_never_retry_in_scenario_mode(transport, code):
    calls, sleeps, replies = transport
    replies.append(response(code))
    with pytest.raises(RuntimeError):
        public._get_klines("30", retries=3, retry_rate_limit_only=True)
    assert len(calls) == 1 and not sleeps


@pytest.mark.parametrize("first", [response(10001), response(10006), requests.Timeout("timeout")])
def test_legacy_default_retry_behavior_is_unchanged(transport, first):
    calls, sleeps, replies = transport
    replies.extend([first, response()])
    assert public._get_klines("30", retries=2) == [["ok"]]
    assert len(calls) == 2 and sleeps == [1]


def test_legacy_default_still_sleeps_after_last_failure(transport):
    calls, sleeps, replies = transport
    replies.extend([response(10001)] * 2)
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        public._get_klines("30", retries=2)
    assert len(calls) == 2 and sleeps == [1, 2]


@pytest.mark.parametrize("offset,elapsed,expected", [
    (100, 1, None), (899.5, 1, None), (1799.5, 1, "candle_boundary_crossed_during_collection"),
    (100, 61, "collection_too_slow"),
])
def test_real_five_timeframe_collection_preserves_freshness_gates(monkeypatch, offset, elapsed, expected):
    from engine.scenario_snapshot import TIMEFRAME_MS, candle_start
    from engine.config import BYBIT_SLEEP_BETWEEN_REQUESTS, TF_INTERVAL_MAP
    from live.scenario_analysis_frames import ANALYSIS_FRAMES
    import live.scenario_preview as preview_module
    intervals = {**TF_INTERVAL_MAP, "15m": "15"}
    lookup = {intervals[tf]: tf for tf in TIMEFRAME_MS}
    now = [1800000000. + offset]
    initial = now[0]
    calls, sleeps, model_calls = [], [], []
    def get(url, **kwargs):
        calls.append(kwargs["params"].copy())
        assert url.endswith("/v5/market/kline")
        if len(calls) == 1:
            return response(10006)
        tf = lookup[kwargs["params"]["interval"]]
        duration = TIMEFRAME_MS[tf]
        opened = candle_start(int(now[0]*1000), duration)
        rows = [[str(opened-i*duration), "100", "101", "99", "100", "10", "1000"]
                for i in range(401 if tf == "15m" else 193 if tf == "30m" else 100)]
        return response(rows=rows)
    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += elapsed
    monkeypatch.setattr(public.requests, "get", get)
    monkeypatch.setattr(public, "time", SimpleNamespace(sleep=sleep))
    gaps = []
    monkeypatch.setattr(preview_module, "time", SimpleNamespace(sleep=gaps.append))
    monkeypatch.setattr(preview_module, "propose", lambda *_a, **_kw: model_calls.append(True))
    if expected:
        with pytest.raises(ValueError, match=f"^{expected}$"):
            collect_snapshot(clock=lambda: now[0])
    else:
        snapshot = collect_snapshot(clock=lambda: now[0])
        assert snapshot["valid"] is True
        assert snapshot["as_of_ms"] == int((initial + elapsed)*1000)
        assert snapshot["timeframes"]["30m"]["forming"]["observed_at_ms"] == snapshot["as_of_ms"]
    assert sleeps == [1] and not model_calls
    if expected:
        assert len(calls) == 1 and not gaps
        return
    assert gaps == [BYBIT_SLEEP_BETWEEN_REQUESTS] * (len(ANALYSIS_FRAMES) - 1)
    assert len(calls) == 6
    assert [call["interval"] for call in calls[1:]] == [intervals[tf] for tf in ANALYSIS_FRAMES]
    assert all(call["limit"] == (1000 if call["interval"] == intervals["15m"] else 193 if call["interval"] == intervals["30m"] else 100) for call in calls)


def test_persistent_limit_aborts_collection_before_other_timeframes_or_model(transport, monkeypatch):
    import live.scenario_preview as preview_module
    calls, sleeps, replies = transport
    model_calls = []
    replies.extend([response(10006)] * 4)
    monkeypatch.setattr(preview_module, "propose", lambda *_a, **_kw: model_calls.append(True))
    with pytest.raises(ValueError, match="^public_rate_limited$"):
        collect_snapshot(clock=lambda: 1800000100.)
    assert len(calls) == 4 and sleeps == [1, 2, 4] and not model_calls


def test_snapshot_paces_reads_and_stops_at_boundary(monkeypatch):
    from live import scenario_preview
    from engine.config import BYBIT_SLEEP_BETWEEN_REQUESTS

    now = [1800001800. - BYBIT_SLEEP_BETWEEN_REQUESTS/2]
    starts = []
    def get(url, **kwargs):
        starts.append(now[0])
        return response(rows=[[str(1800000000000), "100", "101", "99", "100", "10", "1000"]])
    def sleep(seconds):
        now[0] += seconds
    monkeypatch.setattr(public.requests, "get", get)
    monkeypatch.setattr(scenario_preview, "time", SimpleNamespace(sleep=sleep))
    with pytest.raises(ValueError, match="candle_boundary_crossed_during_collection"):
        collect_snapshot(clock=lambda: now[0])
    assert len(starts) == 1


def test_snapshot_never_retries_after_exhausting_collection_time(monkeypatch):
    now = [1800000100.]
    calls = []
    def get(url, **kwargs):
        calls.append(kwargs['timeout'])
        now[0] += 59.5
        return response(10006)
    monkeypatch.setattr(public.requests, "get", get)
    monkeypatch.setattr(public, "time", SimpleNamespace(sleep=lambda seconds: now.__setitem__(0, now[0]+seconds)))
    with pytest.raises(ValueError, match="collection_too_slow"):
        collect_snapshot(clock=lambda: now[0])
    assert len(calls) == 1


def test_rate_limited_frame_can_recover_without_restarting_snapshot(transport, monkeypatch):
    from live import scenario_preview
    from live.scenario_analysis_frames import ANALYSIS_FRAMES
    from engine.config import TF_INTERVAL_MAP
    from engine.scenario_snapshot import TIMEFRAME_MS, candle_start

    calls, sleeps, replies = transport
    monkeypatch.setattr(scenario_preview, "time", SimpleNamespace(sleep=lambda _: None))
    now = 1800000100
    for tf in ANALYSIS_FRAMES:
        if tf == ANALYSIS_FRAMES[-1]:
            replies.extend([response(10006)] * 3)
        width = TIMEFRAME_MS[tf]
        opened = candle_start(now * 1000, width)
        replies.append(response(rows=[[str(opened-i*width), "100", "101", "99", "100", "10", "1000"]
                                      for i in range(193 if tf == "30m" else 100)]))
    assert collect_snapshot(clock=lambda: now)["valid"]
    frames = [TF_INTERVAL_MAP[tf] for tf in ANALYSIS_FRAMES]
    assert [c[1]["params"]["interval"] for c in calls] == frames + [frames[-1]] * 3
    assert sleeps == [1, 2, 4]


def test_extra_retry_is_shared_and_never_overdraws_snapshot(transport):
    calls, sleeps, replies = transport
    budget = public.SnapshotBackoff(5, 3)

    def fetch(tf):
        return public._get_klines(tf, retries=3, retry_rate_limit_only=True,
                                  time_left=lambda: 60, snapshot_backoff=budget)

    replies.extend([response(10006)] * 3 + [response()] + [response(10006)] * 3)
    assert fetch("60") == [["ok"]]
    with pytest.raises(ValueError, match="public_rate_limited"):
        fetch("30")
    assert len(calls) == 7 and sleeps == [1, 2, 4, 1, 2]


def test_late_rate_limit_does_not_expand_total_wait(transport):
    calls, sleeps, replies = transport
    budget = public.SnapshotBackoff(5, 3)
    for tf in ("60", "30", "240", "D"):
        replies.extend([response(10006), response(10006), response()])
        public._get_klines(tf, retries=3, retry_rate_limit_only=True,
                           time_left=lambda: 60, snapshot_backoff=budget)
    replies.extend([response(10006)] * 3)
    with pytest.raises(ValueError, match="public_rate_limited"):
        public._get_klines("W", retries=3, retry_rate_limit_only=True,
                           time_left=lambda: 60, snapshot_backoff=budget)
    assert len(calls) == 15 and sum(sleeps) == 15


@pytest.mark.parametrize("remaining,reset", [(4, None), (60, "1800000004001")])
def test_no_extra_retry_when_deadline_or_reset_prevents_it(transport, remaining, reset):
    calls, sleeps, replies = transport
    replies.extend([response(10006), response(10006), response(10006, reset=reset)])
    with pytest.raises(ValueError, match="public_rate_limited"):
        public._get_klines("60", retries=3, retry_rate_limit_only=True,
                           time_left=lambda: remaining, snapshot_backoff=public.SnapshotBackoff(5, 3))
    assert len(calls) == 3 and sleeps == [1, 2]
