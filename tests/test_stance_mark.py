"""하루 마감 실행 파일 — 시장별 거래일과 캘린더."""

from datetime import date, datetime, timezone

import pytest

import stance_mark


def test_us_session_date_is_the_new_york_date():
    """뉴욕 16:20 마감은 한국 날짜로 다음 날이다."""
    now = datetime(2026, 12, 28, 21, 20, tzinfo=timezone.utc)   # 16:20 ET, 12-29 06:20 KST
    assert stance_mark.session_date("NASDAQ", now) == date(2026, 12, 28)
    assert stance_mark.session_date("KRX", now) == date(2026, 12, 29)


def test_us_calendar_skips_us_holidays():
    pytest.importorskip("pandas_market_calendars")
    is_open = stance_mark.build_calendar("NASDAQ")
    assert is_open(date(2026, 12, 24)) is True
    assert is_open(date(2026, 12, 25)) is False
