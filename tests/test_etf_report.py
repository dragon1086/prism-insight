"""ETF/ETN on-demand report: facts, warnings, assembly and bot/service routing."""
from types import SimpleNamespace

import pandas as pd
import pytest

from prism_core import etf_report


class FakeKis:
    def __init__(self, quote, rows):
        self.quote, self.rows = quote, rows

    def _fetch(self, url, tr_id, params):
        if tr_id == "FHPST02400000":
            return SimpleNamespace(output=self.quote)
        return SimpleNamespace(output1={}, output2=self.rows)


def test_kr_facts_use_kis_units_and_holdings():
    # Values observed from KIS for KODEX 200 on 2026-12-09.
    quote = {"stck_prpr": "82025", "nav": "82040.79", "dprt": "-0.02", "trc_errt": "0.84",
             "etf_ntas_ttam": "211242", "etf_cnfg_issu_cnt": "202", "etf_trc_ert_mltp": "1.00",
             "etf_div_name": "수익증권형", "etf_rprs_bstp_kor_isnm": "KOSPI200", "stck_lstn_date": "20021014",
             "mbcr_name": "삼성자산운용(ETF)", "mtrt_date": "0"}
    rows = [{"stck_shrn_iscd": "005930", "hts_kor_isnm": "삼성전자", "etf_cnfg_issu_rlim": "31.34"}]
    facts = etf_report.kr_etf_facts("069500", source=FakeKis(quote, rows))
    assert facts["kind"] == "ETF" and facts["maturity"] is None
    assert facts["net_assets"] == pytest.approx(211242 * 1e8)
    assert facts["holdings"] == [("삼성전자", 31.34)]
    assert facts["expense_ratio"] is None


def test_kr_etn_is_labelled_and_warned():
    quote = {"etf_div_name": "ETN", "etf_trc_ert_mltp": "2.00", "mtrt_date": "20270611"}
    facts = etf_report.kr_etf_facts("Q500067", source=FakeKis(quote, []))
    warning = etf_report.derivative_warning("신한 레버리지 10년 국채선물 ETN", facts)
    assert facts["kind"] == "ETN" and "2배 레버리지" in warning and "20270611" in warning


_NPORT = b"""<?xml version="1.0"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/nport"><formData>
<genInfo><seriesId>S000012345</seriesId><repPdDate>2026-09-30</repPdDate></genInfo>
<fundInfo><netAssets>16772744192.5</netAssets></fundInfo>
<invstOrSecs>
<invstOrSec><name>NVIDIA Corp</name><pctVal>9.5</pctVal></invstOrSec>
<invstOrSec><name>Swap on ICE Semiconductor Index</name><pctVal>-12.25</pctVal></invstOrSec>
<invstOrSec><name>Broken row</name><pctVal>N/A</pctVal></invstOrSec>
</invstOrSecs></formData></edgarSubmission>"""


def test_nport_parse_keeps_largest_exposures_and_checks_series():
    from prism_core.us_fund_holdings import parse_nport

    parsed = parse_nport(_NPORT, "S000012345")
    assert parsed["report_date"] == "2026-09-30" and parsed["net_assets"] == pytest.approx(16772744192.5)
    assert parsed["holdings"] == [("Swap on ICE Semiconductor Index", -12.25), ("NVIDIA Corp", 9.5)]
    assert parse_nport(_NPORT, "S000099999") is None  # another series of the same trust


def test_nport_swap_lines_named_na_use_their_title():
    from prism_core.us_fund_holdings import parse_nport

    xml = _NPORT.replace(b"<name>Swap on ICE Semiconductor Index</name>",
                         b"<name>N/A</name><title>ICE SEMICONDUCTOR INDEX SWAP</title>")
    assert ("ICE SEMICONDUCTOR INDEX SWAP", -12.25) in parse_nport(xml, "S000012345")["holdings"]


def test_latest_nport_filing_is_read_from_the_html_list(monkeypatch):
    from prism_core import us_fund_holdings

    page = (b'<a href="/Archives/edgar/data/1424958/000119312526404435/0001193125-26-404435-index.htm">'
            b'<a href="/Archives/edgar/data/1424958/000119312526287433/0001193125-26-287433-index.htm">')
    seen = []
    monkeypatch.setattr(us_fund_holdings, "_get", lambda url: seen.append(url) or page)
    assert us_fund_holdings._latest_filing_dir("S000027920") == (
        "https://www.sec.gov/Archives/edgar/data/1424958/000119312526404435")
    assert "output=atom" not in seen[0]  # SEC answers 400 to the atom feed for series ids


def test_us_facts_use_kis_master_and_sec_without_yahoo(monkeypatch):
    from prism_core import us_fund_holdings, us_market_data

    monkeypatch.setattr(us_market_data, "product_info",
                        lambda t: {"etp_chas_erng_rt_dbnb": "-3.000000", "lstg_stck_num": "31701200"})
    monkeypatch.setattr(us_fund_holdings, "nport_holdings", lambda t: None)  # SEC blocked
    facts = etf_report.us_etf_facts("SQQQ")
    assert facts["multiple"] == -3.0 and facts["listed_shares"] == 31701200
    assert facts["holdings"] == [] and facts["net_assets"] is None
    assert "인버스" in etf_report.derivative_warning("ProShares UltraPro Short QQQ", facts)


def test_us_etp_check_uses_kis_multiple(monkeypatch):
    from prism_core import us_market_data

    monkeypatch.setattr(us_market_data, "product_info", lambda t: {"etp_chas_erng_rt_dbnb": {"AAPL": "0.000000"}.get(t, "1.000000")})
    assert etf_report.is_us_etp("SPY") and not etf_report.is_us_etp("AAPL")
    monkeypatch.setattr(us_market_data, "product_info", lambda t: (_ for _ in ()).throw(RuntimeError("down")))
    assert etf_report.is_us_etp("SPY") is False


def test_sec_allowlist_admits_only_fund_lookups():
    from prism_core import us_official_company_sources as sources

    sources._validate_url("https://www.sec.gov/files/company_tickers_mf.json")
    sources._validate_url("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=S000012345&type=NPORT-P")
    with pytest.raises(ValueError):
        sources._validate_url("https://www.sec.gov/Archives/edgar/data/1/primary_doc.xml?x=1")


def test_plain_etf_has_no_warning_and_inverse_does():
    assert etf_report.derivative_warning("KODEX 200", {"multiple": 1.0, "kind": "ETF"}) == ""
    assert "인버스" in etf_report.derivative_warning("SQQQ", {"multiple": -3.0, "kind": "ETF"})


def _frame(n=300):
    close = [100 + i * 0.1 for i in range(n)]
    index = pd.date_range("2025-01-01", periods=n, freq="B")
    return pd.DataFrame({"Close": close, "High": [c + 1 for c in close], "Volume": [1000] * n}, index=index)


def test_trend_and_fact_tables_keep_unknowns_explicit():
    trend = etf_report.trend_facts(_frame())
    assert trend["ret_1y"] == pytest.approx((129.9 / (129.9 - 25.2) - 1) * 100)
    facts = {"currency": "KRW", "kind": "ETF", "multiple": 1.0, "holdings": [("삼성전자", 31.34)], "sectors": []}
    tables = etf_report.fact_tables(facts, trend, None, "KOSPI200", None)
    assert "| 총보수(연) | 확인 불가 |" in tables["costs"]
    assert "| 삼성전자 | 31.34% |" in tables["holdings"]
    assert "**확인 불가**" in tables["market"]  # regime unknown stays unknown


class FakeRG:
    """Stands in for cores.report_generation (the US process passes its own loaded copy)."""

    def __init__(self, text):
        self.text, self.messages = text, []

    class ReportAgent:
        def __init__(self, name, instruction, server_names=()):
            self.name, self.instruction = name, instruction

    async def _generate_agent_text(self, agent, message, **kwargs):
        self.messages.append(message)
        return self.text


@pytest.mark.asyncio
async def test_chapter_places_each_table_under_its_heading_and_keeps_house_numbering():
    tables = {"overview": "| 항목 | 값 |\n|---|---|\n| 상품 구분 | ETF |", "holdings": "HOLDINGS",
              "costs": "COSTS", "market": "MARKET"}
    rg = FakeRG("## 엉뚱한 제목\n\n#### 상품 개요\n개요 해설입니다.\n\n#### 구성 종목 현황\n집중도 해설입니다.\n\n"
                "#### 추종 지수와 시장 국면\n국면 해설입니다.")
    chapter = await etf_report.write_etf_chapter("KODEX 200", "069500", "20261209", tables, "", rg)
    assert chapter.startswith("### 2-1. ETF 구성·비용 분석") and "엉뚱한 제목" not in chapter
    assert "#### 상품 개요\n\n| 항목 | 값 |" in chapter and "#### 구성 종목 현황\n\nHOLDINGS" in chapter
    assert chapter.rstrip().endswith("#### 괴리율·비용·유동성 지표\n\nCOSTS")  # dropped heading is appended
    assert "| 상품 구분 | ETF |" in rg.messages[0]  # the writer saw the same numbers


@pytest.mark.asyncio
async def test_kr_etf_report_uses_company_writers_in_house_layout(monkeypatch):
    import cores.agents as agents_module
    import cores.data_prefetch as prefetch_module
    import cores.evaluation_frame as frame_module
    import cores.report_calendar as calendar_module
    import cores.report_generation as rg
    import cores.stock_chart as chart_module

    quote = {"etf_trc_ert_mltp": "2.00", "etf_div_name": "ETF", "etf_rprs_bstp_kor_isnm": "KRX SK하이닉스 지수"}
    real_facts = etf_report.kr_etf_facts
    monkeypatch.setattr(etf_report, "kr_etf_facts", lambda code: real_facts(code, source=FakeKis(quote, [])))
    monkeypatch.setattr(prefetch_module, "prefetch_kr_analysis_data", lambda *a: {})
    monkeypatch.setattr(calendar_module, "calendar_context", lambda d: "")
    monkeypatch.setattr(agents_module, "get_agent_directory", lambda *a, **k: {s: s for s in a[3]})
    monkeypatch.setattr(frame_module, "_daily", lambda market, symbol, days: _frame())
    monkeypatch.setattr(frame_module, "live_regime", lambda market: "sideways")
    monkeypatch.setattr(chart_module, "get_chart_as_base64_html", lambda *a, **k: "<img/>")
    seen = {}

    async def section(agent, section, *a):
        return f"\n\n### 1-{1 if section == 'price_volume_analysis' else 2}. {section} 분석\n\n본문입니다."

    async def market(agent, section, *a):
        return "\n\n### 4. 시장 분석\n\n시장 본문입니다."

    async def chapter_text(agent, message, **k):
        return "#### 상품 개요\n해설입니다."

    async def strategy(reports, combined, *a, product_note=""):
        seen["strategy"] = (product_note, "ETF_PROFILE" in combined)
        return "\n\n### 5-1. 투자 전략 및 의견\n\n#### 핵심 투자 논리: 겉과 속\n\n논리입니다."

    async def summary(reports, *a, product_note=""):
        seen["summary"] = product_note
        return "# RISE (0192L0) 분석 보고서\n\n## 핵심 요약\n\n**한 줄 결론** — 요약입니다."

    monkeypatch.setattr(rg, "generate_report", section)
    monkeypatch.setattr(rg, "generate_market_report", market)
    monkeypatch.setattr(rg, "_generate_agent_text", chapter_text)
    monkeypatch.setattr(rg, "generate_investment_strategy", strategy)
    monkeypatch.setattr(rg, "generate_summary", summary)

    report = await etf_report.analyze_kr_etf("0192L0", "RISE", "20261209")
    order = [report.index(h) for h in ("## 핵심 요약", "## 1. 기술적 분석", "### 가격 및 거래량 차트",
                                       "## 2. ETF 구성·비용 분석", "### 2-1. ETF 구성·비용 분석",
                                       "## 3. 시장 분석", "### 3. 시장 분석", "## 4. 투자 전략",
                                       "### 4-1. 투자 전략 및 의견")]
    assert order == sorted(order) and "5-1." not in report and "### 4. 시장" not in report
    assert "| 기간 | 이 상품 | KOSPI200" in report  # benchmark column for a non-benchmark product
    assert report.startswith("# RISE (0192L0) ETF 분석 보고서") and "2배 레버리지" in report
    assert "ETF·ETN 보고서입니다" in seen["summary"] and seen["strategy"][1]
    assert "레버리지·인버스·ETN 상품" in seen["strategy"][0]


def test_service_routes_etf_to_fund_report_without_filing_cache_rule(monkeypatch, tmp_path):
    from prism_core import report_service

    calls = []
    monkeypatch.setattr(report_service, "get_cached_report", lambda *a, **k: calls.append(k) or (False, "", None, None))
    monkeypatch.setattr(report_service, "generate_report_response_sync", lambda *a: pytest.fail("stock path"))
    monkeypatch.setattr(report_service, "generate_etf_report_response_sync", lambda *a: f"# {a[2]} 보고서\n본문")
    monkeypatch.setattr(report_service, "save_report", lambda *a: tmp_path / "r.md")
    monkeypatch.setattr(report_service, "save_pdf_report", lambda *a: tmp_path / "r.pdf")
    artifact = report_service.generate_report("069500", "KODEX 200", etf=True)
    assert artifact.succeeded and "KODEX 200" in artifact.content
    assert calls == [{}]  # no require_dart_depth for a fund


def test_bot_resolves_alphanumeric_etf_codes_and_names():
    from telegram_ai_bot import TelegramAIBot

    bot = SimpleNamespace(etp_map={"069500": "KODEX 200", "0192L0": "RISE SK하이닉스단일종목레버리지"})
    assert TelegramAIBot.resolve_etf(bot, "0192l0") == ("0192L0", "RISE SK하이닉스단일종목레버리지", None)
    assert TelegramAIBot.resolve_etf(bot, "KODEX 200")[0] == "069500"
    assert TelegramAIBot.resolve_etf(SimpleNamespace(), "KODEX 200")[2]  # no list loaded: not found
