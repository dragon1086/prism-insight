"""Weekly intelligence digest: system regime line, no verdict, prior-close weekly change."""
import json
from datetime import date

import pandas as pd
import pytest

import weekly_firecrawl_intelligence as wfi
import weekly_market_facts as facts

MON, FRI = date(2026, 12, 14), date(2026, 12, 18)


def _log(tmp_path, rows):
    path = tmp_path / "regime_history.jsonl"
    path.write_text("".join(json.dumps({"ts": ts, "market": m, "regime": r}) + "\n" for ts, m, r in rows))
    return path


def test_regime_line_takes_the_last_snapshot_of_each_session(tmp_path):
    path = _log(tmp_path, [
        ("2026-12-11 15:20:00", "KR", "sideways"),          # previous week: ignored
        ("2026-12-14 09:20:00", "KR", "sideways"),
        ("2026-12-14 15:08:00", "KR", "moderate_bear"),     # the session's last snapshot wins
        ("2026-12-15 14:59:00", "KR", "strong_bear"),
        ("2026-12-15 23:34:00", "US", "strong_bull"),       # other market: ignored
    ])
    # Wednesday to Friday have no snapshot (holiday or outage): left out, never guessed.
    assert wfi._system_regime_line("KR", MON, FRI, path) == "월 온건 약세 · 화 강한 약세"


def test_us_regime_line_maps_kst_log_time_to_the_new_york_session(tmp_path):
    path = _log(tmp_path, [
        ("2026-12-15 04:48:00", "US", "moderate_bear"),     # Monday afternoon in New York
        ("2026-12-19 04:47:00", "US", "moderate_bear"),     # Saturday KST = Friday's session
        ("2026-12-22 04:47:00", "US", "strong_bull"),       # next week: ignored
    ])
    assert wfi._system_regime_line("US", MON, FRI, path) == "한 주 내내 온건 약세"


def test_regime_line_is_empty_without_a_log(tmp_path):
    assert wfi._system_regime_line("KR", MON, FRI, tmp_path / "missing.jsonl") == ""
    assert wfi._system_regime_line("KR", MON, FRI, _log(tmp_path, [])) == ""


@pytest.mark.asyncio
async def test_digest_shows_the_regime_and_asks_for_no_verdict(monkeypatch, tmp_path):
    import report_generator as rg

    calls = []

    async def search(queries, prompt, **kwargs):
        calls.append((queries, prompt, kwargs))
        return "본문"

    monkeypatch.setattr(rg, "generate_firecrawl_search_response", search)
    monkeypatch.setattr(facts, "build_kr_facts", lambda *a, **k: "KR 수치")
    monkeypatch.setattr(facts, "build_us_facts", lambda *a, **k: "")
    monkeypatch.setattr(wfi, "REPORT_SNAPSHOT", tmp_path / "snapshot.txt")
    monkeypatch.setattr(wfi, "_system_regime_line", lambda market, *a: {"KR": "한 주 내내 온건 약세", "US": ""}[market])

    message = await wfi.generate_weekly_intelligence()

    assert "🧭 PRISM 시스템 국면(매수 판단 기준): 한 주 내내 온건 약세" in message
    assert message.count("PRISM 시스템 국면") == 1          # US has no snapshot: no line, no guess
    for queries, prompt, kwargs in calls:
        assert kwargs["opinion_style"] is False
        assert "전략 제안" not in prompt and "수급 동향" not in prompt
        assert "한 단어 투자 판단을 쓰지 않는다" in prompt and "지수 ETF" in prompt
        assert not any("수급" in query for query in queries)
    assert calls[0][2]["grounded_facts"] == (
        "KR 수치\n\n[PRISM 시스템 국면 — 이번 주 매수 판단에 실제로 쓰인 값]\n- 한 주 내내 온건 약세"
    )
    assert calls[1][2]["grounded_facts"] == ""
    assert "주간 상승률 상위" in calls[0][1]               # KR themes start from the stocks that actually rose


@pytest.mark.asyncio
@pytest.mark.parametrize("opinion_style", [True, False])
async def test_search_response_verdict_guide_is_optional(monkeypatch, opinion_style):
    import firecrawl_client
    import report_generator as rg

    seen = {}

    class FakeAgent:
        def __init__(self, name, instruction, server_names):
            seen["instruction"] = instruction

    async def text(agent, message, max_tokens):
        return "본문"

    monkeypatch.setattr(firecrawl_client, "firecrawl_search_multi", lambda *a, **k: [])
    monkeypatch.setattr(rg, "Agent", FakeAgent)
    monkeypatch.setattr(rg, "_generate_telegram_text", text)

    kwargs = {} if opinion_style else {"opinion_style": False}
    assert await rg.generate_firecrawl_search_response("q", "p", grounded_facts="수치", **kwargs) == "본문"
    assert ("프리즘 텔레그램 의견 작성 규칙" in seen["instruction"]) is opinion_style


def _index_frame(days):
    return pd.DataFrame(
        {"시가": [o for _, o, _ in days], "고가": [c + 5 for _, _, c in days],
         "저가": [o - 5 for _, o, _ in days], "종가": [c for _, _, c in days]},
        index=pd.to_datetime([d for d, _, _ in days]),
    )


def test_kr_weekly_change_is_measured_from_the_previous_weeks_close(monkeypatch):
    days = [("2026-12-11", 990.0, 1000.0), ("2026-12-14", 1020.0, 1030.0), ("2026-12-18", 1040.0, 1100.0)]
    requested = []

    def fetch(start, end, ticker):
        requested.append(start)
        return _index_frame([d for d in days if start <= d[0].replace("-", "") <= end])

    monkeypatch.setattr(facts, "_market_data_fn", lambda name: fetch)
    lines = facts._kr_index_block(MON, FRI, facts._PERIOD_LABELS["weekly"])
    assert requested[0] < "20261214"                        # looks back for the prior close
    assert lines[0].startswith("- KOSPI: 전주 종가 1,000.00 → 금요일 종가 1,100.00 (+10.00%)")
    assert "주간 고가 1,105.00 / 저가 1,015.00" in lines[0]  # the week's range excludes the prior session
    assert lines[1] == "  · 일별 종가: 12-14 1,030.00 / 12-18 1,100.00"


def test_kr_weekly_change_names_the_open_when_no_prior_session_is_found(monkeypatch):
    frame = _index_frame([("2026-12-14", 1020.0, 1030.0), ("2026-12-18", 1040.0, 1071.0)])
    monkeypatch.setattr(facts, "_market_data_fn", lambda name: lambda *a: frame)
    lines = facts._kr_index_block(MON, FRI, facts._PERIOD_LABELS["weekly"])
    assert lines[0].startswith("- KOSPI: 주간 시가 1,020.00 → 금요일 종가 1,071.00 (+5.00%)")


def test_us_weekly_change_is_measured_from_the_previous_weeks_close(monkeypatch):
    import prism_core.us_market_data as us_data

    hist = pd.DataFrame(
        {"Open": [495.0, 510.0, 520.0], "Close": [500.0, 515.0, 525.0]},
        index=pd.to_datetime(["2026-12-11", "2026-12-14", "2026-12-18"]).tz_localize("America/New_York"),
    )
    monkeypatch.setattr(us_data, "history", lambda ticker, start, end: hist)
    out = facts.build_us_facts(MON, FRI)
    assert "- S&P 500: 전주 종가 500.00 → 12-18 종가 525.00 (+5.00%)" in out
    assert "주간 시가" not in out


def _movers_backend(bars, kospi):
    snapshot = pd.DataFrame({"Amount": [float(len(bars) - i) for i in range(len(bars))]}, index=list(bars))

    def history(start, end, ticker):
        rows = [(d, c) for d, c in bars[ticker] if start <= d.replace("-", "") <= end]
        return pd.DataFrame({"Close": [c for _, c in rows]}, index=pd.to_datetime([d for d, _ in rows]))

    return {
        "get_market_ohlcv_by_ticker": lambda ymd: snapshot,
        "get_market_ohlcv_by_date": history,
        "get_market_ticker_list": lambda ymd, market="ALL": kospi if market == "KOSPI" else [],
        "get_market_ticker_name": lambda ticker: {"000001": "가", "000002": "나"}.get(ticker, ticker),
    }.get


def test_kr_weekly_movers_use_dated_closes_from_the_previous_weeks_close(monkeypatch):
    bars = {
        "000001": [("2026-12-11", 100.0), ("2026-12-14", 110.0), ("2026-12-18", 120.0)],
        "000002": [("2026-12-11", 100.0), ("2026-12-14", 130.0), ("2026-12-18", 130.0)],
        "000003": [("2026-12-11", 100.0), ("2026-12-14", 150.0), ("2026-12-17", 190.0)],   # halted on Friday
        "000004": [("2026-12-16", 100.0), ("2026-12-18", 300.0)],                          # listed inside the week
    }
    monkeypatch.setattr(facts, "_market_data_fn", _movers_backend(bars, list(bars)))
    monkeypatch.setattr(facts, "_kr_index_block", lambda *a, **k: ["- KOSPI: 2500"])
    monkeypatch.setattr(facts, "_MOVERS_PAUSE_SEC", 0)
    text = facts.build_kr_facts(MON, FRI)
    # Monday's move counts: 가 is +20% from the prior Friday, not +9.1% from Monday's close.
    assert "- KOSPI 주간 상승률 상위(거래대금 상위 300 내): 나 +30.0%, 가 +20.0%" in text
    assert "000003" not in text and "000004" not in text
    assert "KOSDAQ 주간 상승률" not in text


def test_kr_weekly_movers_follow_the_last_session_of_a_holiday_week(monkeypatch):
    bars = {"000001": [("2026-12-11", 100.0), ("2026-12-17", 150.0)],
            "000002": [("2026-12-11", 100.0), ("2026-12-17", 90.0)]}
    monkeypatch.setattr(facts, "_market_data_fn", _movers_backend(bars, list(bars)))
    monkeypatch.setattr(facts, "_MOVERS_PAUSE_SEC", 0)
    lines = facts._kr_movers_block(date(2026, 12, 13), FRI, facts._PERIOD_LABELS["weekly"])
    assert lines == ["- KOSPI 주간 상승률 상위(거래대금 상위 300 내): 가 +50.0%, 나 -10.0%"]

