#!/usr/bin/env python3
"""
Weekly Firecrawl Intelligence Report — AI-powered market research via Firecrawl Agent
Generates KR and US market intelligence reports and sends to Telegram channel.

Usage:
    python3 weekly_firecrawl_intelligence.py                              # Send to Telegram
    python3 weekly_firecrawl_intelligence.py --dry-run                     # Print only
    python3 weekly_firecrawl_intelligence.py --broadcast-languages en,ja   # With broadcast

# Crontab entry (add to server):
# 주간 Firecrawl 인텔리전스 (매주 일요일 11:00 KST)
# 0 11 * * 0 cd /root/prism-insight && /root/.pyenv/shims/python weekly_firecrawl_intelligence.py >> /root/prism-insight/logs/weekly_firecrawl_intelligence.log 2>&1
"""
import argparse
import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

from prism_core.log_redaction import install as _install_log_redaction  # noqa: E402
_install_log_redaction()

_DISCLAIMER = "\n\n⚠️ 본 내용은 투자 참고용이며, 투자 판단의 책임은 본인에게 있습니다."


# 1차 매체만 허용. 블로그·커뮤니티가 검색 상위를 먹으면 리포트 수치가 오염된다.
# Shared with the Telegram bot commands so the two paths cannot drift apart.
from cores.search_presets import (  # noqa: E402
    KR_PRIMARY_DOMAINS as _KR_DOMAINS,
    US_PRIMARY_DOMAINS as _US_DOMAINS,
)


REGIME_HISTORY = Path(__file__).parent / "logs" / "regime_history.jsonl"
_MARKET_TZ = {"KR": "Asia/Seoul", "US": "America/New_York"}
_WEEKDAYS = "월화수목금토일"

# The digest reports the market and PRISM's own regime. It does not issue a buy/sell
# verdict: a model verdict written from news can contradict the regime the buy gates used.
_NO_VERDICT_RULES = (
    "작성 규칙:\n"
    "- '결론: 매수/보유/매도/관망' 같은 한 단어 투자 판단을 쓰지 않는다.\n"
    "- 지수 ETF를 포함해 특정 상품·종목의 매수·매도·분할 매수 권유나 비중 제안을 쓰지 않는다.\n"
    "- 'PRISM 시스템 국면'이 주어지면 그와 어긋나는 시장 판단을 쓰지 않는다. "
    "국면 문구는 메시지 머리에 따로 표시되므로 본문에 다시 적지 않는다.\n"
)


def _system_regime_line(market: str, start, end, path=None) -> str:
    """The regime PRISM's buy gates used on each session of the week, from the local regime log.

    The last snapshot of a session wins. A weekday without a snapshot (holiday or outage) is
    left out, and no snapshot at all returns "" so the caller shows nothing instead of a guess.
    """
    from regime_display import regime_label

    kst, local = ZoneInfo("Asia/Seoul"), ZoneInfo(_MARKET_TZ[market])
    rows = []
    try:
        with open(path or REGIME_HISTORY, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                    if str(row.get("market") or "").upper() != market or not row.get("regime"):
                        continue
                    ts = datetime.strptime(str(row["ts"])[:19], "%Y-%m-%d %H:%M:%S")
                    rows.append((ts, str(row["regime"])))
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError as e:
        logger.warning(f"System regime log unavailable: {e}")
        return ""

    by_day = {}
    for ts, regime in sorted(rows):
        day = ts.replace(tzinfo=kst).astimezone(local).date()  # log timestamps are KST
        if start <= day <= end and day.weekday() < 5:
            by_day[day] = regime_label(regime, "ko", code=False)
    if not by_day:
        logger.warning(f"No {market} system regime snapshot for {start} ~ {end}")
        return ""
    if len(by_day) > 1 and len(set(by_day.values())) == 1:
        return f"한 주 내내 {next(iter(by_day.values()))}"
    return " · ".join(f"{_WEEKDAYS[day.weekday()]} {label}" for day, label in sorted(by_day.items()))


def _with_regime(facts: str, regime_line: str) -> str:
    """Append the system regime to the grounded facts handed to the model."""
    if not regime_line:
        return facts
    block = f"[PRISM 시스템 국면 — 이번 주 매수 판단에 실제로 쓰인 값]\n- {regime_line}"
    return f"{facts}\n\n{block}" if facts else block


async def _generate_kr_report(start, end, regime_line: str = "") -> str:
    """Generate KR market intelligence report via Firecrawl search + Claude."""
    from report_generator import generate_firecrawl_search_response
    from weekly_market_facts import build_kr_facts

    period = f"{start:%Y-%m-%d} ~ {end:%Y-%m-%d}"
    md = f"{start:%m월 %d일}~{end:%m월 %d일}"

    # 쿼리에 오늘 날짜 문자열을 박으면 검색엔진이 그 문자열을 포함한 블로그를 물어온다.
    # 날짜는 tbs 최신성 필터로 제어하고, 쿼리는 주제별로 쪼갠다.
    queries = [
        "코스피 코스닥 주간 증시 마감 시황 정리",
        "이번주 증시 주도 테마 급등 업종 특징주",
        "다음주 증시 전망 주요 경제지표 실적발표 일정",
    ]

    analysis_prompt = (
        f"위 자료를 바탕으로 {md}({period}) 한 주간의 한국 주식시장 인텔리전스 리포트를 작성해줘.\n\n"
        "포함 내용:\n"
        f"1. {md} KOSPI/KOSDAQ 주요 흐름 요약 (지수 수치는 검증 데이터 사용)\n"
        "2. 가장 주목받은 테마 3개와 대표 종목 (종목명을 반드시 명시, "
        "검증 데이터에 '주간 상승률 상위'가 있으면 실제로 오른 그 종목들과 등락률을 먼저 반영)\n"
        "3. 다음 주 주요 일정 및 이벤트\n"
        "4. 다음 주에 지켜볼 점 2~3개 (무엇이 확인되면 시장 해석이 달라지는지)\n\n"
        f"{_NO_VERDICT_RULES}"
        # No market-wide investor flow data is fetched yet, so the section would only say "unknown".
        "- 외국인·기관 수급은 확정 자료가 없으므로 항목을 만들지 않는다.\n\n"
        "텔레그램 메시지 형태로 이모지 포함하여 작성. 4000자 이내."
    )

    result = await generate_firecrawl_search_response(
        queries,
        analysis_prompt,
        limit=8,
        tbs="qdr:w",                 # 최근 1주일 내 문서만
        sources=["news", "web"],     # 뉴스 채널은 발행일이 붙어 필터링이 가능하다
        location="KR",
        include_domains=_KR_DOMAINS,
        grounded_facts=_with_regime(build_kr_facts(start, end), regime_line),
        period_label=period,
        opinion_style=False,
    )
    if not result:
        logger.error("Failed to generate KR intelligence report")
        return ""
    return result


async def _generate_us_report(start, end, regime_line: str = "") -> str:
    """Generate US market intelligence report via Firecrawl search + Claude."""
    from report_generator import generate_firecrawl_search_response
    from weekly_market_facts import build_us_facts

    period = f"{start:%Y-%m-%d} ~ {end:%Y-%m-%d}"
    md = f"{start:%m월 %d일}~{end:%m월 %d일}"

    queries = [
        "stock market weekly recap S&P 500 Nasdaq close",
        "sector performance this week best worst performing stocks",
        "Federal Reserve rate outlook Treasury yields this week",
        "week ahead economic calendar earnings preview",
    ]

    analysis_prompt = (
        f"위 자료를 바탕으로 {md}({period}) 한 주간의 미국 주식시장 인텔리전스 리포트를 작성해줘.\n\n"
        "포함 내용:\n"
        f"1. {md} S&P500/NASDAQ 주요 흐름 요약 (지수 수치는 검증 데이터 사용)\n"
        "2. 가장 주목받은 섹터 3개와 대표 종목 (티커 명시)\n"
        "3. 연준(Fed) 관련 동향 및 금리 전망\n"
        "4. 다음 주 주요 일정 (FOMC, 실적 발표 등)\n"
        "5. 다음 주에 지켜볼 점 2~3개 (무엇이 확인되면 시장 해석이 달라지는지)\n\n"
        f"{_NO_VERDICT_RULES}\n"
        "한국어로, 텔레그램 메시지 형태로 이모지 포함하여 작성. 4000자 이내."
    )

    result = await generate_firecrawl_search_response(
        queries,
        analysis_prompt,
        limit=8,
        tbs="qdr:w",
        sources=["news", "web"],
        location="US",
        include_domains=_US_DOMAINS,
        grounded_facts=_with_regime(build_us_facts(start, end), regime_line),
        period_label=period,
        opinion_style=False,
    )
    if not result:
        logger.error("Failed to generate US intelligence report")
        return ""
    return result


REPORT_SNAPSHOT = Path(__file__).parent / "logs" / "weekly_firecrawl_last_report.txt"


def _save_report_snapshot(message: str, start, end) -> None:
    """
    Persist the delivered report so the quality checker can grade it.

    Never let a monitoring concern break delivery — any failure here is logged
    and swallowed.
    """
    try:
        REPORT_SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        header = f"# period: {start} ~ {end}\n# generated: {datetime.now():%Y-%m-%d %H:%M:%S}\n"
        REPORT_SNAPSHOT.write_text(header + message, encoding="utf-8")
    except Exception as e:  # noqa: BLE001 - monitoring must not break the report
        logger.warning(f"Failed to save report snapshot: {e}")


async def generate_weekly_intelligence() -> str:
    """Generate combined weekly intelligence report."""
    from weekly_market_facts import resolve_week_range

    today = datetime.now()
    date_display = today.strftime("%-m/%-d")
    start, end = resolve_week_range(today.date())
    logger.info(f"Weekly intelligence period: {start} ~ {end}")

    kr_regime = _system_regime_line("KR", start, end)
    us_regime = _system_regime_line("US", start, end)
    kr_report = await _generate_kr_report(start, end, kr_regime)
    us_report = await _generate_us_report(start, end, us_regime)

    sections = [
        f"🔥 PRISM 주간 Firecrawl 인텔리전스 ({date_display})",
        f"📅 대상 기간: {start:%Y.%m.%d} ~ {end:%m.%d}",
    ]

    def _section(title: str, regime_line: str, report: str) -> str:
        regime = f"🧭 PRISM 시스템 국면(매수 판단 기준): {regime_line}\n\n" if regime_line else ""
        return f"\n{title}\n━━━━━━━━━━━━━━━━━━━━\n{regime}{report}"

    if kr_report:
        sections.append(_section("🇰🇷 한국시장 인텔리전스", kr_regime, kr_report))

    if us_report:
        sections.append(_section("🇺🇸 미국시장 인텔리전스", us_regime, us_report))

    if not kr_report and not us_report:
        sections.append("\n⚠️ Firecrawl 리포트 생성에 실패했습니다. 로그를 확인해주세요.")

    sections.append(_DISCLAIMER)

    message = "\n".join(sections)
    _save_report_snapshot(message, start, end)
    return message


async def send_to_telegram(message: str):
    """Send message to Telegram channel."""
    try:
        from telegram import Bot
    except ImportError:
        logger.error("python-telegram-bot not installed. Run: pip install python-telegram-bot")
        return

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    channel_id = os.getenv("TELEGRAM_CHANNEL_ID")

    if not token or not channel_id:
        logger.error("TELEGRAM_BOT_TOKEN or TELEGRAM_CHANNEL_ID not set in .env")
        return

    try:
        bot = Bot(token=token)
        # Split message if it exceeds Telegram limit
        if len(message) > 4096:
            # Send in chunks
            for i in range(0, len(message), 4096):
                chunk = message[i:i + 4096]
                await bot.send_message(chat_id=channel_id, text=chunk, parse_mode=None)
        else:
            await bot.send_message(chat_id=channel_id, text=message, parse_mode=None)
        logger.info("Weekly Firecrawl intelligence sent to Telegram successfully")
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")


async def _send_broadcast(message: str, broadcast_languages: list):
    """Send translated report to broadcast language channels."""
    if not broadcast_languages:
        return

    try:
        import sys
        cores_path = str(Path(__file__).parent / "cores")
        if cores_path not in sys.path:
            sys.path.insert(0, cores_path)

        from agents.telegram_translator_agent import translate_telegram_message
        from telegram import Bot

        token = os.getenv("TELEGRAM_BOT_TOKEN")
        if not token:
            logger.error("TELEGRAM_BOT_TOKEN not set")
            return

        bot = Bot(token=token)

        for lang in broadcast_languages:
            try:
                lang_upper = lang.upper()
                channel_id = os.getenv(f"TELEGRAM_CHANNEL_ID_{lang_upper}")
                if not channel_id:
                    logger.warning(f"No channel ID for language: {lang} (TELEGRAM_CHANNEL_ID_{lang_upper})")
                    continue

                logger.info(f"Translating intelligence report to {lang}")
                translated = await translate_telegram_message(
                    message, model="gpt-6-luna", from_lang="ko", to_lang=lang
                )
                if len(translated) > 4096:
                    for i in range(0, len(translated), 4096):
                        chunk = translated[i:i + 4096]
                        await bot.send_message(chat_id=channel_id, text=chunk, parse_mode=None)
                else:
                    await bot.send_message(chat_id=channel_id, text=translated, parse_mode=None)
                logger.info(f"Intelligence report sent to {lang} channel")

            except Exception as e:
                logger.error(f"Broadcast to {lang} failed: {e}")

    except Exception as e:
        logger.error(f"Broadcast error: {e}")


def main():
    parser = argparse.ArgumentParser(description="Weekly Firecrawl Intelligence Report")
    parser.add_argument("--dry-run", action="store_true", help="Print only, don't send")
    parser.add_argument("--broadcast-languages", type=str, default="",
                        help="Broadcast languages (comma-separated, e.g., 'en,ja,zh')")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s'
    )

    async def _run():
        message = await generate_weekly_intelligence()
        print(message)

        if not args.dry_run:
            await send_to_telegram(message)

            broadcast_languages = [l.strip() for l in args.broadcast_languages.split(",") if l.strip()]
            if broadcast_languages:
                await _send_broadcast(message, broadcast_languages)
        else:
            logger.info("Dry run mode — message not sent")

    try:
        asyncio.run(_run())
    except Exception as e:
        logger.error(f"Failed to generate intelligence report: {e}", exc_info=True)
        return 1

    return 0


if __name__ == "__main__":
    exit(main())
