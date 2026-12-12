#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from dotenv import load_dotenv
load_dotenv()  # Load KIS configuration before constructing clients.

import datetime
import pandas as pd
import numpy as np
import logging
import os
from typing import Optional
from prism_core.screening_price_evidence import build_screening_price_evidence
from prism_core.ohlcv_shape import normalize_single_ticker_ohlcv
from cores.kis_market_snapshot import (
    MarketSnapshotBundle, build_kis_snapshot_bundle, fetch_kis_master_universe,
)
from cores.rs_rating import oneil_weighted_return, percentile_ratings
from prism_core import trigger_quality

# Logger configuration
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
ch = logging.StreamHandler()
formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
ch.setFormatter(formatter)
logger.addHandler(ch)


_TICKER_NAME_CACHE: Optional[dict[str, str]] = None
SCREENING_MIN_TRADE_VALUE = 10_000_000_000
EMERGING_LIQUIDITY_MIN_TRADE_VALUE = 5_000_000_000
EMERGING_LIQUIDITY_MAX_CANDIDATES = 1


class MarketSnapshotUnavailableError(RuntimeError):
    """Raised when complete KIS screening inputs are unavailable."""


def _normalize_ticker_code(ticker) -> str:
    ticker_code = str(ticker).strip()
    if ticker_code.isdigit():
        return ticker_code.zfill(6)
    return ticker_code


def _get_ticker_name_map() -> dict[str, str]:
    """Official KIS master names, once per batch process."""
    global _TICKER_NAME_CACHE
    if _TICKER_NAME_CACHE is None:
        try:
            _TICKER_NAME_CACHE = fetch_kis_master_universe()
        except Exception as exc:
            logger.warning("KIS ticker name lookup unavailable: %s", type(exc).__name__)
            _TICKER_NAME_CACHE = {}
    return _TICKER_NAME_CACHE


def _get_display_ticker_name(ticker, name_map: dict[str, str]) -> str:
    """Resolve names through the KIS-only market-data facade."""
    ticker_code = _normalize_ticker_code(ticker)
    name = name_map.get(ticker_code)
    if name:
        return name

    try:
        from cores.market_data import get_market_ticker_name

        resolved = get_market_ticker_name(ticker_code)
    except Exception as e:  # noqa: BLE001 - a label is never worth failing over
        logger.debug(f"Ticker name chain lookup failed for {ticker_code}: {e}")
        return ticker_code

    # The chain returns the ticker itself when no source can answer.
    if resolved and resolved != ticker_code:
        name_map[ticker_code] = resolved
        return resolved
    return ticker_code


# --- Data collection and caching functions ---

def get_multi_day_ohlcv(ticker: str, end_date: str, days: int = 10) -> pd.DataFrame:
    """
    Query N-day OHLCV data for specific stock.

    Args:
        ticker: Stock code
        end_date: End date (YYYYMMDD)
        days: Number of business days to query (default: 10 days)

    Returns:
        DataFrame with columns: Open, High, Low, Close, Volume, Amount
        Index: Date
    """
    from cores.market_data import get_market_ohlcv_by_date

    end_dt = datetime.datetime.strptime(end_date, '%Y%m%d')
    start_date = (end_dt - datetime.timedelta(days=days * 2)).strftime('%Y%m%d')
    try:
        frame = get_market_ohlcv_by_date(start_date, end_date, ticker)
        return frame.tail(days)
    except Exception as exc:
        logger.warning("KIS history unavailable for %s: %s", ticker, type(exc).__name__)
        return pd.DataFrame()


def load_market_snapshot_bundle(trade_date: str) -> MarketSnapshotBundle:
    """Complete KIS inputs only; unavailable inputs stop screening explicitly."""
    try:
        bundle = build_kis_snapshot_bundle(trade_date)
    except Exception as exc:
        raise MarketSnapshotUnavailableError(
            f"KIS snapshot unavailable: {exc}"
        ) from exc
    logger.info(
        "[MARKET-DATA] source=KIS stocks=%d prev_date=%s cap_rows=%d",
        len(bundle.snapshot), bundle.prev_date, len(bundle.cap_df),
    )
    logger.info(
        "[MARKET-DATA] requested_universe=%s eligible_coverage=%s ipo_excluded=%s nontrading_zero_cap_excluded=%s cap_precision_krw=%s master_volume_binary32_compatibility=%s",
        bundle.snapshot.attrs.get("requested_universe"),
        bundle.snapshot.attrs.get("eligible_coverage"),
        bundle.snapshot.attrs.get("ipo_excluded"),
        bundle.snapshot.attrs.get("nontrading_zero_cap_excluded"),
        bundle.cap_df.attrs.get("precision_krw"),
        bundle.cap_df.attrs.get("master_volume_binary32_compatibility"),
    )
    return bundle


def filter_low_liquidity(df: pd.DataFrame, threshold: float = 0.2) -> pd.DataFrame:
    """
    Filter out stocks in bottom N% by volume (low liquidity filtering)
    """
    volume_cutoff = np.percentile(df['Volume'], threshold * 100)
    return df[df['Volume'] > volume_cutoff]

def apply_absolute_filters(df: pd.DataFrame, min_value: int = 500000000) -> pd.DataFrame:
    """
    Absolute criteria filtering:
    - Minimum trade value (500M KRW or more)
    - Sufficient liquidity
    """
    # Minimum trade value filter (500M KRW or more)
    filtered_df = df[df['Amount'] >= min_value]

    # Volume filter: at least 20% of market average
    avg_volume = df['Volume'].mean()
    min_volume = avg_volume * 0.2
    filtered_df = filtered_df[filtered_df['Volume'] >= min_volume]

    return filtered_df

def normalize_and_score(df: pd.DataFrame, ratio_col: str, abs_col: str,
                        ratio_weight: float = 0.6, abs_weight: float = 0.4,
                        ascending: bool = False) -> pd.DataFrame:
    """
    Calculate composite score by normalizing columns and applying weights.

    ratio_col: Relative ratio column (e.g., volume ratio)
    abs_col: Absolute value column (e.g., volume)
    ratio_weight: Weight for relative ratio (default: 0.6)
    abs_weight: Weight for absolute value (default: 0.4)
    ascending: Sort direction (default: False, descending)
    """
    if df.empty:
        return df

    # Calculate max/min values for normalization
    ratio_max = df[ratio_col].max()
    ratio_min = df[ratio_col].min()
    abs_max = df[abs_col].max()
    abs_min = df[abs_col].min()

    # Prevent division by zero
    ratio_range = ratio_max - ratio_min if ratio_max > ratio_min else 1
    abs_range = abs_max - abs_min if abs_max > abs_min else 1

    # Normalize each column (to 0-1 range)
    df[f"{ratio_col}_norm"] = (df[ratio_col] - ratio_min) / ratio_range
    df[f"{abs_col}_norm"] = (df[abs_col] - abs_min) / abs_range

    # Calculate composite score
    df["composite_score"] = (df[f"{ratio_col}_norm"] * ratio_weight) + (df[f"{abs_col}_norm"] * abs_weight)

    # Sort by composite score
    return df.sort_values("composite_score", ascending=ascending)

def enhance_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """
    Add additional information like stock name, sector to DataFrame
    """
    if not df.empty:
        df = df.copy()  # Explicitly create copy to prevent SettingWithCopyWarning
        # A snapshot may already carry names. Do not authenticate to KRX just
        # to replace those labels; resolve only missing labels via the chain.
        name_map = {}
        for column in ("stock_name", "Company Name", "종목명"):
            if column not in df.columns:
                continue
            for ticker, value in df[column].items():
                if isinstance(value, str) and value.strip():
                    name_map.setdefault(_normalize_ticker_code(ticker), value.strip())
        if not name_map:
            name_map = _get_ticker_name_map()
        df["stock_name"] = df.index.map(lambda ticker: _get_display_ticker_name(ticker, name_map))
    return df


# Legacy trigger widths are descriptive proxy assumptions, not executable buy criteria.
TRIGGER_CRITERIA = {
    "거래량 급증 상위주": {"rr_target": 1.2, "sl_max": 0.05},
    "갭 상승 모멘텀 상위주": {"rr_target": 1.2, "sl_max": 0.05},
    "일중 상승률 상위주": {"rr_target": 1.2, "sl_max": 0.05},
    "마감 강도 상위주": {"rr_target": 1.3, "sl_max": 0.05},
    "시총 대비 집중 자금 유입 상위주": {"rr_target": 1.3, "sl_max": 0.05},
    "거래량 증가 상위 횡보주": {"rr_target": 1.5, "sl_max": 0.07},
    "매크로 섹터 리더": {"rr_target": 1.3, "sl_max": 0.07},
    "역발상 가치주": {"rr_target": 1.5, "sl_max": 0.08},
    # T-B (2026-10-22): 0.05 = the tightest regime max loss (cores/buy_gate.REGIME_RULES 5-7%), so
    # this proxy is never wider than any regime cap. The natural MA20 x 0.99 stop is often wider.
    "꾸준 상승 주도주 눌림": {"rr_target": 1.3, "sl_max": 0.05},
    "default": {"rr_target": 1.5, "sl_max": 0.07}
}


def calculate_agent_fit_metrics(ticker: str, current_price: float, trade_date: str, lookback_days: int = 10, trigger_type: str = None) -> dict:
    """Collect descriptive window evidence; screening does not define a trade scenario.

    Compatibility scenario fields are unknown, not zero or fabricated targets.
    The fixed-width headroom proxy is descriptive only and never enters ranking.
    """
    criteria = TRIGGER_CRITERIA.get(trigger_type, TRIGGER_CRITERIA["default"])
    empty_evidence = build_screening_price_evidence(current_price, [], criteria["sl_max"], trade_date)
    multi_day_df = (get_multi_day_ohlcv(ticker, trade_date, lookback_days)
                    if empty_evidence["reference_price"] is not None else pd.DataFrame())
    multi_day_df = normalize_single_ticker_ohlcv(multi_day_df, ticker)
    high_col = "High" if "High" in multi_day_df.columns else "고가"
    evidence = build_screening_price_evidence(
        current_price,
        multi_day_df[high_col].tolist() if high_col in multi_day_df.columns else [],
        criteria["sl_max"], trade_date,
    )
    logger.debug("%s: screening evidence=%s; scenario R/R=N/A", ticker, evidence["status"])
    return {
        "stop_loss_price": None,
        "target_price": None,
        "stop_loss_pct": None,
        "risk_reward_ratio": None,
        "agent_fit_score": None,
        "screening_price_evidence": evidence,
    }


def score_candidates_by_agent_criteria(candidates_df: pd.DataFrame, trade_date: str, lookback_days: int = 10, trigger_type: str = None) -> pd.DataFrame:
    """
    Attach descriptive evidence and unknown scenario fields to candidates.

    v1.16.6: Apply differentiated criteria by trigger type

    Args:
        candidates_df: Candidate stocks DataFrame (index: stock code, Close column required)
        trade_date: Reference trading date
        lookback_days: Number of past business days to query
        trigger_type: Trigger type (used for differentiated criteria)

    Returns:
        DataFrame with descriptive evidence and null scenario fields
    """
    if candidates_df.empty:
        return candidates_df

    result_df = candidates_df.copy()

    # Compatibility fields stay unknown until the actual buy scenario exists.
    result_df["stop_loss_price"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["target_price"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["stop_loss_pct"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["risk_reward_ratio"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["agent_fit_score"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["screening_price_evidence"] = pd.Series(None, index=result_df.index, dtype=object)

    for ticker in result_df.index:
        current_price = result_df.loc[ticker, "Close"]
        metrics = calculate_agent_fit_metrics(ticker, current_price, trade_date, lookback_days, trigger_type)

        result_df.loc[ticker, "stop_loss_price"] = metrics["stop_loss_price"]
        result_df.loc[ticker, "target_price"] = metrics["target_price"]
        result_df.loc[ticker, "stop_loss_pct"] = metrics["stop_loss_pct"]
        result_df.loc[ticker, "risk_reward_ratio"] = metrics["risk_reward_ratio"]
        result_df.loc[ticker, "agent_fit_score"] = metrics["agent_fit_score"]
        result_df.at[ticker, "screening_price_evidence"] = metrics.get("screening_price_evidence")

    return result_df


# === #289: KR screening signals (O'Neil-style RS + extension), regime-aware blend ===
# Regime-aware weights for final_score: (composite/momentum, RS, extension).
# Each component is 0~1 and weights sum to 1.0 → final_score stays in 0~1.
# The unearned constant agent-fit term is removed; remaining weights are renormalized.
REGIME_SCORE_WEIGHTS = {
    "strong_bull":   (0.20 / 0.65, 0.30 / 0.65, 0.15 / 0.65),  # bull: emphasize RS (leaders), lighten extension (but not 0)
    "moderate_bull": (0.25 / 0.65, 0.20 / 0.65, 0.20 / 0.65),
    "sideways":      (0.20 / 0.65, 0.15 / 0.65, 0.30 / 0.65),  # calm: heavier extension penalty (chasing worst here)
    "moderate_bear": (0.15 / 0.65, 0.15 / 0.65, 0.35 / 0.65),
    "strong_bear":   (0.15 / 0.65, 0.15 / 0.65, 0.35 / 0.65),
}
_DEFAULT_SCORE_WEIGHTS = REGIME_SCORE_WEIGHTS["sideways"]

# Extension (overheating) thresholds, measured in ADR units above MA20.
EXTENSION_ADR_T_LOW = 2.0    # <= : healthy (near base) → no penalty (score 1.0)
EXTENSION_ADR_T_HIGH = 6.0   # >= : climax / extended → full penalty (score 0.0)

# Sideways trigger downtrend gate (#289 follow-up): a genuine consolidation base
# forms at/above the 20-day mean. A stock drifting BELOW MA20 on a quiet day is a
# downtrend, not a base, and must not be treated as a buyable "sideways" stock.
# Allow a support test within this fraction of MA20 (0.97 = down to -3% of MA20).
SIDEWAYS_MA20_SUPPORT_TOLERANCE = 0.97

# Multi-week relative-strength lookback (trading days, ~3 months).
SCREENING_SIGNAL_LOOKBACK_DAYS = 60
# O'Neil 다개월 RS Rating 히스토리 (252일 + 버퍼, Phase B SHADOW-gate).
RS_RATING_LOOKBACK_DAYS = 260


def _compute_extension_score(extension_in_adr: float) -> float:
    """#289: Map ADR-extension above MA20 to a 0~1 score.

    1.0 = healthy (price near its 20-day mean, i.e. near a base/pivot),
    0.0 = climax / extended (price far above the mean in volatility-normalized terms).
    Linear taper between EXTENSION_ADR_T_LOW and EXTENSION_ADR_T_HIGH.
    """
    if extension_in_adr <= EXTENSION_ADR_T_LOW:
        return 1.0
    if extension_in_adr >= EXTENSION_ADR_T_HIGH:
        return 0.0
    span = EXTENSION_ADR_T_HIGH - EXTENSION_ADR_T_LOW
    return float(max(0.0, min(1.0, 1.0 - (extension_in_adr - EXTENSION_ADR_T_LOW) / span)))


def calculate_screening_signals(ticker: str, current_price: float, trade_date: str,
                                lookback_days: int = SCREENING_SIGNAL_LOOKBACK_DAYS) -> dict:
    """#289: Compute O'Neil-style screening signals from a single multi-week OHLCV fetch.

    Intentionally independent of calculate_agent_fit_metrics so the agent's 10-day
    descriptive high-window lookback remains independent of RS history.

    Returns dict:
        - extension_in_adr: (Close - MA20)/MA20 expressed in units of ADR% (overheating proxy)
        - extension_score:  0~1 (1=healthy near base, 0=climax/extended)
        - return_nd:        N-day price return % (raw multi-week relative-strength input;
                            benchmark subtraction cancels under cross-candidate normalization)
    """
    result = {"extension_in_adr": 0.0, "extension_score": 1.0, "return_nd": 0.0, "oneil_raw": None}
    if current_price <= 0:
        return result

    # 최적화(B): 260일 1회 fetch 후 60일 슬라이싱 → fetch 2→1 절감.
    # df260.tail(lookback_days) == 독립 60일 fetch의 tail(60)과 동일한 마지막 행.
    df260 = get_multi_day_ohlcv(ticker, trade_date, RS_RATING_LOOKBACK_DAYS)
    if df260.empty:
        return result

    # O'Neil 다개월 RS Rating (Phase B SHADOW-gate): 260일 전체 종가 사용.
    c260 = "Close" if "Close" in df260.columns else "종가"
    if c260 in df260.columns:
        cl260 = df260[c260][df260[c260] > 0]
        result["oneil_raw"] = oneil_weighted_return(cl260)

    # 60일 구간 슬라이싱 (return_nd / MA20 / ADR extension 계산용).
    df = df260.tail(lookback_days)
    if len(df) < 5:
        return result

    high_col = "High" if "High" in df.columns else "고가"
    low_col = "Low" if "Low" in df.columns else "저가"
    close_col = "Close" if "Close" in df.columns else "종가"
    if close_col not in df.columns:
        return result

    closes = df[close_col][df[close_col] > 0]
    if closes.empty:
        return result

    # Multi-week return (relative-strength input).
    first_close = float(closes.iloc[0])
    if first_close > 0:
        result["return_nd"] = (current_price - first_close) / first_close * 100

    # MA20 + ADR(20d) extension.
    recent_closes = closes.tail(20)
    ma20 = float(recent_closes.mean()) if len(recent_closes) > 0 else 0.0
    if ma20 > 0 and high_col in df.columns and low_col in df.columns:
        hl = df.tail(20)
        valid = hl[(hl[high_col] > 0) & (hl[low_col] > 0)]
        if not valid.empty:
            adr_pct = float(((valid[high_col] / valid[low_col] - 1.0) * 100).mean())
            if adr_pct > 0:
                ext = ((current_price - ma20) / ma20 * 100) / adr_pct
                result["extension_in_adr"] = float(ext)
                result["extension_score"] = _compute_extension_score(ext)

    return result


def _compute_ma20(ticker: str, trade_date: str, lookback_days: int = 20) -> float:
    """#289 follow-up: 20-day moving average of close, for the sideways-trigger
    downtrend gate. Returns 0.0 when data is unavailable (the gate treats 0 as
    'unknown → pass' so a data blip never silently drops candidates)."""
    df = get_multi_day_ohlcv(ticker, trade_date, lookback_days)
    if df.empty:
        return 0.0
    close_col = "Close" if "Close" in df.columns else "종가"
    if close_col not in df.columns:
        return 0.0
    closes = df[close_col][df[close_col] > 0].tail(20)
    return float(closes.mean()) if len(closes) > 0 else 0.0


# --- Morning trigger functions (based on market open snapshot) ---
def _drop_below_previous_close(snap: pd.DataFrame, trade_date: str, trigger: str, change_col: str) -> None:
    """Log rows closing below the previous close that a trigger is about to exclude."""
    below = snap[change_col] < 0.0
    rejected = int(below.sum())
    if rejected:
        logger.info(
            "[SCREENING-FILTER] market=KR trigger=%s trade_date=%s reason=close_below_previous_close "
            "rejected=%d sample=%s",
            trigger, trade_date, rejected, ",".join(str(t) for t in snap.index[below][:20]),
        )


def trigger_morning_volume_surge(trade_date: str, snapshot: pd.DataFrame, prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None, top_n: int = 10) -> pd.DataFrame:
    """
    [Morning Trigger 1] Top stocks with intraday volume surge
    - Absolute criteria: Minimum trade value 500M KRW + at least 20% of market average volume
    - Additional filter: Volume increase of 30% or more
    - Composite score: Volume increase rate (60%) + Absolute volume (40%)
    - Secondary filtering: Select only rising stocks (current price > opening price)
    - Penny stock filter: Market cap 50B KRW or more
    """
    logger.debug("trigger_morning_volume_surge started")
    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Merge and filter market cap data (v1.16.6: adjusted to 500B or more)
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["시가총액"]], left_index=True, right_index=True, how="inner")
        # Select stocks with market cap 500B KRW or more (v1.16.6: expanded opportunity pool, 518 stocks)
        snap = snap[snap["시가총액"] >= 500000000000]
        logger.debug(f"Stock count after market cap filtering: {len(snap)}")
        if snap.empty:
            logger.warning("No stocks after market cap filtering")
            return pd.DataFrame()

    # Debug information
    logger.debug(f"Previous day close data sample: {prev['Close'].head()}")
    logger.debug(f"Current day close data sample: {snap['Close'].head()}")

    # Apply absolute criteria (raised to 10B KRW trade value)
    snap = apply_absolute_filters(snap, min_value=SCREENING_MIN_TRADE_VALUE)

    # Calculate volume ratio
    snap["volume_ratio"] = snap["Volume"] / prev["Volume"].replace(0, np.nan)
    # Calculate volume increase rate (percentage)
    snap["volume_increase_rate"] = (snap["volume_ratio"] - 1) * 100

    # Calculate two types of change rates
    snap["intraday_change_rate"] = (snap["Close"] / snap["Open"] - 1) * 100  # Current vs opening price

    # Calculate change rate vs previous day - modified method
    snap["prev_day_change_rate"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100

    # #289: Change rate upper limit unified to 15% (was 20%) — align secondary triggers with primary
    snap = snap[snap["prev_day_change_rate"] <= 15.0]

    # Debug calculation process for first 5 stocks' change rate vs previous day
    for ticker in snap.index[:5]:
        try:
            today_close = snap.loc[ticker, "Close"]
            yesterday_close = prev.loc[ticker, "Close"]
            change_rate = ((today_close - yesterday_close) / yesterday_close) * 100
            logger.debug(f"Stock {ticker} - Today close: {today_close}, Yesterday close: {yesterday_close}, Change rate: {change_rate:.2f}%")
        except Exception as e:
            logger.debug(f"Error during debugging: {e}")

    snap["is_rising"] = snap["Close"] > snap["Open"]

    # A gap-down bounce is "rising" against the open while still trading below
    # the previous close (STX -11.5% on 2026-10-02).  A volume surge on a down
    # day is distribution, not the momentum this trigger looks for.
    _drop_below_previous_close(snap, trade_date, "morning_volume_surge", "prev_day_change_rate")
    snap = snap[snap["prev_day_change_rate"] >= 0.0]

    # Filter for volume increase rate 30% or more
    snap = snap[snap["volume_increase_rate"] >= 30.0]

    if snap.empty:
        logger.debug("trigger_morning_volume_surge: No stocks with volume increase")
        return pd.DataFrame()

    # Primary filtering: Select top stocks by composite score
    scored = normalize_and_score(snap, "volume_increase_rate", "Volume", 0.6, 0.4)
    candidates = scored.head(top_n)

    # Secondary filtering: Select only rising stocks
    result = candidates[candidates["is_rising"] == True].copy()

    if result.empty:
        logger.debug("trigger_morning_volume_surge: No stocks meeting criteria")
        return pd.DataFrame()

    logger.debug(f"Volume surge stocks detected: {len(result)}")
    return enhance_dataframe(result.sort_values("composite_score", ascending=False).head(10))

def trigger_morning_gap_up_momentum(trade_date: str, snapshot: pd.DataFrame, prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None, top_n: int = 15) -> pd.DataFrame:
    """
    [Morning Trigger 2] Top gap-up momentum stocks
    - Absolute criteria: Minimum trade value 500M KRW or more
    - Composite score: Gap rate (50%) + Intraday rise (30%) + Trade value (20%)
    - Secondary filtering: Select only stocks with current price > opening price (sustained rise)
    - Penny stock filter: Market cap 50B KRW or more
    """
    logger.debug("trigger_morning_gap_up_momentum started")
    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Merge and filter market cap data (v1.16.6: adjusted to 500B or more)
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["시가총액"]], left_index=True, right_index=True, how="inner")
        # Select stocks with market cap 500B KRW or more (v1.16.6: expanded opportunity pool, 518 stocks)
        snap = snap[snap["시가총액"] >= 500000000000]
        logger.debug(f"Stock count after market cap filtering: {len(snap)}")
        if snap.empty:
            logger.warning("No stocks after market cap filtering")
            return pd.DataFrame()

    # Apply absolute criteria (raised to 10B KRW trade value)
    snap = apply_absolute_filters(snap, min_value=SCREENING_MIN_TRADE_VALUE)

    # Calculate gap rate
    snap["gap_up_rate"] = (snap["Open"] / prev["Close"] - 1) * 100
    snap["intraday_change_rate"] = (snap["Close"] / snap["Open"] - 1) * 100  # Intraday change rate vs opening
    snap["prev_day_change_rate"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100  # Change rate vs previous close
    snap["sustained_rise"] = snap["Close"] > snap["Open"]

    # Primary filtering: Gap rate 1% or more, change rate 20% or less (v1.16.6: surge stocks can enter)
    snap = snap[(snap["gap_up_rate"] >= 1.0) & (snap["prev_day_change_rate"] <= 15.0)]

    # Score calculation (custom composite score)
    if not snap.empty:
        # Normalize each indicator
        for col in ["gap_up_rate", "intraday_change_rate", "Amount"]:
            col_max = snap[col].max()
            col_min = snap[col].min()
            col_range = col_max - col_min if col_max > col_min else 1
            snap[f"{col}_norm"] = (snap[col] - col_min) / col_range

        # Calculate composite score (apply weights)
        snap["composite_score"] = (
                snap["gap_up_rate_norm"] * 0.5 +
                snap["intraday_change_rate_norm"] * 0.3 +
                snap["Amount_norm"] * 0.2
        )

        # Select top stocks by score
        candidates = snap.sort_values("composite_score", ascending=False).head(top_n)
    else:
        candidates = snap

    # Secondary filtering: Select only stocks with sustained rise
    result = candidates[candidates["sustained_rise"] == True].copy()

    if result.empty:
        logger.debug("trigger_morning_gap_up_momentum: No stocks meeting criteria")
        return pd.DataFrame()

    # Calculate additional information
    result["total_momentum"] = result["gap_up_rate"] + result["intraday_change_rate"]

    logger.debug(f"Gap-up momentum stocks detected: {len(result)}")
    return enhance_dataframe(result.sort_values("composite_score", ascending=False).head(10))


def trigger_morning_value_to_cap_ratio(trade_date: str, snapshot: pd.DataFrame, prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame, top_n: int = 10) -> pd.DataFrame:
    """
    [Morning Trigger 3] Top stocks with concentrated fund inflow vs market cap
    - Absolute criteria: Minimum trade value 500M KRW or more
    - Composite score: Trade value ratio (70%) + Intraday change (30%)
    - Secondary filtering: Select only rising stocks (current price > opening price)
    """
    logger.info("Starting analysis of top stocks with concentrated fund inflow vs market cap")

    # Defense code 1: Input data validation
    if snapshot.empty:
        logger.error("snapshot data is empty")
        return pd.DataFrame()

    if prev_snapshot.empty:
        logger.error("prev_snapshot data is empty")
        return pd.DataFrame()

    if cap_df.empty:
        logger.error("cap_df data is empty")
        return pd.DataFrame()

    # Defense code 2: Check market cap column exists
    if '시가총액' not in cap_df.columns:
        logger.error(f"'market cap' column not found in cap_df. Actual columns: {list(cap_df.columns)}")
        return pd.DataFrame()

    logger.info(f"Input data validation complete - snapshot: {len(snapshot)} items, cap_df: {len(cap_df)} items")

    try:
        # Merge market cap and OHLCV data
        logger.debug("Starting market cap data merge")
        merged = snapshot.merge(cap_df[["시가총액"]], left_index=True, right_index=True, how="inner").copy()
        logger.info(f"Data merge complete: {len(merged)} stocks")

        # Defense code 3: Recheck market cap column after merge
        if '시가총액' not in merged.columns:
            logger.error(f"'market cap' column not found after merge. Post-merge columns: {list(merged.columns)}")
            return pd.DataFrame()

        # Merge with previous trading day data
        common = merged.index.intersection(prev_snapshot.index)
        if len(common) == 0:
            logger.error("No common stocks")
            return pd.DataFrame()

        if len(common) < 50:
            logger.warning(f"Low number of common stocks ({len(common)}). Result quality may be poor")

        merged = merged.loc[common].copy()
        prev = prev_snapshot.loc[common].copy()
        logger.debug(f"Previous day data merge complete - Common stocks: {len(common)}")

        # Apply absolute criteria (raised to 10B KRW trade value)
        logger.debug("Starting absolute criteria filtering")
        merged = apply_absolute_filters(merged, min_value=SCREENING_MIN_TRADE_VALUE)
        if merged.empty:
            logger.warning("No stocks after absolute criteria filtering")
            return pd.DataFrame()

        logger.info(f"Filtering complete: {len(merged)} stocks")

        # Defense code 4: Recheck required columns
        required_columns = ['Amount', '시가총액', 'Close', 'Open']
        missing_columns = [col for col in required_columns if col not in merged.columns]
        if missing_columns:
            logger.error(f"Missing required columns: {missing_columns}")
            return pd.DataFrame()

        # Calculate trade value / market cap ratio
        logger.debug("Starting trade value ratio calculation")
        merged["trade_value_ratio"] = (merged["Amount"] / merged["시가총액"]) * 100

        # Calculate two types of change rates
        merged["intraday_change_rate"] = (merged["Close"] / merged["Open"] - 1) * 100  # Current vs opening price
        merged["prev_day_change_rate"] = ((merged["Close"] - prev["Close"]) / prev["Close"]) * 100  # Same as brokerage app
        merged["is_rising"] = merged["Close"] > merged["Open"]

        # A bounce off a down open is still below yesterday's close: distribution, not inflow (#878).
        _drop_below_previous_close(merged, trade_date, "morning_value_to_cap", "prev_day_change_rate")
        # #289: Change rate upper limit unified to 15% (was 20%) — align secondary triggers with primary
        merged = merged[(merged["prev_day_change_rate"] >= 0.0) & (merged["prev_day_change_rate"] <= 15.0)]
        if merged.empty:
            logger.warning("No stocks after change rate upper limit filtering")
            return pd.DataFrame()

        # Market cap filtering - minimum 500B KRW (v1.16.6: expanded opportunity pool)
        merged = merged[merged["시가총액"] >= 500000000000]
        if merged.empty:
            logger.warning("No stocks after market cap filtering")
            return pd.DataFrame()

        logger.debug(f"Market cap filtering complete - Remaining stocks: {len(merged)}")

        # Calculate composite score
        if not merged.empty:
            # Normalize each indicator
            for col in ["trade_value_ratio", "intraday_change_rate"]:
                col_max = merged[col].max()
                col_min = merged[col].min()
                col_range = col_max - col_min if col_max > col_min else 1
                merged[f"{col}_norm"] = (merged[col] - col_min) / col_range

            # Calculate composite score
            # No absolute trade-value term: mega caps topped this ratio trigger at a 0.06% ratio
            # (SK hynix 2026-12-09); the 10B KRW floor already covers liquidity.
            merged["composite_score"] = (
                    merged["trade_value_ratio_norm"] * 0.7 +
                    merged["intraday_change_rate_norm"] * 0.3
            )

            # Select top stocks
            candidates = merged.sort_values("composite_score", ascending=False).head(top_n)
        else:
            candidates = merged

        # Secondary filtering: Select only rising stocks
        result = candidates[candidates["is_rising"] == True].copy()

        if result.empty:
            logger.info("No stocks meeting criteria")
            return pd.DataFrame()

        logger.info(f"Analysis complete: {len(result)} stocks selected")
        return enhance_dataframe(result.sort_values("composite_score", ascending=False).head(10))

    except Exception as e:
        logger.error(f"Exception occurred during function execution: {e}")
        import traceback
        logger.debug(f"Detailed error:\n{traceback.format_exc()}")
        return pd.DataFrame()

# --- Afternoon trigger functions (based on market close snapshot) ---
def trigger_afternoon_daily_rise_top(trade_date: str, snapshot: pd.DataFrame, prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None, top_n: int = 15) -> pd.DataFrame:
    """
    [Afternoon Trigger 1] Top intraday rise stocks
    - Absolute criteria: Minimum trade value 1B KRW or more
    - Composite score: Intraday rise (60%) + Trade value (40%)
    - Additional filter: Change rate 3% or more
    - Penny stock filter: Market cap 50B KRW or more
    """
    logger.debug("trigger_afternoon_daily_rise_top started")

    # Connect previous trading day data
    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Merge and filter market cap data (v1.16.6: adjusted to 500B or more)
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["시가총액"]], left_index=True, right_index=True, how="inner")
        # Select stocks with market cap 500B KRW or more (v1.16.6: expanded opportunity pool, 518 stocks)
        snap = snap[snap["시가총액"] >= 500000000000]
        logger.debug(f"Stock count after market cap filtering: {len(snap)}")
        if snap.empty:
            logger.warning("No stocks after market cap filtering")
            return pd.DataFrame()

    # Keep the original >=10B KRW path intact, but admit one separately-ranked
    # 5B~10B candidate. A global threshold reduction does not work because
    # absolute Amount normalization pushes this early-liquidity cohort out of
    # the shared top-N before the hybrid selector can evaluate it.
    snap = apply_absolute_filters(
        snap.copy(), min_value=EMERGING_LIQUIDITY_MIN_TRADE_VALUE
    )

    # Calculate two types of change rates
    snap["intraday_change_rate"] = (snap["Close"] / snap["Open"] - 1) * 100  # Current vs opening price
    snap["prev_day_change_rate"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100  # Same as brokerage app
    snap["is_rising"] = snap["Close"] > snap["Open"]

    # Change rate filter: 3% or more, 20% or less (v1.16.6: surge stocks can enter)
    # Bullish candle required — prev_day_change_rate alone measures the move from
    # yesterday's close, so a stock that gapped up and then sold off all day still
    # clears +3% while printing a bearish candle. Mirrors us_trigger_batch.py.
    snap = snap[(snap["prev_day_change_rate"] >= 3.0)
                & (snap["prev_day_change_rate"] <= 15.0)
                & snap["is_rising"]]

    if snap.empty:
        logger.debug("trigger_afternoon_daily_rise_top: No stocks meeting criteria")
        return pd.DataFrame()

    standard = snap[snap["Amount"] >= SCREENING_MIN_TRADE_VALUE].copy()
    emerging = snap[
        (snap["Amount"] >= EMERGING_LIQUIDITY_MIN_TRADE_VALUE)
        & (snap["Amount"] < SCREENING_MIN_TRADE_VALUE)
    ].copy()
    emerging_eligible = len(emerging)

    if not standard.empty:
        standard = normalize_and_score(
            standard, "intraday_change_rate", "Amount", 0.6, 0.4
        ).head(top_n).head(10).copy()
        standard["liquidity_lane"] = "standard"
        standard["liquidity_lane_rank"] = range(1, len(standard) + 1)

    if not emerging.empty:
        emerging = normalize_and_score(
            emerging, "intraday_change_rate", "Amount", 0.6, 0.4
        ).head(EMERGING_LIQUIDITY_MAX_CANDIDATES).copy()
        # Scores are normalized inside each lane. With one surviving row the
        # generic normalizer yields zero; rank one must remain comparable with
        # the standard lane's rank-one candidate in the downstream blend.
        emerging["composite_score"] = 1.0
        emerging["liquidity_lane"] = "emerging"
        emerging["liquidity_lane_rank"] = range(1, len(emerging) + 1)

    result = pd.concat([standard, emerging])
    if result.empty:
        logger.debug("trigger_afternoon_daily_rise_top: No stocks in either liquidity lane")
        return pd.DataFrame()

    result["liquidity_floor"] = result["liquidity_lane"].map(
        {
            "standard": SCREENING_MIN_TRADE_VALUE,
            "emerging": EMERGING_LIQUIDITY_MIN_TRADE_VALUE,
        }
    )
    result["liquidity_ceiling"] = result["liquidity_lane"].map(
        {"standard": None, "emerging": SCREENING_MIN_TRADE_VALUE}
    )
    logger.info(
        "[LIQUIDITY-LANE] market=KR trigger=afternoon_daily_rise "
        "standard=%d emerging_eligible=%d emerging_added=%d",
        len(standard),
        emerging_eligible,
        len(emerging),
    )
    return enhance_dataframe(result)

def trigger_afternoon_closing_strength(trade_date: str, snapshot: pd.DataFrame, prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None, top_n: int = 15) -> pd.DataFrame:
    """
    [Afternoon Trigger 2] Top closing strength stocks
    - Absolute criteria: Minimum trade value 500M KRW + volume increase vs previous day
    - Composite score: Closing strength (50%) + Volume increase rate (30%) + Trade value (20%)
    - Secondary filtering: Select only rising stocks that recovered the previous close
      (close > open and close >= previous close)
    - Penny stock filter: Market cap 50B KRW or more
    """
    logger.debug("trigger_afternoon_closing_strength started")
    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Merge and filter market cap data (v1.16.6: adjusted to 500B or more)
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["시가총액"]], left_index=True, right_index=True, how="inner")
        # Select stocks with market cap 500B KRW or more (v1.16.6: expanded opportunity pool, 518 stocks)
        snap = snap[snap["시가총액"] >= 500000000000]
        logger.debug(f"Stock count after market cap filtering: {len(snap)}")
        if snap.empty:
            logger.warning("No stocks after market cap filtering")
            return pd.DataFrame()

    # Apply absolute criteria (raised to 10B KRW trade value)
    snap = apply_absolute_filters(snap, min_value=SCREENING_MIN_TRADE_VALUE)

    # Calculate closing strength (closer to high = closer to 1)
    snap["closing_strength"] = 0.0  # Set default value
    valid_range = (snap["High"] != snap["Low"])  # Prevent division by zero
    snap.loc[valid_range, "closing_strength"] = (snap.loc[valid_range, "Close"] - snap.loc[valid_range, "Low"]) / (snap.loc[valid_range, "High"] - snap.loc[valid_range, "Low"])

    # Calculate volume increase
    snap["volume_increase_rate"] = (snap["Volume"] / prev["Volume"].replace(0, np.nan) - 1) * 100

    # Calculate two types of change rates
    snap["intraday_change_rate"] = (snap["Close"] / snap["Open"] - 1) * 100  # Current vs opening price
    snap["prev_day_change_rate"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100  # Same as brokerage app

    # #289: Change rate upper limit unified to 15% (was 20%) — exclude limit-up / align with primary
    snap = snap[snap["prev_day_change_rate"] <= 15.0]
    if snap.empty:
        logger.debug("trigger_afternoon_closing_strength: No stocks after change rate filtering")
        return pd.DataFrame()

    snap["volume_increased"] = (snap["Volume"] - prev["Volume"].replace(0, np.nan)) > 0
    snap["is_rising"] = snap["Close"] > snap["Open"]

    # A gap-down recovery can look like a strong bullish intraday candle while
    # still closing below the previous session.  That is not closing strength
    # in the swing-trend sense used by this trigger.  Keep this rule local to
    # closing-strength; reversal and capital-inflow triggers intentionally have
    # different contracts.
    downside_recovery = (
        snap["volume_increased"]
        & snap["is_rising"]
        & (snap["prev_day_change_rate"] < 0.0)
    )
    rejected_count = int(downside_recovery.sum())
    if rejected_count:
        rejected_sample = ",".join(
            str(ticker) for ticker in snap.index[downside_recovery][:20]
        )
        logger.info(
            "[SCREENING-FILTER] market=KR trigger=afternoon_closing_strength "
            "trade_date=%s reason=close_below_previous_close rejected=%d sample=%s",
            trade_date,
            rejected_count,
            rejected_sample,
        )
    snap = snap[snap["prev_day_change_rate"] >= 0.0]
    if snap.empty:
        logger.debug(
            "trigger_afternoon_closing_strength: No stocks after previous-close recovery filtering"
        )
        return pd.DataFrame()

    # Primary filtering: Select only stocks with volume increase
    candidates = snap[snap["volume_increased"] == True].copy()

    # Calculate composite score
    if not candidates.empty:
        # Normalize each indicator
        for col in ["closing_strength", "volume_increase_rate", "Amount"]:
            col_max = candidates[col].max()
            col_min = candidates[col].min()
            col_range = col_max - col_min if col_max > col_min else 1
            candidates[f"{col}_norm"] = (candidates[col] - col_min) / col_range

        # Calculate composite score
        candidates["composite_score"] = (
                candidates["closing_strength_norm"] * 0.5 +
                candidates["volume_increase_rate_norm"] * 0.3 +
                candidates["Amount_norm"] * 0.2
        )

        # Select top stocks by score
        candidates = candidates.sort_values("composite_score", ascending=False).head(top_n)

    # Secondary filtering: Select only rising stocks
    result = candidates[candidates["is_rising"] == True].copy()

    if result.empty:
        logger.debug("trigger_afternoon_closing_strength: No stocks meeting criteria")
        return pd.DataFrame()

    logger.debug(f"Closing strength top stocks detected: {len(result)}")
    return enhance_dataframe(result.sort_values("composite_score", ascending=False).head(10))

def trigger_afternoon_volume_surge_flat(trade_date: str, snapshot: pd.DataFrame, prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None, top_n: int = 20) -> pd.DataFrame:
    """
    [Afternoon Trigger 3] Top volume increase sideways stocks
    - Absolute criteria: Minimum trade value 500M KRW + volume vs market average
    - Composite score: Volume increase rate (60%) + Trade value (40%)
    - Secondary filtering: Select only sideways stocks with change rate within ±5%
    - Penny stock filter: Market cap 50B KRW or more
    """
    logger.debug("trigger_afternoon_volume_surge_flat started")
    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Merge and filter market cap data (v1.16.6: adjusted to 500B or more)
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["시가총액"]], left_index=True, right_index=True, how="inner")
        # Select stocks with market cap 500B KRW or more (v1.16.6: expanded opportunity pool, 518 stocks)
        snap = snap[snap["시가총액"] >= 500000000000]
        logger.debug(f"Stock count after market cap filtering: {len(snap)}")
        if snap.empty:
            logger.warning("No stocks after market cap filtering")
            return pd.DataFrame()

    # Apply absolute criteria (raised to 10B KRW trade value)
    snap = apply_absolute_filters(snap, min_value=SCREENING_MIN_TRADE_VALUE)

    # Calculate volume increase rate
    snap["volume_increase_rate"] = (snap["Volume"] / prev["Volume"].replace(0, np.nan) - 1) * 100

    # Calculate two types of change rates
    snap["intraday_change_rate"] = (snap["Close"] / snap["Open"] - 1) * 100  # Current vs opening price
    snap["prev_day_change_rate"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100  # Same as brokerage app

    # Determine sideways stocks (change rate within ±5%) - v1.16.6: Changed to previous day change rate basis
    snap["is_sideways"] = (snap["prev_day_change_rate"].abs() <= 5)
    snap["is_rising"] = snap["Close"] > snap["Open"]

    # Additional filter: Only stocks with 50% or more volume increase vs previous day
    snap = snap[snap["volume_increase_rate"] >= 50]

    if snap.empty:
        logger.debug("trigger_afternoon_volume_surge_flat: No stocks meeting criteria")
        return pd.DataFrame()

    # Calculate composite score
    scored = normalize_and_score(snap, "volume_increase_rate", "Amount", 0.6, 0.4)

    # Primary filtering: Top stocks by composite score
    candidates = scored.head(top_n)

    # Secondary filtering: Select only sideways stocks, and only on a bullish candle.
    # A volume surge that closes below its own open is distribution, not the
    # accumulation base this trigger is meant to find — is_sideways alone (|move| <= 5%)
    # cannot tell the two apart.
    result = candidates[candidates["is_sideways"] & candidates["is_rising"]].copy()

    if result.empty:
        logger.debug("trigger_afternoon_volume_surge_flat: No stocks meeting criteria")
        return pd.DataFrame()

    # #289 follow-up: downtrend gate. is_sideways only checks |today's move| <= 5%,
    # which mislabels a downtrending stock (below MA20, weak RS) as "sideways"
    # (e.g. 이노션 2026-05-29: -2.2%, below MA20). A real consolidation base sits
    # at/above the 20-day mean — exclude names clearly below MA20.
    kept_mask = []
    for ticker in result.index:
        ma20 = _compute_ma20(ticker, trade_date)
        close_price = float(result.loc[ticker, "Close"])
        # ma20 <= 0 means data unavailable → keep (don't drop on a data blip)
        kept_mask.append(ma20 <= 0 or close_price >= ma20 * SIDEWAYS_MA20_SUPPORT_TOLERANCE)
    excluded = len(result) - sum(kept_mask)
    result = result[pd.Series(kept_mask, index=result.index)].copy()
    if excluded:
        logger.debug(f"trigger_afternoon_volume_surge_flat: downtrend gate excluded "
                     f"{excluded} stock(s) below MA20")

    if result.empty:
        logger.debug("trigger_afternoon_volume_surge_flat: No stocks after downtrend gate")
        return pd.DataFrame()

    # Add debugging logs
    for ticker in result.index[:3]:
        logger.debug(f"Sideways stock debug - {ticker}: Volume increase {result.loc[ticker, 'volume_increase_rate']:.2f}%, "
                     f"Intraday change {result.loc[ticker, 'intraday_change_rate']:.2f}%, Previous day change {result.loc[ticker, 'prev_day_change_rate']:.2f}%, "
                     f"Volume {result.loc[ticker, 'Volume']:,} shares, Previous volume {prev.loc[ticker, 'Volume']:,} shares")

    logger.debug(f"Volume increase sideways stocks detected: {len(result)}")
    return enhance_dataframe(result.sort_values("composite_score", ascending=False).head(10))

def trigger_macro_sector_leader(trade_date: str, snapshot: pd.DataFrame,
                                 prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                 macro_context: dict = None, top_n: int = 10) -> pd.DataFrame:
    """
    [New Trigger] Macro Sector Leader
    - Identifies stocks in macro-leading sectors with relative strength
    - Composite score: Relative strength (30%) + Trading amount (20%) + Sector confidence (30%) + Market cap proxy (20%)
    - Requires macro_context with leading_sectors and sector_map
    """
    logger.debug("trigger_macro_sector_leader started")

    if macro_context is None:
        logger.debug("trigger_macro_sector_leader: No macro_context provided")
        return pd.DataFrame()

    leading_sectors = macro_context.get("leading_sectors", [])
    if not leading_sectors:
        logger.debug("trigger_macro_sector_leader: No leading sectors in macro_context")
        return pd.DataFrame()

    # KR: sector_map is already available in macro_context (no external API needed)
    sector_map = macro_context.get("sector_map", {})

    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Absolute filters (100억원)
    snap = apply_absolute_filters(snap, min_value=SCREENING_MIN_TRADE_VALUE)

    if snap.empty:
        logger.debug("trigger_macro_sector_leader: No stocks pass absolute filters")
        return pd.DataFrame()

    # Limit to top 100 by Amount
    top100 = snap.nlargest(100, "Amount")

    # Build sector confidence lookup and leading sector names
    sector_confidence = {}
    leading_names = set()
    for s in leading_sectors:
        name = s.get("sector", "")
        conf = s.get("confidence", 0.5)
        sector_confidence[name] = conf
        leading_names.add(name)

    # Filter stocks whose sector matches any leading sector (fuzzy substring match)
    matched_rows = []
    matched_confs = []
    for ticker in top100.index:
        stock_sector = sector_map.get(ticker, "")
        if not stock_sector:
            continue
        matched_sector = None
        if stock_sector in leading_names:
            matched_sector = stock_sector
        else:
            for l in leading_names:
                if stock_sector in l or l in stock_sector:
                    matched_sector = l
                    break
        if matched_sector:
            matched_rows.append(ticker)
            matched_confs.append(sector_confidence.get(matched_sector, 0.5))

    if not matched_rows:
        logger.debug("trigger_macro_sector_leader: No stocks matched leading sectors")
        return pd.DataFrame()

    snap_filtered = top100.loc[matched_rows].copy()
    snap_filtered["SectorConfidence"] = matched_confs

    # Calculate daily change for relative strength
    snap_filtered["DailyChange"] = ((snap_filtered["Close"] - prev.loc[matched_rows, "Close"]) /
                                     prev.loc[matched_rows, "Close"]) * 100
    # Expose as prev_day_change_rate so the downstream dispatch (which only reads
    # prev_day_change_rate) reports the real change rate instead of 0.
    snap_filtered["prev_day_change_rate"] = snap_filtered["DailyChange"]

    # Bullish candle required (Close > Open) — same rule the other triggers already apply.
    # A "sector leader" that closes below its own open is not showing leadership today;
    # relative strength alone can stay positive in a falling market.
    snap_filtered = snap_filtered[snap_filtered["Close"] > snap_filtered["Open"]]
    # A gap-down leader can close above its open while still below the previous close
    # (MU on 2026-10-07, picked here after the volume-surge trigger had rejected it).
    # Leadership means rising today, the same rule as the volume-surge/closing-strength triggers.
    _drop_below_previous_close(snap_filtered, trade_date, "macro_sector_leader", "DailyChange")
    snap_filtered = snap_filtered[snap_filtered["DailyChange"] >= 0.0]
    if snap_filtered.empty:
        logger.debug("trigger_macro_sector_leader: No leaders with a bullish candle")
        return pd.DataFrame()

    # Market average change for relative strength calculation
    market_avg_change = (
        ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100
    ).mean()
    snap_filtered["RelativeStrength"] = snap_filtered["DailyChange"] - market_avg_change

    # Normalize each component
    def _norm_col(series: pd.Series) -> pd.Series:
        col_min = series.min()
        col_max = series.max()
        col_range = col_max - col_min if col_max > col_min else 1
        return (series - col_min) / col_range

    snap_filtered["RelativeStrength_norm"] = _norm_col(snap_filtered["RelativeStrength"])
    snap_filtered["Amount_norm"] = _norm_col(snap_filtered["Amount"])
    snap_filtered["SectorConfidence_norm"] = _norm_col(snap_filtered["SectorConfidence"])

    # Market cap proxy: use cap_df if available, otherwise Amount
    if cap_df is not None and not cap_df.empty and "시가총액" in cap_df.columns:
        snap_filtered = snap_filtered.merge(cap_df[["시가총액"]], left_index=True,
                                             right_index=True, how="left")
        snap_filtered["시가총액"] = snap_filtered["시가총액"].fillna(snap_filtered["Amount"])
        snap_filtered["MarketCap_norm"] = _norm_col(snap_filtered["시가총액"])
    else:
        snap_filtered["MarketCap_norm"] = snap_filtered["Amount_norm"]

    snap_filtered["CompositeScore"] = (
        snap_filtered["RelativeStrength_norm"] * 0.3 +
        snap_filtered["Amount_norm"] * 0.2 +
        snap_filtered["SectorConfidence_norm"] * 0.3 +
        snap_filtered["MarketCap_norm"] * 0.2
    )

    result = snap_filtered.sort_values("CompositeScore", ascending=False).head(top_n)

    logger.debug(f"Macro sector leader detected: {len(result)} stocks")
    return enhance_dataframe(result)


def trigger_contrarian_value(trade_date: str, snapshot: pd.DataFrame,
                              prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                              top_n: int = 10) -> pd.DataFrame:
    """
    [New Trigger] Contrarian Value Pick (KR)
    - Identifies quality stocks in a deep drawdown (15%-40% below 52-week high)
    - Requires positive recovery signal today (Close > Open)
    - Scores on drawdown magnitude, liquidity, low P/B ratio, and daily recovery
    - Uses the configured source chain for 52-week high and fundamental data
    """
    from cores.market_data import get_market_ohlcv_by_date, get_market_fundamental_by_date

    logger.debug("trigger_contrarian_value started")

    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Absolute filters (100억원)
    snap = apply_absolute_filters(snap, min_value=SCREENING_MIN_TRADE_VALUE)

    # Filter rising stocks today (Close > Open) — positive recovery signal
    snap["DailyChange"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100
    snap = snap[snap["Close"] > snap["Open"]]

    if snap.empty:
        logger.debug("trigger_contrarian_value: No rising stocks after absolute filter")
        return pd.DataFrame()

    # Limit to top 50 by Amount to reduce data fetch calls
    candidates = snap.nlargest(50, "Amount").copy()

    # Calculate date range for 52-week high lookup
    trade_dt = datetime.datetime.strptime(trade_date, '%Y%m%d')
    start_dt = trade_dt - datetime.timedelta(days=365)
    start_date_str = start_dt.strftime('%Y%m%d')

    # Fetch 52-week high and fundamentals for each candidate
    rows = []
    for i, ticker in enumerate(candidates.index):
        logger.debug(f"trigger_contrarian_value: fetching data for {ticker} ({i+1}/{len(candidates)})")
        try:
            hist = get_market_ohlcv_by_date(start_date_str, trade_date, ticker)
            if hist.empty:
                continue
            high_52w = float(hist["High"].max())
            current_price = float(candidates.loc[ticker, "Close"])
            if high_52w <= 0:
                continue
            drawdown = (current_price - high_52w) / high_52w * 100

            # Filter: drawdown between -15% and -40%
            if not (-40.0 <= drawdown <= -15.0):
                continue

            fund_df = get_market_fundamental_by_date(start_date_str, trade_date, ticker)
            if fund_df.empty:
                continue

            # Get the latest available row
            latest = fund_df.iloc[-1]
            per = float(latest.get("PER", 0) or 0)
            pbr = float(latest.get("PBR", 0) or 0)

            # Must be profitable (PER > 0) and have valid PBR
            if not (np.isfinite(per) and per > 0 and np.isfinite(pbr) and pbr > 0):
                continue

            rows.append({
                "Ticker": ticker,
                "Close": current_price,
                "Volume": candidates.loc[ticker, "Volume"],
                "Amount": candidates.loc[ticker, "Amount"],
                "DailyChange": candidates.loc[ticker, "DailyChange"],
                "Drawdown": drawdown,
                "PriceToBook": pbr,
                "TrailingPE": per,
            })
        except Exception as e:
            logger.debug(f"trigger_contrarian_value: skipping {ticker} due to error: {e}")
            continue

    if not rows:
        logger.debug("trigger_contrarian_value: No qualifying stocks after fundamentals filter")
        return pd.DataFrame()

    result_df = pd.DataFrame(rows).set_index("Ticker")
    # Same fix as trigger_macro_sector_leader: downstream dispatch reads only
    # prev_day_change_rate, so mirror DailyChange into it (was reported as 0).
    result_df["prev_day_change_rate"] = result_df["DailyChange"]

    def _norm_col(series: pd.Series) -> pd.Series:
        col_min = series.min()
        col_max = series.max()
        col_range = col_max - col_min if col_max > col_min else 1
        return (series - col_min) / col_range

    # Drawdown magnitude: deeper = higher score (negate because drawdown is negative)
    result_df["Drawdown_norm"] = _norm_col(-result_df["Drawdown"])
    # Liquidity
    result_df["Amount_norm"] = _norm_col(result_df["Amount"])
    # Low PBR: lower = better value (invert)
    result_df["PB_norm"] = 1.0 - _norm_col(result_df["PriceToBook"])
    # Recovery signal: daily change > 0, normalized
    result_df["Recovery_norm"] = _norm_col(result_df["DailyChange"].clip(lower=0))

    result_df["CompositeScore"] = (
        result_df["Drawdown_norm"] * 0.3 +
        result_df["Amount_norm"] * 0.2 +
        result_df["PB_norm"] * 0.3 +
        result_df["Recovery_norm"] * 0.2
    )

    result = result_df.sort_values("CompositeScore", ascending=False).head(top_n)

    logger.debug(f"Contrarian value pick detected: {len(result)} stocks")
    return enhance_dataframe(result)


def _get_regime_slots(market_regime: str) -> tuple:
    """Return (topdown_slots, bottomup_slots) based on market regime."""
    REGIME_SLOTS = {
        "strong_bull": (2, 1),
        "moderate_bull": (1, 2),
        "sideways": (1, 2),
        "moderate_bear": (1, 2),
        "strong_bear": (0, 3),
    }
    td, bu = REGIME_SLOTS.get(market_regime, (1, 2))  # default: sideways ratios
    # Post-FTD 정찰(파일럿) 재진입: PULSE_PILOT_REEXPOSURE ON + 해당 시장 파일럿 윈도우면
    # 배치당 신규 진입 슬롯을 총 1개로 캡한다. post-FTD 정찰 진입은 주도주(top-down) 우선,
    # 정상 금액 1종목만. 금액은 절대 건드리지 않는다(sim/real parity). 신규 진입 수만 조인다.
    # fail-open: 파일럿 판정 중 예외 발생 시 원래 슬롯 유지(기존 약세장 브랜치 스타일).
    try:
        from cores.regime_policy import pilot_reexposure_active
        if (td + bu) > 1 and pilot_reexposure_active("kr"):
            capped = (1, 0) if td >= 1 else (0, min(bu, 1))
            logger.info("[PULSE_PILOT] 파일럿 신규진입 캡: %s (%d,%d)->(%d,%d)",
                        market_regime, td, bu, capped[0], capped[1])
            return capped
    except Exception as _pe:
        logger.debug("[PULSE_PILOT] slot-cap fail-open: %s", _pe)
    # 약세·횡보장 모멘텀추격(top-down) 억제 옵션 (env-gated, 기본 off = 현행 유지).
    # ON 시 sideways/moderate_bear의 top-down 슬롯을 0으로 하고 그 자리를 다음 순위 bottom-up
    # 후보로 채운다(총 3종목 유지, strong_bear (0,3)과 같은 형태). 2026-10-07: KR 세 번째 자리
    # 섀도(26배치, 9/7~10/2)에서 세 번째 후보가 실제 2종목보다 10거래일 평균·승률 모두 나았다.
    if (td > 0 and market_regime in ("sideways", "moderate_bear")
            and os.getenv("REGIME_WEAK_NO_TOPDOWN", "false").strip().lower()
            in ("1", "true", "yes", "on")):
        logger.info("[REGIME_SLOTS] weak-regime top-down 억제: %s (%d,%d)->(0,%d)",
                    market_regime, td, bu, td + bu)
        return (0, td + bu)
    return (td, bu)


def _get_regime_selection_plan(market_regime: str) -> tuple[int, int, int]:
    """Return top-down, bottom-up, and their hard total selection limit."""
    topdown_slots, bottomup_slots = _get_regime_slots(market_regime)
    return (
        topdown_slots,
        bottomup_slots,
        max(0, int(topdown_slots) + int(bottomup_slots)),
    )


def _build_topdown_pool(trigger_candidates: dict, macro_context: dict, score_column: str,
                        trigger_weights: dict = None) -> list:
    """Build top-down candidate pool from leading sectors.

    trigger_weights: optional trigger-quality priority (prism_core.trigger_quality).
    Returns list of (ticker, trigger_name, topdown_score, ticker_df) sorted by topdown_score desc.
    """
    if not macro_context:
        return []

    leading_sectors = macro_context.get("leading_sectors", [])
    if not leading_sectors:
        return []

    sector_map = macro_context.get("sector_map", {})
    if not sector_map:
        return []

    # Build confidence lookup: sector_name -> confidence
    sector_confidence = {}
    leading_names = set()
    for s in leading_sectors:
        name = s.get("sector", "")
        conf = s.get("confidence", 0.5)
        sector_confidence[name] = conf
        leading_names.add(name)

    pool = []
    for trigger_name, df in trigger_candidates.items():
        if df.empty or score_column not in df.columns:
            continue
        for ticker in df.index:
            stock_sector = sector_map.get(ticker, "")
            if not stock_sector:
                continue
            # Exact match first, then fuzzy substring match
            matched_sector = None
            if stock_sector in leading_names:
                matched_sector = stock_sector
            else:
                for l in leading_names:
                    if stock_sector in l or l in stock_sector:
                        matched_sector = l
                        break
            if matched_sector:
                base_score = df.loc[ticker, score_column]
                confidence = sector_confidence.get(matched_sector, 0.5)
                topdown_score = base_score * (1 + confidence * 0.3)
                if trigger_weights:
                    topdown_score = trigger_quality.weighted_score(
                        topdown_score, trigger_weights.get(trigger_name, 1.0))
                pool.append((ticker, trigger_name, topdown_score, df.loc[[ticker]]))

    # Sort by topdown_score descending
    pool.sort(key=lambda x: x[2], reverse=True)
    return pool


def _shadow_candidate_value(row, *names):
    for name in names:
        if name in row.index and not pd.isna(row[name]):
            return row[name]
    return None


def _counterfactual_bottomup_order(
    trigger_candidates: dict,
    score_column: str,
    *,
    limit: int = 3,
    trigger_weights: dict = None,
) -> list[dict]:
    """Mirror the current bottom-up ordering without changing live selection."""
    selected = set()
    ordered = []

    def append_candidate(trigger_name, ticker, frame):
        row = frame.loc[ticker]
        if isinstance(row, pd.DataFrame):
            row = row.iloc[0]
        score = _shadow_candidate_value(
            row,
            score_column,
            "final_score",
            "composite_score",
            "CompositeScore",
        )
        price = _shadow_candidate_value(row, "Close", "current_price", "종가")
        company_name = _shadow_candidate_value(
            row, "stock_name", "Company Name", "종목명"
        )
        ordered.append(
            {
                "ticker": str(ticker),
                "company_name": str(company_name or ""),
                "trigger_type": str(trigger_name),
                "screening_price": price,
                "score": score,
            }
        )
        selected.add(ticker)

    # Phase 2 mirror: one unique leader from each trigger that keeps the
    # guaranteed pick under trigger quality (all triggers when neutral).
    for trigger_name in trigger_quality.guaranteed_pick_triggers(
            trigger_candidates, trigger_weights):
        frame = trigger_candidates[trigger_name]
        if frame.empty:
            continue
        sorted_frame = (
            frame.sort_values(score_column, ascending=False)
            if score_column in frame.columns
            else frame
        )
        for ticker in sorted_frame.index:
            if ticker not in selected:
                append_candidate(trigger_name, ticker, sorted_frame)
                break
        if len(ordered) >= limit:
            return ordered

    # Phase 3 mirror: fill any remaining slots by overall score.
    remaining = []
    for trigger_name, frame in trigger_candidates.items():
        for ticker in frame.index:
            if ticker in selected:
                continue
            row = frame.loc[ticker]
            if isinstance(row, pd.DataFrame):
                row = row.iloc[0]
            score = _shadow_candidate_value(
                row,
                score_column,
                "final_score",
                "composite_score",
                "CompositeScore",
            )
            score = float(score or 0.0)
            if trigger_weights:
                score = trigger_quality.weighted_score(
                    score, trigger_weights.get(trigger_name, 1.0))
            remaining.append((score, trigger_name, ticker, frame))
    remaining.sort(key=lambda item: item[0], reverse=True)
    for _, trigger_name, ticker, frame in remaining:
        if ticker in selected:
            continue
        append_candidate(trigger_name, ticker, frame)
        if len(ordered) >= limit:
            break
    return ordered


def _emit_weak_regime_third_slot_shadow(
    *,
    trigger_candidates: dict,
    score_column: str,
    selected_tickers: set,
    trade_date: str | None,
    trigger_mode: str | None,
    market_regime: str,
    topdown_slots: int,
    max_selections: int,
    trigger_weights: dict = None,
) -> None:
    """Record a 2-vs-3 counterfactual; never mutate the returned candidates."""
    if (
        market_regime not in {"sideways", "moderate_bear"}
        or topdown_slots != 0
        or max_selections != 2
        or not trade_date
        or trigger_mode not in {"morning", "afternoon"}
        or os.getenv("REGIME_WEAK_NO_TOPDOWN", "false").strip().lower()
        not in {"1", "true", "yes", "on"}
    ):
        return
    try:
        from observability.third_slot_shadow import emit_evaluation, shadow_enabled

        if not shadow_enabled():
            return
        counterfactual = _counterfactual_bottomup_order(
            trigger_candidates, score_column, limit=3,
            trigger_weights=trigger_weights,
        )
        if len(counterfactual) != 3:
            return
        if {row["ticker"] for row in counterfactual[:2]} != {
            str(ticker) for ticker in selected_tickers
        }:
            logger.warning(
                "[THIRD_SLOT_SHADOW] live/counterfactual ordering mismatch; skipped"
            )
            return
        candidates = []
        for rank, row in enumerate(counterfactual, start=1):
            candidates.append(
                {
                    **row,
                    "rank": rank,
                    "role": "LIVE_SELECTED" if rank <= 2 else "SHADOW_THIRD",
                }
            )
        event = emit_evaluation(
            trade_date=trade_date,
            trigger_mode=trigger_mode,
            regime=market_regime,
            candidates=candidates,
        )
        if event is not None:
            logger.info(
                "[THIRD_SLOT_SHADOW] recorded %s rank3=%s",
                trigger_mode,
                candidates[2]["ticker"],
            )
    except Exception as error:
        logger.warning(
            "[THIRD_SLOT_SHADOW] capture failed-open: %s", type(error).__name__
        )


# --- Comprehensive selection function ---
def select_final_tickers(
    triggers: dict,
    trade_date: str = None,
    use_hybrid: bool = True,
    lookback_days: int = 10,
    macro_context: dict = None,
    trigger_mode: str | None = None,
    trigger_weights: dict = None,
    selection_diagnostics: dict | None = None,
) -> dict:
    """
    Consolidate stocks selected from each trigger and choose final stocks.

    Hybrid method (use_hybrid=True):
    1. Collect top 10 candidates from each trigger
    2. Collect descriptive price evidence without inventing a trade scenario
    3. Rank with regime-weighted momentum, RS, and extension signals
    4. Select rank 1 by final score from each trigger

    Args:
        triggers: Dictionary of DataFrame results by trigger
        trade_date: Reference trading date (required in hybrid mode)
        use_hybrid: Whether to use hybrid selection (default: True)
        lookback_days: Number of past business days for descriptive price evidence (default: 10)
        trigger_mode: Batch session used only for third-slot SHADOW identity
        trigger_weights: Optional trigger-quality priority {trigger: weight}.
            None/empty keeps the legacy ordering exactly.

    Returns:
        Dictionary of finally selected stocks
    """
    final_result = {}

    # 1. Collect candidates from each trigger
    trigger_candidates = {}  # Trigger name -> DataFrame
    all_tickers = set()  # For duplicate checking

    for name, df in triggers.items():
        if not df.empty:
            # Max 10 candidates from each trigger (already returned with head(10))
            candidates = df.copy()
            trigger_candidates[name] = candidates
            all_tickers.update(candidates.index.tolist())

    if not trigger_candidates:
        logger.warning("No candidates from all triggers.")
        return final_result

    # 2. Hybrid mode: Collect screening evidence + #289 RS/extension signals
    if use_hybrid and trade_date:
        logger.info(f"Hybrid selection mode - Collect screening evidence with {lookback_days}-day data")

        # #289: regime-aware blend weights (composite, RS, extension)
        _regime = macro_context.get("market_regime", "sideways") if macro_context else "sideways"
        w_comp, w_rs, w_ext = REGIME_SCORE_WEIGHTS.get(_regime, _DEFAULT_SCORE_WEIGHTS)
        logger.info(f"[#289] Blend weights for regime '{_regime}': "
                    f"composite={w_comp}, RS={w_rs}, extension={w_ext}")

        # #289: pre-compute O'Neil-style signals across ALL unique candidates (cross-trigger),
        # then normalize the multi-week return into a relative-strength score (0~1).
        screening_signals = {}  # ticker -> {extension_in_adr, extension_score, return_nd}
        for _name, _cdf in trigger_candidates.items():
            for _ticker in _cdf.index:
                if _ticker in screening_signals:
                    continue
                _cp = _cdf.loc[_ticker, "Close"] if "Close" in _cdf.columns else 0
                screening_signals[_ticker] = calculate_screening_signals(_ticker, float(_cp), trade_date)

        rs_score_map = {}
        if screening_signals:
            _returns = [s["return_nd"] for s in screening_signals.values()]
            _r_min, _r_max = min(_returns), max(_returns)
            _r_range = _r_max - _r_min if _r_max > _r_min else 0.0
            for _ticker, s in screening_signals.items():
                rs_score_map[_ticker] = ((s["return_nd"] - _r_min) / _r_range) if _r_range > 0 else 0.5

        # Phase B: RS Rating SHADOW/LIVE gate (env: RS_RATING_ENABLED, 기본 false=SHADOW).
        # SHADOW: 기존 return_nd 기반 rs_score 100% 불변, oneil 백분위 로그만.
        # LIVE:   rs_score를 oneil 백분위(pct/99.0)로 교체; oneil_raw=None은 기존 값 유지.
        _rs_rating_enabled = os.getenv("RS_RATING_ENABLED", "false").strip().lower() == "true"
        _oneil_raw_map = {t: s["oneil_raw"] for t, s in screening_signals.items()
                          if s.get("oneil_raw") is not None}
        _oneil_pct_map = percentile_ratings(_oneil_raw_map) if _oneil_raw_map else {}
        if not _rs_rating_enabled:
            for _ticker, pct in _oneil_pct_map.items():
                logger.info("[RS-RATING][SHADOW] %s oneil_pct=%.0f cur_rs=%.2f",
                            _ticker, pct, rs_score_map.get(_ticker, 0.5))
        else:
            for _ticker in list(screening_signals.keys()):
                if _ticker in _oneil_pct_map:
                    rs_score_map[_ticker] = _oneil_pct_map[_ticker] / 99.0

        for name, candidates_df in trigger_candidates.items():
            # Attach descriptive evidence without granting scenario-fit credit.
            scored_df = score_candidates_by_agent_criteria(candidates_df, trade_date, lookback_days, trigger_type=name)

            # #289: final score = regime-weighted blend of composite + RS + extension
            if "composite_score" in scored_df.columns:
                # Normalize composite score (0~1) within trigger
                cp_max = scored_df["composite_score"].max()
                cp_min = scored_df["composite_score"].min()
                cp_range = cp_max - cp_min if cp_max > cp_min else 1
                scored_df["composite_score_norm"] = (scored_df["composite_score"] - cp_min) / cp_range

                # #289: attach RS + extension signals (cross-candidate)
                scored_df["rs_score"] = [rs_score_map.get(t, 0.5) for t in scored_df.index]
                scored_df["rs_relative"] = [screening_signals.get(t, {}).get("return_nd", 0.0) for t in scored_df.index]
                scored_df["extension_score"] = [screening_signals.get(t, {}).get("extension_score", 1.0) for t in scored_df.index]
                scored_df["extension_in_adr"] = [screening_signals.get(t, {}).get("extension_in_adr", 0.0) for t in scored_df.index]

                # Regime-aware score uses only observed signals; no invented scenario credit.
                scored_df["final_score"] = (
                    scored_df["composite_score_norm"] * w_comp +
                    scored_df["rs_score"] * w_rs +
                    scored_df["extension_score"] * w_ext
                )

                # Sort by final score
                scored_df = scored_df.sort_values("final_score", ascending=False)

                # Logging
                logger.info(f"[{name}] Hybrid score calculation complete:")
                for ticker in scored_df.index[:3]:
                    logger.info(f"  - {ticker} ({scored_df.loc[ticker, 'stock_name'] if 'stock_name' in scored_df.columns else ''}): "
                               f"Composite={scored_df.loc[ticker, 'composite_score']:.3f}, "
                               f"RS={scored_df.loc[ticker, 'rs_score']:.3f}, "
                               f"Ext={scored_df.loc[ticker, 'extension_score']:.3f}(adr={scored_df.loc[ticker, 'extension_in_adr']:.1f}), "
                               f"Final={scored_df.loc[ticker, 'final_score']:.3f}, "
                               "Scenario R/R=N/A")

            trigger_candidates[name] = scored_df

    # 3. Final stock selection (hybrid top-down + bottom-up)
    selected_tickers = set()
    score_column = "final_score" if use_hybrid and trade_date else "composite_score"
    # Determine regime and slot allocation.  When macro context is available,
    # the configured top-down + bottom-up plan is also the final hard cap.  The
    # old fixed-three refill silently defeated weak-regime exposure reduction.
    market_regime = macro_context.get("market_regime", "sideways") if macro_context else "sideways"
    if macro_context:
        selection_plan = _get_regime_selection_plan(market_regime)
        topdown_slots = selection_plan[0]
        max_selections = selection_plan[2]
    else:
        # Preserve the legacy pure bottom-up fallback when macro intelligence
        # is unavailable rather than reducing opportunity on a data outage.
        topdown_slots, max_selections = (0, 3)

    # Build top-down pool
    topdown_pool = _build_topdown_pool(trigger_candidates, macro_context, score_column,
                                       trigger_weights)

    # Diagnostics
    if topdown_pool:
        topdown_sectors = set(macro_context.get("sector_map", {}).get(t[0], "") for t in topdown_pool)
        logger.info(f"Top-down pool: {len(topdown_pool)} candidates from sectors {topdown_sectors}")
    else:
        logger.info("Top-down pool: empty (pure bottom-up mode)")

    # Phase 1: Fill top-down slots
    topdown_filled = 0
    for ticker, trigger_name, td_score, ticker_df in topdown_pool:
        if topdown_filled >= topdown_slots:
            break
        if ticker not in selected_tickers:
            tagged_df = ticker_df.copy()
            tagged_df["SelectionChannel"] = "top-down"
            if trigger_name in final_result:
                final_result[trigger_name] = pd.concat([final_result[trigger_name], tagged_df])
            else:
                final_result[trigger_name] = tagged_df
            selected_tickers.add(ticker)
            topdown_filled += 1
            stock_sector = macro_context.get("sector_map", {}).get(ticker, "N/A") if macro_context else "N/A"
            logger.info(f"[TOP-DOWN] {ticker} selected (sector={stock_sector}, score={td_score:.3f}, trigger={trigger_name})")

    # Phase 2: Fill bottom-up slots (per-trigger top-1 logic). Triggers with
    # measurably weak history lose only this guarantee and compete in Phase 3.
    phase2_order = trigger_quality.guaranteed_pick_triggers(trigger_candidates, trigger_weights)
    for name in trigger_candidates:
        if name not in phase2_order:
            logger.info("[TRIGGER_QUALITY] %s w=%.3f -> no guaranteed pick, competes in weighted fill",
                        name, trigger_weights.get(name, 1.0))
    before_guarantee = set(selected_tickers)
    fill_picks = []
    for name in phase2_order:
        df = trigger_candidates[name]
        if not df.empty and len(selected_tickers) < max_selections:
            if score_column in df.columns:
                sorted_df = df.sort_values(score_column, ascending=False)
            else:
                sorted_df = df
            for ticker in sorted_df.index:
                if ticker not in selected_tickers:
                    tagged_df = sorted_df.loc[[ticker]].copy()
                    tagged_df["SelectionChannel"] = "bottom-up"
                    if name in final_result:
                        final_result[name] = pd.concat([final_result[name], tagged_df])
                    else:
                        final_result[name] = tagged_df
                    selected_tickers.add(ticker)
                    logger.info(f"[BOTTOM-UP] {ticker} selected (trigger={name})")
                    break

    # Phase 3: Fill remaining by overall score if needed
    if len(selected_tickers) < max_selections:
        all_candidates = []
        for name, df in trigger_candidates.items():
            for ticker in df.index:
                if ticker not in selected_tickers:
                    score = df.loc[ticker, score_column] if score_column in df.columns else 0
                    if trigger_weights:
                        score = trigger_quality.weighted_score(score, trigger_weights.get(name, 1.0))
                    all_candidates.append((name, ticker, score, df.loc[[ticker]]))
        all_candidates.sort(key=lambda x: x[2], reverse=True)

        for trigger_name, ticker, _, ticker_df in all_candidates:
            if ticker not in selected_tickers and len(selected_tickers) < max_selections:
                tagged_df = ticker_df.copy()
                tagged_df["SelectionChannel"] = "bottom-up"
                if trigger_name in final_result:
                    final_result[trigger_name] = pd.concat([final_result[trigger_name], tagged_df])
                else:
                    final_result[trigger_name] = tagged_df
                selected_tickers.add(ticker)
                fill_picks.append((trigger_name, ticker))
                logger.info(f"[BOTTOM-UP] {ticker} selected (fill, trigger={trigger_name})")

    if selection_diagnostics is not None:
        # Hard cap and score basis, read by the optional steady-leader live merge.
        selection_diagnostics["max_selections"] = max_selections
        selection_diagnostics["score_column"] = score_column
        # Evidence only (docs/TWO_WEEK_REVIEW_ko.md): candidates that lost the guaranteed pick.
        selection_diagnostics["trigger_quality"] = trigger_quality.selection_record(
            trigger_candidates, phase2_order, before_guarantee, selected_tickers, fill_picks,
            trigger_weights, score_column, max_selections=max_selections)
        # Observation only: every scored candidate, not just the picks.
        try:
            from observability import candidate_ledger
            selection_diagnostics["candidate_ledger"] = candidate_ledger.build_rows(
                trigger_candidates, final_result, score_column=score_column)
        except Exception as exc:  # noqa: BLE001 - observation must not affect selection
            logger.warning("Candidate ledger capture unavailable: %s", type(exc).__name__)

    # Log selection summary
    bottomup_count = len(selected_tickers) - topdown_filled
    strategy = "hybrid_topdown_bottomup" if topdown_filled > 0 else "pure_bottomup"
    logger.info(f"Selection summary: {topdown_filled} top-down + {bottomup_count} bottom-up = {len(selected_tickers)} total (regime={market_regime}, strategy={strategy})")

    _emit_weak_regime_third_slot_shadow(
        trigger_candidates=trigger_candidates,
        score_column=score_column,
        selected_tickers=selected_tickers,
        trade_date=trade_date,
        trigger_mode=trigger_mode,
        market_regime=market_regime,
        topdown_slots=topdown_slots,
        max_selections=max_selections,
        trigger_weights=trigger_weights,
    )

    return final_result

# How far back to walk when today is not a trading session. A long weekend plus
# a holiday stretch stays inside a week; beyond that something is wrong and we
# should say so rather than silently screening month-old data.
_TRADE_DATE_LOOKBACK_DAYS = 7


def _resolve_trade_date(today_str: str) -> str:
    """Use the local exchange calendar, without guessed fallback sessions."""
    from check_market_day import is_market_day

    day = datetime.datetime.strptime(today_str, "%Y%m%d").date()
    for _ in range(_TRADE_DATE_LOOKBACK_DAYS):
        if is_market_day(day):
            return day.strftime("%Y%m%d")
        day -= datetime.timedelta(days=1)
    raise MarketSnapshotUnavailableError("No local-calendar trading session found")


POCKET_PIVOT_MIN_MARKET_CAP = 500_000_000_000


def _pocket_pivot_observe(trade_date: str, prev_date: str, snapshot: pd.DataFrame,
                          prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame,
                          market_regime: Optional[str]) -> Optional[dict]:
    """Observe the "Pocket Pivot Base" trigger (POCKET_PIVOT_TRIGGER_MODE=observe, default off).

    Runs after selection on the same KIS universe and floors (trade value >= 100억, market cap
    >= 5000억); results go to JSON metadata and the candidate ledger only, never to selection.
    Fail-open: any error returns None and leaves the batch unchanged.
    """
    try:
        from prism_core import pocket_pivot_trigger as ppt
        if ppt.resolve_mode(logger) != "observe":
            return None
        complete = ppt.session_complete("KR", trade_date)
        universe = ppt.observe_universe(snapshot, prev_snapshot, complete=complete,
                                        min_amount=SCREENING_MIN_TRADE_VALUE)
        caps = (pd.to_numeric(cap_df["시가총액"], errors="coerce")
                if cap_df is not None and "시가총액" in cap_df.columns else pd.Series(dtype=float))
        eligible = caps[caps >= POCKET_PIVOT_MIN_MARKET_CAP].index
        universe = universe.loc[universe.index.intersection(eligible)]
        return ppt.run_observe(
            market="KR", batch_trade_date=trade_date,
            signal_date=trade_date if complete else prev_date,
            universe=universe, fetch_history=get_multi_day_ohlcv, names=_get_ticker_name_map(),
            universe_basis={"session_complete": complete, "up_day_prefilter": complete,
                            "min_trade_value_krw": SCREENING_MIN_TRADE_VALUE,
                            "min_market_cap_krw": POCKET_PIVOT_MIN_MARKET_CAP,
                            "market_cap_basis": "batch_cap_df"},
            market_regime=market_regime, log=logger)
    except Exception as exc:  # noqa: BLE001 - observation must never change the batch
        logger.warning("[POCKET-PIVOT] observe unavailable: %s", type(exc).__name__)
        return None


STEADY_LEADER_MIN_MARKET_CAP = 500_000_000_000


def _steady_leader_detect(trade_date: str, prev_date: str, snapshot: pd.DataFrame,
                          prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame):
    """Detect the "꾸준 상승 주도주 눌림" trigger (STEADY_LEADER_TRIGGER_MODE, default off).

    Same KIS universe and floors as the other afternoon triggers (trade value >= 100억, market
    cap >= 5000억), completed daily bars only. Returns (block, universe) or None when off or on
    any error (fail-open: the batch stays unchanged).
    """
    try:
        from prism_core import steady_leader_trigger as slt
        mode = slt.resolve_mode(logger)
        if mode == "off":
            return None
        complete = slt.session_complete("KR", trade_date)
        universe = slt.observe_universe(snapshot, prev_snapshot, complete=complete,
                                        min_amount=SCREENING_MIN_TRADE_VALUE)
        caps = (pd.to_numeric(cap_df["시가총액"], errors="coerce")
                if cap_df is not None and "시가총액" in cap_df.columns else pd.Series(dtype=float))
        eligible = caps[caps >= STEADY_LEADER_MIN_MARKET_CAP].index
        universe = universe.loc[universe.index.intersection(eligible)]
        block = slt.evaluate(
            market="KR", mode=mode, batch_trade_date=trade_date,
            signal_date=trade_date if complete else prev_date,
            universe=universe, fetch_history=get_multi_day_ohlcv, names=_get_ticker_name_map(),
            universe_basis={"session_complete": complete, "up_day_prefilter": complete,
                            "min_trade_value_krw": SCREENING_MIN_TRADE_VALUE,
                            "min_market_cap_krw": STEADY_LEADER_MIN_MARKET_CAP,
                            "market_cap_basis": "batch_cap_df"},
            log=logger)
        return block, universe
    except Exception as exc:  # noqa: BLE001 - the optional trigger must never change the batch
        logger.warning("[STEADY-LEADER] unavailable: %s", type(exc).__name__)
        return None


def _steady_leader_live_merge(final_results: dict, block: dict, snapshot: pd.DataFrame,
                              prev_snapshot: pd.DataFrame, selection_diagnostics: dict) -> dict:
    """Live mode: add at most one T-B pick within the regime's hard cap (fail-open)."""
    try:
        from prism_core import steady_leader_trigger as slt
        cap = selection_diagnostics.get("max_selections")
        if cap is None:
            block["live"] = {"applied": False, "reason": "CAP_UNKNOWN"}
            return final_results
        names = _get_ticker_name_map()

        def pick_frame(ticker, candidate):
            if ticker not in snapshot.index:
                return None
            row = snapshot.loc[[ticker], ["Close", "Volume", "Amount"]].copy()
            prev_close = (pd.to_numeric(prev_snapshot.loc[ticker, "Close"], errors="coerce")
                          if ticker in prev_snapshot.index else float("nan"))
            row["prev_day_change_rate"] = (row["Close"] / prev_close - 1) * 100 if prev_close else float("nan")
            row["stock_name"] = names.get(ticker) or candidate.get("name") or ticker
            for column, value in slt.pick_columns(candidate).items():
                row[column] = value
            return row

        merged, decision = slt.merge_live(final_results, block, max_selections=cap,
                                          pick_frame=pick_frame,
                                          score_column=selection_diagnostics.get("score_column"),
                                          log=logger)
        block["live"] = decision
        slt.unmark_displaced(selection_diagnostics.get("candidate_ledger"),
                             decision.get("displaced_ticker"))
        return merged
    except Exception as exc:  # noqa: BLE001 - keep the regular selection on any error
        logger.warning("[STEADY-LEADER] live merge unavailable: %s", type(exc).__name__)
        block["live"] = {"applied": False, "reason": "ERROR"}
        return final_results


# --- Batch execution function ---
def run_batch(trigger_time: str, log_level: str = "INFO", output_file: str = None, macro_context: dict = None,
              *, watch_batch_ref: str | None = None):
    """
    trigger_time: "morning" or "afternoon"
    log_level: "DEBUG", "INFO", "WARNING", etc. (INFO recommended for production)
    output_file: JSON file path to save results (optional)
    """
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    ch.setLevel(numeric_level)
    logger.info(f"Log level: {log_level.upper()}")

    today_str = datetime.datetime.today().strftime("%Y%m%d")
    trade_date = _resolve_trade_date(today_str)
    logger.info(f"Batch reference trading date: {trade_date}")
    quality_snapshot = trigger_quality.load_trigger_quality("KR", trade_date)
    trigger_quality.log_snapshot(quality_snapshot, logger)

    market_data = load_market_snapshot_bundle(trade_date)
    snapshot = market_data.snapshot
    prev_snapshot = market_data.prev_snapshot
    prev_date = market_data.prev_date
    cap_df = market_data.cap_df
    from observability import candidate_ledger as _ledger
    _ledger.save_screening_inputs({"snapshot": snapshot, "prev_snapshot": prev_snapshot, "cap": cap_df},
                                  market="KR", trade_date=trade_date, mode=trigger_time, log=logger,
                                  run_id=(_run_id := datetime.datetime.now().isoformat(timespec="seconds")))
    from prism_core.market_intelligence import optional_participation
    market_participation = optional_participation(snapshot, prev_snapshot, "KR", trade_date)
    # Observation for the alert's theme brief; never feeds candidate selection.
    try:
        from prism_core.kr_market_movers import market_movers
        movers = market_movers(snapshot, prev_snapshot, cap_df, _get_ticker_name_map())
    except Exception as exc:  # noqa: BLE001 - optional observation must not stop screening
        logger.warning("Market movers unavailable: %s", type(exc).__name__)
        movers = []
    logger.debug(f"Previous trading date: {prev_date}")
    logger.debug(f"Market cap data stock count: {len(cap_df)}")

    if trigger_time == "morning":
        logger.info("=== Morning batch execution ===")
        # Execute morning triggers - pass cap_df
        res1 = trigger_morning_volume_surge(trade_date, snapshot, prev_snapshot, cap_df)
        res2 = trigger_morning_gap_up_momentum(trade_date, snapshot, prev_snapshot, cap_df)
        res3 = trigger_morning_value_to_cap_ratio(trade_date, snapshot, prev_snapshot, cap_df)
        triggers = {"거래량 급증 상위주": res1, "갭 상승 모멘텀 상위주": res2, "시총 대비 집중 자금 유입 상위주": res3}
    elif trigger_time == "afternoon":
        logger.info("=== Afternoon batch execution ===")
        # Execute afternoon triggers - pass cap_df
        res1 = trigger_afternoon_daily_rise_top(trade_date, snapshot, prev_snapshot, cap_df)
        res2 = trigger_afternoon_closing_strength(trade_date, snapshot, prev_snapshot, cap_df)
        res3 = trigger_afternoon_volume_surge_flat(trade_date, snapshot, prev_snapshot, cap_df)
        triggers = {"일중 상승률 상위주": res1, "마감 강도 상위주": res2, "거래량 증가 상위 횡보주": res3}
    else:
        logger.error("Invalid trigger_time value. Please enter 'morning' or 'afternoon'.")
        return

    # === New triggers: active based on market regime ===
    if macro_context:
        # #289: Macro sector trigger now active in ALL regimes (incl. strong_bull) so that
        # sector leaders surface even in surging markets; downstream RS/extension blend
        # re-ranks them to favor non-extended leaders.
        res_macro = trigger_macro_sector_leader(trade_date, snapshot, prev_snapshot, cap_df, macro_context)
        if not res_macro.empty:
            triggers["매크로 섹터 리더"] = res_macro
            logger.info(f"매크로 섹터 리더: {len(res_macro)} candidates")

        # Contrarian value is not called since 2026-12-05 (0 buys of 26 candidates in 11 months; no edge
        # over the near-high control in a 5-year price replay). trigger_contrarian_value stays for a one-block revert.

    # Log results by trigger
    for name, df in triggers.items():
        if df.empty:
            logger.info(f"{name}: No stocks meet the criteria.")
        else:
            logger.info(f"{name} detected stocks ({len(df)} stocks):")
            for ticker in df.index:
                stock_name = df.loc[ticker, "stock_name"] if "stock_name" in df.columns else ""
                logger.info(f"- {ticker} ({stock_name})")

            # Output detailed information only at debug level
            logger.debug(f"Detailed information:\n{df}\n{'-'*40}")

    # Final selection results
    selection_diagnostics = {}
    final_results = select_final_tickers(
        triggers,
        trade_date=trade_date,
        macro_context=macro_context,
        trigger_mode=trigger_time,
        trigger_weights=quality_snapshot.weights,
        selection_diagnostics=selection_diagnostics,
    )
    selection_record = selection_diagnostics.get("trigger_quality")
    trigger_quality.emit_selection_record(selection_record, market="KR", trade_date=trade_date,
                                          trigger_mode=trigger_time, log=logger)

    # "꾸준 상승 주도주 눌림" (default off). observe: metadata + ledger only. live: at most one
    # pick joins final_results within the regime's hard cap, before the ledger is written.
    steady = (_steady_leader_detect(trade_date, prev_date, snapshot, prev_snapshot, cap_df)
              if trigger_time == "afternoon" else None)
    steady_block = steady[0] if steady else None
    if steady_block and steady_block["mode"] == "live":
        final_results = _steady_leader_live_merge(final_results, steady_block, snapshot,
                                                  prev_snapshot, selection_diagnostics)
    try:
        from observability import candidate_ledger
        candidate_ledger.record(selection_diagnostics.get("candidate_ledger"), market="KR",
                                trade_date=trade_date, mode=trigger_time, log=logger,
                                market_regime=(macro_context or {}).get("market_regime"), run_id=_run_id)
    except Exception as exc:  # noqa: BLE001 - observation must not stop screening
        logger.warning("Candidate ledger unavailable: %s", type(exc).__name__)
    if steady_block:
        from prism_core import steady_leader_trigger as _slt
        _slt.record_ledger(steady_block, universe=steady[1], market="KR",
                           market_regime=(macro_context or {}).get("market_regime"), log=logger)

    # Observation only (default off): never enters final_results or selection.
    pocket_pivot_block = (
        _pocket_pivot_observe(trade_date, prev_date, snapshot, prev_snapshot, cap_df,
                              (macro_context or {}).get("market_regime"))
        if trigger_time == "afternoon" else None)

    # Optional research observes final selection, including an empty candidate set.
    if watch_batch_ref:
        try:
            from observability.oneil_watchlist import observe_batch
            observe_batch(final_results, trade_date, watch_batch_ref, market="KR",
                          regime_context=macro_context)
        except Exception:  # noqa: BLE001 - optional research cannot affect selection
            logger.warning("Optional KR watchlist SHADOW unavailable")

    # Save results as JSON (if requested)
    if output_file:
        import json

        # Include detailed information of selected stocks
        output_data = {}

        # Process by trigger type
        for trigger_type, stocks_df in final_results.items():
            if not stocks_df.empty:
                if trigger_type not in output_data:
                    output_data[trigger_type] = []

                for ticker in stocks_df.index:
                    stock_info = {
                        "code": ticker,
                        "name": stocks_df.loc[ticker, "stock_name"] if "stock_name" in stocks_df.columns else "",
                        "current_price": float(stocks_df.loc[ticker, "Close"]) if "Close" in stocks_df.columns else 0,
                        "change_rate": float(stocks_df.loc[ticker, "prev_day_change_rate"]) if "prev_day_change_rate" in stocks_df.columns else 0,
                        "volume": int(stocks_df.loc[ticker, "Volume"]) if "Volume" in stocks_df.columns else 0,
                        "trade_value": float(stocks_df.loc[ticker, "Amount"]) if "Amount" in stocks_df.columns else 0,
                    }

                    # Add trigger type specific data
                    if "volume_increase_rate" in stocks_df.columns and trigger_type == "거래량 급증 상위주":
                        stock_info["volume_increase"] = float(stocks_df.loc[ticker, "volume_increase_rate"])
                    elif "gap_up_rate" in stocks_df.columns:
                        stock_info["gap_rate"] = float(stocks_df.loc[ticker, "gap_up_rate"])
                    elif "trade_value_ratio" in stocks_df.columns:
                        stock_info["trade_value_ratio"] = float(stocks_df.loc[ticker, "trade_value_ratio"])
                        stock_info["market_cap"] = float(stocks_df.loc[ticker, "시가총액"])
                    elif "closing_strength" in stocks_df.columns:
                        stock_info["closing_strength"] = float(stocks_df.loc[ticker, "closing_strength"])

                    # Export descriptive evidence separately from unknown scenario fields.
                    if "screening_price_evidence" in stocks_df.columns:
                        evidence = stocks_df.at[ticker, "screening_price_evidence"]
                        stock_info["screening_price_evidence"] = evidence if isinstance(evidence, dict) else None
                    if "agent_fit_score" in stocks_df.columns:
                        for field in ("agent_fit_score", "risk_reward_ratio", "stop_loss_pct",
                                      "stop_loss_price", "target_price"):
                            stock_info[field] = None
                    stock_info["screening_score_version"] = (
                        "momentum_rs_extension_v2" if "final_score" in stocks_df.columns
                        else "trigger_native_unblended"
                    )
                    if "final_score" in stocks_df.columns:
                        stock_info["final_score"] = float(stocks_df.loc[ticker, "final_score"])

                    # #289: observability — RS + extension signals
                    if "rs_score" in stocks_df.columns:
                        stock_info["rs_score"] = float(stocks_df.loc[ticker, "rs_score"])
                        stock_info["rs_relative"] = float(stocks_df.loc[ticker, "rs_relative"]) if "rs_relative" in stocks_df.columns else 0
                    if "extension_score" in stocks_df.columns:
                        stock_info["extension_score"] = float(stocks_df.loc[ticker, "extension_score"])
                        stock_info["extension_in_adr"] = float(stocks_df.loc[ticker, "extension_in_adr"]) if "extension_in_adr" in stocks_df.columns else 0

                    if "SelectionChannel" in stocks_df.columns:
                        stock_info["selection_channel"] = str(stocks_df.loc[ticker, "SelectionChannel"])
                    stock_info["trigger_quality_weight"] = quality_snapshot.weight(trigger_type)
                    if "steady_leader_signal_date" in stocks_df.columns:
                        from prism_core.steady_leader_trigger import export_fields
                        stock_info["steady_leader"] = export_fields(stocks_df.loc[ticker])

                    if "liquidity_lane" in stocks_df.columns:
                        stock_info["liquidity_lane"] = str(stocks_df.loc[ticker, "liquidity_lane"])
                        stock_info["liquidity_lane_rank"] = int(stocks_df.loc[ticker, "liquidity_lane_rank"])
                        stock_info["liquidity_floor"] = float(stocks_df.loc[ticker, "liquidity_floor"])
                        _ceiling = stocks_df.loc[ticker, "liquidity_ceiling"]
                        stock_info["liquidity_ceiling"] = None if pd.isna(_ceiling) else float(_ceiling)

                    output_data[trigger_type].append(stock_info)

        # Derive hybrid metadata from final_results
        _market_regime = macro_context.get("market_regime", "sideways") if macro_context else None
        _primary_trend_regime = macro_context.get("primary_trend_regime") if macro_context else None
        _effective_entry_regime = macro_context.get("effective_entry_regime") if macro_context else None
        _swing_state = macro_context.get("swing_state") if macro_context else None
        _topdown_slots, _bottomup_slots = _get_regime_slots(_market_regime) if _market_regime else (0, 3)
        _topdown_count = sum(
            1 for _, stocks_df in final_results.items()
            for ticker in stocks_df.index
            if "SelectionChannel" in stocks_df.columns and stocks_df.loc[ticker, "SelectionChannel"] == "top-down"
        )
        _bottomup_count = sum(
            1 for _, stocks_df in final_results.items()
            for ticker in stocks_df.index
            if "SelectionChannel" not in stocks_df.columns or stocks_df.loc[ticker, "SelectionChannel"] == "bottom-up"
        )

        # Add execution time and metadata
        output_data["metadata"] = {
            **({"market_participation": market_participation} if market_participation else {}),
            **({"market_movers": {"prev_date": prev_date, "rows": movers}} if movers else {}),
            "run_time": datetime.datetime.now().isoformat(),
            "trigger_mode": trigger_time,
            "trade_date": trade_date,
            "selection_mode": "hybrid",
            "lookback_days": 10,
            "selection_strategy": "hybrid_topdown_bottomup" if macro_context else "pure_bottomup",
            "market_regime": _market_regime,
            "primary_trend_regime": _primary_trend_regime or _market_regime,
            "effective_entry_regime": _effective_entry_regime or _market_regime,
            "swing_state": _swing_state,
            "topdown_slots": _topdown_slots,
            "bottomup_slots": _bottomup_slots,
            "topdown_count": _topdown_count,
            "bottomup_count": _bottomup_count,
            "emerging_liquidity_min_trade_value": EMERGING_LIQUIDITY_MIN_TRADE_VALUE,
            "emerging_liquidity_max_candidates": EMERGING_LIQUIDITY_MAX_CANDIDATES,
            "trigger_quality": {**quality_snapshot.to_metadata(),
                                **({"selection": selection_record} if selection_record else {})},
            **({"pocket_pivot_observe": pocket_pivot_block} if pocket_pivot_block else {}),
            **({"steady_leader": steady_block} if steady_block else {}),
        }

        # Save JSON file
        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(output_data, f, ensure_ascii=False, indent=2)

        logger.info(f"Selection results saved to {output_file}.")

    return final_results

if __name__ == "__main__":
    # Usage: python trigger_batch.py morning [DEBUG|INFO|...] [--output filepath]
    import argparse

    parser = argparse.ArgumentParser(description="Execute trigger batch")
    parser.add_argument("mode", help="Execution mode (morning or afternoon)")
    parser.add_argument("log_level", nargs="?", default="INFO", help="Logging level")
    parser.add_argument("--output", help="JSON file path to save results")

    args = parser.parse_args()

    run_batch(args.mode, args.log_level, args.output)
