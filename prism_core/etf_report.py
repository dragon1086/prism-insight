"""On-demand ETF/ETN report for the Telegram /report and /us_report commands.

Report-only: never a screening, BUY or SELL input. The stock report pipeline is
built around filings, earnings and peers, which an ETF does not have, so this
path fetches what describes a fund instead (holdings, NAV premium, tracking
error, size, fees, the market regime) and lets the model interpret only those
numbers. A value the source does not give prints as unknown, never a guess.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_KR_PRICE = ("/uapi/etfetn/v1/quotations/inquire-price", "FHPST02400000")
_KR_COMPONENTS = ("/uapi/etfetn/v1/quotations/inquire-component-stock-price", "FHKST121600C0")
_TOP = 10
# KR benchmark: KODEX 200 stands in for KOSPI 200 so both sides use the same daily source.
_BENCHMARK = {"KR": ("069500", "KOSPI200(KODEX 200 기준)"), "US": ("SPY", "S&P 500(SPY 기준)")}
UNKNOWN = "확인 불가"
_SECTOR_KO = {"technology": "정보기술", "healthcare": "헬스케어", "financial_services": "금융",
              "consumer_cyclical": "경기소비재", "consumer_defensive": "필수소비재", "communication_services": "커뮤니케이션",
              "industrials": "산업재", "energy": "에너지", "utilities": "유틸리티", "realestate": "부동산",
              "basic_materials": "소재"}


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
        "sectors": [],
    }
    try:
        body = source._fetch(*_KR_COMPONENTS, {**params, "FID_COND_SCR_DIV_CODE": "11216"})
        rows = getattr(body, "output2", None) or []
        facts["holdings"] = [(row.get("hts_kor_isnm") or row.get("stck_shrn_iscd"), _num(row.get("etf_cnfg_issu_rlim")))
                             for row in rows if row.get("hts_kor_isnm") or row.get("stck_shrn_iscd")][:_TOP]
    except Exception as e:  # noqa: BLE001 - holdings are optional
        logger.warning("ETF holdings unavailable for %s: %s", code, type(e).__name__)
    return facts


def _us_multiple(name: str, category: str):
    text = f"{name} {category}"
    match = re.search(r"\b(\d(?:\.\d)?)[xX]\b", text)
    if match:
        multiple = float(match.group(1))
    elif "UltraPro" in text:
        multiple = 3.0
    elif "Ultra" in text:
        multiple = 2.0
    else:
        multiple = 1.0
    inverse = "Inverse" in category or re.search(r"\b(Short|Bear|Inverse)\b", name) is not None
    return -multiple if inverse else multiple


def us_etf_facts(ticker: str) -> dict:
    """yfinance fund profile; the premium compares NAV with the same session's close."""
    import yfinance as yf

    stock = yf.Ticker(ticker)
    info = stock.info or {}
    name, category = info.get("longName") or info.get("shortName") or ticker, info.get("category") or ""
    nav, close = _num(info.get("navPrice")), _num(info.get("previousClose"))
    inception = info.get("fundInceptionDate")
    facts = {
        "currency": "USD",
        "kind": "ETF",
        "price": close,
        "price_label": "NAV 기준일 종가",
        "nav": nav,
        "premium": (close / nav - 1) * 100 if close and nav else None,
        "tracking_error": None,
        "net_assets": _num(info.get("totalAssets")),
        "multiple": _us_multiple(name, category),
        "index": category or None,
        "manager": info.get("fundFamily") or None,
        "listed": datetime.fromtimestamp(inception, timezone.utc).strftime("%Y%m%d") if inception else None,
        "maturity": None,
        "component_count": None,
        "expense_ratio": _num(info.get("netExpenseRatio")),  # already a percentage
        "holdings": [],
        "sectors": [],
        "description": "",
    }
    try:
        funds = stock.funds_data
        top = funds.top_holdings
        if top is not None:
            facts["holdings"] = [(f"{row['Name']} ({symbol})", _num(row["Holding Percent"]) * 100)
                                 for symbol, row in top.head(_TOP).iterrows() if _num(row["Holding Percent"])]
        facts["sectors"] = sorted(((_SECTOR_KO.get(k, k), v * 100) for k, v in (funds.sector_weightings or {}).items() if v),
                                  key=lambda item: -item[1])[:6]
        facts["description"] = (funds.description or "")[:800]
    except Exception as e:  # noqa: BLE001 - holdings are optional
        logger.warning("ETF holdings unavailable for %s: %s", ticker, type(e).__name__)
    return facts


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


def render_facts(facts: dict, trend: dict | None, benchmark: dict | None, benchmark_label: str,
                 regime_label: str | None) -> str:
    """Deterministic fact tables shared by the writer prompt and the published report."""
    cur = facts["currency"]
    multiple = facts.get("multiple")
    listed = facts.get("listed")
    rows = [
        ("상품 구분", facts.get("kind") or UNKNOWN),
        ("운용사·발행사", facts.get("manager") or UNKNOWN),
        ("추종 지수·분류", facts.get("index") or UNKNOWN),
        ("추종 배수", f"{multiple:g}배" if multiple is not None else UNKNOWN),
        ("상장일", f"{listed[:4]}.{listed[4:6]}.{listed[6:8]}" if listed and len(listed) >= 8 else UNKNOWN),
        ("순자산 규모", _money(facts.get("net_assets"), cur)),
        ("총보수(연)", _pct(facts.get("expense_ratio"), signed=False)),
        (facts.get("price_label", "현재가"), _price(facts.get("price"), cur)),
        ("순자산가치(NAV)", _price(facts.get("nav"), cur)),
        ("괴리율(시장가-NAV)", _pct(facts.get("premium"))),
        ("추적오차율", _pct(facts.get("tracking_error"), signed=False)),
        ("구성 종목 수", f"{facts['component_count']:,.0f}" if facts.get("component_count") else UNKNOWN),
    ]
    if facts.get("maturity"):
        rows.append(("만기일", facts["maturity"]))
    out = ["### 상품 기본 정보", "", "| 항목 | 값 |", "|---|---|"] + [f"| {k} | {v} |" for k, v in rows]
    if facts.get("holdings"):
        out += ["", f"### 상위 구성 종목 (최대 {_TOP}개)", "", "| 종목 | 비중 |", "|---|---|"]
        out += [f"| {name} | {_pct(weight, signed=False)} |" for name, weight in facts["holdings"]]
    if facts.get("sectors"):
        out += ["", "### 업종 비중", "", "| 업종 | 비중 |", "|---|---|"]
        out += [f"| {name} | {_pct(weight, signed=False)} |" for name, weight in facts["sectors"]]
    if trend:
        def vs(key):
            level = trend.get(key)
            return UNKNOWN if level is None else f"{_price(level, cur)} (현재가 {_pct((trend['close'] / level - 1) * 100)})"

        bench = benchmark or {}
        out += ["", f"### 가격·거래량 추세 ({trend['last_date']} 종가 기준)", "",
                f"| 기간 | 이 상품 | {benchmark_label} |", "|---|---|---|"]
        for key, label in (("ret_1m", "1개월"), ("ret_3m", "3개월"), ("ret_6m", "6개월"), ("ret_1y", "1년")):
            out.append(f"| {label} | {_pct(trend.get(key))} | {_pct(bench.get(key))} |")
        out += ["", "| 지표 | 값 |", "|---|---|",
                f"| 20일 이동평균 | {vs('ma20')} |", f"| 50일 이동평균 | {vs('ma50')} |",
                f"| 200일 이동평균 | {vs('ma200')} |", f"| 52주 고가 대비 | {_pct(trend.get('from_high'))} |",
                "| 최근 5일 거래량 ÷ 60일 평균 | "
                + (f"{trend['volume_pace']:.2f}배" if trend.get("volume_pace") else UNKNOWN) + " |",
                "| 20일 평균 거래량 | " + (f"{trend['avg_volume']:,.0f}" if trend.get("avg_volume") else UNKNOWN) + " |"]
    out += ["", "### 시장 국면", "", f"현재 {'한국' if cur == 'KRW' else '미국'} 시장 국면: **{regime_label or UNKNOWN}** "
            "(프리즘 6단계 국면 판정과 같은 계산)"]
    return "\n".join(out)


_WRITER_INSTRUCTION = """당신은 개인 투자자에게 ETF·ETN을 설명하는 애널리스트입니다.
아래 <facts>의 숫자와 설명만 근거로 쓰고, 없는 숫자는 만들지 마세요. "확인 불가" 항목은 추정하지 말고 확인되지 않았다고만 쓰세요.
개별 기업 재무·실적 분석은 쓰지 마세요. 이 상품이 무엇을 담고 무엇을 따라가는지, 지금 가격 흐름과 시장 국면, 비용과 거래 위험을 설명합니다.
뉴스·테마는 근거로 쓰지 않습니다. 매수·매도 지시를 하지 말고, 어떤 조건이면 유리하고 어떤 조건이면 불리한지로 설명하세요.
한국어 합쇼체(~습니다)로, 일반 개인 투자자가 이해하는 쉬운 말로 씁니다. 표는 다시 그리지 말고 문장으로 해석하세요.
출력은 아래 제목 다섯 개를 이 순서로 그대로 쓰는 마크다운입니다. 다른 큰 제목(#)은 쓰지 마세요.
## 핵심 요약
## 1. 무엇을 담고 무엇을 따라가는가
## 2. 가격·거래량 추세
## 3. 괴리율·비용·유동성
## 4. 추종 지수와 시장 국면
## 5. 투자 포인트와 위험"""


async def _write(name: str, code: str, reference_date: str, facts_md: str, warning: str, description: str) -> str:
    from cores.agents.report_agent import ReportAgent
    from cores.report_generation import _generate_agent_text

    message = (f"상품: {name} ({code}), 기준일 {reference_date}\n\n<facts>\n{facts_md}\n"
               + (f"\n운용사 상품 설명(영문 원문, 참고용):\n{description}\n" if description else "")
               + (f"\n파생형 경고(보고서 맨 앞에 이미 실림, 5장에서 풀어서 설명):\n{warning}\n" if warning else "")
               + "</facts>")
    agent = ReportAgent(name="etf_report_writer", instruction=_WRITER_INSTRUCTION, server_names=())
    text = await _generate_agent_text(agent, message, max_tokens=12000, max_iterations=1)
    return (text or "").strip()


def _chart(market: str, code: str, name: str, frame) -> str | None:
    try:
        if market == "US":
            from prism_core.oneil_runtime_inputs import _root_module
            chart = _root_module("_etf_us_stock_chart", "prism-us/cores/us_stock_chart.py")
            return chart.get_us_price_chart_html(code, name, frame.copy(), width=900, dpi=80)
        from cores.stock_chart import create_price_chart, get_chart_as_base64_html
        return get_chart_as_base64_html(code, name, create_price_chart, "Price Chart", width=900, dpi=80,
                                        image_format="jpg", compress=True, days=730, adjusted=True)
    except Exception as e:  # noqa: BLE001 - optional chart
        logger.warning("ETF chart unavailable for %s: %s", code, type(e).__name__)
        return None


async def analyze_etf(market: str, code: str, name: str, reference_date: str | None = None) -> str:
    """Build the Korean ETF/ETN report markdown for one product."""
    from cores.evaluation_frame import REGIME_KO, _daily, live_regime
    from cores.report_generation import get_disclaimer
    from cores.utils import clean_markdown

    market = market.upper()
    reference_date = reference_date or datetime.now().strftime("%Y%m%d")
    facts = await asyncio.to_thread(us_etf_facts if market == "US" else kr_etf_facts, code)

    async def history(symbol):
        try:
            return await asyncio.to_thread(_daily, market, symbol, 400)
        except Exception as e:  # noqa: BLE001 - trend stays unknown
            logger.warning("Daily bars unavailable for %s: %s", symbol, type(e).__name__)
            return None

    bench_code, bench_label = _BENCHMARK[market]
    frame, bench_frame = await history(code), await history(bench_code)
    trend = trend_facts(frame) if frame is not None and len(frame) else None
    benchmark = trend_facts(bench_frame) if bench_frame is not None and len(bench_frame) else None
    regime = await asyncio.to_thread(live_regime, market)
    facts_md = render_facts(facts, trend, benchmark, bench_label, REGIME_KO.get(regime, regime))
    warning = derivative_warning(name, facts)
    body = await _write(name, code, reference_date, facts_md, warning, facts.get("description", ""))
    # Only model prose is cleaned; the deterministic tables and headings are published as built.
    body = re.sub(r"^\s*#\s[^\n]*\n+", "", body)  # the report already has its title
    # clean_markdown would join a heading to the next Korean line without a blank line between them.
    body = clean_markdown(re.sub(r"(?m)^(#{2,4} [^\n]+)\n(?=\S)", r"\1\n\n", body))
    chart = _chart(market, code, name, frame) if frame is not None else None

    date = f"{reference_date[:4]}.{reference_date[4:6]}.{reference_date[6:]}"
    parts = [f"# {name} ({code}) {facts['kind']} 분석 보고서", "", f"**발행일:** {date}", "", "---", ""]
    if warning:
        parts += [warning, ""]
    parts += [body, "", "## 자료 (숫자 기준)", "", facts_md, ""]
    if chart:
        parts += ["### 가격 차트", "", chart, ""]
    parts += ["---", "", get_disclaimer("ko")]
    return "\n".join(parts) + "\n"
