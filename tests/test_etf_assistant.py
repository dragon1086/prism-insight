"""/etf assistant: ETF database sync and read side, the model tool set, and the bot wiring."""
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from prism_core import etf_chat
from prism_core import etf_universe as db


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "etf.sqlite"
    monkeypatch.setenv(db.DB_ENV, str(path))
    conn = db.connect(path)
    db.replace_market(conn, "KR", [
        {"market": "KR", "code": "069500", "name": "KODEX 200", "kind": "ETF", "multiple": 1.0, "currency": "KRW",
         "net_assets": 2.1e13, "premium_pct": -0.02, "holdings_source": "KIS 상위 약 30개"},
        {"market": "KR", "code": "0192L0", "name": "RISE SK하이닉스단일종목레버리지", "kind": "ETF", "multiple": 2.0,
         "currency": "KRW", "net_assets": 1.78e10},
    ], {"069500": [{"name": "삼성전자", "code": "005930", "weight": 31.3},
                   {"name": "SK하이닉스", "code": "000660", "weight": 24.9}],
        "0192L0": [{"name": "SK하이닉스", "code": "000660", "weight": 100.0}]}, started_at="2026-12-09T18:40", failed=0)
    db.replace_market(conn, "US", [
        {"market": "US", "code": "SOXL", "name": "DIREXION SEMICONDUCTOR DAILY 3X", "kind": "ETF", "multiple": 3.0,
         "currency": "USD", "net_assets": 1.17e10, "net_assets_basis": "상장주식수×전일 종가 추정"},
    ], {}, started_at="2026-12-09T19:40", failed=0)
    conn.close()
    return path


def test_insert_statement_matches_the_column_list():
    listed = db._INSERT_ETF.split("(", 1)[1].split(")", 1)[0]
    assert [c.strip() for c in listed.split(",")] == list(db.ETF_COLUMNS)
    assert db._INSERT_ETF.count("?") == len(db.ETF_COLUMNS)


def test_read_side_search_profile_reverse_lookup_and_overlap(store):
    assert [r["code"] for r in db.search("SK하이닉스 레버리지")] == ["0192L0"]
    assert db.search("SEMICONDUCTOR", "US")[0]["code"] == "SOXL"
    profile = db.profile("KR", "0192l0")
    assert profile["multiple"] == 2.0 and profile["holdings"][0]["name"] == "SK하이닉스"
    assert [r["etf_code"] for r in db.holders("SK하이닉스")] == ["0192L0", "069500"]  # heaviest first
    overlap = db.overlap("KR", "069500", "KR", "0192L0")
    assert overlap["overlap_pct_of_known"] == 24.9
    status = db.status()
    assert status["products"] == {"KR": 2, "US": 1} and status["with_holdings"] == {"KR": 2}


@pytest.mark.parametrize("sql", [
    "DELETE FROM etf", "UPDATE etf SET name = 'x'", "SELECT 1; DELETE FROM etf",
    "ATTACH DATABASE '/tmp/x.sqlite' AS x", "PRAGMA writable_schema = 1", "DROP TABLE holding",
])
def test_sql_tool_refuses_anything_but_one_read(store, sql):
    assert "error" in db.run_readonly_sql(sql)
    assert db.status()["products"] == {"KR": 2, "US": 1}  # nothing changed


def test_sql_tool_answers_flexible_reads(store):
    result = db.run_readonly_sql(
        "SELECT e.code, h.weight_pct FROM etf e JOIN holding h ON h.etf_code = e.code "
        "WHERE h.name = 'SK하이닉스' ORDER BY h.weight_pct DESC")
    assert result["rows"] == [["0192L0", 100.0], ["069500", 24.9]] and not result["truncated"]


def test_kr_sync_builds_rows_and_keeps_previous_snapshot_on_a_thin_run(store, monkeypatch):
    import cores.kis_market_snapshot as snapshot

    class FakeKis:
        def __init__(self, bad=()):
            self.bad = bad

        def _fetch(self, url, tr_id, params):
            if params["FID_INPUT_ISCD"] in self.bad:
                raise RuntimeError("quote failed")
            if tr_id == "FHPST02400000":
                return SimpleNamespace(output={"stck_prpr": "82025", "etf_ntas_ttam": "211242", "etf_trc_ert_mltp": "1.00",
                                               "prdy_ctrt": "-1.47", "dprt": "-0.02"})
            return SimpleNamespace(output2=[{"stck_shrn_iscd": "005930", "hts_kor_isnm": "삼성전자",
                                             "etf_cnfg_issu_rlim": "31.34"}])

    monkeypatch.setattr(snapshot, "fetch_kis_master_etps", lambda: {"069500": "KODEX 200", "102110": "TIGER 200"})
    conn = db.connect(store)
    with pytest.raises(RuntimeError, match="kept the previous snapshot"):
        db.sync_kr(conn, source=FakeKis(bad={"069500", "102110"}), pause=0)
    assert db.status()["products"]["KR"] == 2  # untouched
    result = db.sync_kr(conn, source=FakeKis(), pause=0)
    conn.close()
    assert result == {"total": 2, "ok": 2, "failed": 0}
    tiger = db.profile("KR", "102110")
    assert tiger["net_assets"] == pytest.approx(211242e8) and tiger["day_change_pct"] == -1.47
    assert tiger["holdings"][0]["code"] == "005930" and tiger["holdings_source"] == "KIS 상위 약 30개"


def _master(lines):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("X.COD", "\n".join(lines).encode("cp949"))
    return buffer.getvalue()


def _line(code, name, kind="3", etp="001", price="32.65"):
    cols = ["US", "23", "AMS", "아멕스", code, "AMS" + code, name, name + " ETF", kind, "USD", "4", "", price,
            "1", "1", "930", "1600", "N", "", "000", "0", "0", etp, "   "]
    return "\t".join(cols)


def test_us_sync_uses_kis_masters_and_stops_at_the_first_sec_refusal(store, monkeypatch):
    masters = {"nas": _master([_line("SQQQ", "PROSHARES QQQ -3X"), _line("AAPL", "애플", kind="2")]),
               "nys": _master([_line("SPY", "SS SPDR S&P 500 TRUST", price="724.36")]),
               "ams": _master([_line("SOXL", "DIREXION SEMICONDUCTOR DAILY 3X")])}
    calls = []

    def nport(series):
        calls.append(series)
        raise OSError("http_403")

    conn = db.connect(store)
    result = db.sync_us(conn, pause=0, sec_pause=0, limit=10,
                        download=lambda url: masters[url.split("/")[-1][:3]],
                        product_info=lambda code: {"etp_chas_erng_rt_dbnb": {"SQQQ": "-3.0"}.get(code, "1.0"),
                                                   "lstg_stck_num": "1000"},
                        nport=nport, series_table=lambda: {"SOXL": "S1", "SQQQ": "S2"})
    conn.close()
    assert result["ok"] == 3 and "sec stopped after 0" in result["sec"] and len(calls) == 1  # no second SEC call
    assert db.search("AAPL", "US") == []  # ordinary shares are not ETPs
    sqqq = db.profile("US", "SQQQ")
    assert sqqq["multiple"] == -3.0 and sqqq["net_assets"] == pytest.approx(32650)
    assert sqqq["net_assets_basis"] == "상장주식수×전일 종가 추정"


@pytest.mark.parametrize("index_name,expected", [
    ("S&P 500", "IVV"), ("NASDAQ 100", "QQQM"), ("PHLX Semiconductor Sector Index", "SOXQ"),
    ("Dow Jones U.S. Dividend 100 Price Return Index", "SCHD"), ("S&P 500 Top 10", None),
    ("KEDI 미국양자컴퓨팅 TOP10(PR)", None), (None, None),
])
def test_index_proxy_only_maps_well_known_indices(index_name, expected):
    assert db.index_proxy(index_name) == expected


def test_kr_product_without_holdings_gets_labelled_same_index_reference(store):
    conn = db.connect(store)
    db.replace_market(conn, "KR", [
        {"market": "KR", "code": "133690", "name": "TIGER 미국나스닥100", "index_name": "NASDAQ 100", "currency": "KRW"},
        {"market": "KR", "code": "069500", "name": "KODEX 200", "index_name": "KOSPI200", "currency": "KRW"},
    ], {"069500": [{"name": "삼성전자", "code": "005930", "weight": 31.3}]}, started_at="t", failed=0)
    db.replace_market(conn, "US", [
        {"market": "US", "code": "QQQM", "name": "INVESCO NASDAQ 100", "currency": "USD", "holdings_as_of": "2026-09-30"},
    ], {"QQQM": [{"name": "NVIDIA Corp", "weight": 9.1}, {"name": "Apple Inc", "weight": 8.2}]}, started_at="t", failed=0)
    conn.close()
    ref = db.profile("KR", "133690")["same_index_us_etf"]
    assert ref["code"] == "QQQM" and ref["holdings"][0]["name"] == "NVIDIA Corp" and "다를 수 있습니다" in ref["note"]
    assert "same_index_us_etf" not in db.profile("KR", "069500")  # has its own holdings


def test_sec_roll_refreshes_same_index_reference_funds_first():
    rows = [{"code": "VOO", "net_assets": 9e11, "sec_checked_at": None},
            {"code": "SOXQ", "net_assets": 5e8, "sec_checked_at": None}]
    seen = []
    note = db._roll_nport(rows, {}, sec_max=1, sec_pause=0, nport=lambda s: seen.append(s) or None,
                          series_table=lambda: {"VOO": "S1", "SOXQ": "S2"})
    assert seen == ["S2"] and note == "sec refreshed 1/1"


def test_sec_roll_skips_one_bad_filing_but_stops_at_a_refusal():
    rows = [{"code": c, "net_assets": n, "sec_checked_at": None} for c, n in (("VTI", 3e11), ("SCHD", 7e10), ("XLK", 6e10))]
    outcomes = {"S1": ValueError("source_too_large"), "S2": None, "S3": OSError("http_403")}
    seen = []

    def nport(series):
        seen.append(series)
        if isinstance(outcomes[series], Exception):
            raise outcomes[series]
        return outcomes[series]

    note = db._roll_nport(rows, {}, sec_max=10, sec_pause=0, nport=nport,
                          series_table=lambda: {"VTI": "S1", "SCHD": "S2", "XLK": "S3"})
    assert seen == ["S2", "S1", "S3"]  # SCHD is a same-index reference fund, refreshed first
    assert note == "sec stopped after 1: http_403"
    assert rows[0]["sec_checked_at"] and rows[2]["sec_checked_at"] is None  # skipped vs. retried next run


def test_transient_sec_errors_retry_next_run_and_theme_funds_keep_all_holdings():
    from prism_core import us_fund_holdings

    rows = [{"code": "JEPI", "net_assets": 4e10, "sec_checked_at": None},
            {"code": "BIG", "net_assets": 3e10, "sec_checked_at": None}]
    errors = {"S1": TimeoutError("The read operation timed out"), "S2": ValueError("source_too_large")}
    db._roll_nport(rows, {}, sec_max=5, sec_pause=0, nport=lambda s: (_ for _ in ()).throw(errors[s]),
                   series_table=lambda: {"JEPI": "S1", "BIG": "S2"})
    assert rows[0]["sec_checked_at"] is None and rows[1]["sec_checked_at"]  # timeout retries, too-large waits
    assert us_fund_holdings.is_transient(OSError("http_504")) and not us_fund_holdings.is_transient(OSError("http_403"))
    items = "".join(f"<invstOrSec><name>Stock {i}</name><pctVal>1.4</pctVal></invstOrSec>" for i in range(70))
    xml = (b'<edgarSubmission xmlns="http://www.sec.gov/edgar/nport"><genInfo><seriesId>S9</seriesId></genInfo>'
           + items.encode() + b"</edgarSubmission>")
    assert len(us_fund_holdings.parse_nport(xml, "S9")["holding_rows"]) == 70  # an equal-weight theme fund in full


def test_nport_documents_may_exceed_the_default_sec_size_cap(monkeypatch):
    from prism_core import us_fund_holdings

    seen = {}
    monkeypatch.setattr(us_fund_holdings, "_latest_filing_dir", lambda series: "https://www.sec.gov/Archives/edgar/data/1/2")
    monkeypatch.setattr(us_fund_holdings, "_get", lambda url, **kw: seen.update(kw) or b"<x/>")
    monkeypatch.setattr(us_fund_holdings, "parse_nport", lambda xml, series: {"ok": True})
    assert us_fund_holdings._from_series("S1") == {"ok": True}
    assert seen["max_bytes"] > 5_000_000


def test_prompt_starts_with_facts_not_limits():
    assert "확인된 사실로 답을 시작하세요" in etf_chat._INSTRUCTIONS
    assert "국내 상품의 구성이라고 쓰지 마세요" in etf_chat._INSTRUCTIONS


def test_help_and_footer_state_limits_and_responsibility():
    for text in (etf_chat.ETF_HELP, etf_chat.ETF_FOOTER):
        assert "상위 약 30개" in text and "SEC" in text and "투자 판단과 책임은 본인" in text
    assert etf_chat.ETF_HELP.count("• ") >= 15  # plenty of examples
    footer = etf_chat.ETF_FOOTER
    assert "데이터 출처와 한계" in footer and "• 국내: 한국투자증권" in footer and "• 미국: 한국투자증권" in footer
    assert "N-PORT" in footer and len(footer) < 450  # brief
    assert "사고팔라는 판단" in etf_chat._INSTRUCTIONS and "목표가" in etf_chat._INSTRUCTIONS


@pytest.mark.asyncio
async def test_answer_passes_read_only_tools_and_follow_up_history():
    seen = {}

    async def generate(*, agent, message, tools, **kwargs):
        seen.update(agent=agent, message=message, tools=tools, kwargs=kwargs)
        return "  답변입니다.  "

    history = [{"q": "SOXL 구성 알려줘", "a": "SOXL은 …"}]
    assert await etf_chat.answer("그럼 SOXS는?", history, generate=generate) == "답변입니다."
    names = {tool.name for tool in seen["tools"]}
    assert names == {"search_etfs", "get_etf", "find_etfs_holding", "compare_holdings", "query_database",
                     "price_trend", "data_status"}
    assert "이전 질문: SOXL 구성 알려줘" in seen["message"] and seen["message"].endswith("그럼 SOXS는?")


def _bot():
    from telegram_ai_bot import TelegramAIBot

    bot = object.__new__(TelegramAIBot)
    bot.daily_ask_usage, bot.etf_contexts = {}, {}
    bot.journal_contexts, bot.firecrawl_contexts, bot.insight_contexts = {}, {}, {}
    bot.check_channel_subscription = AsyncMock(return_value=True)
    bot.application = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(
        return_value=SimpleNamespace(message_id=777))))
    return bot


def _update(text="", reply_to=None):
    waiting = SimpleNamespace(delete=AsyncMock())
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=2),
        message=SimpleNamespace(text=text, reply_text=AsyncMock(return_value=waiting),
                                reply_to_message=SimpleNamespace(message_id=reply_to) if reply_to else None))


@pytest.mark.asyncio
async def test_bot_answers_inline_question_and_continues_on_reply(monkeypatch):
    from telegram_ai_bot import TelegramAIBot

    questions = []

    async def answer(question, history=None):
        questions.append((question, [t["q"] for t in history or []]))
        return f"{question}에 대한 답변"

    monkeypatch.setattr(etf_chat, "answer", answer)
    bot = _bot()
    await TelegramAIBot.handle_etf_start(bot, _update("/etf SOXL 구성"), SimpleNamespace(args=["SOXL", "구성"]))
    sent = bot.application.bot.send_message.await_args.kwargs["text"]
    assert "SOXL 구성에 대한 답변" in sent and "투자 판단과 책임은 본인" in sent and 777 in bot.etf_contexts

    await TelegramAIBot.handle_reply_to_evaluation(bot, _update("SOXS는?", reply_to=777), SimpleNamespace())
    assert questions[-1] == ("SOXS는?", ["SOXL 구성"])  # the follow-up saw the first turn
    assert bot.daily_ask_usage["1:etf"]["count"] == 2


@pytest.mark.asyncio
async def test_bot_refunds_the_daily_count_when_the_answer_fails(monkeypatch):
    from telegram_ai_bot import TelegramAIBot

    monkeypatch.setattr(etf_chat, "answer", AsyncMock(side_effect=TimeoutError()))
    bot = _bot()
    update = _update("괴리율 큰 ETF")
    await TelegramAIBot.handle_etf_query(bot, update, SimpleNamespace())
    assert bot.daily_ask_usage["1:etf"]["count"] == 0 and not bot.etf_contexts
    assert "차감되지 않았" in update.message.reply_text.await_args.args[0]
