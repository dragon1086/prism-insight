"""
Data Prefetch Module for US Stock Analysis

Pre-fetches US stock data using yfinance (via USDataClient) to inject into agent
instructions, eliminating the need for yahoo_finance MCP server tool calls.

This reduces token usage by avoiding MCP tool call round-trips for predictable,
parameterized data fetches (OHLCV, holder info, market indices).
"""

import importlib.util
import logging
from datetime import datetime, timedelta, timezone
from numbers import Real
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from prism_core.flow_evidence import (
    compute_us_flow_evidence,
    describe_us_holdings,
    holdings_asof_frame,
    render_flow_evidence,
    us_flow_interpretation_contract,
)
from prism_core.report_technical_facts import render_report_technical_facts

logger = logging.getLogger(__name__)


def _df_to_markdown(df: pd.DataFrame, title: str = "") -> str:
    """Convert DataFrame to markdown table string (no tabulate dependency).

    Args:
        df: DataFrame to convert
        title: Optional title to prepend

    Returns:
        Markdown table string
    """
    if df is None or df.empty:
        return f"### {title}\n\n_No data available_\n" if title else "_No data available_\n"

    result = ""
    if title:
        result += f"### {title}\n\n"

    # Build markdown table without requiring tabulate
    index_name = str(df.index.name) if df.index.name else "Index"
    headers = [index_name] + [str(c) for c in df.columns]
    result += "| " + " | ".join(headers) + " |\n"
    result += "| " + " | ".join(["---"] * len(headers)) + " |\n"
    for idx, row in df.iterrows():
        cells = [str(idx)] + [str(v) for v in row]
        result += "| " + " | ".join(cells) + " |\n"
    return result


def _get_us_data_client():
    """Get USDataClient instance, importing from the local module.

    Returns:
        USDataClient instance
    """
    # Import USDataClient from the same directory
    _current_dir = Path(__file__).parent
    _client_path = _current_dir / "us_data_client.py"
    spec = importlib.util.spec_from_file_location("us_data_client_local", _client_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.USDataClient()


def prefetch_us_stock_ohlcv(ticker: str, period: str = "1y", metadata: dict | None = None) -> str:
    """Prefetch US stock OHLCV data using yfinance.

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL") or index symbol (e.g., "^GSPC")
        period: Data period (default: "1y")

    Returns:
        Markdown formatted OHLCV data string, or empty string on error
    """
    try:
        client = _get_us_data_client()
        # Report-only raw OHLCV: preserve raw O/H/L when adjustment factors are
        # missing. Shared screening/trading callers retain provider defaults.
        df = client.get_ohlcv(ticker, period=period, interval="1d", auto_adjust=False)
        if metadata is not None:
            from prism_core.oneil_batch_setup import enabled, frame_source
            if enabled():
                try:
                    metadata['_oneil_prices'] = frame_source(df, ticker)
                except Exception:
                    logger.warning('Optional oneil price input unavailable')

        if df is None or df.empty:
            logger.warning(f"No OHLCV data for {ticker}")
            return ""

        # Calculate before display formatting, from this exact provider snapshot.
        technical_facts = render_report_technical_facts(df, unit="index points" if ticker.startswith('^') else "USD")
        df = df.sort_index().copy()
        # Reuse this exact fetch; no extra network/LLM call for flow context.
        try:
            now = pd.Timestamp.now(tz="UTC")
            current_flow = compute_us_flow_evidence(df, asof_utc=now)
            flow_facts = render_flow_evidence(current_flow)
            # Preserve a dated historical window when the newest source row is
            # incomplete. Never relabel it as today's flow or institutional trades.
            if any(m.get("status") == "MISSING" for m in current_flow["metrics"].values()):
                columns = ["open", "high", "low", "close", "volume"]
                if all(c in df.columns for c in columns) and not df.columns.duplicated().any():
                    numeric = df[columns].apply(pd.to_numeric, errors="coerce")
                    valid = np.isfinite(numeric).all(axis=1) & (numeric[columns[:4]] > 0).all(axis=1) & (numeric.volume >= 0)
                    historical = df.loc[valid]
                    if not historical.empty:
                        date = pd.Timestamp(historical.index[-1]).date()
                        cutoff = (pd.Timestamp(date, tz="America/New_York") + pd.Timedelta(days=1)).tz_convert("UTC")
                        if cutoff < now:
                            older_flow = compute_us_flow_evidence(df, asof_utc=cutoff)
                            if any(m.get("status") == "computed" for m in older_flow["metrics"].values()):
                                flow_facts += ("\nHistorical price-volume proxy window only / 과거 가격·거래량 참고 지표. "
                                               "Not current flow or institutional net buying; no new signal credit.\n"
                                               + render_flow_evidence(older_flow))
        except Exception:
            # Optional context must not suppress the existing price input.
            flow_facts = "\nFlow evidence: MISSING (calculation_unavailable)\n"
        # Capitalize column names for readability
        df.columns = [col.title().replace("_", " ") for col in df.columns]
        df.index.name = "Date"
        if metadata is not None:
            metadata['_report_ohlcv_frame'] = df.copy(deep=True)

        # yfinance returns a Close column but no per-row finality attestation.
        # Supply provenance next to the table rather than relying on prose caveats.
        observation_note = (
            "\nOHLCV observation metadata: source=yfinance; interval=1d; "
            "price_basis=provider_unadjusted_close; auto_adjust=False; "
            f"fetched_at_utc={datetime.now(ZoneInfo('UTC')).isoformat()}; "
            f"latest_row_date={df.index[-1]}; latest_row_finality=BAR_FINALITY_UNKNOWN. "
            "The fetch time and Close column are not proof that the latest session closed. "
            "Describe the latest row as an observed price/volume unless separate explicit "
            "finality evidence exists; this does not invalidate confirmed historical bars. "
            "Missing Close remains missing, never replaced by an intraday quote. Raw prices "
            "are not total-return adjusted; splits/corporate actions can affect comparisons. "
            "No independent provider Close recovery was attempted; remaining gaps are source limitations.\n"
        )
        return technical_facts + observation_note + _df_to_markdown(df, f"OHLCV: {ticker} ({period})") + flow_facts
    except Exception as e:
        logger.error(f"Error prefetching OHLCV for {ticker}: {e}")
        return ""


# yfinance reports these holder shares as fractions (0.92794997 = 92.79%).
_HOLDER_PERCENT_COLUMNS = {"pctheld", "pctchange"}


def _holder_percent_display(frame: pd.DataFrame) -> pd.DataFrame:
    """Render fractional holder percents as rounded percent text so raw floats cannot be copied."""
    def percent(value):
        if isinstance(value, bool) or not isinstance(value, Real) or not np.isfinite(value):
            return value
        return f"{float(value) * 100:.2f}%"

    result = frame.copy()
    for column in result.columns:
        if str(column).strip().lower() in _HOLDER_PERCENT_COLUMNS:
            result[column] = result[column].map(percent).astype(object)
    rows = [idx for idx in result.index if "percent" in str(idx).lower()]
    if rows and "Value" in result.columns:
        result["Value"] = result["Value"].astype(object)
        for idx in rows:
            result.at[idx, "Value"] = percent(result.at[idx, "Value"])
    return result


def prefetch_us_holder_info(ticker: str) -> str:
    """Prefetch US institutional holder data using yfinance.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Markdown formatted holder data string (major + institutional + mutualfund), or empty string on error
    """
    try:
        client = _get_us_data_client()
        holders = client.get_institutional_holders(ticker)

        if not holders:
            logger.warning(f"No holder data for {ticker}")
            return ""

        fetched_at = pd.Timestamp.now(tz="UTC")
        result = render_flow_evidence(describe_us_holdings(
            holders, asof_utc=fetched_at))
        result += us_flow_interpretation_contract("en")

        # Major holders
        major = holders.get("major_holders")
        if major is not None and not major.empty:
            result += _df_to_markdown(_holder_percent_display(holdings_asof_frame(major, asof_utc=fetched_at)), f"Major Holders: {ticker}")
            result += "\n"

        # Institutional holders
        institutional = holders.get("institutional_holders")
        if institutional is not None and not institutional.empty:
            result += _df_to_markdown(_holder_percent_display(holdings_asof_frame(institutional, asof_utc=fetched_at)), f"Top Institutional Holders: {ticker}")
            result += "\n"

        # Mutual fund holders
        mutualfund = holders.get("mutualfund_holders")
        if mutualfund is not None and not mutualfund.empty:
            result += _df_to_markdown(_holder_percent_display(holdings_asof_frame(mutualfund, asof_utc=fetched_at)), f"Top Mutual Fund Holders: {ticker}")
            result += "\n"

        return result if result else ""
    except Exception as e:
        logger.error(f"Error prefetching holder info for {ticker}: {e}")
        return ""


def prefetch_us_market_indices(reference_date: str = None) -> dict:
    """Prefetch US market index data.

    Args:
        reference_date: Reference date (YYYYMMDD) - used for logging only

    Returns:
        Dictionary with index data as markdown strings:
        - "sp500": S&P 500 data
        - "nasdaq": NASDAQ Composite data
        - "dow": Dow Jones data
        - "russell": Russell 2000 data
        - "vix": VIX data
    """
    indices = {
        "sp500": ("^GSPC", "1y"),
        "nasdaq": ("^IXIC", "1y"),
        "dow": ("^DJI", "1y"),
        "russell": ("^RUT", "1y"),
        "vix": ("^VIX", "3mo"),
    }

    result = {}
    for key, (symbol, period) in indices.items():
        data = prefetch_us_stock_ohlcv(symbol, period=period)
        if data:
            result[key] = data

    if result:
        logger.info(f"Prefetched US market indices: {list(result.keys())}")

    return result


def prefetch_stock_info(ticker: str, metadata: dict | None = None) -> str:
    """Prefetch company info and key statistics via yfinance.

    Replaces yahoo_finance MCP get_stock_info call and
    firecrawl key-statistics/financials page scrapes.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Markdown formatted company info string, or empty string on error
    """
    try:
        client = _get_us_data_client()
        info = client.get_company_info(ticker)

        if not info or not info.get("name"):
            logger.warning(f"No company info for {ticker}")
            return ""

        if metadata is not None:
            metadata['company_website'] = info.get('website')
            from prism_core.oneil_batch_setup import enabled
            if enabled():
                metadata['_oneil_company'] = {
                    key: info.get(key) for key in
                    ('provider_symbol', 'provider_currency', 'financial_currency', 'exchange')
                }

        def _fmt(val, fmt_type="default"):
            if (val is None or val is pd.NA or isinstance(val, (bool, np.bool_))
                    or (isinstance(val, Real) and not np.isfinite(val))
                    or (fmt_type != 'default' and not isinstance(val, Real))):
                return "N/A"
            if fmt_type == 'target_price':
                return _fmt(val, 'currency') if val > 0 else 'N/A'
            if fmt_type == "currency":
                if abs(val) >= 1e12:
                    return f"${val/1e12:.2f}T"
                elif abs(val) >= 1e9:
                    return f"${val/1e9:.2f}B"
                elif abs(val) >= 1e6:
                    return f"${val/1e6:.2f}M"
                return f"${val:,.2f}"
            elif fmt_type == "percent":
                return f"{val*100:.2f}%"
            elif fmt_type == "ratio":
                return f"{val:.2f}"
            elif fmt_type == "number":
                if abs(val) >= 1e9:
                    return f"{val/1e9:.2f}B"
                elif abs(val) >= 1e6:
                    return f"{val/1e6:.2f}M"
                return f"{val:,.0f}"
            return str(val)

        result = f"### Company Info: {info.get('name', ticker)} ({ticker})\n\n"

        result += "#### Valuation Measures\n\n"
        result += "| Metric | Value |\n|--------|-------|\n"
        result += f"| Market Cap | {_fmt(info.get('market_cap'), 'target_price')} |\n"
        result += f"| Enterprise Value | {_fmt(info.get('enterprise_value'), 'currency')} |\n"
        result += f"| Trailing P/E | {_fmt(info.get('pe_ratio'), 'ratio')} |\n"
        result += f"| Forward P/E | {_fmt(info.get('forward_pe'), 'ratio')} |\n"
        result += f"| PEG Ratio | {_fmt(info.get('peg_ratio'), 'ratio')} |\n"
        result += f"| Price/Sales | {_fmt(info.get('price_to_sales'), 'ratio')} |\n"
        result += f"| Price/Book | {_fmt(info.get('price_to_book'), 'ratio')} |\n"
        result += "\n"

        result += "#### Financial Highlights\n\n"
        result += "| Metric | Value |\n|--------|-------|\n"
        result += f"| Revenue | {_fmt(info.get('revenue'), 'currency')} |\n"
        result += f"| Gross Profit | {_fmt(info.get('gross_profit'), 'currency')} |\n"
        result += f"| EBITDA | {_fmt(info.get('ebitda'), 'currency')} |\n"
        result += f"| Net Income | {_fmt(info.get('net_income'), 'currency')} |\n"
        result += f"| Diluted EPS | {_fmt(info.get('earnings_per_share'), 'ratio')} |\n"
        result += f"| Profit Margin | {_fmt(info.get('profit_margin'), 'percent')} |\n"
        result += f"| Operating Margin | {_fmt(info.get('operating_margin'), 'percent')} |\n"
        result += f"| ROA | {_fmt(info.get('return_on_assets'), 'percent')} |\n"
        result += f"| ROE | {_fmt(info.get('return_on_equity'), 'percent')} |\n"
        result += "\n"

        result += "#### Trading Information\n\n"
        result += "| Metric | Value |\n|--------|-------|\n"
        regular_price = info.get('regular_market_price')
        regular_time = info.get('regular_market_time')
        now_utc = datetime.now(timezone.utc)

        def quote_datetime(value):
            if (not isinstance(value, Real) or isinstance(value, (bool, np.bool_))
                    or not np.isfinite(value) or value <= 0):
                return None
            try:
                timestamp = datetime.fromtimestamp(value, tz=timezone.utc)
                return timestamp if timestamp <= now_utc + timedelta(minutes=5) else None
            except (ValueError, OverflowError, OSError):
                return None

        regular_datetime = quote_datetime(regular_time)
        regular_recent = regular_datetime is not None and regular_datetime >= now_utc - timedelta(days=7)
        dated_regular = all(isinstance(value, Real) and not isinstance(value, (bool, np.bool_))
                            and np.isfinite(value) and value > 0
                            for value in (regular_price,)) and regular_recent
        # Select only the report reference, leaving USDataClient.price and all
        # execution consumers unchanged. A timestamp is never transferred between fields.
        reference_price = regular_price if dated_regular else info.get('price')
        reference_source = 'regularMarketPrice' if dated_regular else info.get('price_field_source')
        reference_datetime = regular_datetime if dated_regular else quote_datetime(info.get('price_market_time'))
        if not dated_regular and reference_source == 'regularMarketPrice':
            # The client fallback can itself be the same stale regular quote.
            reference_price = None
            reference_datetime = None
        reference_time = (regular_time if dated_regular else info.get('price_market_time')) if reference_datetime else None
        result += f"| Report reference price (dated regular quote preferred) | {_fmt(reference_price, 'target_price')} |\n"
        result += f"| Report reference field / market timestamp (Unix seconds) | {reference_source or 'N/A'} / {_fmt(reference_time)} |\n"
        result += f"| Report reference market time UTC | {reference_datetime.isoformat() if reference_datetime else 'N/A'} |\n"
        result += "| Report reference freshness rule | regularMarketPrice timestamp within 7 calendar days and at most 5 minutes future; undated currentPrice freshness is UNKNOWN |\n"
        result += f"| Report reference freshness status | {'dated_recent_within_7_calendar_days' if dated_regular else 'UNKNOWN_or_unavailable; not certified fresh'} |\n"
        try:
            exchange_zone = ZoneInfo(info.get('exchange_timezone') or '')
        except (KeyError, ValueError, TypeError):
            exchange_zone = None
        local_time = reference_datetime.astimezone(exchange_zone).isoformat() if reference_datetime and exchange_zone else 'N/A (valid exchange timezone unavailable)'
        result += f"| Report reference exchange-local market time | {local_time} |\n"
        result += f"| Current Price | {_fmt(info.get('price'), 'target_price')} |\n"
        result += f"| Price field source | {info.get('price_field_source') or 'N/A'} |\n"
        result += f"| Capture time UTC (not quote time) | {info.get('captured_at_utc') or 'N/A'} |\n"
        result += f"| Selected price market timestamp (Unix seconds) | {_fmt(info.get('price_market_time'))} |\n"
        result += f"| regularMarketPrice (separate observation) | {_fmt(info.get('regular_market_price'), 'target_price')} |\n"
        result += f"| regularMarketTime (Unix seconds; regularMarketPrice only) | {_fmt(info.get('regular_market_time'))} |\n"
        result += f"| Market state / exchange timezone | {info.get('market_state') or 'N/A'} / {info.get('exchange_timezone') or 'N/A'} |\n"
        result += f"| Previous Close | {_fmt(info.get('previous_close'), 'target_price')} |\n"
        result += f"| Beta | {_fmt(info.get('beta'), 'ratio')} |\n"
        result += f"| 52-Week High | {_fmt(info.get('fifty_two_week_high'), 'target_price')} |\n"
        result += f"| 52-Week Low | {_fmt(info.get('fifty_two_week_low'), 'target_price')} |\n"
        result += f"| 50-Day Average | {_fmt(info.get('fifty_day_avg'), 'target_price')} |\n"
        result += f"| 200-Day Average | {_fmt(info.get('two_hundred_day_avg'), 'target_price')} |\n"
        result += f"| Avg Volume (3mo) | {_fmt(info.get('avg_volume') or None, 'number')} |\n"
        result += f"| Shares Outstanding | {_fmt(info.get('shares_outstanding') or None, 'number')} |\n"
        result += f"| Float Shares | {_fmt(info.get('float_shares') or None, 'number')} |\n"
        result += f"| Short Ratio | {_fmt(info.get('short_ratio'), 'ratio')} |\n"
        result += "\n"

        result += "#### Dividend Info\n\n"
        result += "| Metric | Value |\n|--------|-------|\n"
        annual_dividend = info.get('dividend_rate')
        quote = reference_price
        valid_dividend = (isinstance(annual_dividend, Real) and not isinstance(annual_dividend, (bool, np.bool_))
                          and np.isfinite(annual_dividend) and annual_dividend >= 0)
        valid_quote = (isinstance(quote, Real) and not isinstance(quote, (bool, np.bool_))
                       and np.isfinite(quote) and quote > 0)
        annual_yield = annual_dividend / quote if valid_dividend and valid_quote else None
        result += f"| Annual dividendRate (USD/share/year, provider indicated) | {_fmt(annual_dividend if valid_dividend else None, 'currency')} |\n"
        result += f"| Indicated annualized dividend yield (dividendRate / report reference price) | {_fmt(annual_yield, 'percent')} |\n"
        result += f"| Dividend Yield (provider raw; unit unverified) | {_fmt(info.get('dividend_yield'))} |\n"
        result += f"| Payout Ratio | {_fmt(info.get('payout_ratio'), 'percent')} |\n"
        result += "\nAnnualized yield is a calculation from provider indicated annual dividend per share, not realized trailing yield or a guaranteed payment. Quote capture/market timestamps do not certify a final session Close.\n"
        result += "\n"

        result += "#### Analyst Targets\n\n"
        result += "| Metric | Value |\n|--------|-------|\n"
        result += f"| Target High | {_fmt(info.get('target_high'), 'target_price')} |\n"
        result += f"| Target Low | {_fmt(info.get('target_low'), 'target_price')} |\n"
        result += f"| Target Mean | {_fmt(info.get('target_mean'), 'target_price')} |\n"
        result += f"| Target Median | {_fmt(info.get('target_median'), 'target_price')} |\n"
        result += f"| Recommendation | {info.get('recommendation', 'N/A')} |\n"
        result += f"| Number of Analysts | {_fmt(info.get('num_analysts'), 'number')} |\n"
        result += "\n"

        from prism_core.report_financial_math import render_target_upside_calculations

        result = render_target_upside_calculations(
            info, reference_price, reference_source or 'unknown',
            reference_datetime.isoformat() if reference_datetime else None,
            'dated_recent_within_7_calendar_days' if dated_regular else 'UNKNOWN_or_unavailable',
        ) + result
        return result
    except Exception as e:
        logger.error(f"Error prefetching stock info for {ticker}: {e}")
        return ""


def prefetch_recommendations(ticker: str) -> str:
    """Prefetch analyst recommendations via yfinance.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Markdown formatted recommendations string, or empty string on error
    """
    try:
        import yfinance as yf
        stock = yf.Ticker(ticker)
        recs = stock.recommendations

        if recs is None or recs.empty:
            logger.warning(f"No recommendations for {ticker}")
            return ""

        return _df_to_markdown(recs, f"Analyst Recommendations: {ticker}")
    except Exception as e:
        logger.error(f"Error prefetching recommendations for {ticker}: {e}")
        return ""


def prefetch_analysis_estimates(ticker: str, status: dict | None = None) -> str:
    """Prefetch earnings/revenue estimates and analyst data via yfinance.

    Replaces firecrawl scrape of Yahoo Finance Analysis page for company_status agent.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Markdown data and collection status. Capture time is not publication time.
    """
    components = (
        ('earnings_estimate', 'Earnings Estimates'), ('revenue_estimate', 'Revenue Estimates'),
        ('eps_trend', 'EPS Trend'), ('eps_revisions', 'EPS Revisions'),
        ('growth_estimates', 'Growth Estimates'), ('analyst_price_targets', 'Analyst Price Targets'),
        ('recommendations_summary', 'Recommendations Summary'),
    )
    captured = datetime.now(timezone.utc).isoformat()
    states, blocks = {}, []

    def usable(value):
        return isinstance(value, Real) and not isinstance(value, (bool, np.bool_)) and np.isfinite(value)

    def display(value):
        if (value is None or isinstance(value, (bool, np.bool_))
                or (isinstance(value, Real) and not usable(value)) or value is pd.NA):
            return 'N/A'
        return value

    def usable_target(value):
        return usable(value) and value > 0

    try:
        import yfinance as yf
        stock = yf.Ticker(ticker)
    except Exception:  # noqa: BLE001 - provider construction failure becomes explicit status
        stock = None
    for key, title in components:
        states[key] = 'missing'
        if stock is None:
            states[key] = 'error'
            continue
        try:
            value = getattr(stock, key)  # Exactly one access per existing property; no retries.
            if key == 'analyst_price_targets':
                if isinstance(value, dict) and any(usable_target(value.get(k)) for k in ('high', 'low', 'mean', 'median')):
                    lines = [f'### {title}: {ticker}', '', '| Metric | Value |', '|---|---|']
                    for field in ('current', 'high', 'low', 'mean', 'median'):
                        cell = f'${value[field]:,.2f}' if usable_target(value.get(field)) else 'N/A'
                        lines.append(f'| {field.title()} | {cell} |')
                    blocks.append('\n'.join(lines))
                    states[key] = 'available'
            elif isinstance(value, pd.DataFrame):
                # Analyst counts or historical values alone are not forecasts.
                columns = [c for c in value.columns if c in ('avg', 'low', 'high')]
                relevant = value[columns] if key in ('earnings_estimate', 'revenue_estimate') else value
                if any(usable(v) for v in relevant.to_numpy().flat):
                    clean = value.astype(object).apply(lambda column: column.map(display))
                    blocks.append(_df_to_markdown(clean, f'{title}: {ticker}'))
                    states[key] = 'available'
        except Exception as exc:  # noqa: BLE001 - independent provider failures must not discard other components
            states[key] = 'error'
            logger.debug('Analyst component %s unavailable for %s (%s)', key, ticker, type(exc).__name__)
    available = sum(value == 'available' for value in states.values())
    overall = ('complete' if available == len(components) else 'partial' if available
               else 'error' if 'error' in states.values() else 'missing')
    if status is not None:
        status.update(status=overall, components=states, source='Yahoo Finance / yfinance',
                      captured_at=captured, estimate_published_at=None)
    header = (f'### Analyst collection status: {overall}\n'
              f'Source: Yahoo Finance / yfinance\nCapture time (UTC): {captured}\n'
              'Estimate publication time: unavailable (capture time is not publication time).\n'
              'Status complete means each requested component has some usable values, not that '
              'every field or fiscal period is verified. Missing means no usable values were '
              'collected, not that the issuer has no estimates.\n'
              'Fiscal/forecast period labels are provider labels, not inferred calendar dates.\n'
              'Estimate tables retain raw provider units; growth values are not rescaled. '
              'No direct peer data or peer average is inferred.\n' +
              '\n'.join(f'- {key}: {value}' for key, value in states.items()))
    if not available:
        header += '\nNo usable analyst estimates were collected; unavailable is not zero.'
    return header + '\n\n' + '\n\n'.join(blocks)


def prefetch_company_profile(ticker: str) -> str:
    """Prefetch company profile data via yfinance.

    Replaces firecrawl profile page scrape for company_overview agent.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Markdown formatted company profile string, or empty string on error
    """
    try:
        import yfinance as yf
        stock = yf.Ticker(ticker)
        info = stock.info

        if not info:
            logger.warning(f"No profile info for {ticker}")
            return ""

        result = f"### Company Profile: {info.get('longName', ticker)}\n\n"

        result += "#### Basic Information\n\n"
        result += "| Field | Value |\n|-------|-------|\n"
        result += f"| Company Name | {info.get('longName', 'N/A')} |\n"
        result += f"| Sector | {info.get('sector', 'N/A')} |\n"
        result += f"| Industry | {info.get('industry', 'N/A')} |\n"
        result += f"| Website | {info.get('website', 'N/A')} |\n"
        employees = info.get('fullTimeEmployees')
        valid_employees = (isinstance(employees, Real) and not isinstance(employees, (bool, np.bool_))
                           and np.isfinite(employees) and employees >= 0)
        result += f"| Full-Time Employees (상근 직원, 전체 인력 아님) | {employees:,.0f} |\n" if valid_employees else "| Full-Time Employees (상근 직원, 전체 인력 아님) | N/A |\n"
        city = info.get('city', '')
        state = info.get('state', '')
        country = info.get('country', '')
        address = ", ".join(filter(None, [city, state, country]))
        result += f"| Headquarters | {address or 'N/A'} |\n"
        result += "\n"

        description = info.get('longBusinessSummary', '')
        if description:
            result += "#### Business Description\n\n"
            result += f"{description}\n\n"

        officers = info.get('companyOfficers', [])
        if officers:
            result += "#### Key Executives\n\n"
            result += "| Name | Title | Total Pay |\n|------|-------|-----------|\n"
            for officer in officers[:10]:
                name = officer.get('name', 'N/A')
                title = officer.get('title', 'N/A')
                pay = officer.get('totalPay', 0)
                pay_str = f"${pay:,.0f}" if pay else "N/A"
                result += f"| {name} | {title} | {pay_str} |\n"
            result += "\n"

        return result
    except Exception as e:
        logger.error(f"Error prefetching company profile for {ticker}: {e}")
        return ""


def prefetch_financial_statements(ticker: str, metadata: dict | None = None,
                                  quarterly_out: dict | None = None) -> str:
    """Prefetch financial statements (income statement, balance sheet, cash flow) via yfinance.

    Replaces SEC EDGAR get_financials/get_key_metrics calls.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Markdown formatted financial statements string, or empty string on error
    """
    try:
        import yfinance as yf
        stock = yf.Ticker(ticker)

        result = ""
        income, balance = None, None

        # Annual income statement
        try:
            income = stock.income_stmt
            if income is not None and not income.empty:
                result += _df_to_markdown(income, f"Annual Income Statement: {ticker}")
                result += "\n"
        except Exception as e:
            logger.debug(f"No annual income statement for {ticker}: {e}")

        # Annual balance sheet
        try:
            balance = stock.balance_sheet
            if balance is not None and not balance.empty:
                result += _df_to_markdown(balance, f"Annual Balance Sheet: {ticker}")
                result += "\n"
        except Exception as e:
            logger.debug(f"No annual balance sheet for {ticker}: {e}")

        # Annual cash flow
        try:
            cashflow = stock.cashflow
            if cashflow is not None and not cashflow.empty:
                result += _df_to_markdown(cashflow, f"Annual Cash Flow: {ticker}")
                result += "\n"
        except Exception as e:
            logger.debug(f"No annual cash flow for {ticker}: {e}")

        # Quarterly income statement (latest 4 quarters)
        try:
            q_income = stock.quarterly_income_stmt
            if quarterly_out is not None:
                # Deterministic quarterly table for report 2-1 (BUY F1 needs the latest two quarters'
                # operating income; the writer omitted it from the raw statements).
                try:
                    from prism_core.us_quarterly_facts import quarterly_rows
                    quarterly_out['quarterly_results'] = quarterly_rows(q_income)
                except Exception:
                    logger.warning('Optional quarterly results table unavailable')
            if metadata is not None:
                try:
                    from prism_core.oneil_batch_setup import financial_source
                    metadata['_oneil_financials'] = financial_source(q_income, ticker)
                except Exception:
                    logger.warning('Optional oneil financial input unavailable')
            if q_income is not None and not q_income.empty:
                result += _df_to_markdown(q_income, f"Quarterly Income Statement: {ticker}")
                result += "\n"
        except Exception as e:
            logger.debug(f"No quarterly income statement for {ticker}: {e}")

        # Quarterly balance sheet
        try:
            q_balance = stock.quarterly_balance_sheet
            if q_balance is not None and not q_balance.empty:
                result += _df_to_markdown(q_balance, f"Quarterly Balance Sheet: {ticker}")
                result += "\n"
        except Exception as e:
            logger.debug(f"No quarterly balance sheet for {ticker}: {e}")

        # Quarterly cash flow
        try:
            q_cashflow = stock.quarterly_cashflow
            if q_cashflow is not None and not q_cashflow.empty:
                result += _df_to_markdown(q_cashflow, f"Quarterly Cash Flow: {ticker}")
                result += "\n"
        except Exception as e:
            logger.debug(f"No quarterly cash flow for {ticker}: {e}")

        if not result:
            logger.warning(f"No financial statements for {ticker}")
            return ""

        from prism_core.report_financial_math import render_annual_leverage_calculations

        return render_annual_leverage_calculations(income, balance) + result
    except Exception as e:
        logger.error(f"Error prefetching financial statements for {ticker}: {e}")
        return ""


def _clean_xbrl_label(raw: str) -> str:
    """Clean XBRL member names into readable labels.

    Args:
        raw: Raw XBRL member name (e.g., "IPhoneMember", "GreaterChinaSegmentMember")

    Returns:
        Human-readable label (e.g., "iPhone", "Greater China")
    """
    import re
    label = raw.replace("Member", "").replace("Segment", "")

    known = {
        "IPhone": "iPhone", "IPad": "iPad", "IMac": "iMac",
        "WearablesHomeandAccessories": "Wearables, Home & Accessories",
        "WearablesHomeAndAccessories": "Wearables, Home & Accessories",
        "ServiceOther": "Services & Other",
        "OEMAndOther": "OEM & Other",
        "LinkedInCorporation": "LinkedIn",
        "MicrosoftThreeSixFiveCommercialProductsAndCloudServices": "Microsoft 365 Commercial",
        "MicrosoftThreeSixFiveConsumerProductsAndCloudServices": "Microsoft 365 Consumer",
        "ServerProductsAndCloudServices": "Server Products & Cloud Services",
        "SearchAndNewsAdvertising": "Search & News Advertising",
        "DynamicsProductsAndCloudServices": "Dynamics Products & Cloud Services",
        "EnterpriseAndPartnerServices": "Enterprise & Partner Services",
        "WindowsAndDevices": "Windows & Devices",
        "OtherProductsAndServices": "Other Products & Services",
        "ComputeAndNetworking": "Compute & Networking",
        "ProfessionalVisualization": "Professional Visualization",
        "RestOfAsiaPacific": "Rest of Asia Pacific",
        "GreaterChina": "Greater China",
        "OtherCountries": "Other Countries",
        "NonUs": "International",
    }
    if label in known:
        return known[label]

    # CamelCase to spaces
    label = re.sub(r'([a-z])([A-Z])', r'\1 \2', label)
    label = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', label)
    return label.strip()


def _parse_10k_segment_revenue(html_content: str) -> str:
    """Read only proven USD revenue facts; unsupported XBRL is omitted, not guessed."""
    import re
    from datetime import date
    from decimal import Decimal, InvalidOperation
    from lxml import etree

    try:
        root = etree.fromstring(html_content.encode(), etree.HTMLParser(no_network=True))
    except (etree.ParserError, ValueError):
        return ""
    if root is None:
        return ""

    def local(tag):
        return str(tag).rsplit("}", 1)[-1].rsplit(":", 1)[-1].lower()

    def children(node, name):
        return [child for child in node.iter() if local(child.tag) == name]

    def content(node):
        return "".join(node.itertext()).strip()

    contexts = {}
    units = set()
    seen_ids = set()
    ambiguous_ids = set()
    for node in root.iter():
        if local(node.tag) in ("context", "unit"):
            identifier = node.get("id")
            if identifier in seen_ids:
                ambiguous_ids.add(identifier)
            seen_ids.add(identifier)
    for node in root.iter():
        kind = local(node.tag)
        if kind in ("context", "unit") and (
                not node.get("id") or node.get("id") in ambiguous_ids):
            continue
        if kind == "unit":
            measures = children(node, "measure")
            if (len(measures) == 1 and content(measures[0]) == "iso4217:USD"
                    and not children(node, "divide")):
                units.add(node.get("id"))
        elif kind == "context":
            starts, ends = children(node, "startdate"), children(node, "enddate")
            if len(starts) != 1 or len(ends) != 1:
                continue
            try:
                start, end = date.fromisoformat(content(starts[0])), date.fromisoformat(content(ends[0]))
            except ValueError:
                continue
            days = (end - start).days + 1
            if days <= 0 or days > 380 or children(node, "typedmember"):
                continue
            dims = tuple(sorted((item.get("dimension", ""), content(item))
                                for item in children(node, "explicitmember")))
            identifiers = children(node, "identifier")
            if dims and identifiers:
                dims += tuple(("Entity", content(item)) for item in identifiers)
            contexts[node.get("id")] = (start.isoformat(), end.isoformat(), days, dims)

    # Exact concepts avoid treating revenue-related liabilities/growth ratios as sales.
    revenue_concepts = {
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "Revenues", "SalesRevenueNet", "SalesRevenueGoodsNet", "SalesRevenueServicesNet",
    }
    values = {}
    conflicts = set()
    for node in root.iter():
        if local(node.tag) != "nonfraction":
            continue
        attrs = {local(key): val for key, val in node.attrib.items()}
        # Nested/continued inline facts require transformation rules not supported here.
        # Never concatenate excluded footnotes or continuation fragments into a number.
        if (attrs.get("continuedat")
                or any(local(child.tag) in ("exclude", "continuation", "nonfraction", "fraction", "nonnumeric")
                       for child in node.iterdescendants())
                or any(local(parent.tag) in ("nonfraction", "fraction", "continuation", "exclude")
                       for parent in node.iterancestors())):
            continue
        concept = attrs.get("name", "")
        if concept not in {"us-gaap:" + item for item in revenue_concepts}:
            continue
        ctx = contexts.get(attrs.get("contextref"))
        if not ctx or not ctx[3] or attrs.get("unitref") not in units or attrs.get("nil") in ("true", "1"):
            continue
        transform = attrs.get("format", "").split(":")[-1].lower()
        if transform not in ("", "num-dot-decimal", "numdotdecimal"):
            continue
        raw = content(node).replace("\u00a0", " ").strip()
        # No locale inference, parentheses/sign guessing, or malformed comma stripping.
        if not re.fullmatch(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", raw):
            continue
        try:
            scale = int(attrs.get("scale", "0"))
            if not -12 <= scale <= 12 or attrs.get("sign", "") not in ("", "-"):
                continue
            value = Decimal(raw.replace(",", "")) * (Decimal(10) ** scale)
            if attrs.get("sign") == "-":
                if value < 0:
                    continue
                value = -value
        except (ValueError, InvalidOperation):
            continue
        key = (concept, ctx)
        if key in values and values[key] != value:
            conflicts.add(key)
        values[key] = value

    rows = []
    for (concept, ctx), value in sorted(values.items(), key=lambda item: (item[0][1][1], item[0]), reverse=True):
        if (concept, ctx) in conflicts:
            continue
        start, end, days, dims = ctx
        # Include every dimension: dropping a consolidation/channel axis conflates facts.
        label = "; ".join(f"{axis.split(':')[-1]}: {_clean_xbrl_label(member.split(':')[-1])}"
                          for axis, member in dims)
        number = format(abs(value), ",f")
        if "." in number:
            number = number.rstrip("0").rstrip(".")
        money = ("-$" if value < 0 else "$") + number
        rows.append(f"| {label} | {concept.split(':')[-1]} | {start} ~ {end} ({days} days) | {money} |")
    if not rows:
        return ""
    return ("### Segment Revenue Data (from SEC filing, USD; scale applied)\n\n"
            "Only verified monetary revenue facts are shown. Percentages and unsupported facts are omitted; "
            "absence does not mean zero. Periods are actual XBRL durations, not inferred fiscal years.\n\n"
            "| Dimensions | Revenue concept | Actual period | Revenue (USD) |\n"
            "|---|---|---|---|\n" + "\n".join(rows[:80]) + "\n")

def prefetch_segment_revenue(ticker: str, filings=None) -> str:
    """Prefetch segment revenue data from latest 10-K filing via Yahoo Finance CDN.

    Uses yfinance sec_filings to find 10-K URL, downloads XBRL inline HTML from
    cdn.yahoofinance.com, and parses segment revenue breakdowns.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Markdown formatted segment revenue data, or empty string on error
    """
    try:
        import yfinance as yf
        import urllib.request
        from urllib.parse import urlsplit

        if filings is None:
            filings = yf.Ticker(ticker).sec_filings

        if not filings:
            logger.warning(f"No SEC filings for {ticker}")
            return ""

        # Provider ordering is not a freshness guarantee. Reject undated entries.
        candidates = []
        for f in filings:
            ftype = f.get('type', '')
            if ftype not in ('10-K', '10-Q'):
                continue
            try:
                filed = datetime.fromisoformat(str(f.get('date', ''))[:10]).date()
            except ValueError:
                continue
            url = f.get('exhibits', {}).get(ftype, '')
            if url.startswith('https://'):
                candidates.append((filed, f))

        if not candidates:
            logger.warning(f"No 10-K/10-Q filing found for {ticker}")
            return ""

        filed, filing = max(candidates, key=lambda item: item[0])
        filing_type = filing.get('type', '10-K')
        url = filing.get('exhibits', {}).get(filing_type, '')
        parsed_url = urlsplit(url)
        if parsed_url.scheme != 'https' or not parsed_url.hostname or parsed_url.username or parsed_url.password:
            logger.warning(f"No {filing_type} exhibit URL for {ticker}")
            return ""

        # Download filing HTML from Yahoo Finance CDN
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        max_bytes = 25_000_000
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310 - HTTPS scheme and host validated above
            payload = resp.read(max_bytes + 1)
        if len(payload) > max_bytes:
            logger.warning(f"SEC filing exceeds bounded download limit for {ticker}")
            return ""
        html_content = payload.decode('utf-8', errors='replace')

        if not html_content:
            logger.warning(f"Empty {filing_type} HTML for {ticker}")
            return ""

        result = _parse_10k_segment_revenue(html_content)
        if result:
            # Update title to reflect actual filing type
            result = result.replace("from SEC filing", f"from {filing_type} filing, filed {filed}")
            result += f"\nFiling source: {url}\n"
            logger.info(f"Parsed segment revenue for {ticker} from {filing_type} ({len(html_content):,} chars HTML)")
        else:
            logger.warning(f"No segment revenue data found in {filing_type} for {ticker}")

        return result
    except Exception as e:
        logger.warning(f"Segment revenue prefetch failed for {ticker}: {e}")
        return ""


def prefetch_us_analysis_data(ticker: str) -> dict:
    """Prefetch all data needed for US stock analysis agents.

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")

    Returns:
        Dictionary with prefetched data:
        - "stock_ohlcv": OHLCV data as markdown
        - "holder_info": Institutional holder data as markdown
        - "market_indices": Dict of index data
    """
    result = {}

    # 1. Stock OHLCV
    stock_ohlcv = prefetch_us_stock_ohlcv(ticker, period="1y", metadata=result)
    if stock_ohlcv:
        result["stock_ohlcv"] = stock_ohlcv

    # 2. Holder info
    holder_info = prefetch_us_holder_info(ticker)
    if holder_info:
        result["holder_info"] = holder_info

    # 3. Market indices
    market_indices = prefetch_us_market_indices()
    if market_indices:
        result["market_indices"] = market_indices

    # 4. Stock info (for company_status - replaces key-statistics/financials firecrawl + yahoo_finance MCP)
    company_metadata = {}
    stock_info = prefetch_stock_info(ticker, metadata=company_metadata)
    if stock_info:
        result["stock_info"] = stock_info
    result['_company_website'] = company_metadata.get('company_website')

    # 5. Recommendations (for company_status - replaces yahoo_finance MCP get_recommendations)
    recommendations = prefetch_recommendations(ticker)
    if recommendations:
        result["recommendations"] = recommendations

    # 6. Company profile (for company_overview - replaces firecrawl profile page)
    company_profile = prefetch_company_profile(ticker)
    if company_profile:
        result["company_profile"] = company_profile

    # 7. Analysis estimates (for company_status - replaces firecrawl Analysis page)
    analysis_status = {}
    analysis_estimates = prefetch_analysis_estimates(ticker, status=analysis_status)
    if analysis_estimates:
        result["analysis_estimates"] = analysis_estimates
    if analysis_status:
        result['analysis_estimates_status'] = analysis_status

    # 8. Financial statements (for company_status - replaces SEC EDGAR financials)
    from prism_core.oneil_batch_setup import enabled
    financial_statements = (prefetch_financial_statements(ticker, metadata=result, quarterly_out=result)
                            if enabled() else prefetch_financial_statements(ticker, quarterly_out=result))
    if financial_statements:
        result["financial_statements"] = financial_statements
    if enabled():
        try:
            from prism_core.oneil_batch_setup import assemble_batch_source
            result['_oneil_batch_source'] = assemble_batch_source(
                ticker, result.pop('_oneil_prices', None),
                result.pop('_oneil_financials', None),
                company_metadata.pop('_oneil_company', {}))
        except Exception:
            logger.warning('Optional oneil batch input unavailable')
        finally:
            result.pop('_oneil_prices', None)
            result.pop('_oneil_financials', None)

    # 9. Segment revenue (for company_overview - parsed from 10-K XBRL via Yahoo Finance CDN)
    try:
        import yfinance as yf
        filings = yf.Ticker(ticker).sec_filings or []
    except Exception:
        filings = []
    result['_sec_filings'] = filings
    segment_revenue = prefetch_segment_revenue(ticker, filings=filings)
    if segment_revenue:
        result["segment_revenue"] = segment_revenue

    if result:
        logger.info(f"Prefetched US data for {ticker}: {list(result.keys())}")
    else:
        logger.warning(f"Failed to prefetch any US data for {ticker}")

    return result


def _log_regime_snapshot(market: str, computed: dict) -> None:
    """Append a regime snapshot to logs/regime_history.jsonl for distribution analysis.

    사이클당 1회 기록 → 운영에서 regime 분포/휩쏘 관측용. 실패해도 무해(파이프라인 영향 0).
    """
    try:
        if not computed:
            return
        import json as _json
        import os as _os
        from datetime import datetime as _dt
        rec = {
            "ts": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
            "market": market,
            "regime": computed.get("market_regime"),
            "primary_trend_regime": computed.get("primary_trend_regime"),
            "effective_entry_regime": computed.get("effective_entry_regime"),
            "swing_state": computed.get("swing_state"),
            "confidence": computed.get("regime_confidence"),
        }
        s = computed.get("index_summary") or {}
        rec["index_summary"] = s
        for k in ("sp500_vs_50d_ma", "sp500_vs_200d_ma", "sp500_ma_50_200_cross",
                  "sp500_4w_change_pct", "vix_level",
                  "kospi_vs_60d_ma", "kospi_vs_120d_ma", "kospi_ma_60_120_cross",
                  "kospi_2w_change_pct",
                  "highvol_override_mode", "highvol_drawdown_override",
                  "distribution_days"):
            if k in s:
                rec[k] = s[k]
        log_dir = _os.path.join(_os.getcwd(), "logs")
        _os.makedirs(log_dir, exist_ok=True)
        with open(_os.path.join(log_dir, "regime_history.jsonl"), "a") as f:
            f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
        from observability.events import emit_event
        emit_event(
            "market.regime_snapshot",
            service="prism-us-regime",
            market=market,
            attributes={
                "ingestion_mode": "live",
                **{key: value for key, value in rec.items() if key not in {"ts", "market"}},
            },
        )
        logger.info(f"[regime] {market}: {rec['regime']} (conf {rec['confidence']})")
    except Exception as e:
        logger.warning(f"[regime] snapshot log failed: {e}")


def prefetch_us_macro_intelligence_data(reference_date: str = None) -> dict:
    """Prefetch data for US macro intelligence analysis.

    Fetches S&P 500, NASDAQ, VIX index data, then computes market regime
    programmatically from price data (not LLM-based).

    Args:
        reference_date: Analysis date (YYYYMMDD). All fetched rows are capped
            at this ET trading-date boundary; it is not merely a log label.

    Returns:
        Dictionary with:
        - "sp500_ohlcv_md": S&P 500 20-day OHLCV as markdown
        - "nasdaq_ohlcv_md": NASDAQ 20-day OHLCV as markdown
        - "vix_ohlcv_md": VIX 20-day OHLCV as markdown
        - "computed_regime": programmatically computed regime info dict
    """
    result = {}

    try:
        if reference_date:
            ref_dt = datetime.strptime(str(reference_date), "%Y%m%d")
        else:
            ref_dt = datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)
        history_start = (ref_dt - timedelta(days=400)).strftime("%Y-%m-%d")
        history_end = (ref_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        logger.warning("Invalid US macro reference_date=%r: %s", reference_date, exc)
        return result

    try:
        client = _get_us_data_client()
    except Exception as e:
        logger.error(f"Failed to get US data client: {e}")
        return result

    # 1. S&P 500
    sp500_df = None
    try:
        sp500_df = client.get_ohlcv(
            "^GSPC", start=history_start, end=history_end, interval="1d"
        )
        if sp500_df is not None and not sp500_df.empty:
            sp500_20d = sp500_df.tail(20)
            sp500_20d.columns = [col.title().replace("_", " ") for col in sp500_20d.columns]
            sp500_20d.index.name = "Date"
            result["sp500_ohlcv_md"] = _df_to_markdown(sp500_20d, "S&P 500 (20 trading days)")
    except Exception as e:
        logger.error(f"Error fetching S&P 500: {e}")

    # 2. NASDAQ
    nasdaq_df = None
    try:
        nasdaq_df = client.get_ohlcv(
            "^IXIC", start=history_start, end=history_end, interval="1d"
        )
        if nasdaq_df is not None and not nasdaq_df.empty:
            nasdaq_20d = nasdaq_df.tail(20)
            nasdaq_20d.columns = [col.title().replace("_", " ") for col in nasdaq_20d.columns]
            nasdaq_20d.index.name = "Date"
            result["nasdaq_ohlcv_md"] = _df_to_markdown(nasdaq_20d, "NASDAQ Composite (20 trading days)")
    except Exception as e:
        logger.error(f"Error fetching NASDAQ: {e}")

    # 3. VIX
    vix_df = None
    try:
        vix_df = client.get_ohlcv(
            "^VIX", start=history_start, end=history_end, interval="1d"
        )
        if vix_df is not None and not vix_df.empty:
            vix_20d = vix_df.tail(20)
            vix_20d.columns = [col.title().replace("_", " ") for col in vix_20d.columns]
            vix_20d.index.name = "Date"
            result["vix_ohlcv_md"] = _df_to_markdown(vix_20d, "VIX (20 trading days)")
    except Exception as e:
        logger.error(f"Error fetching VIX: {e}")

    # 4. Compute regime programmatically
    if sp500_df is not None and not sp500_df.empty:
        result["computed_regime"] = _compute_us_regime(sp500_df, nasdaq_df, vix_df)
        _log_regime_snapshot("US", result["computed_regime"])

    if result:
        logger.info(f"Prefetched US macro intelligence data: {list(result.keys())}")

    from prism_core.market_intelligence import prefetch_us_context, render_context
    context = prefetch_us_context(ref_dt.strftime("%Y%m%d"))
    if context:
        result["market_intelligence"] = context
        result["market_intelligence_md"] = render_context(context)

    return result


# --- O'Neil Distribution Day (deterministic, 정보 주입 전용) ----------------
# 설계 결정(tasks/distribution_day_design.md): 분산일은 결정론적으로 '계산'해 index_summary에
# 정보로만 주입하고, regime의 기계적 강등은 하지 않는다. (강등은 매수+매도 양쪽을 뒤집어
# US melt-up에서 조기청산 손실을 유발했고, 시장별 임계는 과최적화 위험이 컸다.) 분산일을
# 어떻게 가중할지(신규매수 보수화 등)는 프롬프트에서 LLM이 판단한다 — O'Neil 본래의 재량적 용법.
# 분산일 수는 cores/market_pulse.py 상태기계 하나가 센다(게이트와 같은 값, #P1). 아래 상수는 그 기계의
# 기준(O'Neil/IBD: 종가 -0.2%, 거래량 전일 초과, 25거래일 윈도우, +5% 회복 만료)을 설명용으로 남긴 것이다.
DISTRIBUTION_WINDOW = 25
DISTRIBUTION_DROP_PCT = 0.2
DISTRIBUTION_RECOVERY_PCT = 5.0

# 고변동·낙폭 override 파라미터 (TUNABLE — 배포 전 tools/regime_backtest.py 로 검증/튜닝 권장).
# KR cores/data_prefetch.py 와 동일 구현(포크 병렬). 장기이평(50/200일선) 위에 '가격 레벨이
# 지연되어' 떠 있으나 실제로는 급락형 고변동(whipsaw) 국면이 strong/moderate_bull 로 관대하게
# 분류돼 고점매수→손절이 반복되는 것을 방지. 낙폭 조건으로 melt-up(신고가 부근 고변동)은 배제
# → 989줄에서 우려한 'melt-up 조기청산' 문제를 구조적으로 회피(과최적화 경계 존중).
# 참고: US 는 VIX 를 이미 strong_bull/strong_bear 조건에 쓰지만 moderate_bull 분기엔 없어
# 동일 사각지대가 존재 → 여기서 실현변동성+낙폭으로 보강(시장 무관 대칭 구현).
HIVOL_DD_VOL_PCT = 2.5       # 최근 10일 일간수익률 표준편차 임계(%). S&P500 평시 ~1%.
HIVOL_DD_DRAWDOWN_PCT = 8.0  # 최근 20일 고점 대비 낙폭 임계(%).
HIVOL_DD_NET_DECLINE_PCT = -3.0  # 최근 10일 '순변화' 임계(%). 급등형(net +) 배제 핵심조건.
HIVOL_DD_CONFIDENCE = 0.55   # 강등 시 신뢰도(낮춤).
_BULL_REGIMES = ("strong_bull", "moderate_bull")


def _high_vol_drawdown_override(closes, regime: str, confidence: float):
    """급락형 고변동 국면이면 bull 라벨을 sideways 로 강등(순수 함수, 부작용 없음).

    발동 조건(모두 충족): regime 이 bull 계열 AND 최근 10일 실현변동성 >= HIVOL_DD_VOL_PCT
    AND 최근 20일 고점 대비 낙폭 >= HIVOL_DD_DRAWDOWN_PCT (= melt-up 이 아님).
    강등은 sideways 까지만 — 기존 REGIME 매수 문턱/슬롯/가중치가 자동 보수화된다.

    Returns: (regime, confidence, reason) — 미발동 시 reason 은 None.
    """
    if regime not in _BULL_REGIMES:
        return regime, confidence, None
    if closes is None or len(closes) < 11:
        return regime, confidence, None
    arr = np.asarray(closes, dtype=float)
    arr = arr[~np.isnan(arr)]
    if len(arr) < 11:
        return regime, confidence, None
    recent = arr[-11:]
    rets = np.diff(recent) / recent[:-1]
    vol_pct = float(np.std(rets) * 100)
    net_change_pct = (float(arr[-1]) - float(recent[0])) / float(recent[0]) * 100  # 최근 순변화
    window = arr[-20:] if len(arr) >= 20 else arr
    peak = float(np.max(window))
    drawdown_pct = (peak - float(arr[-1])) / peak * 100 if peak > 0 else 0.0
    # 3중 조건: 고변동 AND 고점대비 낙폭 AND '실제로 하락 중'(순변화 마이너스).
    # 순변화 조건이 급등형(net +)/횡보 고변동을 배제 → melt-up 오강등 방지 핵심.
    if (vol_pct >= HIVOL_DD_VOL_PCT
            and drawdown_pct >= HIVOL_DD_DRAWDOWN_PCT
            and net_change_pct <= HIVOL_DD_NET_DECLINE_PCT):
        reason = (
            f"{regime}->sideways (vol10d={vol_pct:.1f}%>={HIVOL_DD_VOL_PCT}, "
            f"dd20d={drawdown_pct:.1f}%>={HIVOL_DD_DRAWDOWN_PCT}, "
            f"net10d={net_change_pct:.1f}%<={HIVOL_DD_NET_DECLINE_PCT})"
        )
        return "sideways", min(confidence, HIVOL_DD_CONFIDENCE), reason
    return regime, confidence, None


def _root_regime_policy():
    """Root cores/regime_policy.py, loaded by path (prism-us/cores shadows `cores`)."""
    import sys as _sys
    rp = _sys.modules.get("prism_root_regime_policy")
    if rp is None:
        path = Path(__file__).resolve().parents[2] / "cores" / "regime_policy.py"
        spec = importlib.util.spec_from_file_location("prism_root_regime_policy", path)
        rp = importlib.util.module_from_spec(spec)
        _sys.modules[spec.name] = rp  # register before exec (frozen dataclass, py3.14)
        spec.loader.exec_module(rp)
    return rp


def _pulse_bars(rp, df, col):
    mp = rp._load_root_cores("market_pulse")
    vol = next((c for c in ("Volume", "volume") if c in df.columns), None)
    return rp._df_to_bars(df.dropna(subset=[col]), col, vol, mp.DailyBar)


def _inject_distribution_days(index_summary, df, close_col, nasdaq_df=None) -> None:
    """Market Pulse 분산일 수를 index_summary에 정보로 주입(강등 없음).

    게이트가 읽는 값과 같은 기계(regime_policy.replay_distribution_days)를 같은 바에 재생한다:
    두 지수 모드(기본)면 S&P 500·나스닥 중 작은 값(#833), `spx` 모드면 S&P 500만.
    거래량 없음·30거래일 미만·오류면 None. regime/confidence는 변경하지 않는다.
    """
    index_summary["distribution_window"] = DISTRIBUTION_WINDOW
    index_summary["distribution_days"] = None
    try:
        rp = _root_regime_policy()
        second = None
        if nasdaq_df is not None and not nasdaq_df.empty and rp.us_pulse_index_mode() == "dual":
            nd_close = next((c for c in ("Close", "close", "Adj Close") if c in nasdaq_df.columns), None)
            if nd_close is not None:
                second = _pulse_bars(rp, nasdaq_df.sort_index(), nd_close)
        index_summary["distribution_days"] = rp.replay_distribution_days(
            _pulse_bars(rp, df.sort_index(), close_col), second)
    except Exception as e:
        logger.warning(f"[regime] distribution days unavailable: {e}")

def _compute_us_swing_state(
    sp500_df: pd.DataFrame,
    close_col: str,
    nasdaq_df: pd.DataFrame | None = None,
) -> dict:
    """Describe the entry timeframe without changing the execution regime.

    A 2018~2026 replay showed that mechanically downgrading structural bull
    regimes during these pauses would often suppress profitable rebound days.
    The state is therefore additive observability/prompt context only.
    """
    closes = sp500_df[close_col].dropna()
    if len(closes) < 20:
        return {"swing_state": "unknown"}

    sp_current = float(closes.iloc[-1])
    sp_ma20 = float(closes.tail(20).mean())
    sp_return10 = (
        (sp_current / float(closes.iloc[-11]) - 1.0) * 100
        if len(closes) >= 11
        else None
    )
    sp_confirmed = sp_current > sp_ma20 and (sp_return10 or 0.0) > 0

    nasdaq_above20 = None
    nasdaq_return10 = None
    if nasdaq_df is not None and not nasdaq_df.empty:
        nd_close_col = next(
            (name for name in ("Close", "close", "Adj Close") if name in nasdaq_df.columns),
            None,
        )
        if nd_close_col:
            nd_closes = nasdaq_df.sort_index()[nd_close_col].dropna()
            if len(nd_closes) >= 20:
                nd_current = float(nd_closes.iloc[-1])
                nasdaq_above20 = nd_current > float(nd_closes.tail(20).mean())
                if len(nd_closes) >= 11:
                    nasdaq_return10 = (
                        nd_current / float(nd_closes.iloc[-11]) - 1.0
                    ) * 100

    nasdaq_confirmed = (
        True
        if nasdaq_above20 is None
        else nasdaq_above20 and (nasdaq_return10 or 0.0) > 0
    )
    if sp_current < sp_ma20 and (sp_return10 or 0.0) <= -2.0:
        state = "pullback"
    elif sp_confirmed and nasdaq_confirmed:
        state = "trend_up"
    else:
        state = "consolidation"

    return {
        "swing_state": state,
        "sp500_return_10d_pct": round(sp_return10, 2) if sp_return10 is not None else None,
        "sp500_vs_20d_ma_pct": round((sp_current / sp_ma20 - 1.0) * 100, 2),
        "nasdaq_return_10d_pct": (
            round(nasdaq_return10, 2) if nasdaq_return10 is not None else None
        ),
        "nasdaq_vs_20d_ma": (
            "above" if nasdaq_above20 else "below"
        ) if nasdaq_above20 is not None else None,
    }


# --- K8b regime label (SHADOW only, H-1110-us-regime-v3) ----------------------
# Research: tasks/research-20261110/us-regime-v3/k8b.py. Recorded next to the
# production regime; never replaces it. US_REGIME_K8B_MODE=off|shadow (default off).
from prism_core.us_regime_k8b import K8B_MIN_SESSIONS as _K8B_MIN_SESSIONS  # noqa: E402
from prism_core.us_regime_k8b import K8B_ORDER as _K8B_ORDER  # noqa: E402
from prism_core.us_regime_k8b import index_label as _k8b_index_label  # noqa: E402


def _k8b_ibd_state(sp500_df, sp_close: str, nasdaq_df, nd_close: str) -> str:
    """Combined US Market Pulse state, replayed like research labels.py (C1)."""
    rp = _root_regime_policy()
    combined, _ = rp.combined_us_states(
        _pulse_bars(rp, sp500_df, sp_close), _pulse_bars(rp, nasdaq_df, nd_close),
        rp._load_root_cores("market_pulse").MarketPulse,
    )
    return combined[-1]


def _compute_us_regime_k8b_shadow(sp500_df, sp_close: str, nasdaq_df) -> dict:
    """K8b shadow fields. Missing data stays None with a reason, never a stage."""
    out = {
        "regime_k8b_shadow": None,
        "regime_k8b_shadow_sp": None,
        "regime_k8b_shadow_ndx": None,
        "k8b_ibd_state": None,
        "k8b_shadow_missing_reason": None,
    }
    try:
        if nasdaq_df is None or nasdaq_df.empty:
            out["k8b_shadow_missing_reason"] = "nasdaq_missing"
            return out
        nasdaq_df = nasdaq_df.sort_index()
        nd_close = next((c for c in ("Close", "close", "Adj Close") if c in nasdaq_df.columns), None)
        if nd_close is None:
            out["k8b_shadow_missing_reason"] = "nasdaq_close_missing"
            return out
        sp = sp500_df[sp_close].dropna().to_numpy(float)
        nd = nasdaq_df[nd_close].dropna().to_numpy(float)
        if len(sp) < _K8B_MIN_SESSIONS or len(nd) < _K8B_MIN_SESSIONS:
            out["k8b_shadow_missing_reason"] = (
                f"history_short: sp={len(sp)} ndx={len(nd)} < {_K8B_MIN_SESSIONS}"
            )
            return out
        try:
            out["k8b_ibd_state"] = _k8b_ibd_state(sp500_df, sp_close, nasdaq_df, nd_close)
        except Exception as e:  # unknown IBD state caps the label at moderate_bull
            out["k8b_shadow_missing_reason"] = f"ibd_state_unavailable: {e}"
        ibd_up = out["k8b_ibd_state"] == "UPTREND"
        sp_label, nd_label = _k8b_index_label(sp, ibd_up), _k8b_index_label(nd, ibd_up)
        out["regime_k8b_shadow_sp"], out["regime_k8b_shadow_ndx"] = sp_label, nd_label
        out["regime_k8b_shadow"] = min(sp_label, nd_label, key=_K8B_ORDER.index)
    except Exception as e:
        logger.warning(f"[regime] US K8b shadow failed: {e}")
        out.update(regime_k8b_shadow=None, regime_k8b_shadow_sp=None,
                   regime_k8b_shadow_ndx=None, k8b_shadow_missing_reason=f"error: {e}")
    return out


# History window prefetch_us_macro_intelligence_data hands _compute_us_regime (calendar days).
US_REGIME_WINDOW_DAYS = 400


def us_regime_labels_before(today=None) -> list:
    """US regime labels of the completed sessions before ``today`` (ET), oldest first.

    Each label is _compute_us_regime (K8b when US_REGIME_K8B_MODE=live) on that session's own
    production window of S&P 500/NASDAQ/VIX, walked back only as far as prism_core.sideways_from_bull
    needs. No NASDAQ history, or a window the fetch cannot fully cover, stays unknown. The list also
    carries the last session's date and the S&P 500 closes up to it (``last_session``,
    ``index_closes``) for the extended-bull gate, so that gate needs no second fetch.
    """
    from prism_core.deceptive_bull import SessionLabels
    from prism_core.sideways_from_bull import LOOKBACK_SESSIONS, walk_back_labels

    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    start = (today - timedelta(days=US_REGIME_WINDOW_DAYS + 2 * LOOKBACK_SESSIONS)).strftime("%Y-%m-%d")
    client = _get_us_data_client()
    frames = {}
    for symbol in ("^GSPC", "^IXIC", "^VIX"):
        # end is exclusive: completed sessions only, today's bar is still forming.
        df = client.get_ohlcv(symbol, start=start, end=today.strftime("%Y-%m-%d"), interval="1d")
        df = None if df is None or df.empty else df.sort_index()
        frames[symbol] = None if df is None else df[df.index.date < today]
    sp, nd, vix = frames["^GSPC"], frames["^IXIC"], frames["^VIX"]
    if sp is None or sp.empty or nd is None or nd.empty:
        return SessionLabels()

    def label_at(i):
        day = sp.index[i]
        window_start = day - pd.Timedelta(days=US_REGIME_WINDOW_DAYS)
        if max(sp.index[0], nd.index[0]) > window_start + pd.Timedelta(days=7):
            return None

        def cut(df):
            return None if df is None else df[(df.index >= window_start) & (df.index <= day)]
        return _compute_us_regime(cut(sp), cut(nd), cut(vix)).get("market_regime")

    labels = SessionLabels(walk_back_labels(label_at, len(sp)))
    close_col = next((c for c in ("Close", "close") if c in sp.columns), None)   # ^GSPC: price index
    if close_col is not None:
        closes = sp[close_col].dropna()
        # Only when the last close belongs to the last label's session; otherwise it stays unknown.
        if len(closes) and closes.index[-1] == sp.index[-1]:
            labels.last_session = sp.index[-1].date()
            labels.index_closes = [float(v) for v in closes]
    return labels


def _compute_us_regime(sp500_df: pd.DataFrame, nasdaq_df: pd.DataFrame = None, vix_df: pd.DataFrame = None) -> dict:
    """Compute US market regime programmatically from index data.

    Uses S&P 500 20-day MA, 4-week change, and VIX level for classification.

    Returns:
        Dict with regime classification, index summary, and confidence.
    """
    if sp500_df is None or sp500_df.empty or len(sp500_df) < 10:
        return {"market_regime": "sideways", "regime_confidence": 0.3, "simple_ma_regime": "sideways"}

    sp500_df = sp500_df.sort_index()
    df_20d = sp500_df.tail(20)

    # Find close column
    close_col = None
    for col_name in ["Close", "close", "Adj Close"]:
        if col_name in sp500_df.columns:
            close_col = col_name
            break
    if not close_col:
        close_col = sp500_df.columns[3]

    current_price = float(df_20d[close_col].iloc[-1])
    ma_20d = float(df_20d[close_col].mean())

    # 4-week change (20 trading days)
    if len(df_20d) >= 20:
        price_4w_ago = float(df_20d[close_col].iloc[0])
    elif len(df_20d) >= 10:
        price_4w_ago = float(df_20d[close_col].iloc[0])
    else:
        price_4w_ago = float(df_20d[close_col].iloc[0])
    change_4w_pct = ((current_price - price_4w_ago) / price_4w_ago) * 100

    # MA position (short-term, 20-day)
    ma_diff_pct = ((current_price - ma_20d) / ma_20d) * 100
    above_ma = current_price > ma_20d

    # Trend MAs (50/200) from FULL history — needs ~1y fetch.
    # O'Neil/Minervini trend template: 200MA = primary bull/bear divider, 50MA = intermediate.
    closes_full = sp500_df[close_col].dropna()
    ma_50 = float(closes_full.tail(50).mean()) if len(closes_full) >= 50 else None
    ma_200 = float(closes_full.tail(200).mean()) if len(closes_full) >= 200 else None
    above_50 = (current_price > ma_50) if ma_50 is not None else None
    above_200 = (current_price > ma_200) if ma_200 is not None else None
    # golden = 50MA above 200MA (bullish alignment); False = dead cross
    golden = (ma_50 > ma_200) if (ma_50 is not None and ma_200 is not None) else None

    # VIX level
    vix_current = None
    vix_level = "moderate"
    if vix_df is not None and not vix_df.empty:
        vix_close = None
        for col_name in ["Close", "close", "Adj Close"]:
            if col_name in vix_df.columns:
                vix_close = col_name
                break
        if vix_close:
            vix_current = float(vix_df[vix_close].iloc[-1])
            if vix_current < 15:
                vix_level = "low"
            elif vix_current < 20:
                vix_level = "moderate"
            elif vix_current < 25:
                vix_level = "elevated"
            else:
                vix_level = "high"

    # simple_ma_regime
    if abs(ma_diff_pct) <= 0.5:
        simple_ma_regime = "sideways"
    elif above_ma:
        simple_ma_regime = "bull"
    else:
        simple_ma_regime = "bear"

    # S&P 500 20d trend
    if change_4w_pct > 2:
        sp500_trend = "up"
    elif change_4w_pct < -2:
        sp500_trend = "down"
    else:
        sp500_trend = "sideways"

    # NASDAQ trend
    nasdaq_trend = "sideways"
    if nasdaq_df is not None and not nasdaq_df.empty:
        try:
            nasdaq_df = nasdaq_df.sort_index()
            nd_20d = nasdaq_df.tail(20)
            nd_close = None
            for col_name in ["Close", "close", "Adj Close"]:
                if col_name in nasdaq_df.columns:
                    nd_close = col_name
                    break
            if nd_close and len(nd_20d) >= 10:
                nd_current = float(nd_20d[nd_close].iloc[-1])
                nd_prev = float(nd_20d[nd_close].iloc[0])
                nd_change = ((nd_current - nd_prev) / nd_prev) * 100
                if nd_change > 2:
                    nasdaq_trend = "up"
                elif nd_change < -2:
                    nasdaq_trend = "down"
        except Exception:
            pass

    # Market regime classification.
    # Trend-template (200MA primary divider) when 200MA available; else legacy 20MA logic.
    # Output strings unchanged (6 regimes) so downstream buy-matrix/prompts stay compatible.
    if ma_200 is not None:
        if above_200:
            # Primary uptrend (price above 200MA)
            if above_50 and golden and change_4w_pct > 3 and vix_level in ("low", "moderate"):
                regime = "strong_bull"
                confidence = 0.90
            elif above_50 or change_4w_pct >= 0:
                regime = "moderate_bull"
                confidence = 0.78
            else:
                # above primary trend but short-term pullback below 50MA
                regime = "sideways"
                confidence = 0.62
        else:
            # Primary downtrend (price below 200MA) → never 'bull'. Bear-rally protection:
            # a sharp 4w bounce here is classified cautious (sideways), not strong_bull.
            if golden is False and change_4w_pct < -5 and vix_level in ("elevated", "high"):
                regime = "strong_bear"
                confidence = 0.90
            elif change_4w_pct < 0:
                regime = "moderate_bear"
                confidence = 0.78
            else:
                regime = "sideways"
                confidence = 0.55
    else:
        # Legacy 20MA logic (insufficient history for 200MA) — backward compatible
        if above_ma and change_4w_pct > 3 and vix_level in ("low", "moderate"):
            regime = "strong_bull"
            confidence = 0.85
        elif above_ma and change_4w_pct >= 0:
            regime = "moderate_bull"
            confidence = 0.75
        elif abs(ma_diff_pct) <= 1 and abs(change_4w_pct) < 2:
            regime = "sideways"
            confidence = 0.65
        elif not above_ma and change_4w_pct < -5 and vix_level in ("elevated", "high"):
            regime = "strong_bear"
            confidence = 0.85
        else:
            regime = "moderate_bear"
            confidence = 0.75

    index_summary = {
        "sp500_20d_trend": sp500_trend,
        "sp500_vs_20d_ma": "above" if above_ma else "below",
        "sp500_4w_change_pct": round(change_4w_pct, 2),
        "sp500_current": round(current_price, 2),
        "sp500_20d_ma": round(ma_20d, 2),
        "nasdaq_20d_trend": nasdaq_trend,
    }
    swing_context = _compute_us_swing_state(sp500_df, close_col, nasdaq_df)
    index_summary.update(swing_context)
    # Trend MA fields (additive — present only when enough history)
    if ma_50 is not None:
        index_summary["sp500_50d_ma"] = round(ma_50, 2)
        index_summary["sp500_vs_50d_ma"] = "above" if above_50 else "below"
    if ma_200 is not None:
        index_summary["sp500_200d_ma"] = round(ma_200, 2)
        index_summary["sp500_vs_200d_ma"] = "above" if above_200 else "below"
    if golden is not None:
        index_summary["sp500_ma_50_200_cross"] = "golden" if golden else "dead"
    if vix_current is not None:
        index_summary["vix_current"] = round(vix_current, 2)
        index_summary["vix_level"] = vix_level

    # O'Neil 분산일 결정론 카운트를 index_summary에 정보로 주입(강등 없음 — LLM이 프롬프트에서 판단)
    _inject_distribution_days(index_summary, sp500_df, close_col, nasdaq_df)

    # 고변동·낙폭 override (모드: active[기본]/shadow/off). KR 과 동일 시맨틱.
    #   shadow = 강등 '판단'만 계산·로깅, regime 은 그대로(긴급 관찰용).
    #   active = 실제 강등 적용.  off = 완전 비활성.
    import os as _os
    # The validated acute-drawdown override is now active by default.  The env
    # flag remains available for an explicit emergency rollback to shadow/off.
    _mode = _os.environ.get("REGIME_HIVOL_OVERRIDE", "active").strip().lower()
    index_summary["highvol_override_mode"] = _mode
    index_summary["highvol_drawdown_override"] = None
    if _mode != "off":
        _new_regime, _new_conf, _reason = _high_vol_drawdown_override(
            closes_full.to_numpy(), regime, confidence
        )
        index_summary["highvol_drawdown_override"] = _reason
        if _reason:
            if _mode == "active":
                logger.info(f"[regime] US HIVOL override ACTIVE: {_reason}")
                regime, confidence = _new_regime, _new_conf
            else:
                logger.info(f"[regime] US HIVOL override SHADOW(관찰,미적용): would {_reason}")

    index_summary["primary_trend_regime"] = regime
    index_summary["effective_entry_regime"] = regime

    k8b = {}
    k8b_mode = _os.environ.get("US_REGIME_K8B_MODE", "off").strip().lower()
    if k8b_mode in ("shadow", "live"):
        k8b = _compute_us_regime_k8b_shadow(sp500_df, close_col, nasdaq_df)
        k8b["k8b_mode"] = k8b_mode
        k8b["legacy_regime"] = regime
        if k8b_mode == "live" and k8b.get("regime_k8b_shadow"):
            regime = k8b["regime_k8b_shadow"]
        k8b["k8b_live_applied"] = k8b_mode == "live" and regime == k8b.get("regime_k8b_shadow")
        index_summary.update(k8b)  # index_summary rides into market.regime_snapshot
        index_summary["primary_trend_regime"] = regime
        index_summary["effective_entry_regime"] = regime

    return {
        **k8b,
        "market_regime": regime,
        "primary_trend_regime": regime,
        "effective_entry_regime": regime,
        "swing_state": swing_context["swing_state"],
        "regime_confidence": confidence,
        "simple_ma_regime": simple_ma_regime,
        "index_summary": index_summary,
    }
