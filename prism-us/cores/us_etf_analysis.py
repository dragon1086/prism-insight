"""US ETF report built from the US company report's own writers, charts and evidence blocks.

Runs in the US process (``cores`` == prism-us/cores), so root helpers come through
``us_analysis``'s already-loaded modules. Report-only; facts come from
``prism_core.etf_report`` (KIS product master + SEC N-PORT, no Yahoo).
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
from datetime import datetime
from pathlib import Path

from cores import us_analysis as ua
from prism_core import etf_report as etf

logger = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parents[2]


def _daily(market, symbol, days):
    from datetime import timedelta

    from prism_core.us_market_data import daily_history
    end = datetime.now().date()
    return daily_history(symbol, end - timedelta(days=days), end, adjusted=True)


def _live_regime():
    from prism_core.oneil_runtime_inputs import _root_module
    frame = _root_module("_etf_evaluation_frame", "cores/evaluation_frame.py")
    regime = frame.live_regime("US")
    return frame.REGIME_KO.get(regime, regime)


async def analyze_us_etf(ticker: str, name: str, reference_date: str | None = None) -> str:
    async with ua.MCPApp(name="us_etf_analysis").run():  # same app scope as analyze_us_stock
        return await _analyze(ticker, name, reference_date or datetime.now().strftime("%Y%m%d"))


async def _analyze(ticker: str, name: str, reference_date: str) -> str:
    language = "ko"
    rg = ua._report_gen_module
    facts = await asyncio.to_thread(etf.us_etf_facts, ticker)

    try:
        spec = importlib.util.spec_from_file_location("us_data_prefetch", Path(ua.__file__).parent / "data_prefetch.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        prefetched = await asyncio.to_thread(module.prefetch_us_analysis_data, ticker)
    except Exception as e:  # noqa: BLE001 - writers fall back to their tools, as in analyze_us_stock
        logger.warning("US ETF prefetch failed for %s: %s", ticker, e)
        prefetched = {}
    prefetched.update(await ua.collect_us_public_report_inputs(
        ticker, reference_date, prefetched.pop("_sec_filings", []), _ROOT / "runtime" / "us_official_macro",
        company_website=prefetched.pop("_company_website", None)))
    prefetched.pop("_oneil_batch_source", None)
    prefetched["shared_macro_available"] = ua.has_macro_evidence(prefetched.get("official_macro"))

    sections = ["price_volume_analysis", "market_index_analysis"]
    agents = ua.get_us_agent_directory(name, ticker, reference_date, sections, language, prefetched_data=prefetched)
    prefetched["report_technical_reference"] = ua.extract_report_technical_facts(prefetched.get("stock_ohlcv", ""))
    shared = ua.reference_context(prefetched, language)
    reports = {}
    for section in sections:
        try:
            if section == "market_index_analysis":
                reports[section] = await ua.generate_market_report(agents[section], section, reference_date, logger, language)
            else:
                agent = ua.add_shared_context(agents[section], shared, "", language)
                reports[section] = await ua.generate_report(agent, section, name, ticker, reference_date, logger, language)
        except Exception as e:  # noqa: BLE001
            logger.error("US ETF section %s failed: %s", section, e)
            reports[section] = f"Analysis failed: {section}"
    if prefetched["report_technical_reference"]:
        reports["price_volume_analysis"] += "\n\n" + prefetched["report_technical_reference"]

    from prism_core.market_report_context import public_market_analysis
    from prism_core.us_theme_flow import build_report_block
    reports["market_index_analysis"] = etf.renumber(public_market_analysis(reports["market_index_analysis"], None, language), 4, 3)
    reports["market_index_analysis"] += build_report_block(reference_date, language) or ""
    reports["market_index_analysis"] += "\n\n" + ua.render_public_source_receipt(prefetched.get("official_macro"), "macro", language)

    trend = await etf.bars_trend("US", ticker, _daily)
    benchmark = None if ticker == etf._BENCHMARK["US"][0] else await etf.bars_trend("US", etf._BENCHMARK["US"][0], _daily)
    if trend:
        facts["price"], facts["price_label"] = trend["close"], "최근 종가"
        if not facts.get("net_assets") and facts.get("listed_shares"):
            facts["net_assets"] = facts["listed_shares"] * trend["close"]
            facts["net_assets_label"] = "규모 추정 (상장주식수×최근 종가)"
    regime = await asyncio.to_thread(_live_regime)
    tables = etf.fact_tables(facts, trend, benchmark, etf._BENCHMARK["US"][1], regime)
    warning = etf.derivative_warning(name, facts)
    reports["etf_profile"] = await etf.write_etf_chapter(name, ticker, reference_date, tables, warning, rg)

    summary_note, strategy_note = etf.product_notes(warning)
    combined = shared + "".join(f"\n\n--- {key.upper()} ---\n\n{reports[key]}"
                                for key in ("price_volume_analysis", "etf_profile", "market_index_analysis"))
    strategy = await ua.generate_investment_strategy(reports, combined, name, ticker, reference_date, logger, language,
                                                     product_note=strategy_note)
    reports["investment_strategy"] = etf.renumber_strategy(strategy)
    summary = await ua.generate_summary({"shared_reference": shared, **reports}, name, ticker, reference_date, logger,
                                        language, product_note=summary_note)

    charts = ""
    frame = prefetched.get("_report_ohlcv_frame")
    if frame is not None and len(frame):
        for title, make in (("주가 차트", ua.get_us_price_chart_html), ("기술적 지표 차트 (RSI·MACD)", ua.get_us_technical_chart_html)):
            try:
                html = make(ticker, name, frame.copy(deep=True), width=900, dpi=80)
            except Exception as e:  # noqa: BLE001 - optional chart
                logger.warning("US ETF chart %s unavailable: %s", title, type(e).__name__)
                html = None
            if html:
                charts += f"#### {title}\n\n{html}\n\n"

    public, appendix = ua.evidence_appendix(reports, language, prefetched["report_technical_reference"],
                                            competitive_records=False)
    if frame is not None and prefetched["report_technical_reference"]:
        from prism_core.report_technical_facts import render_public_technical_facts
        appendix = appendix.replace(prefetched["report_technical_reference"],
                                    render_public_technical_facts(frame, language=language), 1)
    report = etf.assemble(name, ticker, facts["kind"], reference_date, warning,
                          etf.strip_summary_title(summary, name, ticker), [public["price_volume_analysis"], charts],
                          public["etf_profile"], public["market_index_analysis"], public["investment_strategy"],
                          [], ua.get_disclaimer(language))
    from prism_core.report_presentation import humanize_report_status
    return humanize_report_status(ua.clean_markdown(report) + appendix, language)
