"""On-demand ETF/ETN report for the Telegram /report and /us_report commands.

Report-only: never a screening, BUY or SELL input. The report reuses the company
report's writers, charts and skeleton (technical, investor flow, market, strategy,
summary) and puts an ETF chapter (holdings, NAV premium, tracking error, size, fees,
regime) where filings and fundamentals would be. A value the source does not give
prints as unknown, never a guess. US orchestration lives in prism-us/cores/us_etf_analysis.py.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime

logger = logging.getLogger(__name__)

_KR_PRICE = ("/uapi/etfetn/v1/quotations/inquire-price", "FHPST02400000")
_KR_COMPONENTS = ("/uapi/etfetn/v1/quotations/inquire-component-stock-price", "FHKST121600C0")
_TOP = 10
# KR benchmark: KODEX 200 stands in for KOSPI 200 so both sides use the same daily source.
_BENCHMARK = {"KR": ("069500", "KOSPI200(KODEX 200 기준)"), "US": ("SPY", "S&P 500(SPY 기준)")}
UNKNOWN = "확인 불가"


def _num(value):
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def kr_etf_facts(code: str, *, source=None) -> dict:
    """KIS ETF/ETN quote and holdings (read-only quotations)."""
    from cores.market_data.kis_source import KisSource

    source = source or KisSource()
    params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}
    quote = getattr(source._fetch(*_KR_PRICE, params), "output", None) or {}
    net_assets = _num(quote.get("etf_ntas_ttam"))  # KIS unit: 100 million KRW
    maturity = str(quote.get("mtrt_date") or "").strip()
    facts = {
        "currency": "KRW",
        "kind": "ETN" if quote.get("etf_div_name") == "ETN" or code.startswith("Q") else "ETF",
        "price": _num(quote.get("stck_prpr")),
        "nav": _num(quote.get("nav")),
        "premium": _num(quote.get("dprt")),
        "tracking_error": _num(quote.get("trc_errt")),
        "net_assets": net_assets * 100_000_000 if net_assets else None,
        "multiple": _num(quote.get("etf_trc_ert_mltp")),
        "index": quote.get("etf_rprs_bstp_kor_isnm") or None,
        "manager": quote.get("mbcr_name") or None,
        "listed": quote.get("stck_lstn_date") or None,
        "maturity": maturity if maturity not in ("", "0") else None,
        "component_count": _num(quote.get("etf_cnfg_issu_cnt")),
        "expense_ratio": None,  # KIS quotes carry no fee field
        "holdings": [],
        "holding_rows": [],  # every row KIS returns (about the top 30), with codes, for the ETF database
        "sectors": [],
        "day_change": _num(quote.get("prdy_ctrt")),
        "volume": _num(quote.get("acml_vol")),
        "from_year_high": _num(quote.get("dryy_hgpr_vrss_prpr_rate")),
        "listed_shares": _num(quote.get("lstn_stcn")),
        "category": quote.get("etf_div_name") or None,
    }
    try:
        body = source._fetch(*_KR_COMPONENTS, {**params, "FID_COND_SCR_DIV_CODE": "11216"})
        rows = getattr(body, "output2", None) or []
        facts["holding_rows"] = [{"code": row.get("stck_shrn_iscd") or None, "name": row.get("hts_kor_isnm") or None,
                                  "weight": _num(row.get("etf_cnfg_issu_rlim"))}
                                 for row in rows if row.get("hts_kor_isnm") or row.get("stck_shrn_iscd")]
        facts["holdings"] = [(row["name"] or row["code"], row["weight"]) for row in facts["holding_rows"][:_TOP]]
    except Exception as e:  # noqa: BLE001 - holdings are optional
        logger.warning("ETF holdings unavailable for %s: %s", code, type(e).__name__)
    return facts


def is_us_etp(ticker: str) -> bool:
    """KIS lists a tracking multiple only for ETPs (0 for an ordinary share); unknown stays a stock."""
    try:
        from prism_core import us_market_data

        return bool(_num(us_market_data.product_info(ticker).get("etp_chas_erng_rt_dbnb")))
    except Exception as e:  # noqa: BLE001 - the company report remains the default
        logger.warning("US ETP check unavailable for %s: %s", ticker, type(e).__name__)
        return False


def us_etf_facts(ticker: str) -> dict:
    """KIS product master plus the latest SEC N-PORT holdings (no unlicensed sources)."""
    from prism_core import us_market_data
    from prism_core.us_fund_holdings import nport_holdings

    info = us_market_data.product_info(ticker)
    shares = _num(info.get("lstg_stck_num"))
    nport = nport_holdings(ticker) or {}
    report_date = nport.get("report_date")
    return {
        "currency": "USD",
        "kind": "ETF",
        "price": None,  # filled from the daily bars by analyze_us_etf
        "nav": None,
        "premium": None,
        "tracking_error": None,
        "net_assets": nport.get("net_assets"),
        "net_assets_label": f"순자산 규모 (SEC 공시 {report_date} 기준)" if report_date else None,
        "listed_shares": shares,
        "multiple": _num(info.get("etp_chas_erng_rt_dbnb")),
        "index": None,
        "manager": None,
        "listed": None,
        "maturity": None,
        "component_count": nport.get("holdings_count"),
        "expense_ratio": None,
        "holdings": nport.get("holdings") or [],
        "holdings_label": f"SEC N-PORT 공시, {report_date} 기준" if report_date else None,
        "sectors": [],
    }


def derivative_warning(name: str, facts: dict) -> str:
    """Front-page warning for leveraged, inverse or note-type products."""
    multiple = facts.get("multiple")
    inverse = (multiple is not None and multiple < 0) or "인버스" in name
    leveraged = (multiple is not None and abs(multiple) > 1) or "레버리지" in name
    notes = []
    if leveraged or inverse:
        label = "인버스" if inverse and not leveraged else ("레버리지" if not inverse else "인버스 레버리지")
        times = f" {abs(multiple):g}배" if multiple and abs(multiple) != 1 else ""
        notes.append(f"이 상품은 하루 수익률의{times} {label} 상품입니다. 매일 배수를 다시 맞추기 때문에 여러 날 보유하면 "
                     "기초지수 수익률의 단순 배수와 달라지고, 오르내림이 반복되는 장에서는 지수가 제자리여도 손실이 쌓입니다. "
                     "단기 매매용으로 설계된 상품입니다.")
    if facts.get("kind") == "ETN":
        due = f" 만기일은 {facts['maturity']}입니다." if facts.get("maturity") else ""
        notes.append("ETN은 증권사가 발행한 채권형 상품이라 발행사가 지급하지 못하면 손실이 날 수 있고, "
                     f"유동성공급자 보유 비중이 높으면 가격이 지표가치와 벌어지기 쉽습니다.{due}")
    return "\n\n".join(f"> ⚠️ {note}" for note in notes)


def trend_facts(frame) -> dict:
    """Returns, moving averages and volume pace from daily bars (oldest first)."""
    close = frame["Close"].astype(float)
    last = float(close.iloc[-1])

    def ret(sessions):
        return (last / float(close.iloc[-1 - sessions]) - 1) * 100 if len(close) > sessions else None

    def ma(sessions):
        return float(close.tail(sessions).mean()) if len(close) >= sessions else None

    high = float(frame["High"].astype(float).tail(252).max())
    volume = frame["Volume"].astype(float) if "Volume" in frame.columns else None
    pace = None
    if volume is not None and len(volume) >= 60 and volume.tail(60).mean() > 0:
        pace = float(volume.tail(5).mean() / volume.tail(60).mean())
    return {"close": last, "ret_1m": ret(21), "ret_3m": ret(63), "ret_6m": ret(126), "ret_1y": ret(252),
            "ma20": ma(20), "ma50": ma(50), "ma200": ma(200), "from_high": (last / high - 1) * 100 if high else None,
            "volume_pace": pace, "avg_volume": float(volume.tail(20).mean()) if volume is not None else None,
            "last_date": str(frame.index[-1])[:10]}


async def bars_trend(market: str, symbol: str, daily) -> dict | None:
    """Trend facts from ~400 calendar days of bars; unknown (None) when the bars are unavailable."""
    try:
        frame = await asyncio.to_thread(daily, market, symbol, 400)
    except Exception as e:  # noqa: BLE001 - trend stays unknown
        logger.warning("Daily bars unavailable for %s: %s", symbol, type(e).__name__)
        return None
    return trend_facts(frame) if frame is not None and len(frame) else None


def _pct(value, signed=True):
    if value is None:
        return UNKNOWN
    return f"{value:+.2f}%" if signed else f"{value:.2f}%"


def _money(value, currency):
    if not value:
        return UNKNOWN
    if currency == "KRW":
        return f"{value / 1e12:,.2f}조원" if value >= 1e12 else f"{value / 1e8:,.0f}억원"
    return f"${value / 1e9:,.2f}B" if value >= 1e9 else f"${value / 1e6:,.1f}M"


def _price(value, currency):
    if value is None:
        return UNKNOWN
    return f"{value:,.0f}원" if currency == "KRW" else f"${value:,.2f}"


def fact_tables(facts: dict, trend: dict | None, benchmark: dict | None, benchmark_label: str,
                regime_label: str | None) -> dict:
    """Deterministic tables, one per chapter subsection (keys match ``SUBSECTIONS``)."""
    cur = facts["currency"]
    multiple = facts.get("multiple")
    listed = facts.get("listed")

    def table(rows, head=("항목", "값")):
        return "\n".join([f"| {head[0]} | {head[1]} |", "|---|---|"] + [f"| {k} | {v} |" for k, v in rows])

    overview = [
        ("상품 구분", facts.get("kind") or UNKNOWN),
        ("운용사·발행사", facts.get("manager") or UNKNOWN),
        ("추종 지수·분류", facts.get("index") or UNKNOWN),
        ("추종 배수", f"{multiple:g}배" if multiple is not None else UNKNOWN),
        ("상장일", f"{listed[:4]}.{listed[4:6]}.{listed[6:8]}" if listed and len(listed) >= 8 else UNKNOWN),
        (facts.get("net_assets_label") or "순자산 규모", _money(facts.get("net_assets"), cur)),
        ("구성 종목 수", f"{facts['component_count']:,.0f}" if facts.get("component_count") else UNKNOWN),
    ]
    if facts.get("maturity"):
        overview.append(("만기일", facts["maturity"]))
    holdings = ""
    if facts.get("holdings"):
        basis = f" ({facts['holdings_label']})" if facts.get("holdings_label") else ""
        holdings = f"상위 구성 종목 최대 {_TOP}개{basis}\n\n" + table(
            [(name, _pct(weight, signed=False)) for name, weight in facts["holdings"]], ("종목", "비중"))
    if facts.get("sectors"):
        holdings += "\n\n" + table([(name, _pct(w, signed=False)) for name, w in facts["sectors"]], ("업종", "비중"))
    costs = [
        (facts.get("price_label", "현재가"), _price(facts.get("price"), cur)),
        ("순자산가치(NAV)", _price(facts.get("nav"), cur)),
        ("괴리율(시장가-NAV)", _pct(facts.get("premium"))),
        ("추적오차율", _pct(facts.get("tracking_error"), signed=False)),
        ("총보수(연)", _pct(facts.get("expense_ratio"), signed=False)),
    ]
    if trend:
        costs += [("20일 평균 거래량", f"{trend['avg_volume']:,.0f}" if trend.get("avg_volume") else UNKNOWN),
                  ("최근 5일 거래량 ÷ 60일 평균", f"{trend['volume_pace']:.2f}배" if trend.get("volume_pace") else UNKNOWN)]
    market = ""
    if trend:
        periods = (("ret_1m", "1개월"), ("ret_3m", "3개월"), ("ret_6m", "6개월"), ("ret_1y", "1년"))
        if benchmark:
            rows = [f"| 기간 | 이 상품 | {benchmark_label} |", "|---|---|---|"] + [
                f"| {label} | {_pct(trend.get(key))} | {_pct(benchmark.get(key))} |" for key, label in periods]
        else:  # the product is its own benchmark (KODEX 200), or the benchmark bars were unavailable
            rows = ["| 기간 | 이 상품 |", "|---|---|"] + [f"| {label} | {_pct(trend.get(key))} |" for key, label in periods]
        market = "\n".join([f"기간 수익률 ({trend['last_date']} 종가 기준)", ""] + rows) + "\n\n"
    market += (f"현재 {'한국' if cur == 'KRW' else '미국'} 시장 국면: **{regime_label or UNKNOWN}** "
               "(프리즘 6단계 국면 판정과 같은 계산)")
    return {"overview": table(overview), "holdings": holdings or f"구성 종목: {UNKNOWN}",
            "costs": table(costs), "market": market}


# clean_markdown keeps a heading only when it carries a section keyword (개요·현황·지표·시장).
SUBSECTIONS = (("overview", "#### 상품 개요"), ("holdings", "#### 구성 종목 현황"),
               ("costs", "#### 괴리율·비용·유동성 지표"), ("market", "#### 추종 지수와 시장 국면"))

_CHAPTER_INSTRUCTION = """당신은 개인 투자자에게 ETF·ETN을 분석해 주는 애널리스트입니다. 기업 분석 보고서의 '펀더멘털 분석' 자리에 들어갈
'ETF 구성·비용 분석' 장을 씁니다. <facts>의 숫자만 근거로 쓰고, 없는 숫자는 만들지 마세요.
"확인 불가" 항목은 한 번만 짧게 밝히고 반복하지 마세요. 표는 보고서에 따로 실리므로 다시 그리지 말고 해석을 쓰세요.
겉으로 보이는 것과 들여다봐야 보이는 것을 구분해 주세요(예: 이름은 지수 분산형이지만 상위 두 종목이 절반을 넘는 경우,
괴리율이 커서 시장가로 사면 순자산가치보다 비싸게 사는 경우, 레버리지·인버스 상품이 매일 배수를 다시 맞춰 오래 보유하면
기초지수의 단순 배수와 달라지는 경우). 뉴스·테마는 근거로 쓰지 않습니다.

## 형식
- 첫 줄 제목: "### 2-1. ETF 구성·비용 분석"
- 이어서 아래 네 소제목을 이 순서 그대로 쓰고, 각각 2~4문단의 산문으로 씁니다.
#### 상품 개요
#### 구성 종목 현황
#### 괴리율·비용·유동성 지표
#### 추종 지수와 시장 국면
- 다른 ##·### 제목은 만들지 마세요. 중요한 판단과 숫자는 **굵게** 강조합니다.
- 보고서 본문은 반드시 높임말(합쇼체, '~입니다', '~합니다')로 씁니다."""


def place_tables(chapter: str, tables: dict) -> str:
    """Put each fact table right under its subsection heading; append any the writer dropped."""
    for key, heading in SUBSECTIONS:
        match = re.search(rf"(?m)^{re.escape(heading)}[^\n]*\n", chapter)
        if match:
            chapter = chapter[:match.end()] + "\n" + tables[key] + "\n\n" + chapter[match.end():]
        else:
            chapter += f"\n\n{heading}\n\n{tables[key]}\n"
    return chapter


async def write_etf_chapter(name: str, code: str, reference_date: str, tables: dict, warning: str,
                            report_generation) -> str:
    """The ETF chapter in the house report style; ``report_generation`` is the root module
    (passed in because the US process shadows ``cores``)."""
    from prism_core.report_presentation import report_narrative_contract

    facts = "\n\n".join(f"{heading[5:]}\n{tables[key]}" for key, heading in SUBSECTIONS)
    message = (f"{name}({code})의 ETF 구성·비용 분석 장을 작성해주세요. 기준일 {reference_date}\n\n<facts>\n{facts}\n"
               + (f"\n파생형·ETN 위험(보고서 맨 앞 경고와 같은 내용):\n{warning}\n" if warning else "")
               + "</facts>")
    agent = report_generation.ReportAgent(name="etf_profile_agent",
                                          instruction=_CHAPTER_INSTRUCTION + report_narrative_contract("ko"))
    text = await report_generation._generate_agent_text(agent, message, max_tokens=12000, max_iterations=1)
    text = re.sub(r"^\s*#{1,2}\s[^\n]*\n+", "", (text or "").strip())  # no stray report-level titles
    if not text.lstrip().startswith("### 2-1."):
        text = "### 2-1. ETF 구성·비용 분석\n\n" + text
    return place_tables(text, tables)


def product_notes(warning: str) -> tuple[str, str]:
    """How an ETF maps onto the stock summary/strategy formats (summary note, strategy note)."""
    derivative = ("\n- 레버리지·인버스·ETN 상품입니다. 매일 배수를 다시 맞추거나 발행사 위험이 있다는 점을 판단에 반영하고, "
                  "중기·장기 보유 관점에서는 이 구조가 맞지 않을 수 있음을 분명히 쓰세요." if warning else "")
    summary = ("\n\n## 이 보고서는 ETF·ETN 보고서입니다\n위 형식을 그대로 따르되 다음만 바꿔 쓰세요.\n"
               "- 3번 '재료와 테마 흐름'은 뉴스 장이 없으므로 시장 분석 장의 업종·테마 흐름과 구성 종목 흐름에서만 씁니다.\n"
               "- 4번 '숫자 뒤에 숨은 이야기'는 공시 대신 'ETF 구성·비용 분석' 장에서 겉과 속을 찾습니다"
               "(구성 집중도, 괴리율·추적오차, 규모·거래량, 배수 구조).\n"
               "- 5번 '경쟁사와 비교하면'은 생략합니다.\n"
               "- 6번은 '구성 종목과 가격·수급의 연결'이라는 머리말로, 상위 구성 종목과 추종 지수의 흐름이 "
               "이 상품의 가격과 투자자 매매를 설명하는지 씁니다." + derivative)
    strategy = ("\n\n## 이 보고서는 ETF·ETN 보고서입니다\n"
                "- 기업 기본 정보·실적·공시 대신 'ETF 구성·비용 분석' 장을 기본 정보로 사용합니다.\n"
                "- 핵심 모니터링 요소의 실적 지표 대신 상위 구성 종목, 추종 지수, 괴리율, 순자산 규모 변화를 씁니다.\n"
                "- 제목 번호는 '### 4-1. 투자 전략 및 의견'으로 씁니다." + derivative)
    return summary, strategy


def renumber(text: str, old: int, new: int) -> str:
    """Company-report writers number their own headings (market 4, strategy 5); the ETF report has no news chapter."""
    return re.sub(rf"(?m)^(#{{2,4}})[ \t]+{old}(?=[.-])", rf"\g<1> {new}", text.lstrip("\n"))


def renumber_strategy(strategy: str) -> str:
    return renumber(strategy, 5, 4)


def assemble(name: str, code: str, kind: str, reference_date: str, warning: str, summary: str,
             technical: list[str], chapter: str, market: str, strategy: str, references: list[str],
             disclaimer: str) -> str:
    """Same skeleton and headings as the company report, with the ETF chapter in place of fundamentals."""
    date = f"{reference_date[:4]}.{reference_date[4:6]}.{reference_date[6:]}"
    parts = [f"# {name} ({code}) {kind} 분석 보고서", "", f"**발행일:** {date}", "", "---", ""]
    if warning:
        parts += [warning, ""]
    parts += [summary.strip(), "", "## 1. 기술적 분석", ""] + [t for t in technical if t] + [
        "## 2. ETF 구성·비용 분석", "", chapter, "", "## 3. 시장 분석", "", market, "",
        "## 4. 투자 전략", "", strategy, ""]
    if any(references):
        parts += ["## 자료 기준과 주요 계산 지표", "", "\n\n".join(r for r in references if r), ""]
    parts += ["---", "", disclaimer]
    return "\n".join(parts) + "\n"


def strip_summary_title(summary: str, name: str, code: str) -> str:
    summary = re.sub(r"^#\s*" + re.escape(name) + r"\s*\(" + re.escape(code) + r"\)[^\n]*\n+", "", summary.lstrip("\n"))
    summary = re.sub(r"^\*{0,2}(Publication Date|발행일)\*{0,2}\s*:\s*[^\n]+\n+", "", summary)
    return re.sub(r"^-{3,}\s*\n+", "", summary).lstrip("\n")


async def analyze_kr_etf(code: str, name: str, reference_date: str | None = None) -> str:
    """Korean ETF/ETN report built from the company report's own writers and charts."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    import cores.report_generation as rg
    from cores.agents import get_agent_directory
    from cores.data_prefetch import prefetch_kr_analysis_data
    from cores.evaluation_frame import REGIME_KO, _daily, live_regime
    from cores.report_calendar import calendar_context
    from cores.stock_chart import create_price_chart, create_trading_volume_chart, get_chart_as_base64_html
    from cores.utils import clean_markdown
    from prism_core.kr_report_context import synthesis_reference_context
    from prism_core.market_report_context import public_market_analysis
    from prism_core.report_presentation import humanize_report_status

    language = "ko"
    reference_date = reference_date or datetime.now().strftime("%Y%m%d")
    facts = await asyncio.to_thread(kr_etf_facts, code)
    year_ago = (datetime.strptime(reference_date, "%Y%m%d") - timedelta(days=365)).strftime("%Y%m%d")
    try:
        prefetched = await asyncio.to_thread(prefetch_kr_analysis_data, code, reference_date, year_ago)
    except Exception as e:  # noqa: BLE001 - writers fall back to their tools, as in analyze_stock
        logger.warning("ETF prefetch failed for %s: %s", code, e)
        prefetched = {}
    prefetched["price_observed_at"] = datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None).isoformat(timespec="minutes")
    prefetched["report_calendar_context"] = await asyncio.to_thread(calendar_context, reference_date)

    sections = ["price_volume_analysis", "investor_trading_analysis", "market_index_analysis"]
    agents = get_agent_directory(name, code, reference_date, sections, language, prefetched_data=prefetched)
    reports = {}
    for section in sections:  # sequential, like the company report's default mode
        try:
            if section == "market_index_analysis":
                reports[section] = await rg.generate_market_report(agents[section], section, reference_date, logger, language)
            else:
                reports[section] = await rg.generate_report(agents[section], section, name, code, reference_date, logger, language)
        except Exception as e:  # noqa: BLE001
            logger.error("ETF section %s failed: %s", section, e)
            reports[section] = f"Analysis failed: {section}"
    reports["market_index_analysis"] = renumber(public_market_analysis(
        reports["market_index_analysis"], None, language, require_citation_integrity=True), 4, 3)

    trend = await bars_trend("KR", code, _daily)
    benchmark = None if code == _BENCHMARK["KR"][0] else await bars_trend("KR", _BENCHMARK["KR"][0], _daily)
    regime = await asyncio.to_thread(live_regime, "KR")
    tables = fact_tables(facts, trend, benchmark, _BENCHMARK["KR"][1], REGIME_KO.get(regime, regime))
    warning = derivative_warning(name, facts)
    reports["etf_profile"] = await write_etf_chapter(name, code, reference_date, tables, warning, rg)

    summary_note, strategy_note = product_notes(warning)
    shared = synthesis_reference_context(prefetched, language)
    combined = shared + "".join(f"\n\n--- {key.upper()} ---\n\n{reports[key]}"
                                for key in ("price_volume_analysis", "investor_trading_analysis", "etf_profile",
                                            "market_index_analysis"))
    strategy = await rg.generate_investment_strategy(reports, combined, name, code, reference_date, logger, language,
                                                     product_note=strategy_note)
    reports["investment_strategy"] = renumber_strategy(strategy)
    summary = await rg.generate_summary({"shared_reference": shared, **reports}, name, code, reference_date, logger,
                                        language, product_note=summary_note)

    def chart(function, title, **kwargs):
        try:
            return get_chart_as_base64_html(code, name, function, title, width=900, dpi=80, image_format="jpg",
                                            compress=True, **kwargs)
        except Exception as e:  # noqa: BLE001 - optional chart
            logger.warning("ETF chart %s unavailable: %s", title, type(e).__name__)
            return None

    price_chart = chart(create_price_chart, "Price Chart", days=730, adjusted=True)
    volume_chart = chart(create_trading_volume_chart, "Trading Volume Chart", days=30)
    charts = ""
    if price_chart or volume_chart:
        charts = "### 가격 및 거래량 차트\n\n" + "".join(
            f"#### {title}\n\n{html}\n\n" for title, html in (("가격 차트", price_chart), ("거래량 차트", volume_chart)) if html)
    references = [prefetched.get("report_calculation_reference", ""), prefetched.get("market_calculation_reference", "")]
    report = assemble(name, code, facts["kind"], reference_date, warning, strip_summary_title(summary, name, code),
                      [reports["price_volume_analysis"], charts, reports["investor_trading_analysis"]],
                      reports["etf_profile"], reports["market_index_analysis"], reports["investment_strategy"],
                      references, rg.get_disclaimer(language))
    return humanize_report_status(clean_markdown(report), language)
