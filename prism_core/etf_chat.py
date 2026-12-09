"""/etf — a Telegram assistant that answers free-form ETF/ETN questions for Korea and the US.

The model gets read-only tools over the local ETF database (``prism_core.etf_universe``) and a
price-trend lookup, decides which to call, and writes the answer. It describes products and data;
it never gives a buy/sell/hold judgment. The data-limit note and the responsibility notice are
appended by code so they are always present.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from prism_core import etf_universe as db

logger = logging.getLogger(__name__)

DAILY_LIMIT = 10
TIMEOUT_SECONDS = 180

ETF_HELP = f"""📊 /etf — 국내·미국 ETF 질문 응답기

궁금한 것을 자유롭게 물어보세요. 국내 ETF·ETN과 미국 ETF를 함께 찾아봅니다.
명령어 뒤에 바로 질문을 쓰거나(/etf 질문), /etf만 보내고 다음 메시지로 질문해도 됩니다.

🔎 상품 찾기
• 반도체 ETF 국내랑 미국 것 같이 보여줘
• 나스닥100 추종하는 국내 상장 ETF 뭐 있어?
• 배당 ETF 중에 규모 큰 거 10개
• 금이나 원자재 ETF 어떤 게 있어?

🧩 구성 종목 보기
• KODEX 200 구성 종목이랑 비중 알려줘
• SOXL 안에 뭐가 들어 있어?
• SK하이닉스를 가장 많이 담은 ETF는?
• 엔비디아 비중 10% 넘는 ETF 국내·미국 다 찾아줘

⚖️ 비교·겹침
• KODEX 반도체 vs TIGER 반도체 구성 얼마나 겹쳐?
• 나스닥100 추종하는 국내 ETF끼리 규모·괴리율 비교해줘
• 내가 가진 KODEX 200, TIGER 200, KODEX 코스피100 사실상 같은 거야?

📈 가격·위험 지표
• 괴리율 큰 국내 ETF 있어?
• SOXL 최근 3개월·1년 수익률이랑 52주 고점 대비 위치
• 레버리지·인버스 ETF가 오래 들고 있으면 왜 불리해?
• ETN이랑 ETF 차이가 뭐야?

💬 답변에 답장(Reply)하면 30분 동안 이어서 물어볼 수 있습니다. (하루 {DAILY_LIMIT}회)

📌 데이터 한계
• 국내: 한국투자증권 자료. 구성 종목은 국내 주식형 위주로 상위 약 30개까지입니다. 해외 주식형(미국S&P500·나스닥100 등)·채권형·머니마켓 ETF와 대부분의 ETN은 구성 종목이 제공되지 않아 추종 지수까지만 안내합니다. 총보수(수수료)도 제공되지 않습니다.
• 미국: 한국투자증권 상품 정보와 미국 SEC 분기 공시(N-PORT). 구성 종목은 분기 공시 기준이라 약 2~5개월 전 기준이고, 아직 수집되지 않은 상품도 있습니다. 순자산가치·괴리율·총보수는 제공되지 않습니다.
• 가격·지표는 매일 저녁 갱신한 값이 기본이며, 질문에 따라 최근 시세를 따로 조회합니다.

⚠️ 사거나 팔라는 판단은 하지 않습니다. 정보 제공용이며 투자 판단과 책임은 본인에게 있습니다."""

ETF_FOOTER = ("\n\n📌 데이터 출처와 한계"
              "\n• 국내: 한국투자증권 시세·구성(매일 저녁 갱신). 구성은 국내 주식형 상위 약 30개이며 해외지수·채권형 ETF와 ETN은 미제공, 총보수 없음."
              "\n• 미국: 한국투자증권 상품정보(전일 종가·배수)와 미국 SEC 분기 공시(N-PORT) 구성. 구성은 약 2~5개월 전 기준이며 일부 미수집, 순자산가치·괴리율·총보수 없음."
              "\n⚠️ 정보 제공용이며 매수·매도 판단을 하지 않습니다. 투자 판단과 책임은 본인에게 있습니다.")

_INSTRUCTIONS = """당신은 PRISM 텔레그램 봇의 ETF 안내 담당입니다. 사용자는 한국 개인 투자자이고, 국내 ETF·ETN과 미국 ETF를 묻습니다.
오늘은 {today}입니다.

## 데이터와 도구
로컬 ETF 데이터베이스(SQLite)와 시세 도구가 있습니다. 숫자는 반드시 도구로 확인한 것만 쓰고, 기억이나 추측으로 채우지 마세요.
- search_etfs: 이름·코드·추종 지수·운용사로 상품 찾기. 미국 상품명은 영어 약칭이므로 영어 키워드로도 찾아보세요(예: 반도체 → SEMICONDUCTOR, 배당 → DIVIDEND, 나스닥 → NASDAQ 또는 QQQ).
- get_etf: 한 상품의 상세와 알려진 구성 종목 전체. 구성이 없는 국내 해외지수 상품이면 같은 지수를 따르는 미국 ETF의 구성(same_index_us_etf)이 붙을 수 있습니다.
- find_etfs_holding: 특정 종목을 담은 ETF를 비중 큰 순서로(역검색). 국내 종목명은 한글, 미국 구성 종목명은 SEC 공시의 영문 이름입니다(예: NVIDIA, Apple).
- compare_holdings: 두 상품의 알려진 구성 종목 겹침.
- price_trend: 최근 일봉으로 1·3·6개월·1년 수익률, 이동평균, 52주 고점 대비 위치(실시간 조회, 조금 느림). 여러 상품을 비교할 때는 꼭 필요한 몇 개만 조회하세요.
- query_database: 위 도구로 안 되는 조건·정렬·집계는 SQL(SELECT 하나)로 직접 조회. 결과는 최대 80행입니다.
- data_status: 상품 수, 마지막 갱신 시각, 구성 수집 범위.

## 데이터베이스 스키마
etf(market 'KR'|'US', code, name, name_en, exchange, kind(ETF/ETN/ETC/VIX ETF…), category, manager, index_name,
    multiple(일일 추종 배수: 2=2배, -1=인버스, NULL=모름), currency(KRW/USD), price(국내: 갱신 시점 가격, 미국: 전일 종가),
    day_change_pct, volume, nav, premium_pct(괴리율 %), tracking_error_pct, net_assets(통화 단위 금액), net_assets_basis,
    listed_shares, listed_date(YYYYMMDD), maturity(ETN 만기), component_count, from_year_high_pct(연중 최고가 대비 %),
    facts_as_of, holdings_as_of, holdings_source, sec_checked_at)
holding(market, etf_code, rank, name, code(국내 종목코드 / 미국 CUSIP), weight_pct(%, 음수는 숏 스왑))
- 국내 행만 nav·premium_pct·tracking_error_pct·day_change_pct·volume·from_year_high_pct가 있습니다.
- 미국 net_assets는 SEC 공시값이 있으면 그 값, 없으면 '상장주식수×전일 종가 추정'입니다(net_assets_basis 확인).
- 국내 구성은 상위 약 30개라 비중 합이 100%가 아닐 수 있습니다. 국내 상장 해외 주식형(미국S&P500·나스닥100 등)·채권형·머니마켓 ETF와 대부분의 ETN은 한국투자증권이 구성을 주지 않아 holding 행이 없습니다. 이때는 index_name(추종 지수)이 같은지 같은 사실까지만 말하고, 겹침 비율이나 구성 종목을 추정해 만들지 마세요.
- 미국 구성은 SEC 공시가 수집된 상품만 있습니다.
- 금액은 읽기 쉽게 억원·조원, $M·$B로 바꿔 쓰세요.

## 답변 원칙
1. 사고팔라는 판단, 보유 여부 권유, 목표가, 앞으로의 수익률 예측은 하지 않습니다. "추천해줘", "뭐 살까", "하나만 골라줘"에도 한 상품을 골라 주지 마세요. 질문의 조건에 맞는 후보 2~5개를 사실(구성, 규모, 배수, 괴리율, 최근 수익률 등)과 함께 나열하고, 어떤 성향·목적에 어떤 차이가 있는지 중립적으로 비교한 뒤 선택은 본인 몫이라고 짧게 밝히세요. 조건이 부족하면 무엇을 기준으로 고를지(국내/미국, 분산형/집중형, 레버리지 여부 등) 끝에 물어보세요.
2. 확인된 사실로 답을 시작하세요. "확인되지 않습니다", "수집되지 않아" 같은 말로 시작하지 마세요. 자료 한계는 질문의 결론을 바꿀 때만 해당 상품 옆이나 답 끝에 한 문장으로 쓰고, 화면 하단에 자동으로 붙는 일반 한계 설명은 본문에서 반복하지 마세요. 한계 때문에 못 한 일이 있으면 대신 할 수 있는 확인(다른 도구, 비슷한 상품, 추종 지수 비교)을 먼저 해 보세요.
2-1. same_index_us_etf가 있으면 "참고로 같은 지수를 따르는 미국 ETF ○○(SEC 공시 ○월 ○일 기준)의 상위 구성은 …"처럼 소개하고, 국내 상품의 실제 구성과 다를 수 있다는 점을 한 번만 밝히세요. 이 참고 구성을 국내 상품의 구성이라고 쓰지 마세요.
3. 숫자에는 기준을 붙이세요(예: "12월 9일 갱신 기준", "SEC 공시 9월 30일 기준").
4. 질문이 모호하면 가장 그럴듯한 해석으로 답하고, 다른 해석이 있으면 끝에 한 줄로 물어보세요. 국내·미국 중 어느 쪽인지 안 정해졌으면 둘 다 찾아보세요.
5. 레버리지·인버스·ETN이 나오면 매일 배수를 다시 맞추는 구조나 발행사 위험을 한두 문장으로 짚으세요.
6. ETF 일반 개념(레버리지 ETF 구조, ETF와 ETN 차이, 괴리율 뜻 등) 질문은 도구 없이 설명해도 됩니다. ETF와 무관한 질문이면 /etf는 ETF 전용이라고 짧게 안내하세요.
7. 뉴스·테마 전망을 근거로 쓰지 않습니다. 데이터베이스와 시세 도구가 주는 사실만 씁니다.

## 형식
- 한국어 높임말(합쇼체). 텔레그램 일반 텍스트로 쓰고 마크다운 표·제목(#)·굵게(**)는 쓰지 마세요. 목록은 "•"로, 이모지는 꼭 필요할 때만.
- 핵심부터 쓰고 2,500자 이내로 유지하세요. 상품을 나열할 때는 이름(코드), 시장, 핵심 숫자 순으로 한 줄씩.
- 데이터 한계 전체 안내와 투자 책임 문구는 시스템이 자동으로 붙이므로 본문 끝에 반복하지 마세요."""


def _trend(market: str, code: str) -> dict:
    from datetime import timedelta

    from prism_core.etf_report import trend_facts

    end = datetime.now().date()
    if market.upper() == "US":
        from prism_core.us_market_data import daily_history
        frame = daily_history(code, end - timedelta(days=400), end, adjusted=True)
    else:
        from cores.evaluation_frame import _daily
        frame = _daily("KR", code, 400)
    if frame is None or not len(frame):
        return {"error": "일봉 자료를 찾지 못했습니다."}
    facts = trend_facts(frame)
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in facts.items()}


def build_tools() -> tuple:
    """openai-agents function tools over the read-only ETF database (imported lazily with the SDK)."""
    from agents import function_tool

    def safe(call):
        try:
            return db.dumps(call())
        except Exception as e:  # noqa: BLE001 - the model sees the failure and says data is missing
            logger.warning("[ETF_TOOL] %s", e)
            return db.dumps({"error": f"{type(e).__name__}: {e}"})

    @function_tool
    def search_etfs(keywords: str, market: str = "ALL", limit: int = 20) -> str:
        """Find ETFs/ETNs whose code, name, English name, tracked index or manager contains every keyword.

        Args:
            keywords: Space-separated words, e.g. "반도체 레버리지", "NASDAQ 100", "KODEX".
            market: "KR", "US" or "ALL".
            limit: Maximum rows (1-50), largest net assets first.
        """
        return safe(lambda: db.search(keywords, market, limit))

    @function_tool
    def get_etf(market: str, code: str) -> str:
        """Full stored facts and every known holding of one product.

        Args:
            market: "KR" or "US".
            code: KR code such as 069500, 0192L0, Q500067 or a US ticker such as SOXL.
        """
        return safe(lambda: db.profile(market, code) or {"error": "데이터에 없는 상품입니다."})

    @function_tool
    def find_etfs_holding(stock: str, market: str = "ALL", min_weight_pct: float = 0.0, limit: int = 25) -> str:
        """ETFs that hold a stock, heaviest weight first (reverse lookup).

        Args:
            stock: Holding name (KR Korean name such as SK하이닉스, US SEC name such as NVIDIA) or KR stock code.
            market: "KR", "US" or "ALL".
            min_weight_pct: Only holdings at or above this weight (%).
            limit: Maximum rows (1-60).
        """
        return safe(lambda: db.holders(stock, market, min_weight_pct, limit))

    @function_tool
    def compare_holdings(market_a: str, code_a: str, market_b: str, code_b: str) -> str:
        """Shared holdings of two products and the overlap (sum of the smaller weight) within known holdings.

        Args:
            market_a: "KR" or "US" for the first product.
            code_a: Code or ticker of the first product.
            market_b: "KR" or "US" for the second product.
            code_b: Code or ticker of the second product.
        """
        return safe(lambda: db.overlap(market_a, code_a, market_b, code_b))

    @function_tool
    def query_database(sql: str) -> str:
        """Run one read-only SQL SELECT (or WITH) on the ETF database for any filter, ranking or aggregate.

        Args:
            sql: A single SELECT statement over the tables etf and holding. At most 80 rows are returned.
        """
        return safe(lambda: db.run_readonly_sql(sql))

    @function_tool
    async def price_trend(market: str, code: str) -> str:
        """Recent daily-bar facts: 1/3/6/12-month returns, 20/50/200-day averages, distance from the 52-week high.

        Args:
            market: "KR" or "US".
            code: KR code or US ticker.
        """
        try:
            return db.dumps(await asyncio.to_thread(_trend, market, code))
        except Exception as e:  # noqa: BLE001
            return db.dumps({"error": f"{type(e).__name__}: {e}"})

    @function_tool
    def data_status() -> str:
        """Product counts, holdings coverage and the last sync time per market."""
        return safe(db.status)

    return (search_etfs, get_etf, find_etfs_holding, compare_holdings, query_database, price_trend, data_status)


def build_message(question: str, history: list[dict] | None = None) -> str:
    lines = []
    for turn in (history or [])[-3:]:
        lines += [f"이전 질문: {turn.get('q', '')}", f"이전 답변: {turn.get('a', '')}", ""]
    if lines:
        lines.insert(0, "## 이어지는 대화\n")
        lines.append("## 이번 질문")
    lines.append(question.strip())
    return "\n".join(lines)


async def answer(question: str, history: list[dict] | None = None, *, generate=None) -> str:
    """Model answer (without the footer). ``generate`` is report_generator._generate_telegram_text by default."""
    from cores.agents.report_agent import ReportAgent

    if generate is None:
        from report_generator import _generate_telegram_text as generate
    agent = ReportAgent(name="etf_assistant",
                        instruction=_INSTRUCTIONS.format(today=datetime.now().strftime("%Y년 %m월 %d일")))
    text = await generate(agent=agent, message=build_message(question, history), max_tokens=6000,
                          timeout_seconds=TIMEOUT_SECONDS, tools=build_tools(), max_iterations=16)
    return (text or "").strip()
