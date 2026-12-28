#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
US Trigger Batch System

Surge stock detection system for US market.
Adapted from Korean trigger_batch.py for US market characteristics.

Key Differences from Korean Version:
- Data source: yfinance (vs pykrx)
- Market cap: disabled for legacy indices; explicit threshold for opt-in listed stocks
- Trading value filter: $50M USD (vs 100억 KRW)
- Change rate filter: 20% max (same)
- Market hours: 09:30-16:00 EST (vs 09:00-15:30 KST)

Usage:
    python prism-us/us_trigger_batch.py morning INFO --output trigger_results_us.json
    python prism-us/us_trigger_batch.py afternoon INFO --output trigger_results_us.json
"""

from dotenv import load_dotenv
load_dotenv()

import sys
import os
import datetime
import logging
import json
from zoneinfo import ZoneInfo
import pandas as pd
import numpy as np

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cores.us_surge_detector import (
    get_snapshot,
    get_previous_snapshot,
    get_batched_snapshot_pair,
    get_multi_day_ohlcv,
    get_market_cap_df,
    get_major_tickers,
    get_nearest_business_day,
    apply_absolute_filters,
    normalize_and_score,
    enhance_dataframe,
)
from cores.rs_rating import oneil_weighted_return, percentile_ratings
from cores.kis_us_market_screen import fetch_exact_daily_bars, fetch_market_screen
from prism_core.screening_price_evidence import build_screening_price_evidence
from prism_core.ohlcv_shape import normalize_single_ticker_ohlcv
from prism_core import trigger_quality

# Logger setup
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
ch = logging.StreamHandler()
formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
ch.setFormatter(formatter)
if not logger.handlers:
    logger.addHandler(ch)


# Legacy trigger widths are descriptive proxy assumptions, not executable buy criteria.
TRIGGER_CRITERIA = {
    "Volume Surge Top": {"rr_target": 1.2, "sl_max": 0.05},
    "Gap Up Momentum Top": {"rr_target": 1.2, "sl_max": 0.05},
    "Intraday Rise Top": {"rr_target": 1.2, "sl_max": 0.05},
    "Closing Strength Top": {"rr_target": 1.3, "sl_max": 0.05},
    "Value-to-Cap Ratio Top": {"rr_target": 1.3, "sl_max": 0.05},
    "Volume Surge Sideways": {"rr_target": 1.5, "sl_max": 0.07},
    "Macro Sector Leader": {"rr_target": 1.3, "sl_max": 0.07},
    "Contrarian Value Pick": {"rr_target": 1.5, "sl_max": 0.08},
    # T-B (2026-10-22): 0.05 = the tightest regime max loss (cores/buy_gate.REGIME_RULES 5-7%), so
    # this proxy is never wider than any regime cap. The natural MA20 x 0.99 stop is often wider.
    "Steady Leader Pullback": {"rr_target": 1.3, "sl_max": 0.05},
    "default": {"rr_target": 1.5, "sl_max": 0.07}
}

# Expanded common-stock universe baseline. The user approved $1B as the
# quality floor; environment overrides remain explicit and observable.
DEFAULT_US_SCREENING_UNIVERSE = "listed_common"
DEFAULT_US_MIN_MARKET_CAP_USD = 1_000_000_000

# Trading value floor: $50M USD for every trigger and the universe pre-filter.
# Issue #822 replay (298 sessions): at $50M the names that entered each
# trigger's top-3 matched the names they displaced (30-session +3.5% vs +3.5%),
# while $20M/$30M floors added $30M-$50M names that lagged in both halves.
MIN_TRADING_VALUE = 50_000_000
MORNING_TARGET_CANDIDATES = 3
MARKET_CAP_MIN_COVERAGE = 0.8
# KIS market screen (#822): price only the names KIS already shows near the
# trading-value floor. Measured 2026-09-28 09:50 ET: KIS turnover was a median
# 0.64x of yfinance's Close*Volume for the same names, so the shortlist keeps a
# wide margin (30% of the floor); pricing a few more names costs seconds. The
# screen is used only if it holds the index members it should hold.
KIS_SHORTLIST_AMOUNT_FRACTION = 0.3
KIS_SCREEN_MIN_INDEX_COVERAGE = 0.97
# Eligibility metadata (#822): with the whole market priced, ~900 names clear the
# floor and a sequential 300 s .info pass could not finish (2026-09-29: 145 names
# excluded, alphabetically late). Classification fields rarely change, so they
# are reused for 7 days; market cap comes from the KIS screen when present.
METADATA_BUDGET_SECONDS = 300
METADATA_WORKERS = 4
ELIGIBILITY_CACHE_TTL = datetime.timedelta(days=7)
ELIGIBILITY_CAP_TTL = datetime.timedelta(days=1)
ELIGIBILITY_METADATA_FIELDS = ('quoteType', 'exchange', 'currency', 'longName', 'shortName', 'sector',
                               'industry', 'fundFamily', 'legalType', 'category', 'marketCap')
MARKET_CAP_MAX_WORKERS = 8

_SNAPSHOT_NUMERIC_COLUMNS = ("Open", "High", "Low", "Close", "Volume", "Amount")


def _sanitize_numeric_snapshot(frame: pd.DataFrame, *, source: str) -> pd.DataFrame:
    """Drop malformed ticker rows instead of letting nested yfinance cells abort a batch."""
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame()
    missing = [column for column in _SNAPSHOT_NUMERIC_COLUMNS if column not in frame]
    if missing:
        logger.warning(
            "[SNAPSHOT-SANITIZE] source=%s missing_columns=%s",
            source,
            ",".join(missing),
        )
        return pd.DataFrame()

    clean = frame.loc[~frame.index.duplicated(keep="last")].copy()
    invalid = pd.Series(False, index=clean.index)
    nested_types = (pd.Series, pd.DataFrame, np.ndarray, list, tuple, dict, set)
    for column in _SNAPSHOT_NUMERIC_COLUMNS:
        values = clean[column]
        if not isinstance(values, pd.Series):
            logger.warning(
                "[SNAPSHOT-SANITIZE] source=%s duplicate_column=%s",
                source,
                column,
            )
            return pd.DataFrame()
        scalar_values = values.map(
            lambda value: np.nan if isinstance(value, nested_types) else value
        )
        numeric = pd.to_numeric(scalar_values, errors="coerce")
        invalid |= numeric.isna() | ~np.isfinite(numeric)
        clean.loc[:, column] = numeric

    if invalid.any():
        logger.warning(
            "[SNAPSHOT-SANITIZE] source=%s dropped_rows=%d total_rows=%d",
            source,
            int(invalid.sum()),
            len(clean),
        )
    return clean.loc[~invalid].copy()


def _aligned_trigger_inputs(
    snapshot: pd.DataFrame, prev_snapshot: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame]:
    current = _sanitize_numeric_snapshot(snapshot, source="current")
    previous = _sanitize_numeric_snapshot(prev_snapshot, source="previous")
    if current.empty or previous.empty:
        return pd.DataFrame(), pd.DataFrame()
    common = current.index.intersection(previous.index)
    if common.empty:
        return pd.DataFrame(), pd.DataFrame()
    return current.loc[common].copy(), previous.loc[common].copy()


def _run_trigger_fail_open(name: str, trigger, *args, _diagnostics=None, **kwargs) -> pd.DataFrame:
    """Isolate one trigger failure so other triggers and the batch keep running."""
    try:
        result = trigger(*args, **kwargs)
        return result if isinstance(result, pd.DataFrame) else pd.DataFrame()
    except Exception as error:  # noqa: BLE001 - explicit batch fail-open boundary
        if _diagnostics is not None:
            _diagnostics.append({'trigger': name, 'error_type': type(error).__name__})
        logger.exception(
            "[TRIGGER-FAIL-OPEN] trigger=%s error=%s",
            name,
            type(error).__name__,
        )
        return pd.DataFrame()

# --- #289 KR 다주 상대강도 스크리닝 US 이식 ---
# Multi-week relative-strength lookback (trading days, ~3 months).
SCREENING_SIGNAL_LOOKBACK_DAYS = 60
# O'Neil 다개월 RS Rating 히스토리 (252일 + 버퍼, Phase B SHADOW-gate).
RS_RATING_LOOKBACK_DAYS = 260

# Extension (overheating) thresholds, measured in ADR units above MA20.
EXTENSION_ADR_T_LOW = 2.0    # <= : healthy (near base) → no penalty (score 1.0)
EXTENSION_ADR_T_HIGH = 6.0   # >= : climax / extended → full penalty (score 0.0)

# Regime-aware weights for FinalScore: (composite/momentum, RS, extension).
# Each component is 0~1 and weights sum to 1.0 → FinalScore stays in 0~1.
# The unearned constant agent-fit term is removed; remaining weights are renormalized.
# KR #289 기본값 미러 (trigger_batch.py REGIME_SCORE_WEIGHTS).
REGIME_SCORE_WEIGHTS = {
    "strong_bull":   (0.20 / 0.65, 0.30 / 0.65, 0.15 / 0.65),  # bull: emphasize RS (leaders), lighten extension
    "moderate_bull": (0.25 / 0.65, 0.20 / 0.65, 0.20 / 0.65),
    "sideways":      (0.20 / 0.65, 0.15 / 0.65, 0.30 / 0.65),  # calm: heavier extension penalty (chasing worst here)
    "moderate_bear": (0.15 / 0.65, 0.15 / 0.65, 0.35 / 0.65),
    "strong_bear":   (0.15 / 0.65, 0.15 / 0.65, 0.35 / 0.65),
}
_DEFAULT_SCORE_WEIGHTS = REGIME_SCORE_WEIGHTS["sideways"]  # KR #289 default mirror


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
                                lookback_days: int = SCREENING_SIGNAL_LOOKBACK_DAYS,
                                quality_capture: dict = None,
                                expected_completed_session: str = None) -> dict:
    """#289: Compute O'Neil-style screening signals from a single multi-week OHLCV fetch.

    Intentionally independent of calculate_agent_fit_metrics so the agent's 10-day
    descriptive high-window lookback remains independent of RS history.

    Uses US data source (yfinance via get_multi_day_ohlcv from cores.us_surge_detector).
    On fetch failure returns safe defaults: extension_score=1.0, return_nd=0.0
    (rs_score fallback=0.5 applied at call site via min-max normalization sentinel).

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
    if quality_capture is not None:
        try:
            from prism_core.screening_quality import build_screening_quality_context
            quality_capture[ticker] = build_screening_quality_context(
                df260, trade_date, expected_completed_session=expected_completed_session)
        except Exception:
            # Optional observation must never affect scores or abort selection.
            quality_capture[ticker] = {
                'schema_version': 'screening_quality_context_v1', 'status': 'MISSING',
                'requested_trade_date': f'{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:8]}',
                'reason': 'capture_error', 'scoring_applied': False,
                'compatibility_status': 'NEEDS_SCENARIO',
            }
    if df260.empty:
        return result

    # O'Neil 다개월 RS Rating (Phase B SHADOW-gate): 260일 전체 종가 사용.
    if "Close" in df260.columns:
        cl260 = df260["Close"][df260["Close"] > 0]
        result["oneil_raw"] = oneil_weighted_return(cl260)

    # 60일 구간 슬라이싱 (return_nd / MA20 / ADR extension 계산용).
    df = df260.tail(lookback_days)
    if len(df) < 5:
        return result

    # US data source (yfinance) always uses capitalized English column names
    high_col = "High"
    low_col = "Low"
    close_col = "Close"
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


def calculate_agent_fit_metrics(ticker: str, current_price: float, trade_date: str,
                                lookback_days: int = 10, trigger_type: str = None) -> dict:
    """Collect descriptive window evidence; screening does not define a trade scenario.

    Compatibility scenario fields are unknown, not zero or fabricated targets.
    The fixed-width headroom proxy is descriptive only and never enters ranking.
    """
    criteria = TRIGGER_CRITERIA.get(trigger_type, TRIGGER_CRITERIA["default"])
    empty_evidence = build_screening_price_evidence(current_price, [], criteria["sl_max"], trade_date)
    multi_day_df = (get_multi_day_ohlcv(ticker, trade_date, lookback_days)
                    if empty_evidence["reference_price"] is not None else pd.DataFrame())
    multi_day_df = normalize_single_ticker_ohlcv(multi_day_df, ticker)
    high_col = "High"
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


def score_candidates_by_agent_criteria(candidates_df: pd.DataFrame, trade_date: str,
                                       lookback_days: int = 10, trigger_type: str = None) -> pd.DataFrame:
    """
    Attach descriptive evidence and unknown scenario fields to candidates.

    Args:
        candidates_df: Candidate DataFrame (index: ticker, must have Close column)
        trade_date: Reference trading date
        lookback_days: Number of past trading days
        trigger_type: Trigger type for differentiated criteria

    Returns:
        DataFrame with descriptive evidence and null scenario fields
    """
    if candidates_df.empty:
        return candidates_df

    result_df = candidates_df.copy()

    # Compatibility fields stay unknown until the actual buy scenario exists.
    result_df["StopLossPrice"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["TargetPrice"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["StopLossPct"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["RiskRewardRatio"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["AgentFitScore"] = pd.Series(None, index=result_df.index, dtype=object)
    result_df["screening_price_evidence"] = pd.Series(None, index=result_df.index, dtype=object)

    for ticker in result_df.index:
        current_price = result_df.loc[ticker, "Close"]
        # Ensure current_price is a scalar (not Series)
        if hasattr(current_price, 'item'):
            current_price = current_price.item()
        elif hasattr(current_price, 'iloc'):
            current_price = current_price.iloc[0]
        metrics = calculate_agent_fit_metrics(ticker, float(current_price), trade_date,
                                             lookback_days, trigger_type)

        result_df.loc[ticker, "StopLossPrice"] = metrics["stop_loss_price"]
        result_df.loc[ticker, "TargetPrice"] = metrics["target_price"]
        result_df.loc[ticker, "StopLossPct"] = metrics["stop_loss_pct"]
        result_df.loc[ticker, "RiskRewardRatio"] = metrics["risk_reward_ratio"]
        result_df.loc[ticker, "AgentFitScore"] = metrics["agent_fit_score"]
        result_df.at[ticker, "screening_price_evidence"] = metrics.get("screening_price_evidence")

    return result_df


# === Morning Triggers (Market Open Snapshot) ===

def _drop_below_previous_close(snap: pd.DataFrame, trade_date: str, trigger: str) -> None:
    """Log rows closing below the previous close that a trigger is about to exclude."""
    below = snap["DailyChange"] < 0.0
    rejected = int(below.sum())
    if rejected:
        logger.info(
            "[SCREENING-FILTER] market=US trigger=%s trade_date=%s reason=close_below_previous_close "
            "rejected=%d sample=%s",
            trigger, trade_date, rejected, ",".join(str(t) for t in snap.index[below][:20]),
        )


def trigger_morning_volume_surge(trade_date: str, snapshot: pd.DataFrame,
                                 prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                 top_n: int = 10) -> pd.DataFrame:
    """
    [Morning Trigger 1] Volume Surge Top
    - Absolute criteria: Min trading value $50M + 20% of market average volume
    - Additional filter: Volume increase >= 30%
    - Composite score: Volume increase rate (60%) + Absolute volume (40%)
    - Secondary filter: Only rising stocks (current > open)
    - Market cap filter: >= $20B USD
    """
    logger.debug("trigger_morning_volume_surge started")

    snap, prev = _aligned_trigger_inputs(snapshot, prev_snapshot)
    if snap.empty:
        return pd.DataFrame()

    # Market cap merge (for scoring, no minimum filter)
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["MarketCap"]], left_index=True, right_index=True, how="inner")
        logger.debug(f"After market cap merge: {len(snap)} stocks")

    # Absolute filters
    snap = apply_absolute_filters(snap, min_value=MIN_TRADING_VALUE)

    # Volume ratio calculation
    snap["VolumeRatio"] = snap["Volume"] / prev["Volume"].replace(0, np.nan)
    snap["VolumeIncreaseRate"] = (snap["VolumeRatio"] - 1) * 100

    # Change rate calculations
    snap["IntradayChange"] = (snap["Close"] / snap["Open"] - 1) * 100
    snap["DailyChange"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100

    # v1.16.6: Max change rate filter (20%)
    snap = snap[snap["DailyChange"] <= 20.0]

    snap["IsRising"] = snap["Close"] > snap["Open"]

    # A gap-down bounce is "rising" against the open while still trading below
    # the previous close (STX -11.5% on 2026-10-02).  A volume surge on a down
    # day is distribution, not the momentum this trigger looks for.
    _drop_below_previous_close(snap, trade_date, "morning_volume_surge")
    snap = snap[snap["DailyChange"] >= 0.0]

    # Volume increase >= 30% filter
    snap = snap[snap["VolumeIncreaseRate"] >= 30.0]

    if snap.empty:
        logger.debug("trigger_morning_volume_surge: No volume surge stocks")
        return pd.DataFrame()

    # Primary filter: Composite score top N
    scored = normalize_and_score(snap, "VolumeIncreaseRate", "Volume", 0.6, 0.4)
    candidates = scored.head(top_n)

    # Secondary filter: Only rising stocks
    result = candidates[candidates["IsRising"]].copy()

    if result.empty:
        logger.debug("trigger_morning_volume_surge: No qualifying stocks")
        return pd.DataFrame()

    logger.debug(f"Volume surge detected: {len(result)} stocks")
    return enhance_dataframe(result.sort_values("CompositeScore", ascending=False).head(10))


def trigger_morning_gap_up_momentum(trade_date: str, snapshot: pd.DataFrame,
                                    prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                    top_n: int = 15) -> pd.DataFrame:
    """
    [Morning Trigger 2] Gap Up Momentum Top
    - Absolute criteria: Min trading value $50M
    - Composite score: Gap up rate (50%) + Intraday change (30%) + Trading value (20%)
    - Secondary filter: Only stocks maintaining momentum (close > open)
    - Market cap filter: >= $20B USD
    """
    logger.debug("trigger_morning_gap_up_momentum started")

    snap, prev = _aligned_trigger_inputs(snapshot, prev_snapshot)
    if snap.empty:
        return pd.DataFrame()

    # Market cap merge (for scoring, no minimum filter)
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["MarketCap"]], left_index=True, right_index=True, how="inner")
        logger.debug(f"After market cap merge: {len(snap)} stocks")

    # Absolute filters
    snap = apply_absolute_filters(snap, min_value=MIN_TRADING_VALUE)

    # Gap up calculation
    if snap.empty:
        return pd.DataFrame()
    prev = prev.loc[snap.index]
    snap["GapUpRate"] = (snap["Open"] / prev["Close"] - 1) * 100
    snap["IntradayChange"] = (snap["Close"] / snap["Open"] - 1) * 100
    snap["DailyChange"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100
    snap["MomentumContinuing"] = snap["Close"] > snap["Open"]

    # Primary filter: Gap up >= 1%, Daily change <= 15%
    snap = snap[(snap["GapUpRate"] >= 1.0) & (snap["DailyChange"] <= 15.0)]

    if snap.empty:
        logger.debug("trigger_morning_gap_up_momentum: No gap up stocks")
        return pd.DataFrame()

    # Composite score calculation
    for col in ["GapUpRate", "IntradayChange", "Amount"]:
        col_max = snap[col].max()
        col_min = snap[col].min()
        col_range = col_max - col_min if col_max > col_min else 1
        snap[f"{col}_norm"] = (snap[col] - col_min) / col_range

    snap["CompositeScore"] = (
        snap["GapUpRate_norm"] * 0.5 +
        snap["IntradayChange_norm"] * 0.3 +
        snap["Amount_norm"] * 0.2
    )

    candidates = snap.sort_values("CompositeScore", ascending=False).head(top_n)

    # Secondary filter: Momentum continuing stocks only
    result = candidates[candidates["MomentumContinuing"]].copy()

    if result.empty:
        logger.debug("trigger_morning_gap_up_momentum: No qualifying stocks")
        return pd.DataFrame()

    result["TotalMomentum"] = result["GapUpRate"] + result["IntradayChange"]

    logger.debug(f"Gap up momentum detected: {len(result)} stocks")
    return enhance_dataframe(result.sort_values("CompositeScore", ascending=False).head(10))


def trigger_morning_value_to_cap_ratio(trade_date: str, snapshot: pd.DataFrame,
                                       prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                       top_n: int = 10,
                                       exclude_tickers: set[str] | None = None) -> pd.DataFrame:
    """
    [Morning Trigger 3] Value-to-Cap Ratio Top (Concentrated Capital Inflow)
    - Absolute criteria: Min trading value $50M
    - Composite score: Trading value ratio (70%) + Intraday change (30%)
    - Secondary filter: Only rising stocks at or above the previous close
    """
    logger.info("Value-to-Cap ratio analysis started")

    # Validation - cap_df is required for value-to-cap ratio calculation
    if cap_df is None:
        logger.warning("Value-to-Cap ratio skipped: Market cap data not available (cap_df is None)")
        return pd.DataFrame()

    if snapshot.empty or prev_snapshot.empty or cap_df.empty:
        logger.error("Input data is empty")
        return pd.DataFrame()

    if 'MarketCap' not in cap_df.columns:
        logger.error(f"MarketCap column not found. Columns: {list(cap_df.columns)}")
        return pd.DataFrame()

    try:
        clean_snapshot, clean_previous = _aligned_trigger_inputs(
            snapshot, prev_snapshot
        )
        if clean_snapshot.empty:
            return pd.DataFrame()

        # Merge market cap data
        merged = clean_snapshot.merge(cap_df[["MarketCap"]], left_index=True, right_index=True, how="inner").copy()
        logger.info(f"Merged data: {len(merged)} stocks")

        # Common stocks with previous day
        common = merged.index.intersection(clean_previous.index)
        if len(common) == 0:
            logger.error("No common stocks")
            return pd.DataFrame()

        merged = merged.loc[common].copy()
        prev = clean_previous.loc[common].copy()

        # Absolute filters
        merged = apply_absolute_filters(merged, min_value=MIN_TRADING_VALUE)
        if merged.empty:
            return pd.DataFrame()

        if exclude_tickers:
            merged = merged[~merged.index.isin(exclude_tickers)].copy()
            if merged.empty:
                return pd.DataFrame()

        # Trading value / Market cap ratio
        merged["ValueCapRatio"] = (merged["Amount"] / merged["MarketCap"]) * 100

        # Change rate calculations
        merged["IntradayChange"] = (merged["Close"] / merged["Open"] - 1) * 100
        merged["DailyChange"] = ((merged["Close"] - prev["Close"]) / prev["Close"]) * 100
        merged["IsRising"] = merged["Close"] > merged["Open"]

        # Same distribution-day rule as volume surge and the KR mirror (#878).
        _drop_below_previous_close(merged, trade_date, "morning_value_to_cap")
        # v1.16.6: Max change rate filter (20%)
        merged = merged[(merged["DailyChange"] >= 0.0) & (merged["DailyChange"] <= 20.0)]
        if merged.empty:
            return pd.DataFrame()

        # Composite score
        for col in ["ValueCapRatio", "IntradayChange"]:
            col_max = merged[col].max()
            col_min = merged[col].min()
            col_range = col_max - col_min if col_max > col_min else 1
            merged[f"{col}_norm"] = (merged[col] - col_min) / col_range

        # No absolute trade-value term (KR mirror: mega caps topped this ratio trigger, 2026-12-09).
        merged["CompositeScore"] = (
            merged["ValueCapRatio_norm"] * 0.7 +
            merged["IntradayChange_norm"] * 0.3
        )

        # Capacity fill must return up to ``top_n`` usable rows, not take a
        # mixed top-N and then discover that bearish rows consumed the quota.
        result = (
            merged[merged["IsRising"]]
            .sort_values("CompositeScore", ascending=False)
            .head(top_n)
            .copy()
        )

        if result.empty:
            return pd.DataFrame()

        logger.info(f"Analysis complete: {len(result)} stocks selected")
        return enhance_dataframe(result.sort_values("CompositeScore", ascending=False).head(10))

    except Exception as e:
        logger.error(f"Error in value-to-cap analysis: {e}")
        import traceback
        logger.debug(traceback.format_exc())
        return pd.DataFrame()


# === Afternoon Triggers (Market Close Snapshot) ===

def trigger_afternoon_daily_rise_top(trade_date: str, snapshot: pd.DataFrame,
                                     prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                     top_n: int = 15) -> pd.DataFrame:
    """
    [Afternoon Trigger 1] Intraday Rise Top
    - Absolute criteria: Min trading value $50M
    - Composite score: Intraday change (60%) + Trading value (40%)
    - Additional filter: Change rate >= 3%
    - Market cap filter: >= $20B USD
    """
    logger.debug("trigger_afternoon_daily_rise_top started")

    snap, prev = _aligned_trigger_inputs(snapshot, prev_snapshot)
    if snap.empty:
        return pd.DataFrame()

    # Market cap filter
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["MarketCap"]], left_index=True, right_index=True, how="inner")

    # Absolute filters
    snap = apply_absolute_filters(snap, min_value=MIN_TRADING_VALUE)

    # Change rate calculations
    snap["IntradayChange"] = (snap["Close"] / snap["Open"] - 1) * 100
    snap["DailyChange"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100

    # Bullish candle required (Close > Open) — same rule the other triggers already apply.
    # Without it a stock that gapped up and then faded all day still qualifies on
    # DailyChange alone, which contradicts the "Intraday Rise" premise of this trigger.
    snap["IsRising"] = snap["Close"] > snap["Open"]

    # Filter: 3% <= change <= 15%, bullish candle only
    snap = snap[(snap["DailyChange"] >= 3.0) & (snap["DailyChange"] <= 15.0) & snap["IsRising"]]

    if snap.empty:
        logger.debug("trigger_afternoon_daily_rise_top: No qualifying stocks")
        return pd.DataFrame()

    # Composite score calculation
    scored = normalize_and_score(snap, "IntradayChange", "Amount", 0.6, 0.4)

    # Select top N
    result = scored.head(top_n).copy()

    logger.debug(f"Daily rise top detected: {len(result)} stocks")
    return enhance_dataframe(result.head(10))


def trigger_afternoon_closing_strength(trade_date: str, snapshot: pd.DataFrame,
                                       prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                       top_n: int = 15) -> pd.DataFrame:
    """
    [Afternoon Trigger 2] Closing Strength Top
    - Absolute criteria: Min trading value $50M + Volume increase from previous day
    - Composite score: Closing strength (50%) + Volume increase (30%) + Trading value (20%)
    - Secondary filter: Only rising stocks (close > open)
    - Market cap filter: >= $20B USD
    """
    logger.debug("trigger_afternoon_closing_strength started")

    snap, prev = _aligned_trigger_inputs(snapshot, prev_snapshot)
    if snap.empty:
        return pd.DataFrame()

    # Market cap filter
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["MarketCap"]], left_index=True, right_index=True, how="inner")

    # Absolute filters
    snap = apply_absolute_filters(snap, min_value=MIN_TRADING_VALUE)

    # Closing strength (closer to high = closer to 1)
    if snap.empty:
        return pd.DataFrame()
    prev = prev.loc[snap.index]
    snap["ClosingStrength"] = 0.0
    valid_range = (snap["High"] != snap["Low"])
    snap.loc[valid_range, "ClosingStrength"] = (
        (snap.loc[valid_range, "Close"] - snap.loc[valid_range, "Low"]) /
        (snap.loc[valid_range, "High"] - snap.loc[valid_range, "Low"])
    )

    # Volume increase
    snap["VolumeIncreaseRate"] = (snap["Volume"] / prev["Volume"].replace(0, np.nan) - 1) * 100

    # Change rate calculations
    snap["IntradayChange"] = (snap["Close"] / snap["Open"] - 1) * 100
    snap["DailyChange"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100

    snap["VolumeIncreased"] = (snap["Volume"] - prev["Volume"].replace(0, np.nan)) > 0
    snap["IsRising"] = snap["Close"] > snap["Open"]

    # Mirrors KR closing strength: a gap-down recovery that still closes below
    # the previous session is not closing strength.
    _drop_below_previous_close(snap, trade_date, "afternoon_closing_strength")
    snap = snap[snap["DailyChange"] >= 0.0]

    # Primary filter: Volume increase stocks
    candidates = snap[snap["VolumeIncreased"]].copy()

    if candidates.empty:
        logger.debug("trigger_afternoon_closing_strength: No volume increase stocks")
        return pd.DataFrame()

    # Composite score
    for col in ["ClosingStrength", "VolumeIncreaseRate", "Amount"]:
        col_max = candidates[col].max()
        col_min = candidates[col].min()
        col_range = col_max - col_min if col_max > col_min else 1
        candidates[f"{col}_norm"] = (candidates[col] - col_min) / col_range

    candidates["CompositeScore"] = (
        candidates["ClosingStrength_norm"] * 0.5 +
        candidates["VolumeIncreaseRate_norm"] * 0.3 +
        candidates["Amount_norm"] * 0.2
    )

    candidates = candidates.sort_values("CompositeScore", ascending=False).head(top_n)

    # Secondary filter: Rising stocks only
    result = candidates[candidates["IsRising"]].copy()

    if result.empty:
        logger.debug("trigger_afternoon_closing_strength: No qualifying stocks")
        return pd.DataFrame()

    logger.debug(f"Closing strength top detected: {len(result)} stocks")
    return enhance_dataframe(result.sort_values("CompositeScore", ascending=False).head(10))


# Sideways trigger downtrend gate (#289 follow-up, mirrors KR trigger_batch.py):
# a genuine consolidation base forms at/above the 20-day mean; a stock below MA20
# on a quiet day is a downtrend, not a base. Allow a support test within -3% of MA20.
SIDEWAYS_MA20_SUPPORT_TOLERANCE = 0.97


def _compute_ma20(ticker: str, trade_date: str, lookback_days: int = 20) -> float:
    """20-day moving average of close for the sideways downtrend gate.
    Returns 0.0 when data is unavailable (gate treats 0 as 'unknown → pass')."""
    df = get_multi_day_ohlcv(ticker, trade_date, lookback_days)
    if df.empty:
        return 0.0
    close_col = "Close" if "Close" in df.columns else "종가"
    if close_col not in df.columns:
        return 0.0
    closes = df[close_col][df[close_col] > 0].tail(20)
    return float(closes.mean()) if len(closes) > 0 else 0.0


def trigger_afternoon_volume_surge_flat(trade_date: str, snapshot: pd.DataFrame,
                                        prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                        top_n: int = 20) -> pd.DataFrame:
    """
    [Afternoon Trigger 3] Volume Surge Sideways (Consolidation Stocks)
    - Absolute criteria: Min trading value $50M + Market average volume
    - Composite score: Volume increase rate (60%) + Trading value (40%)
    - Secondary filter: Sideways stocks only (change within +-5%)
    - Market cap filter: >= $20B USD
    """
    logger.debug("trigger_afternoon_volume_surge_flat started")

    snap, prev = _aligned_trigger_inputs(snapshot, prev_snapshot)
    if snap.empty:
        return pd.DataFrame()

    # Market cap filter
    if cap_df is not None and not cap_df.empty:
        snap = snap.merge(cap_df[["MarketCap"]], left_index=True, right_index=True, how="inner")

    # Absolute filters
    snap = apply_absolute_filters(snap, min_value=MIN_TRADING_VALUE)

    # Volume increase rate
    snap["VolumeIncreaseRate"] = (snap["Volume"] / prev["Volume"].replace(0, np.nan) - 1) * 100

    # Change rate calculations
    snap["IntradayChange"] = (snap["Close"] / snap["Open"] - 1) * 100
    snap["DailyChange"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100

    # Sideways determination (change within +-5%)
    snap["IsSideways"] = (snap["DailyChange"].abs() <= 5)
    snap["IsRising"] = snap["Close"] > snap["Open"]

    # Additional filter: Volume increase >= 50%
    snap = snap[snap["VolumeIncreaseRate"] >= 50]

    if snap.empty:
        logger.debug("trigger_afternoon_volume_surge_flat: No qualifying stocks")
        return pd.DataFrame()

    # Composite score
    scored = normalize_and_score(snap, "VolumeIncreaseRate", "Amount", 0.6, 0.4)

    # Primary filter: Top N by composite score
    candidates = scored.head(top_n)

    # Secondary filter: Sideways stocks only, and only on a bullish candle.
    # A volume surge that closes below its own open is distribution, not the
    # accumulation base this trigger is meant to find — IsSideways alone (|move| <= 5%)
    # cannot tell the two apart.
    result = candidates[candidates["IsSideways"] & candidates["IsRising"]].copy()

    if result.empty:
        logger.debug("trigger_afternoon_volume_surge_flat: No sideways stocks")
        return pd.DataFrame()

    # #289 follow-up: downtrend gate. IsSideways only checks |today's move| <= 5%,
    # mislabeling a downtrending stock (below MA20) as "sideways". A real base sits
    # at/above the 20-day mean — exclude names clearly below MA20.
    kept_mask = []
    for ticker in result.index:
        ma20 = _compute_ma20(ticker, trade_date)
        close_price = float(result.loc[ticker, "Close"])
        kept_mask.append(ma20 <= 0 or close_price >= ma20 * SIDEWAYS_MA20_SUPPORT_TOLERANCE)
    excluded = len(result) - sum(kept_mask)
    result = result[pd.Series(kept_mask, index=result.index)].copy()
    if excluded:
        logger.debug(f"trigger_afternoon_volume_surge_flat: downtrend gate excluded "
                     f"{excluded} stock(s) below MA20")

    if result.empty:
        logger.debug("trigger_afternoon_volume_surge_flat: No stocks after downtrend gate")
        return pd.DataFrame()

    logger.debug(f"Volume surge sideways detected: {len(result)} stocks")
    return enhance_dataframe(result.sort_values("CompositeScore", ascending=False).head(10))


def trigger_macro_sector_leader(trade_date: str, snapshot: pd.DataFrame,
                                 prev_snapshot: pd.DataFrame, cap_df: pd.DataFrame = None,
                                 macro_context: dict = None, top_n: int = 10) -> pd.DataFrame:
    """
    [New Trigger] Macro Sector Leader
    - Identifies stocks in macro-leading sectors with relative strength
    - Composite score: Relative strength (30%) + Trading amount (20%) + Sector confidence (30%) + Market cap proxy (20%)
    - Requires macro_context with leading_sectors
    """
    logger.debug("trigger_macro_sector_leader started")

    if macro_context is None:
        logger.debug("trigger_macro_sector_leader: No macro_context provided")
        return pd.DataFrame()

    leading_sectors = macro_context.get("leading_sectors", [])
    if not leading_sectors:
        logger.debug("trigger_macro_sector_leader: No leading sectors in macro_context")
        return pd.DataFrame()

    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Absolute filters
    snap = apply_absolute_filters(snap, min_value=MIN_TRADING_VALUE)

    if snap.empty:
        logger.debug("trigger_macro_sector_leader: No stocks pass absolute filters")
        return pd.DataFrame()

    # Limit to top 100 by Amount to avoid too many API calls
    top100 = snap.nlargest(100, "Amount")

    # Get sector map for candidate tickers
    sector_map = get_us_sector_map(top100.index.tolist())

    from prism_core.sector_taxonomy import matched_leader
    # Narrow industry leadership cannot promote unrelated companies in its sector.
    matched_rows = []
    matched_confs = []
    for ticker in top100.index:
        stock_sector = sector_map.get(ticker, "")
        if not stock_sector:
            continue
        leader = matched_leader(leading_sectors, sector_map, ticker)
        if leader is not None:
            matched_rows.append(ticker)
            matched_confs.append(leader.get("confidence", 0.5))

    if not matched_rows:
        logger.debug("trigger_macro_sector_leader: No stocks matched leading sectors")
        return pd.DataFrame()

    snap_filtered = top100.loc[matched_rows].copy()
    snap_filtered["SectorConfidence"] = matched_confs

    # Calculate daily change for relative strength
    snap_filtered["DailyChange"] = ((snap_filtered["Close"] - prev.loc[matched_rows, "Close"]) /
                                     prev.loc[matched_rows, "Close"]) * 100

    # Bullish candle required (Close > Open) — same rule the other triggers already apply.
    # A "sector leader" that closes below its own open is not showing leadership today;
    # relative strength alone can stay positive in a falling market.
    snap_filtered = snap_filtered[snap_filtered["Close"] > snap_filtered["Open"]]
    # A gap-down leader can close above its open while still below the previous close
    # (MU on 2026-10-07, picked here after the volume-surge trigger had rejected it).
    # Leadership means rising today, the same rule as the volume-surge/closing-strength triggers.
    _drop_below_previous_close(snap_filtered, trade_date, "macro_sector_leader")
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
    if cap_df is not None and not cap_df.empty:
        snap_filtered = snap_filtered.merge(cap_df[["MarketCap"]], left_index=True,
                                             right_index=True, how="left")
        snap_filtered["MarketCap"] = snap_filtered["MarketCap"].fillna(snap_filtered["Amount"])
        snap_filtered["MarketCap_norm"] = _norm_col(snap_filtered["MarketCap"])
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
    [New Trigger] Contrarian Value Pick
    - Identifies quality stocks in a deep drawdown (15%-40% below 52-week high)
    - Requires positive recovery signal today (Close > Open)
    - Scores on drawdown magnitude, liquidity, low P/B ratio, and daily recovery
    """
    import yfinance as yf

    logger.debug("trigger_contrarian_value started")

    common = snapshot.index.intersection(prev_snapshot.index)
    snap = snapshot.loc[common].copy()
    prev = prev_snapshot.loc[common].copy()

    # Absolute filters
    snap = apply_absolute_filters(snap, min_value=MIN_TRADING_VALUE)

    # Filter rising stocks today (Close > Open) — positive recovery signal
    snap["DailyChange"] = ((snap["Close"] - prev["Close"]) / prev["Close"]) * 100
    snap = snap[snap["Close"] > snap["Open"]]

    if snap.empty:
        logger.debug("trigger_contrarian_value: No rising stocks after absolute filter")
        return pd.DataFrame()

    # Limit to top 50 by Amount to reduce yfinance calls
    candidates = snap.nlargest(50, "Amount").copy()

    # Fetch 52-week high and fundamentals for each candidate
    rows = []
    for i, ticker in enumerate(candidates.index):
        logger.debug(f"trigger_contrarian_value: fetching data for {ticker} ({i+1}/{len(candidates)})")
        try:
            hist = yf.download(ticker, period="1y", auto_adjust=True, progress=False)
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

            info = yf.Ticker(ticker).info
            trailing_pe = info.get("trailingPE", None)
            price_to_book = info.get("priceToBook", None)

            # Must be profitable (PE > 0) and have valid P/B
            if trailing_pe is None or trailing_pe <= 0:
                continue
            if price_to_book is None or price_to_book <= 0:
                continue

            rows.append({
                "Ticker": ticker,
                "Close": current_price,
                "Volume": candidates.loc[ticker, "Volume"],
                "Amount": candidates.loc[ticker, "Amount"],
                "DailyChange": candidates.loc[ticker, "DailyChange"],
                "Drawdown": drawdown,
                "PriceToBook": price_to_book,
                "TrailingPE": trailing_pe,
            })
        except Exception as e:
            logger.debug(f"trigger_contrarian_value: skipping {ticker} due to error: {e}")
            continue

    if not rows:
        logger.debug("trigger_contrarian_value: No qualifying stocks after fundamentals filter")
        return pd.DataFrame()

    result_df = pd.DataFrame(rows).set_index("Ticker")

    def _norm_col(series: pd.Series) -> pd.Series:
        col_min = series.min()
        col_max = series.max()
        col_range = col_max - col_min if col_max > col_min else 1
        return (series - col_min) / col_range

    # Drawdown magnitude: deeper = higher score (negate because drawdown is negative)
    result_df["Drawdown_norm"] = _norm_col(-result_df["Drawdown"])
    # Liquidity
    result_df["Amount_norm"] = _norm_col(result_df["Amount"])
    # Low PB ratio: lower = better value (invert)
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


# === Final Selection ===

# Post-FTD 파일럿 재진입 판정은 root cores/regime_policy.py 에 있다. prism-us/cores 가
# sys.path 우선이라 `from cores.regime_policy import ...` 는 shadowing 되므로, 파일경로로
# 직접 1회 로드해 캐시한다(us_stock_tracking_agent._import_from_main_cores 와 동일 패턴).
_REGIME_POLICY_MOD = "__UNSET__"


def _load_root_regime_policy():
    """root cores/regime_policy.py 를 파일경로로 1회 로드해 캐시. 실패 시 None(호출부 fail-open)."""
    global _REGIME_POLICY_MOD
    if _REGIME_POLICY_MOD == "__UNSET__":
        try:
            import importlib.util
            _name = "prism_root_regime_policy_uspilot"
            _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            _fp = os.path.join(_root, "cores", "regime_policy.py")
            spec = importlib.util.spec_from_file_location(_name, _fp)
            _m = importlib.util.module_from_spec(spec)
            # py3.14 @dataclass(frozen=True) 는 exec 중 sys.modules[cls.__module__] 를 조회하므로
            # exec_module 전에 반드시 등록해야 한다(미등록 시 NoneType.__dict__ AttributeError).
            sys.modules[_name] = _m
            spec.loader.exec_module(_m)
            _REGIME_POLICY_MOD = _m
        except Exception as e:
            logger.warning("[PULSE_PILOT] regime_policy 로드 실패, fail-open: %s", e)
            _REGIME_POLICY_MOD = None
    return _REGIME_POLICY_MOD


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
    # Post-FTD 정찰(파일럿) 재진입: PULSE_PILOT_REEXPOSURE ON + US 파일럿 윈도우면 배치당
    # 신규 진입 슬롯을 총 1개로 캡한다. post-FTD 정찰 진입은 주도주(top-down) 우선, 정상 금액
    # 1종목만. 금액은 절대 건드리지 않는다(sim/real parity). 신규 진입 수만 조인다.
    # fail-open: 파일럿 판정 중 예외 발생 시 원래 슬롯 유지(기존 약세장 브랜치 스타일).
    try:
        _rp = _load_root_regime_policy()
        if (td + bu) > 1 and _rp is not None and _rp.pilot_reexposure_active("us"):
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
    # KR trigger_batch._get_regime_slots 와 동일 로직/동일 env var (bug-fix parity).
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


def _build_topdown_pool(trigger_candidates: dict, macro_context: dict, score_column: str, sector_map: dict = None,
                        trigger_weights: dict = None) -> list:
    """Build top-down candidate pool from leading sectors.

    Args:
        trigger_candidates: Dict of trigger_name -> DataFrame
        macro_context: Macro intelligence context dict
        score_column: Column name for scores (e.g., "FinalScore", "CompositeScore")
        sector_map: Ticker -> sector mapping (for US, passed explicitly from get_us_sector_map)
        trigger_weights: Optional trigger-quality priority (prism_core.trigger_quality)

    Returns list of (ticker, trigger_name, topdown_score, ticker_df) sorted by topdown_score desc.
    """
    if not macro_context:
        return []

    leading_sectors = macro_context.get("leading_sectors", [])
    if not leading_sectors:
        return []

    if not sector_map:
        return []

    from prism_core.sector_taxonomy import matched_leader
    pool = []
    for trigger_name, df in trigger_candidates.items():
        if df.empty or score_column not in df.columns:
            continue
        for ticker in df.index:
            stock_sector = sector_map.get(ticker, "")
            if not stock_sector:
                continue
            leader = matched_leader(leading_sectors, sector_map, ticker)
            if leader is not None:
                base_score = df.loc[ticker, score_column]
                confidence = leader.get("confidence", 0.5)
                topdown_score = base_score * (1 + confidence * 0.3)
                if trigger_weights:
                    topdown_score = trigger_quality.weighted_score(
                        topdown_score, trigger_weights.get(trigger_name, 1.0))
                pool.append((ticker, trigger_name, topdown_score, df.loc[[ticker]]))

    pool.sort(key=lambda x: x[2], reverse=True)
    return pool


def get_us_sector_map(tickers: list) -> dict:
    """Map US tickers to GICS sectors using yfinance."""
    import yfinance as yf
    from prism_core.sector_taxonomy import SectorMap
    sector_map = SectorMap()
    for ticker in tickers:
        try:
            info = yf.Ticker(ticker).info
            sector_map[ticker] = info.get("sector", "Other")
            sector_map.industries[ticker] = info.get("industry", "")
        except Exception:
            sector_map[ticker] = "Other"
    return sector_map


def select_final_tickers(triggers: dict, trade_date: str = None, use_hybrid: bool = True,
                         lookback_days: int = 10, macro_context: dict = None,
                         quality_capture: dict = None, expected_completed_session: str = None,
                         trigger_weights: dict = None, selection_diagnostics: dict = None) -> dict:
    """
    Aggregate selected stocks from all triggers and make final selection.

    Hybrid method (use_hybrid=True):
    1. Collect top 10 candidates from each trigger
    2. Collect descriptive price evidence for all candidates
    3. Final score = regime-weighted momentum + RS + extension
    4. Select #1 from each trigger by final score

    Args:
        triggers: Dict of trigger results (trigger_name -> DataFrame)
        trade_date: Reference trading date (required for hybrid mode)
        use_hybrid: Whether to use hybrid selection (default: True)
        lookback_days: Number of past days for descriptive price evidence
        trigger_weights: Optional trigger-quality priority {trigger: weight}.
            None/empty keeps the legacy ordering exactly.

    Returns:
        Dict of final selected stocks
    """
    final_result = {}
    trigger_candidates = {}
    all_tickers = set()

    # Collect candidates from each trigger
    for name, df in triggers.items():
        if not df.empty:
            candidates = df.copy()
            trigger_candidates[name] = candidates
            all_tickers.update(candidates.index.tolist())

    if not trigger_candidates:
        logger.warning("No candidates from any trigger")
        return final_result

    # Hybrid mode: collect descriptive evidence + RS/extension signals.
    if use_hybrid and trade_date:
        logger.info(f"Hybrid selection mode - collecting screening evidence with {lookback_days}-day data")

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
                _cp = float(_cdf.loc[_ticker, "Close"]) if "Close" in _cdf.columns else 0.0
                capture_args = ({'quality_capture': quality_capture,
                                 'expected_completed_session': expected_completed_session}
                                if quality_capture is not None else {})
                screening_signals[_ticker] = calculate_screening_signals(_ticker, _cp, trade_date, **capture_args)

        rs_score_map = {}
        if screening_signals:
            _returns = [s["return_nd"] for s in screening_signals.values()]
            _r_min, _r_max = min(_returns), max(_returns)
            _r_range = _r_max - _r_min if _r_max > _r_min else 0.0
            for _ticker, s in screening_signals.items():
                rs_score_map[_ticker] = ((s["return_nd"] - _r_min) / _r_range) if _r_range > 0 else 0.5

        # Phase B: RS Rating SHADOW/LIVE gate (env: RS_RATING_ENABLED, 기본 true=LIVE).
        # SHADOW(false): 기존 return_nd 기반 rs_score 100% 불변, oneil 백분위 로그만.
        # LIVE:   RSScore를 oneil 백분위(pct/99.0)로 교체; oneil_raw=None은 기존 값 유지.
        _rs_rating_enabled = os.getenv("RS_RATING_ENABLED", "true").strip().lower() == "true"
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
            scored_df = score_candidates_by_agent_criteria(candidates_df, trade_date,
                                                         lookback_days, trigger_type=name)

            # #289: final score = regime-weighted blend of composite + RS + extension
            if "CompositeScore" in scored_df.columns:
                # Normalize composite score (0~1) within trigger
                cp_max = scored_df["CompositeScore"].max()
                cp_min = scored_df["CompositeScore"].min()
                cp_range = cp_max - cp_min if cp_max > cp_min else 1
                scored_df["CompositeScore_norm"] = (scored_df["CompositeScore"] - cp_min) / cp_range

                # #289: attach RS + extension signals (cross-candidate)
                scored_df["RSScore"] = [rs_score_map.get(t, 0.5) for t in scored_df.index]
                scored_df["RSRelative"] = [screening_signals.get(t, {}).get("return_nd", 0.0) for t in scored_df.index]
                scored_df["ExtensionScore"] = [screening_signals.get(t, {}).get("extension_score", 1.0) for t in scored_df.index]
                scored_df["ExtensionInADR"] = [screening_signals.get(t, {}).get("extension_in_adr", 0.0) for t in scored_df.index]

                # #289: FinalScore = regime-weighted blend
                scored_df["FinalScore"] = (
                    scored_df["CompositeScore_norm"] * w_comp +
                    scored_df["RSScore"] * w_rs +
                    scored_df["ExtensionScore"] * w_ext
                )

                scored_df = scored_df.sort_values("FinalScore", ascending=False)

                # Logging (KR #289 style)
                logger.info(f"[{name}] Hybrid score calculation complete:")
                for ticker in scored_df.index[:3]:
                    company = scored_df.loc[ticker, "CompanyName"] if "CompanyName" in scored_df.columns else ""
                    logger.info(f"  - {ticker} ({company}): "
                               f"Composite={scored_df.loc[ticker, 'CompositeScore']:.3f}, "
                               f"RS={scored_df.loc[ticker, 'RSScore']:.3f}, "
                               f"Ext={scored_df.loc[ticker, 'ExtensionScore']:.3f}(adr={scored_df.loc[ticker, 'ExtensionInADR']:.1f}), "
                               f"Final={scored_df.loc[ticker, 'FinalScore']:.3f}, "
                               "Scenario R/R=N/A")

            trigger_candidates[name] = scored_df

    # Final selection
    selected_tickers = set()
    score_column = "FinalScore" if use_hybrid and trade_date else "CompositeScore"

    # Build sector map once for all candidate tickers (used by both top-down and logging)
    candidate_tickers = []
    for name, df in trigger_candidates.items():
        if not df.empty:
            candidate_tickers.extend(df.index.tolist())
    sector_map = get_us_sector_map(list(set(candidate_tickers))) if candidate_tickers else {}

    # Determine regime and slot allocation
    market_regime = macro_context.get("market_regime", "sideways") if macro_context else "sideways"
    if macro_context:
        topdown_slots, bottomup_slots, max_selections = (
            _get_regime_selection_plan(market_regime)
        )
    else:
        # No macro context means there is no trustworthy regime throttle.
        # Preserve the legacy three-candidate, pure bottom-up fallback.
        topdown_slots, bottomup_slots, max_selections = (0, 3, 3)

    # Build top-down pool from leading sectors (empty when macro_context is None)
    topdown_pool = _build_topdown_pool(trigger_candidates, macro_context, score_column, sector_map,
                                       trigger_weights)

    # Compute unique leading sectors that have candidates in pool (for utilization logging)
    topdown_sectors_matched = list({
        sector_map.get(ticker, "")
        for ticker, _, _, _ in topdown_pool
        if sector_map.get(ticker, "")
    })

    # Log regime and allocation
    if macro_context:
        logger.info(
            f"[Hybrid] Regime={market_regime} | Slots: top-down={topdown_slots}, bottom-up={bottomup_slots} | "
            f"Top-down pool: {len(topdown_pool)} candidates from {len(topdown_sectors_matched)} leading sectors"
        )
    else:
        logger.info("[Hybrid] macro_context=None -> pure bottom-up (3 slots)")

    # --- Phase 1: Fill top-down slots ---
    topdown_filled = 0
    for ticker, trigger_name, topdown_score, ticker_df in topdown_pool:
        if topdown_filled >= topdown_slots:
            break
        if ticker in selected_tickers:
            continue
        stock_sector = sector_map.get(ticker, "")
        company = ticker_df.loc[ticker, "CompanyName"] if "CompanyName" in ticker_df.columns else ""
        logger.info(
            f"[TOP-DOWN] {ticker} ({company}) via [{trigger_name}] | "
            f"sector={stock_sector}, topdown_score={topdown_score:.3f}"
        )
        tagged_df = ticker_df.copy()
        tagged_df["SelectionChannel"] = "top-down"
        if trigger_name in final_result:
            final_result[trigger_name] = pd.concat([final_result[trigger_name], tagged_df])
        else:
            final_result[trigger_name] = tagged_df
        selected_tickers.add(ticker)
        topdown_filled += 1

    # Remaining slots after top-down (includes unused top-down slots)
    remaining_slots = max_selections - len(selected_tickers)

    # --- Phase 2: Fill bottom-up slots (per-trigger top-1) ---
    # Triggers with measurably weak history lose only this guarantee and
    # compete in the weighted Phase 3 fill.
    phase2_order = trigger_quality.guaranteed_pick_triggers(trigger_candidates, trigger_weights)
    for name in trigger_candidates:
        if name not in phase2_order:
            logger.info("[TRIGGER_QUALITY] %s w=%.3f -> no guaranteed pick, competes in weighted fill",
                        name, trigger_weights.get(name, 1.0))
    before_guarantee = set(selected_tickers)
    fill_picks = []
    for name in phase2_order:
        df = trigger_candidates[name]
        if remaining_slots <= 0:
            break
        if df.empty:
            continue
        if score_column in df.columns:
            sorted_df = df.sort_values(score_column, ascending=False)
        else:
            sorted_df = df

        for ticker in sorted_df.index:
            if ticker not in selected_tickers:
                company = sorted_df.loc[ticker, "CompanyName"] if "CompanyName" in sorted_df.columns else ""
                logger.info(f"[BOTTOM-UP] {ticker} ({company}) via [{name}] (per-trigger top-1)")
                tagged_df = sorted_df.loc[[ticker]].copy()
                tagged_df["SelectionChannel"] = "bottom-up"
                if name in final_result:
                    final_result[name] = pd.concat([final_result[name], tagged_df])
                else:
                    final_result[name] = tagged_df
                selected_tickers.add(ticker)
                remaining_slots -= 1
                break

    # --- Phase 3: Fill remaining by overall score ---
    if remaining_slots > 0:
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
            if remaining_slots <= 0:
                break
            if ticker not in selected_tickers:
                company = ticker_df.loc[ticker, "CompanyName"] if "CompanyName" in ticker_df.columns else ""
                logger.info(f"[BOTTOM-UP] {ticker} ({company}) via [{trigger_name}] (overall score fill)")
                tagged_df = ticker_df.copy()
                tagged_df["SelectionChannel"] = "bottom-up"
                if trigger_name in final_result:
                    final_result[trigger_name] = pd.concat([final_result[trigger_name], tagged_df])
                else:
                    final_result[trigger_name] = tagged_df
                selected_tickers.add(ticker)
                fill_picks.append((trigger_name, ticker))
                remaining_slots -= 1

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

    # Summary log
    bottomup_filled = len(selected_tickers) - topdown_filled
    logger.info(
        f"[Hybrid] Selected {topdown_filled} top-down, {bottomup_filled} bottom-up "
        f"(regime={market_regime}) | Top-down pool: {len(topdown_pool)} candidates "
        f"from {len(topdown_sectors_matched)} sectors, used {topdown_filled}/{topdown_slots} slots"
    )

    return final_result


# === Batch Execution ===

def _prioritized_universe(directory_symbols):
    """Reorder (never add to) the directory: index members first, then A-Z.

    The expanded snapshot stops at a wall-clock budget. Directory order lists
    every NASDAQ row before NYSE/AMEX, so NYSE large caps (JPM, XOM, LLY...)
    fell past the budget and were never screened.
    """
    symbols = sorted(set(directory_symbols))
    try:
        majors = set(get_major_tickers())
    except Exception as exc:
        logger.warning('Major-index priority unavailable: %s', type(exc).__name__)
        majors = set()
    return ([s for s in symbols if s in majors]
            + [s for s in symbols if s not in majors])


def _eligibility_cache_path():
    """Runtime cache path; US_ELIGIBILITY_CACHE_PATH overrides, empty disables."""
    raw = os.getenv('US_ELIGIBILITY_CACHE_PATH')
    if raw is None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(root, 'runtime', 'us_eligibility_metadata.json')
    return raw.strip() or None


def _load_eligibility_cache(path):
    if not path:
        return {}
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_eligibility_cache(path, cache):
    """Atomic best-effort write; a failure only costs the next run a refetch."""
    if not path:
        return
    import tempfile
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.us-eligibility-', dir=os.path.dirname(path))
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(cache, handle, sort_keys=True)
        os.replace(temporary, path)
    except OSError as exc:
        logger.warning('Eligibility metadata cache not saved: %s', type(exc).__name__)


def _kis_request():
    """Quotation-only KIS request function for the primary US account."""
    try:
        from trading.us_stock_trading import USStockTrading
    except ModuleNotFoundError as exc:
        # The root ``trading`` package may already be cached in this process.
        if exc.name != 'trading.us_stock_trading':
            raise
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'trading')
        if path not in sys.path:
            sys.path.insert(0, path)
        from us_stock_trading import USStockTrading
    trader = USStockTrading()
    return lambda url, tr_id, params: trader._request(url, tr_id, params)


def _kis_price_shortlist(tickers, minimum):
    """Narrow the directory to names KIS shows with enough cap and turnover.

    Returns ``(shortlist, screen, diagnostic)``; ``shortlist`` is None when the
    caller must keep the full-directory collection (disabled, KIS failure, or
    a screen missing index members it should contain).
    """
    if os.getenv('US_SCREENING_KIS_SHORTLIST', 'true').lower() != 'true':
        return None, None, {'status': 'DISABLED'}
    try:
        screen, diagnostic = fetch_market_screen(_kis_request(), minimum)
    except Exception as exc:
        logger.warning('KIS market screen unavailable, keeping full collection: %s',
                       type(exc).__name__)
        return None, None, {'status': 'UNAVAILABLE', 'error_type': type(exc).__name__}
    try:
        majors = set(get_major_tickers()).intersection(tickers)
    except Exception as exc:
        logger.warning('Index members unavailable for KIS screen check: %s', type(exc).__name__)
        majors = set()
    coverage = len(majors.intersection(screen.index)) / len(majors) if majors else 0.0
    diagnostic['index_member_count'] = len(majors)
    diagnostic['index_member_coverage'] = round(coverage, 4)
    if diagnostic.get('status') != 'COMPLETE' or coverage < KIS_SCREEN_MIN_INDEX_COVERAGE:
        diagnostic['status'] = 'REJECTED'
        logger.warning('KIS market screen rejected, keeping full collection: %s', diagnostic)
        return None, None, diagnostic
    floor = MIN_TRADING_VALUE * KIS_SHORTLIST_AMOUNT_FRACTION
    shortlist = [ticker for ticker in tickers
                 if ticker in screen.index and screen.at[ticker, 'Amount'] >= floor]
    diagnostic.update({'status': 'USED', 'shortlist_amount_floor_usd': floor,
                       'directory_in_screen': int(screen.index.isin(tickers).sum()),
                       'shortlist_count': len(shortlist)})
    return shortlist, screen, diagnostic


def _fill_previous_from_kis(previous_date, tickers, current, previous, screen):
    """Fill previous-session bars the free provider left out with KIS daily prices.

    yfinance can drop a completed session for most symbols (2026-10-22: the
    10/21 bar was missing for 581/583 names). Only exact-date KIS bars are
    added; symbols KIS cannot confirm stay missing. Returns
    ``(previous, diagnostic)``.
    """
    if os.getenv('US_SNAPSHOT_KIS_DAILY_FALLBACK', 'true').lower() != 'true':
        return previous, {'status': 'DISABLED'}
    if screen is None or 'KisExchange' not in screen:
        return previous, {'status': 'NO_EXCHANGE_MAP'}
    missing = [ticker for ticker in tickers
               if ticker in current.index and ticker not in previous.index
               and ticker in screen.index]
    if not missing:
        return previous, {'status': 'NOT_NEEDED'}
    # Most liquid names first, so a budget stop can only drop the thinnest ones.
    missing.sort(key=lambda ticker: -float(current.at[ticker, 'Amount']))
    try:
        bars, diagnostic = fetch_exact_daily_bars(
            _kis_request(), {ticker: screen.at[ticker, 'KisExchange'] for ticker in missing},
            previous_date)
    except Exception as exc:
        logger.warning('KIS previous-bar fallback unavailable: %s', type(exc).__name__)
        return previous, {'status': 'UNAVAILABLE', 'error_type': type(exc).__name__,
                          'requested_count': len(missing)}
    diagnostic['status'] = 'USED' if not bars.empty else 'EMPTY'
    if bars.empty:
        return previous, diagnostic
    attrs = dict(previous.attrs.get('snapshot_coverage', {}))
    filled = pd.concat([previous, bars.reindex(columns=previous.columns)]) if not previous.empty \
        else bars
    count = attrs.get('requested_count', len(tickers))
    attrs.update({'valid_count': len(filled), 'missing_count': count - len(filled),
                  'status': ('COMPLETE' if count and len(filled) >= count else 'PARTIAL'),
                  'kis_daily_fallback_count': len(bars)})
    filled.attrs['snapshot_coverage'] = attrs
    return filled, diagnostic


def _load_screening_inputs(trade_date):
    """Apply one common-stock/cap/liquidity boundary before every US trigger."""
    mode = os.getenv('US_SCREENING_UNIVERSE', DEFAULT_US_SCREENING_UNIVERSE)
    if mode == 'major_indices':
        tickers = get_major_tickers()
        current = get_snapshot(trade_date, tickers)
        previous, date = get_previous_snapshot(trade_date, tickers)
        return tickers, current, previous, date, None
    if mode != 'listed_common':
        raise ValueError('Unknown US_SCREENING_UNIVERSE')

    import math
    import time
    from collections import Counter
    import yfinance as yf
    from prism_core.safe_sleeve import PRODUCTS as SLEEVE_PRODUCTS
    from prism_core.us_stock_universe import fetch_universe, eligibility_reason

    try:
        minimum = float(os.getenv(
            'US_SCREENING_MIN_MARKET_CAP_USD', str(DEFAULT_US_MIN_MARKET_CAP_USD)))
    except ValueError as exc:
        raise ValueError('Invalid expanded-universe market-cap threshold') from exc
    if not math.isfinite(minimum) or minimum <= 0:
        raise ValueError('Invalid expanded-universe market-cap threshold')
    universe = fetch_universe()
    # Safe-asset sleeve funds hold waiting money and are never stock candidates.
    tickers = _prioritized_universe(record.symbol for record in universe.records
                                    if record.symbol not in SLEEVE_PRODUCTS["US"])
    unverified_names = {record.symbol for record in universe.records if not record.name_verified}
    shortlist, screen, screen_diagnostic = _kis_price_shortlist(tickers, minimum)
    if shortlist is not None:
        tickers = shortlist
    current, previous, date, collection = get_batched_snapshot_pair(trade_date, tickers)
    previous, previous_fallback = _fill_previous_from_kis(date, tickers, current, previous, screen)
    collection = {**collection, 'previous_kis_fallback': previous_fallback}
    from prism_core.batch_run_status import snapshot_coverage
    raw_coverage = snapshot_coverage(current, previous, tickers, trade_date, date)
    from prism_core.market_intelligence import optional_participation
    if screen is not None:
        # Advance/decline over every directory name KIS lists above the cap floor,
        # not only the priced shortlist.
        listed = screen.loc[screen.index.isin([r.symbol for r in universe.records]), ['ChangeRate']]
        raw_participation = optional_participation(listed, None, 'US', trade_date, len(listed))
    else:
        raw_participation = optional_participation(current, previous, 'US', trade_date, len(tickers))
    kept = []
    reasons = Counter()
    checked = 0
    started = time.monotonic()
    paired = [ticker for ticker in tickers
              if ticker in current.index and ticker in previous.index]
    # Every trigger requires at least this dollar turnover. Applying the same
    # absolute floor before metadata avoids thousands of unnecessary
    # free-provider profile requests without changing any trigger rule.
    liquidity_eligible = [ticker for ticker in paired
                          if float(current.at[ticker, 'Amount']) >= MIN_TRADING_VALUE]
    reasons['missing_snapshot_pair'] += len(tickers) - len(paired)
    reasons['below_liquidity_floor'] += len(paired) - len(liquidity_eligible)
    # Most liquid names first, so a budget stop can only drop the thinnest ones.
    ordered = sorted(liquidity_eligible, key=lambda t: -float(current.at[t, 'Amount']))
    now = datetime.datetime.now(datetime.timezone.utc)
    cache_path = _eligibility_cache_path()
    cache = _load_eligibility_cache(cache_path)
    kis_caps = screen['MarketCap'] if screen is not None and 'MarketCap' in screen else None

    def cached_info(ticker):
        entry = cache.get(ticker)
        try:
            age = now - datetime.datetime.fromisoformat(entry['fetched_at'])
        except (KeyError, TypeError, ValueError):
            return None
        if not datetime.timedelta(0) <= age <= ELIGIBILITY_CACHE_TTL:
            return None
        info = {key: entry.get(key) for key in ELIGIBILITY_METADATA_FIELDS}
        kis_cap = kis_caps.get(ticker) if kis_caps is not None else None
        if kis_cap is not None and math.isfinite(float(kis_cap)) and float(kis_cap) > 0:
            info['marketCap'] = float(kis_cap)      # same-session cap from KIS
        elif age > ELIGIBILITY_CAP_TTL:
            return None                             # no fresh cap source
        return info

    infos, to_fetch, exhausted = {}, [], set()
    for ticker in ordered:
        info = cached_info(ticker)
        if info is None:
            to_fetch.append(ticker)
        else:
            infos[ticker] = info
    cache_hits = len(infos)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=METADATA_WORKERS) as pool:
        for offset in range(0, len(to_fetch), METADATA_WORKERS):
            batch = to_fetch[offset:offset + METADATA_WORKERS]
            if time.monotonic() - started >= METADATA_BUDGET_SECONDS:
                exhausted.update(to_fetch[offset:])
                break
            futures = {ticker: pool.submit(lambda t: yf.Ticker(t).info, ticker) for ticker in batch}
            for ticker, future in futures.items():
                try:
                    info = future.result()
                except Exception as exc:
                    # Counted as metadata_unavailable below; never cached.
                    logger.debug('Eligibility profile unavailable for %s: %s', ticker, type(exc).__name__)
                    info = None
                if isinstance(info, dict):
                    infos[ticker] = info
                    if info.get('quoteType') and info.get('exchange'):
                        cache[ticker] = {**{key: info.get(key) for key in ELIGIBILITY_METADATA_FIELDS},
                                         'fetched_at': now.isoformat()}
    for ticker in ordered:
        if ticker in exhausted:
            reasons['metadata_budget_exhausted'] += 1
            continue
        checked += 1
        info = infos.get(ticker)
        if info is None:
            reason = 'metadata_unavailable'
        else:
            reason = eligibility_reason(info, minimum, name_verified=ticker not in unverified_names)
            if any(info.get(key) is None for key in ('quoteType', 'exchange', 'currency', 'marketCap')):
                reason = 'missing_metadata'
        if reason:
            reasons[reason] += 1
        else:
            kept.append(ticker)
    _save_eligibility_cache(cache_path, cache)
    diagnostic = {
        'mode': mode, 'min_market_cap_usd': minimum,
        'directory_counts': universe.counts,
        'kis_market_screen': screen_diagnostic,
        'price_coverage': raw_coverage, 'collection': collection,
        'market_participation': raw_participation,
        'liquidity_floor_usd': MIN_TRADING_VALUE,
        'liquidity_eligible_count': len(liquidity_eligible),
        'metadata_checked_count': checked, 'eligible_count': len(kept),
        'metadata_cache_hits': cache_hits, 'metadata_fetched': len(to_fetch) - len(exhausted),
        'exclusion_reasons': dict(reasons),
        'metadata_status': ('PARTIAL' if any(reasons[key] for key in (
            'metadata_unavailable', 'metadata_budget_exhausted', 'missing_metadata',
            'missing_market_cap', 'unknown_company_classification')) else 'COMPLETE'),
    }
    logger.info('US expanded universe eligibility: %s', diagnostic)
    return tickers, current.loc[kept].copy(), previous.loc[kept].copy(), date, diagnostic


def _pocket_pivot_observe(trade_date, prev_date, snapshot, prev_snapshot, universe_diagnostic,
                          market_regime):
    """Observe the "Pocket Pivot Base" trigger (POCKET_PIVOT_TRIGGER_MODE=observe, default off).

    Uses the batch's eligible universe (listed_common: >= $1B cap and >= $50M value already
    applied) and the same $50M floor on the signal day. Before the 16:00 ET close the signal day is
    the previous completed session. Results go to JSON metadata and the candidate ledger only,
    never to selection. Fail-open: any error returns None and leaves the batch unchanged.
    """
    try:
        from prism_core import pocket_pivot_trigger as ppt
        if ppt.resolve_mode(logger) != "observe":
            return None
        complete = ppt.session_complete("US", trade_date)
        universe = ppt.observe_universe(snapshot, prev_snapshot, complete=complete,
                                        min_amount=MIN_TRADING_VALUE)
        return ppt.run_observe(
            market="US", batch_trade_date=trade_date,
            signal_date=trade_date if complete else prev_date,
            universe=universe, fetch_history=get_multi_day_ohlcv,
            universe_basis={"session_complete": complete, "up_day_prefilter": complete,
                            "min_trading_value_usd": MIN_TRADING_VALUE,
                            "min_market_cap_usd": (universe_diagnostic or {}).get('min_market_cap_usd'),
                            "market_cap_basis": ("batch_universe_eligibility" if universe_diagnostic
                                                 else "not_checked_major_indices")},
            market_regime=market_regime, log=logger)
    except Exception as exc:  # noqa: BLE001 - observation must never change the batch
        logger.warning("[POCKET-PIVOT] observe unavailable: %s", type(exc).__name__)
        return None


def _steady_leader_detect(trade_date, prev_date, snapshot, prev_snapshot, universe_diagnostic):
    """Detect the "Steady Leader Pullback" trigger (STEADY_LEADER_TRIGGER_MODE, default off).

    Uses the batch's eligible universe (listed_common: >= $1B cap and >= $50M value already
    applied) and the same $50M floor on the signal day, completed daily bars only (before the
    16:00 ET close the signal day is the previous session). Returns (block, universe) or None
    when off or on any error (fail-open: the batch stays unchanged).
    """
    try:
        from prism_core import steady_leader_trigger as slt
        mode = slt.resolve_mode(logger)
        if mode == "off":
            return None
        complete = slt.session_complete("US", trade_date)
        universe = slt.observe_universe(snapshot, prev_snapshot, complete=complete,
                                        min_amount=MIN_TRADING_VALUE)
        block = slt.evaluate(
            market="US", mode=mode, batch_trade_date=trade_date,
            signal_date=trade_date if complete else prev_date,
            universe=universe, fetch_history=get_multi_day_ohlcv,
            universe_basis={"session_complete": complete, "up_day_prefilter": complete,
                            "min_trading_value_usd": MIN_TRADING_VALUE,
                            "min_market_cap_usd": (universe_diagnostic or {}).get('min_market_cap_usd'),
                            "market_cap_basis": ("batch_universe_eligibility" if universe_diagnostic
                                                 else "not_checked_major_indices")},
            log=logger)
        return block, universe
    except Exception as exc:  # noqa: BLE001 - the optional trigger must never change the batch
        logger.warning("[STEADY-LEADER] unavailable: %s", type(exc).__name__)
        return None


def _steady_leader_live_merge(final_results, block, snapshot, prev_snapshot, selection_diagnostics):
    """Live mode: add at most one T-B pick within the regime's hard cap (fail-open)."""
    try:
        from prism_core import steady_leader_trigger as slt
        cap = selection_diagnostics.get("max_selections")
        if cap is None:
            block["live"] = {"applied": False, "reason": "CAP_UNKNOWN"}
            return final_results

        def pick_frame(ticker, candidate):
            if ticker not in snapshot.index:
                return None
            row = snapshot.loc[[ticker], ["Close", "Volume", "Amount"]].copy()
            prev_close = (pd.to_numeric(prev_snapshot.loc[ticker, "Close"], errors="coerce")
                          if ticker in prev_snapshot.index else float("nan"))
            row["DailyChange"] = (row["Close"] / prev_close - 1) * 100
            try:
                row = enhance_dataframe(row)
            except Exception as exc:  # noqa: BLE001 - a missing display name is not a reason to skip
                logger.debug("[STEADY-LEADER] name lookup unavailable for %s: %s",
                             ticker, type(exc).__name__)
            if "CompanyName" not in row.columns or not row["CompanyName"].iloc[0]:
                row["CompanyName"] = ticker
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


def run_batch(trigger_time: str, log_level: str = "INFO", output_file: str = None, macro_context: dict = None, override_date: str = None, watch_batch_ref: str = None):
    """
    Execute trigger batch.

    Args:
        trigger_time: "morning" or "afternoon"
        log_level: Logging level
        output_file: Path to save results as JSON (optional)
        macro_context: Optional macro context dict with market_regime, leading_sectors, lagging_sectors
    """
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    ch.setLevel(numeric_level)
    logger.info(f"Log level: {log_level.upper()}")

    # Use US Eastern Time for date calculation (not local KST)
    if override_date:
        trade_date = override_date
        logger.info(f"Batch reference date: {trade_date} (override)")
    else:
        us_eastern = ZoneInfo("America/New_York")
        today_str = datetime.datetime.now(tz=us_eastern).strftime("%Y%m%d")
        trade_date = get_nearest_business_day(today_str, prev=True)
        logger.info(f"Batch reference date: {trade_date} (US Eastern Time)")
    quality_snapshot = trigger_quality.load_trigger_quality("US", trade_date)
    trigger_quality.log_snapshot(quality_snapshot, logger)

    tickers, snapshot, prev_snapshot, prev_date, universe_diagnostic = _load_screening_inputs(trade_date)
    from prism_core.batch_run_status import snapshot_coverage
    coverage = (universe_diagnostic['price_coverage'] if universe_diagnostic else
                snapshot_coverage(snapshot, prev_snapshot, tickers, trade_date, prev_date))
    trigger_errors = []
    if universe_diagnostic and universe_diagnostic['metadata_status'] != 'COMPLETE':
        trigger_errors.append({'trigger': 'Universe Eligibility', 'error_type': 'IncompleteMetadata'})
    logger.info('US snapshot coverage: %s', coverage)
    from observability import candidate_ledger as _ledger
    _ledger.save_screening_inputs({"snapshot": snapshot, "prev_snapshot": prev_snapshot},
                                  market="US", trade_date=trade_date, mode=trigger_time, log=logger,
                                  run_id=(_run_id := datetime.datetime.now().isoformat(timespec="seconds")))
    from prism_core.market_intelligence import optional_participation
    market_participation = (universe_diagnostic['market_participation'] if universe_diagnostic else
                            optional_participation(snapshot, prev_snapshot, "US", trade_date, len(tickers)))
    logger.debug(f"Previous trading day: {prev_date}")

    # Market cap is not a hard universe filter. It is loaded on demand only
    # when the morning primary triggers cannot fill the three analysis slots.
    cap_df = None
    cap_lookup_attempted = False
    cap_lookup_coverage = None
    primary_candidate_count = None
    capacity_fill_candidate_count = 0

    if trigger_time == "morning":
        logger.info("=== Morning Batch Execution ===")
        res1 = _run_trigger_fail_open(
            "Volume Surge Top",
            trigger_morning_volume_surge,
            trade_date,
            snapshot,
            prev_snapshot,
            None,
            _diagnostics=trigger_errors,
        )
        res2 = _run_trigger_fail_open(
            "Gap Up Momentum Top",
            trigger_morning_gap_up_momentum,
            trade_date,
            snapshot,
            prev_snapshot,
            None,
            _diagnostics=trigger_errors,
        )
        primary_tickers = set(res1.index).union(res2.index)
        primary_candidate_count = len(primary_tickers)
        needed = max(0, MORNING_TARGET_CANDIDATES - primary_candidate_count)
        res3 = pd.DataFrame()

        if needed:
            cap_lookup_attempted = True
            cap_source = _sanitize_numeric_snapshot(
                snapshot, source="capacity_fill_current"
            )
            cap_universe = (
                apply_absolute_filters(cap_source, min_value=MIN_TRADING_VALUE)
                if not cap_source.empty
                else pd.DataFrame()
            )
            cap_tickers = cap_universe.index.tolist()
            cap_df = _run_trigger_fail_open(
                "Market Cap Lookup",
                get_market_cap_df,
                cap_tickers,
                _diagnostics=trigger_errors,
                max_workers=MARKET_CAP_MAX_WORKERS,
            )
            cap_lookup_coverage = (
                len(cap_df) / len(cap_tickers) if cap_tickers else 0.0
            )
            logger.info(
                "[CAPACITY-FILL] primary=%d target=%d needed=%d "
                "cap_universe=%d cap_rows=%d coverage=%.1f%%",
                primary_candidate_count,
                MORNING_TARGET_CANDIDATES,
                needed,
                len(cap_tickers),
                len(cap_df),
                cap_lookup_coverage * 100,
            )
            if cap_lookup_coverage >= MARKET_CAP_MIN_COVERAGE:
                res3 = _run_trigger_fail_open(
                    "Value-to-Cap Ratio Top",
                    trigger_morning_value_to_cap_ratio,
                    trade_date,
                    snapshot,
                    prev_snapshot,
                    cap_df,
                    top_n=needed,
                    exclude_tickers=primary_tickers,
                    _diagnostics=trigger_errors,
                )
                if not res3.empty:
                    res3["CapacityFill"] = True
                    res3["CapacityFillReason"] = "primary_candidates_below_target"
                    capacity_fill_candidate_count = len(res3)
            else:
                logger.warning(
                    "[CAPACITY-FILL] skipped Value-to-Cap: cap coverage %.1f%% < %.1f%%",
                    cap_lookup_coverage * 100,
                    MARKET_CAP_MIN_COVERAGE * 100,
                )
        else:
            logger.info(
                "[CAPACITY-FILL] skipped: primary candidates already meet target (%d/%d)",
                primary_candidate_count,
                MORNING_TARGET_CANDIDATES,
            )

        triggers = {
            "Volume Surge Top": res1,
            "Gap Up Momentum Top": res2,
            "Value-to-Cap Ratio Top": res3
        }
    elif trigger_time == "afternoon":
        logger.info("=== Afternoon Batch Execution ===")
        res1 = _run_trigger_fail_open(
            "Intraday Rise Top",
            trigger_afternoon_daily_rise_top,
            trade_date,
            snapshot,
            prev_snapshot,
            cap_df,
            _diagnostics=trigger_errors,
        )
        res2 = _run_trigger_fail_open(
            "Closing Strength Top",
            trigger_afternoon_closing_strength,
            trade_date,
            snapshot,
            prev_snapshot,
            cap_df,
            _diagnostics=trigger_errors,
        )
        res3 = _run_trigger_fail_open(
            "Volume Surge Sideways",
            trigger_afternoon_volume_surge_flat,
            trade_date,
            snapshot,
            prev_snapshot,
            cap_df,
            _diagnostics=trigger_errors,
        )
        triggers = {
            "Intraday Rise Top": res1,
            "Closing Strength Top": res2,
            "Volume Surge Sideways": res3
        }
    else:
        logger.error("Invalid trigger_time. Use 'morning' or 'afternoon'.")
        return

    # === New triggers: active in all market conditions ===
    # Macro Sector Leader (requires macro_context)
    if macro_context:
        market_regime = macro_context.get("market_regime", "sideways")
        # Macro sector trigger: active in all regimes except strong_bull (momentum is primary there)
        if market_regime not in ("strong_bull",):
            res_macro = _run_trigger_fail_open(
                "Macro Sector Leader",
                trigger_macro_sector_leader,
                trade_date,
                snapshot,
                prev_snapshot,
                cap_df,
                macro_context,
                _diagnostics=trigger_errors,
            )
            if not res_macro.empty:
                triggers["Macro Sector Leader"] = res_macro
                logger.info(f"Macro Sector Leader: {len(res_macro)} candidates")

        # Contrarian value is not called since 2026-12-05 (0 buys of 26 candidates in 11 months; no edge
        # over the near-high control in a 5-year price replay). trigger_contrarian_value stays for a one-block revert.

    # Log trigger results
    active_triggers = sum(1 for df in triggers.values() if not df.empty)
    total_triggers = len(triggers)
    logger.info(f"Active triggers: {active_triggers}/{total_triggers}")

    for name, df in triggers.items():
        if df.empty:
            logger.info(f"{name}: No qualifying stocks")
        else:
            logger.info(f"{name} detected ({len(df)} stocks):")
            for ticker in df.index:
                company = df.loc[ticker, "CompanyName"] if "CompanyName" in df.columns else ""
                logger.info(f"  - {ticker} ({company})")

    # Final selection
    quality_capture = ({} if os.getenv('US_SCREENING_QUALITY_CAPTURE_ENABLED', '').lower() == 'true' else None)
    capture_args = ({'quality_capture': quality_capture, 'expected_completed_session': prev_date}
                    if quality_capture is not None else {})
    selection_diagnostics = {}
    final_results = select_final_tickers(triggers, trade_date=trade_date, macro_context=macro_context,
                                         trigger_weights=quality_snapshot.weights,
                                         selection_diagnostics=selection_diagnostics, **capture_args)
    selection_record = selection_diagnostics.get("trigger_quality")
    trigger_quality.emit_selection_record(selection_record, market="US", trade_date=trade_date,
                                          trigger_mode=trigger_time, log=logger)

    # "Steady Leader Pullback" (default off). observe: metadata + ledger only. live: at most one
    # pick joins final_results within the regime's hard cap, before the ledger is written.
    steady = (_steady_leader_detect(trade_date, prev_date, snapshot, prev_snapshot, universe_diagnostic)
              if trigger_time == "afternoon" else None)
    steady_block = steady[0] if steady else None
    if steady_block and steady_block["mode"] == "live":
        final_results = _steady_leader_live_merge(final_results, steady_block, snapshot,
                                                  prev_snapshot, selection_diagnostics)
    try:
        from observability import candidate_ledger
        candidate_ledger.record(selection_diagnostics.get("candidate_ledger"), market="US",
                                trade_date=trade_date, mode=trigger_time, log=logger,
                                market_regime=(macro_context or {}).get("market_regime"), run_id=_run_id)
    except Exception as exc:  # noqa: BLE001 - observation must not stop screening
        logger.warning("Candidate ledger unavailable: %s", type(exc).__name__)
    if steady_block:
        from prism_core import steady_leader_trigger as _slt
        _slt.record_ledger(steady_block, universe=steady[1], market="US",
                           market_regime=(macro_context or {}).get("market_regime"), log=logger)

    # Observation only (default off): never enters final_results or selection.
    pocket_pivot_block = (
        _pocket_pivot_observe(trade_date, prev_date, snapshot, prev_snapshot, universe_diagnostic,
                              (macro_context or {}).get("market_regime"))
        if trigger_time == "afternoon" else None)

    # Research observes a copy boundary, never modifies ranking, JSON or BUY inputs.
    if watch_batch_ref:
        try:
            from observability.oneil_watchlist import observe_batch
            observe_batch(final_results, trade_date, watch_batch_ref, regime_context=macro_context)
        except Exception:
            logger.warning("Optional watchlist SHADOW unavailable")

    # Save to JSON if requested
    if output_file:
        output_data = {}

        for trigger_type, stocks_df in final_results.items():
            if not stocks_df.empty:
                if trigger_type not in output_data:
                    output_data[trigger_type] = []

                for ticker in stocks_df.index:
                    stock_info = {
                        "ticker": ticker,
                        "name": stocks_df.loc[ticker, "CompanyName"] if "CompanyName" in stocks_df.columns else "",
                        "current_price": float(stocks_df.loc[ticker, "Close"]) if "Close" in stocks_df.columns else 0,
                        "change_rate": float(stocks_df.loc[ticker, "DailyChange"]) if "DailyChange" in stocks_df.columns else 0,
                        "volume": int(stocks_df.loc[ticker, "Volume"]) if "Volume" in stocks_df.columns else 0,
                        "trade_value": float(stocks_df.loc[ticker, "Amount"]) if "Amount" in stocks_df.columns else 0,
                    }

                    # Trigger-specific data
                    if "VolumeIncreaseRate" in stocks_df.columns and trigger_type == "Volume Surge Top":
                        stock_info["volume_increase"] = float(stocks_df.loc[ticker, "VolumeIncreaseRate"])
                    elif "GapUpRate" in stocks_df.columns:
                        stock_info["gap_rate"] = float(stocks_df.loc[ticker, "GapUpRate"])
                    elif "ValueCapRatio" in stocks_df.columns:
                        stock_info["value_cap_ratio"] = float(stocks_df.loc[ticker, "ValueCapRatio"])
                        stock_info["market_cap"] = float(stocks_df.loc[ticker, "MarketCap"])
                    elif "ClosingStrength" in stocks_df.columns:
                        stock_info["closing_strength"] = float(stocks_df.loc[ticker, "ClosingStrength"])

                    # Unknown scenario fields are not executable screening targets.
                    if "screening_price_evidence" in stocks_df.columns:
                        evidence = stocks_df.at[ticker, "screening_price_evidence"]
                        stock_info["screening_price_evidence"] = evidence if isinstance(evidence, dict) else None
                    if "AgentFitScore" in stocks_df.columns:
                        for field in ("agent_fit_score", "risk_reward_ratio", "stop_loss_pct",
                                      "stop_loss_price", "target_price"):
                            stock_info[field] = None
                    stock_info["screening_score_version"] = (
                        "momentum_rs_extension_v2" if "FinalScore" in stocks_df.columns
                        else "trigger_native_unblended"
                    )
                    if "FinalScore" in stocks_df.columns:
                        stock_info["final_score"] = float(stocks_df.loc[ticker, "FinalScore"])

                    # Selection channel (top-down vs bottom-up)
                    if "SelectionChannel" in stocks_df.columns:
                        stock_info["selection_channel"] = str(stocks_df.loc[ticker, "SelectionChannel"])
                    stock_info["trigger_quality_weight"] = quality_snapshot.weight(trigger_type)
                    if "steady_leader_signal_date" in stocks_df.columns:
                        from prism_core.steady_leader_trigger import export_fields
                        stock_info["steady_leader"] = export_fields(stocks_df.loc[ticker])

                    if "CapacityFill" in stocks_df.columns:
                        stock_info["capacity_fill"] = bool(stocks_df.loc[ticker, "CapacityFill"])
                        stock_info["capacity_fill_reason"] = str(stocks_df.loc[ticker, "CapacityFillReason"])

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

        # Metadata
        output_data["metadata"] = {
            "snapshot_coverage": coverage,
            **({'screening_quality_candidates': quality_capture} if quality_capture is not None else {}),
            **({'universe_eligibility': universe_diagnostic} if universe_diagnostic else {}),
            "trigger_errors": trigger_errors,
            **({"market_participation": market_participation} if market_participation else {}),
            "run_time": datetime.datetime.now().isoformat(),
            "trigger_mode": trigger_time,
            "trade_date": trade_date,
            "selection_mode": "hybrid",
            "lookback_days": 10,
            "market": "US",
            "min_market_cap_usd": universe_diagnostic['min_market_cap_usd'] if universe_diagnostic else None,
            "min_trading_value_usd": MIN_TRADING_VALUE,
            "selection_strategy": "hybrid_topdown_bottomup" if macro_context else "pure_bottomup",
            "market_regime": _market_regime,
            "primary_trend_regime": _primary_trend_regime or _market_regime,
            "effective_entry_regime": _effective_entry_regime or _market_regime,
            "swing_state": _swing_state,
            "topdown_slots": _topdown_slots,
            "bottomup_slots": _bottomup_slots,
            "topdown_count": _topdown_count,
            "bottomup_count": _bottomup_count,
            "morning_target_candidates": MORNING_TARGET_CANDIDATES,
            "primary_candidate_count": primary_candidate_count,
            "capacity_fill_candidate_count": capacity_fill_candidate_count,
            "market_cap_lookup_attempted": cap_lookup_attempted,
            "market_cap_lookup_coverage": cap_lookup_coverage,
            "trigger_quality": {**quality_snapshot.to_metadata(),
                                **({"selection": selection_record} if selection_record else {})},
            **({"pocket_pivot_observe": pocket_pivot_block} if pocket_pivot_block else {}),
            **({"steady_leader": steady_block} if steady_block else {}),
        }

        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(output_data, f, ensure_ascii=False, indent=2)

        logger.info(f"Results saved to {output_file}")

    return final_results


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="US Trigger Batch Execution")
    parser.add_argument("mode", help="Execution mode (morning or afternoon)")
    parser.add_argument("log_level", nargs="?", default="INFO", help="Logging level")
    parser.add_argument("--output", help="Output JSON file path")

    args = parser.parse_args()

    run_batch(args.mode, args.log_level, args.output)
