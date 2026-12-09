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


def test_trend_and_rendered_facts_keep_unknowns_explicit():
    trend = etf_report.trend_facts(_frame())
    assert trend["ret_1y"] == pytest.approx((129.9 / (129.9 - 25.2) - 1) * 100)
    facts = {"currency": "KRW", "kind": "ETF", "multiple": 1.0, "holdings": [("삼성전자", 31.34)], "sectors": []}
    text = etf_report.render_facts(facts, trend, None, "KOSPI200", None)
    assert "| 총보수(연) | 확인 불가 |" in text
    assert "| 삼성전자 | 31.34% |" in text
    assert "**확인 불가**" in text  # regime unknown stays unknown


@pytest.mark.asyncio
async def test_analyze_etf_assembles_warning_body_facts_and_disclaimer(monkeypatch):
    import cores.evaluation_frame as frame_module

    facts = {"currency": "USD", "kind": "ETF", "multiple": 3.0, "holdings": [], "sectors": [], "listed_shares": 1000}
    monkeypatch.setattr(etf_report, "us_etf_facts", lambda code: facts)
    monkeypatch.setattr(frame_module, "_daily", lambda market, symbol, days: _frame())
    monkeypatch.setattr(frame_module, "live_regime", lambda market: "sideways")
    monkeypatch.setattr(etf_report, "_chart", lambda *a: None)

    async def write(*args):
        return "# 제목 중복\n\n## 핵심 요약\n\n요약입니다.\n## 3. 괴리율·비용·유동성\n총보수는 연 0.75%입니다."

    monkeypatch.setattr(etf_report, "_write", write)
    report = await etf_report.analyze_etf("US", "SOXL", "Direxion Daily Semiconductor Bull 3X Shares", "20261209")
    assert report.startswith("# Direxion Daily Semiconductor Bull 3X Shares (SOXL) ETF 분석 보고서")
    assert "3배 레버리지" in report and "## 핵심 요약" in report and "제목 중복" not in report
    assert "**횡보장**" in report and "## 자료 (숫자 기준)" in report
    assert "\n## 3. 괴리율·비용·유동성\n\n총보수는" in report  # heading not glued to Korean prose
    assert "| 규모 추정 (상장주식수×최근 종가) | $129.9K |" not in report  # $ millions formatting below
    assert "| 규모 추정 (상장주식수×최근 종가) | $0.1M |" in report and "| 최근 종가 | $129.90 |" in report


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
