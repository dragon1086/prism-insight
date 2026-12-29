"""Regression tests for dynamic ChatGPT OAuth quota telemetry.

Run: .venv/bin/python -m pytest tests/test_oauth_healthcheck.py -q
"""
from __future__ import annotations

import importlib.util
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


_SOURCE = Path(__file__).resolve().parents[1] / "tools" / "oauth_healthcheck.py"
_SPEC = importlib.util.spec_from_file_location("oauth_healthcheck", _SOURCE)
assert _SPEC and _SPEC.loader
oauth_healthcheck = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(oauth_healthcheck)


def _probe(monkeypatch, status=200, payload=None):
    """Run the probe against a fake backend; the fake session only supports GET."""
    from cores.chatgpt_proxy import token_manager
    import aiohttp

    monkeypatch.setattr(token_manager, "TokenManager", lambda: SimpleNamespace(
        get_token=AsyncMock(return_value="fake-token"),
        get_account_id=AsyncMock(return_value="fake-account"),
    ))
    sent = {}

    class Response:
        async def __aenter__(self):
            self.status = status
            return self
        async def __aexit__(self, *args):
            pass
        async def json(self):
            return payload

    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def get(self, url, **kwargs):
            sent.update(kwargs, url=url)
            return Response()

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    return asyncio.run(oauth_healthcheck._probe_quota()), sent


def _usage(**rate_limit) -> dict:
    return {
        "plan_type": "prolite",
        "rate_limit": {
            "allowed": True, "limit_reached": False, "secondary_window": None,
            "primary_window": {"used_percent": 13, "limit_window_seconds": 604_800,
                               "reset_after_seconds": 86_400, "reset_at": 1_800_000_000},
            **rate_limit,
        },
        "credits": {"has_credits": False, "unlimited": False, "balance": None},
    }


def test_probe_needs_no_model_so_a_retired_model_cannot_break_it(monkeypatch):
    # 2026-12-29 06:00: the probe's pinned model left the account catalog and
    # every quota report became a 400 failure while the quota itself was fine.
    (quota, _), sent = _probe(monkeypatch, payload=_usage())
    assert sent["url"] == "https://chatgpt.com/backend-api/wham/usage"
    assert "json" not in sent and "data" not in sent
    text, danger = oauth_healthcheck._format_quota_report(quota)
    assert danger is False
    assert "🗓 주간(7일): 사용 13% · 잔량 87%" in text
    assert text.count("리셋:") == 1


@pytest.mark.parametrize("extra", [{}, {"primary_window": None}])
def test_reached_limit_is_reported_as_exhausted(monkeypatch, extra):
    (quota, _), _ = _probe(monkeypatch, payload=_usage(allowed=False, limit_reached=True, **extra))
    text, danger = oauth_healthcheck._format_quota_report(quota)
    assert danger is True
    assert "🚨 쿼터 소진됨" in text


@pytest.mark.parametrize("payload", [
    {}, _usage(primary_window=None), _usage(primary_window={"limit_window_seconds": 604_800}), ["unexpected"],
])
def test_missing_usage_is_unknown_not_zero(monkeypatch, payload):
    (quota, detail), _ = _probe(monkeypatch, payload=payload)
    assert quota is None
    assert "잔량은 확인되지 않았습니다" in detail


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
def test_failed_probe_reports_status_only(monkeypatch, status):
    (quota, detail), _ = _probe(monkeypatch, status, {"detail": "secret-token"})
    assert quota is None
    assert str(status) in detail and "잔량은 확인되지 않았습니다" in detail
    assert "secret-token" not in detail


def _quota(**overrides: int | str) -> dict:
    quota = {
        "exhausted": False,
        "plan_type": "prolite",
        "primary_used_pct": 10,
        "primary_window_min": 300,
        "primary_reset_at": 0,
        "primary_reset_after_s": 10_800,
        "secondary_used_pct": 10,
        "secondary_window_min": 10_080,
        "secondary_reset_at": 0,
        "secondary_reset_after_s": 604_800,
        "credits_has": "false",
        "credits_balance": "-",
        "credits_unlimited": "false",
    }
    quota.update(overrides)
    return quota


def test_legacy_five_hour_and_weekly_telemetry_keeps_both_windows():
    text, danger = oauth_healthcheck._format_quota_report(_quota())

    assert danger is False
    assert "🗓 주간(7일): 사용 10% · 잔량 90%" in text
    assert "⏱ 5시간: 사용 10% · 잔량 90%" in text


def test_current_single_week_telemetry_uses_primary_window_and_omits_secondary():
    text, danger = oauth_healthcheck._format_quota_report(_quota(
        primary_window_min=10_080,
        primary_reset_after_s=588_000,
        secondary_window_min=0,
        secondary_used_pct=0,
        secondary_reset_after_s=0,
    ))

    assert danger is False
    assert "🗓 주간(7일): 사용 10% · 잔량 90%" in text
    assert "5시간" not in text
    assert text.count("리셋:") == 1


def test_unavailable_window_does_not_trigger_low_quota_warning():
    text, danger = oauth_healthcheck._format_quota_report(_quota(
        primary_window_min=10_080,
        primary_used_pct=10,
        secondary_window_min=0,
        secondary_used_pct=100,
    ))

    assert danger is False
    assert "⚠️" not in text


def test_available_low_quota_and_exhaustion_remain_dangerous():
    low_text, low_danger = oauth_healthcheck._format_quota_report(_quota(
        primary_used_pct=81,
    ))
    exhausted_text, exhausted_danger = oauth_healthcheck._format_quota_report(_quota(
        exhausted=True,
        secondary_window_min=0,
    ))

    assert low_danger is True
    assert "⏱ 5시간: 사용 81% · 잔량 19% ⚠️" in low_text
    assert exhausted_danger is True
    assert "🚨 쿼터 소진됨" in exhausted_text


# ---------------------------------------------------------------- log window
# 2026-09-30 23:30: the US morning batch touched us_morning.log, and the scan
# re-counted 160 of the previous day's 429 lines still in the file's tail.

def _stamp(seconds_ago, fmt="%Y-%m-%d %H:%M:%S"):
    return time.strftime(fmt, time.localtime(time.time() - seconds_ago))


def _scan(monkeypatch, tmp_path, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(oauth_healthcheck, "LOG_DIR", tmp_path)
    return oauth_healthcheck._scan_logs()


def test_touched_log_does_not_recount_yesterdays_errors(monkeypatch, tmp_path):
    old = f"{_stamp(86400)},554 - httpx - INFO - HTTP Request: POST x \"HTTP/1.1 429 Too Many Requests\"\n"
    fresh = f"{_stamp(60)},001 - __main__ - INFO - [MARKET_PULSE] batch=morning\n"
    hits, samples = _scan(monkeypatch, tmp_path, "us_morning.log", old * 160 + fresh)
    assert (hits, samples) == (0, [])


def test_recent_errors_and_their_continuation_lines_count(monkeypatch, tmp_path):
    text = (f"{_stamp(86400)},1 - mcp_agent - ERROR - Error code: 429 - {{'error': 'old'}}\n"
            f"{_stamp(120)},2 - mcp_agent - ERROR - Error executing task: Error code: 429 - {{'error':\n"
            "    'The usage limit has been reached', 'type': 'insufficient_quota'}\n"
            f"[INFO] {_stamp(60, '%Y-%m-%dT%H:%M:%S')} RateLimitError from proxy\n")
    hits, samples = _scan(monkeypatch, tmp_path, "orchestrator.log", text)
    assert hits == 3
    assert all("old" not in sample for sample in samples)


def test_untimestamped_log_keeps_the_mtime_window(monkeypatch, tmp_path):
    hits, _ = _scan(monkeypatch, tmp_path, "plain.log", "Token refresh failed\nok\n")
    assert hits == 1
