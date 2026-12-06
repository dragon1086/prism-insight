"""
Data Prefetch Module for Korean Stock Analysis

Pre-fetches stock data through the repository-owned provider-chain adapter
(not via MCP protocol), eliminating MCP tool call round-trips during analysis.

Architecture:
- Direct call: repository market_data adapter → provider chain → Dict → markdown
- MCP fallback: if import fails, agents use MCP tool calls as before (no prefetch)

This mirrors the US module's pattern (us_data_client.py direct import).
"""

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


_KIS_UNAVAILABLE_CONTEXT = """## KIS verified market data
- Source: KIS
- Status: KIS data unavailable
- Price, volume, and market capitalization: UNKNOWN
"""


def _dict_to_markdown(data: dict, title: str = "") -> str:
    """Convert MCP server's dict response to markdown table string.

    The kospi_kosdaq MCP server functions return Dict[str, Any] with date keys.
    This converts them back to DataFrame for markdown rendering.

    Args:
        data: Date-keyed dict from MCP server functions (e.g., {"2026-02-09": {"Open": ..., ...}})
        title: Optional title to prepend

    Returns:
        Markdown table string, or empty string if data is empty/error
    """
    if not data or "error" in data:
        return ""

    metadata = data.get("__meta__") if isinstance(data, dict) else None
    rows = {key: value for key, value in data.items() if key != "__meta__"}
    df = pd.DataFrame.from_dict(rows, orient='index')
    if df.empty:
        return ""

    df.index.name = "Date"
    # Library/provider responses may arrive newest-first. Preserve every row,
    # but use chronological order when all labels are valid dates.
    dates = pd.to_datetime(df.index, errors="coerce")
    if dates.notna().all():
        df = df.iloc[np.argsort(dates, kind="stable")]

    result = ""
    if title:
        result += f"### {title}\n\n"

    if isinstance(metadata, dict):
        if metadata.get("note"):
            result += f"> **데이터 상태:** {metadata['note']}\n\n"
        fields = []
        for key in ("data_status", "as_of", "observed_at", "source", "provider", "bar_status", "latest_only", "unit", "derivation", "precision_krw"):
            value = metadata.get(key)
            if isinstance(value, (str, int, float, bool)) and value != "":
                fields.append(f"{key}={str(value).replace(chr(10), ' ')[:256]}")
        if fields:
            result += "> **원천 메타데이터:** " + "; ".join(fields) + "\n\n"
        derivation = metadata.get("derivation_fields")
        if isinstance(derivation, list) and all(isinstance(item, str) for item in derivation):
            result += "> **계산 입력:** " + ", ".join(derivation)[:256] + "\n\n"

    result += df.to_markdown(index=True) + "\n"
    return result


def _frame_to_markdown(frame: pd.DataFrame, title: str) -> str:
    """Render a KIS DataFrame without routing through the MCP compatibility layer."""
    if frame is None or frame.empty:
        return ""
    rendered = frame.copy().sort_index().tail(5)
    rendered = rendered.astype(object).where(pd.notna(rendered), "UNKNOWN")
    rendered.index = [
        value.strftime("%Y%m%d") if hasattr(value, "strftime") else str(value)
        for value in rendered.index
    ]
    rendered.index.name = "Date"
    return f"### {title}\n\n{rendered.to_markdown(index=True)}\n"


def _get_mcp_server_module():
    """Reuse the same provider chain as tools, without legacy eager KRX login.

    Returns:
        The repository KIS adapter, or None if import fails
    """
    try:
        from cores.market_data import mcp_server as server
        return server
    except ImportError:
        logger.warning("Repository market-data adapter unavailable, prefetch disabled")
        return None


def _prefetch_sector_info(reference_date: str, market: str) -> dict:
    """Optional KIS classification; unavailable fields cannot erase price data."""
    try:
        from cores.kis_sector_map import get_sector_info
        data = get_sector_info(reference_date, market=market)
        return data if isinstance(data, dict) and "error" not in data else {}
    except Exception as exc:
        logger.warning("Sector classification unavailable: %s", type(exc).__name__)
        return {}


def prefetch_stock_ohlcv(company_code: str, start_date: str, end_date: str, *, _capture=None) -> str:
    """Prefetch stock OHLCV data via kospi_kosdaq MCP server library.

    Args:
        company_code: 6-digit stock code (e.g., "005930")
        start_date: Start date (YYYYMMDD)
        end_date: End date (YYYYMMDD)

    Returns:
        Markdown formatted OHLCV data string, or empty string on error
    """
    try:
        server = _get_mcp_server_module()
        if not server:
            return ""

        data = server.get_stock_ohlcv(start_date, end_date, company_code)
        if _capture is not None:
            _capture["stock_ohlcv"] = data

        return _dict_to_markdown(data, f"Stock OHLCV: {company_code} ({start_date}~{end_date})")
    except Exception as e:
        logger.error(f"Error prefetching OHLCV for {company_code}: {e}")
        return ""


def prefetch_telegram_summary_data(
    company_code: str,
    reference_date: str,
    *,
    asof_kst=None,
) -> str:
    """Fetch compact KIS evidence for Telegram summary generation.

    This is a direct Python call to the repository-owned KIS adapter, not an MCP
    tool call. Missing data stays explicitly unknown; summary agents do not get
    an MCP fallback that could silently reintroduce retired providers.
    """
    try:
        end = datetime.strptime(str(reference_date), "%Y%m%d")
    except ValueError:
        logger.warning("Invalid Telegram summary reference date: %r", reference_date)
        return _KIS_UNAVAILABLE_CONTEXT

    try:
        from cores.market_data import get_market_cap_by_date, get_market_ohlcv_by_date
    except ImportError:
        logger.warning("KIS market-data adapter unavailable for Telegram summary")
        return _KIS_UNAVAILABLE_CONTEXT

    start_date = (end - timedelta(days=10)).strftime("%Y%m%d")
    end_date = end.strftime("%Y%m%d")
    current_kst = asof_kst or datetime.now(ZoneInfo("Asia/Seoul"))
    market_cap_date = current_kst.strftime("%Y%m%d")

    try:
        ohlcv = get_market_ohlcv_by_date(start_date, end_date, company_code)
    except Exception as exc:  # noqa: BLE001 - fail-soft evidence boundary
        logger.warning("KIS Telegram OHLCV unavailable: %s", type(exc).__name__)
        ohlcv = pd.DataFrame()

    try:
        market_cap = get_market_cap_by_date(
            market_cap_date,
            market_cap_date,
            company_code,
        )
    except Exception as exc:  # noqa: BLE001 - fail-soft evidence boundary
        logger.warning("KIS Telegram market cap unavailable: %s", type(exc).__name__)
        market_cap = pd.DataFrame()

    ohlcv_md = _frame_to_markdown(ohlcv, "Recent OHLCV")
    market_cap_md = _frame_to_markdown(
        market_cap,
        f"Current market capitalization (KIS snapshot as of {market_cap_date})",
    )
    if not ohlcv_md and not market_cap_md:
        return _KIS_UNAVAILABLE_CONTEXT

    sections = [
        "## KIS verified market data",
        f"- Reference date: {end_date}",
        "- Source: KIS",
        "- Use only the values below. Missing values are UNKNOWN.",
    ]
    sections.append(ohlcv_md or "### Recent OHLCV\nUNKNOWN")
    sections.append(market_cap_md or "### Market capitalization\nUNKNOWN")
    return "\n\n".join(sections)


def prefetch_stock_trading_volume(company_code: str, start_date: str, end_date: str, *, _capture=None) -> str:
    """Prefetch investor trading volume data via kospi_kosdaq MCP server library.

    Args:
        company_code: 6-digit stock code
        start_date: Start date (YYYYMMDD)
        end_date: End date (YYYYMMDD)

    Returns:
        Markdown formatted trading volume data string, or empty string on error
    """
    try:
        server = _get_mcp_server_module()
        if not server:
            return ""

        data = server.get_stock_trading_volume(start_date, end_date, company_code)
        if _capture is not None:
            _capture["trading_volume"] = data

        return _dict_to_markdown(data, f"Investor Trading Volume: {company_code} ({start_date}~{end_date})")
    except Exception as e:
        logger.error(f"Error prefetching trading volume for {company_code}: {e}")
        return ""


def prefetch_index_ohlcv(index_ticker: str, start_date: str, end_date: str, *, _capture=None) -> str:
    """Prefetch market index OHLCV data via kospi_kosdaq MCP server library.

    Args:
        index_ticker: Index ticker ("1001" for KOSPI, "2001" for KOSDAQ)
        start_date: Start date (YYYYMMDD)
        end_date: End date (YYYYMMDD)

    Returns:
        Markdown formatted index data string, or empty string on error
    """
    try:
        server = _get_mcp_server_module()
        if not server:
            return ""

        index_name = "KOSPI" if index_ticker == "1001" else "KOSDAQ" if index_ticker == "2001" else index_ticker

        data = server.get_index_ohlcv(start_date, end_date, index_ticker)
        if _capture is not None:
            _capture["index_" + index_ticker] = data

        return _dict_to_markdown(data, f"{index_name} Index ({start_date}~{end_date})")
    except Exception as e:
        logger.error(f"Error prefetching index OHLCV for {index_ticker}: {e}")
        return ""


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
            service="prism-kr-regime",
            market=market,
            attributes={
                "ingestion_mode": "live",
                **{key: value for key, value in rec.items() if key not in {"ts", "market"}},
            },
        )
        logger.info(f"[regime] {market}: {rec['regime']} (conf {rec['confidence']})")
    except Exception as e:
        logger.warning(f"[regime] snapshot log failed: {e}")


def prefetch_macro_intelligence_data(reference_date: str) -> dict:
    """Prefetch data for macro intelligence analysis.

    Fetches KOSPI/KOSDAQ index data and sector mapping, then computes market regime
    programmatically from price data (not LLM-based).

    Args:
        reference_date: Analysis date (YYYYMMDD)

    Returns:
        Dictionary with:
        - "kospi_ohlcv_md": KOSPI 20-day OHLCV as markdown
        - "kosdaq_ohlcv_md": KOSDAQ 20-day OHLCV as markdown
        - "sector_map": ticker → sector mapping dict
        - "computed_regime": programmatically computed regime info dict
    """
    from datetime import datetime, timedelta

    result = {}

    server = _get_mcp_server_module()
    if not server:
        return result

    ref_dt = datetime.strptime(reference_date, "%Y%m%d")
    start_date = (ref_dt - timedelta(days=45)).strftime("%Y%m%d")
    # regime 계산용 별도 장기 구간(60/120일선 필요). 마크다운(start_date, 45일)은 불변.
    regime_start_date = (ref_dt - timedelta(days=250)).strftime("%Y%m%d")

    # 1. KOSPI index OHLCV
    kospi_md = prefetch_index_ohlcv("1001", start_date, reference_date)
    if kospi_md:
        result["kospi_ohlcv_md"] = kospi_md

    # 2. KOSDAQ index OHLCV
    kosdaq_md = prefetch_index_ohlcv("2001", start_date, reference_date)
    if kosdaq_md:
        result["kosdaq_ohlcv_md"] = kosdaq_md

    # 3. Sector map (ticker → sector name) via get_sector_info
    try:
        import json as _json
        # Fetch KOSPI + KOSDAQ sector classifications
        kospi_sectors = _prefetch_sector_info(reference_date, "KOSPI")
        kosdaq_sectors = _prefetch_sector_info(reference_date, "KOSDAQ")
        sector_data = {}
        for raw in [kospi_sectors, kosdaq_sectors]:
            parsed = _json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(parsed, dict) and "error" not in parsed:
                sector_data.update(parsed)
        if sector_data:
            result["sector_map"] = sector_data
            logger.info(f"Prefetched sector_map: {len(sector_data)} tickers")
        else:
            logger.warning("Sector map not available from get_sector_info")
    except Exception as e:
        logger.error(f"Error fetching sector map: {e}")

    # 4. Compute regime from raw KOSPI data
    try:
        kospi_raw = server.get_index_ohlcv(regime_start_date, reference_date, "1001")
        kosdaq_raw = server.get_index_ohlcv(regime_start_date, reference_date, "2001")
        if kospi_raw:
            result["computed_regime"] = _compute_kr_regime(kospi_raw, kosdaq_raw)
            _log_regime_snapshot("KR", result["computed_regime"])
    except Exception as e:
        logger.error(f"Error computing regime: {e}")

    if result:
        logger.info(f"Prefetched macro intelligence data: {list(result.keys())}")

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
# 문제: 장기이평(60/120일선) 위에 '가격 레벨이 지연되어' 떠 있으나 실제로는 급락형 고변동
# (whipsaw) 국면이 strong/moderate_bull 로 관대하게 분류돼 고점매수→손절이 반복되는 것.
# 분산일과 달리 이건 '강등'을 하되, melt-up(급등, 신고가 부근 고변동)은 건드리지 않는다:
#   낙폭 조건(20일 고점 대비 하락)이 있어야만 발동하므로 신고가 부근 급등장은 배제된다.
#   → 247-250줄에서 우려한 'melt-up 조기청산' 문제를 구조적으로 회피(과최적화 경계 존중).
HIVOL_DD_VOL_PCT = 2.5       # 최근 10일 일간수익률 표준편차 임계(%). KOSPI 평시 ~1%.
HIVOL_DD_DRAWDOWN_PCT = 8.0  # 최근 20일 고점 대비 낙폭 임계(%).
HIVOL_DD_NET_DECLINE_PCT = -3.0  # 최근 10일 '순변화' 임계(%). 급등형(net +) 배제 핵심조건.
HIVOL_DD_CONFIDENCE = 0.55   # 강등 시 신뢰도(낮춤).
_BULL_REGIMES_KR = ("strong_bull", "moderate_bull")


def _high_vol_drawdown_override(closes, regime: str, confidence: float):
    """급락형 고변동 국면이면 bull 라벨을 sideways 로 강등(순수 함수, 부작용 없음).

    발동 조건(모두 충족):
      1) regime 이 bull 계열(strong_bull/moderate_bull)
      2) 최근 10일 실현변동성(일수익률 std) >= HIVOL_DD_VOL_PCT
      3) 최근 20일 고점 대비 낙폭 >= HIVOL_DD_DRAWDOWN_PCT  (= melt-up 이 아님)

    강등은 sideways 까지만(약세장 아님) — 기존 REGIME 매수 문턱/슬롯/가중치가
    자동으로 보수화된다. melt-up 은 낙폭 조건 때문에 절대 발동하지 않는다.

    Returns:
        (regime, confidence, reason) — 미발동 시 reason 은 None.
    """
    if regime not in _BULL_REGIMES_KR:
        return regime, confidence, None
    if closes is None or len(closes) < 11:
        return regime, confidence, None
    arr = np.asarray(closes, dtype=float)
    arr = arr[~np.isnan(arr)]
    if len(arr) < 11:
        return regime, confidence, None
    recent = arr[-11:]
    rets = np.diff(recent) / recent[:-1]          # 최근 10 일간수익률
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


def _sibling_regime_policy():
    """This directory's regime_policy.py by path, so a shadowed `cores` package cannot swap it."""
    import importlib.util
    import sys
    from pathlib import Path

    rp = sys.modules.get("prism_root_regime_policy")
    if rp is None:
        spec = importlib.util.spec_from_file_location(
            "prism_root_regime_policy", Path(__file__).with_name("regime_policy.py"))
        rp = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = rp  # register before exec (frozen dataclass, py3.14)
        spec.loader.exec_module(rp)
    return rp


def _inject_distribution_days(index_summary, df, close_col) -> None:
    """Market Pulse 분산일 수를 index_summary에 정보로 주입(강등 없음).

    게이트가 읽는 값과 같은 기계(cores.regime_policy.replay_distribution_days)를 같은 KOSPI 바에
    재생한다(FTD·조정 탈출 뒤 창 리셋 포함). 거래량 없음·30거래일 미만·오류면 None.
    regime/confidence는 변경하지 않는다.
    """
    index_summary["distribution_window"] = DISTRIBUTION_WINDOW
    index_summary["distribution_days"] = None
    try:
        rp = _sibling_regime_policy()
        mp = rp._load_root_cores("market_pulse")
        frame = df.sort_index().dropna(subset=[close_col])
        vol = next((c for c in ("Volume", "거래량", "volume") if c in frame.columns), None)
        index_summary["distribution_days"] = rp.replay_distribution_days(
            rp._df_to_bars(frame, close_col, vol, mp.DailyBar))
    except Exception as e:
        logger.warning(f"[regime] distribution days unavailable: {e}")

def _compute_kr_regime(kospi_ohlcv: dict, kosdaq_ohlcv: dict = None) -> dict:
    """Compute KR market regime programmatically from KOSPI OHLCV data.

    Uses 20-day MA position and 2-week change rate for classification.

    Returns:
        Dict with regime classification, index summary, and confidence.
    """
    df = pd.DataFrame.from_dict({key: value for key, value in kospi_ohlcv.items() if key != "__meta__"}, orient='index')
    if df.empty or len(df) < 10:
        return {"market_regime": "sideways", "regime_confidence": 0.3, "simple_ma_regime": "sideways"}

    df.index = pd.to_datetime(df.index)
    df = df.sort_index()
    df_20d = df.tail(20)

    # Determine close column name (could be "Close" or "종가")
    close_col = None
    for col_name in ["Close", "종가"]:
        if col_name in df.columns:
            close_col = col_name
            break
    if not close_col:
        close_col = df.columns[3]  # fallback to 4th column (typically Close)

    current_price = float(df_20d[close_col].iloc[-1])
    ma_20d = float(df_20d[close_col].mean())

    # 2-week change (last 10 trading days)
    if len(df_20d) >= 10:
        price_2w_ago = float(df_20d[close_col].iloc[-10])
    else:
        price_2w_ago = float(df_20d[close_col].iloc[0])
    change_2w_pct = ((current_price - price_2w_ago) / price_2w_ago) * 100

    # MA position (short-term, 20-day = 생명선)
    ma_diff_pct = ((current_price - ma_20d) / ma_20d) * 100
    above_ma = current_price > ma_20d

    # Trend MAs (60/120) from FULL history — needs ~250d fetch.
    # KR 관례: 60일선=수급선(중기), 120일선=경기선(중장기 추세 분기).
    closes_full = df[close_col].dropna()
    ma_60 = float(closes_full.tail(60).mean()) if len(closes_full) >= 60 else None
    ma_120 = float(closes_full.tail(120).mean()) if len(closes_full) >= 120 else None
    above_60 = (current_price > ma_60) if ma_60 is not None else None
    above_120 = (current_price > ma_120) if ma_120 is not None else None
    # golden = 60일선 > 120일선 (정배열 경향); False = 데드크로스
    golden = (ma_60 > ma_120) if (ma_60 is not None and ma_120 is not None) else None

    # simple_ma_regime (pure index-based)
    if abs(ma_diff_pct) <= 0.5:
        simple_ma_regime = "sideways"
    elif above_ma:
        simple_ma_regime = "bull"
    else:
        simple_ma_regime = "bear"

    # KOSPI 20d trend
    if change_2w_pct > 2:
        kospi_trend = "up"
    elif change_2w_pct < -2:
        kospi_trend = "down"
    else:
        kospi_trend = "sideways"

    # Market regime classification.
    # Trend-template (120일선 primary divider) when 120MA available; else legacy 20MA logic.
    # Output strings unchanged (6 regimes) so downstream buy-matrix/prompts stay compatible.
    if ma_120 is not None:
        if above_120:
            # 중장기 상승추세 (가격 > 120일선)
            if above_60 and golden and change_2w_pct > 5:
                regime = "strong_bull"
                confidence = 0.90
            elif above_60 or change_2w_pct >= 0:
                regime = "moderate_bull"
                confidence = 0.78
            else:
                regime = "sideways"
                confidence = 0.62
        else:
            # 120일선 아래 = 중장기 하락추세 → 'bull' 금지. 약세장 반등 방어:
            # 120선 아래에서의 단기 급반등은 strong_bull 이 아니라 sideways(보수)로 분류.
            if golden is False and change_2w_pct < -5:
                regime = "strong_bear"
                confidence = 0.90
            elif change_2w_pct < 0:
                regime = "moderate_bear"
                confidence = 0.78
            else:
                regime = "sideways"
                confidence = 0.55
    else:
        # Legacy 20MA logic (insufficient history for 120MA) — backward compatible
        if above_ma and change_2w_pct > 5:
            regime = "strong_bull"
            confidence = 0.85
        elif above_ma and change_2w_pct >= 0:
            regime = "moderate_bull"
            confidence = 0.75
        elif abs(ma_diff_pct) <= 1 and abs(change_2w_pct) < 2:
            regime = "sideways"
            confidence = 0.65
        elif not above_ma and change_2w_pct < -5:
            regime = "strong_bear"
            confidence = 0.85
        else:
            regime = "moderate_bear"
            confidence = 0.75

    # KOSDAQ trend (if available)
    kosdaq_trend = "sideways"
    if kosdaq_ohlcv:
        try:
            kd_df = pd.DataFrame.from_dict({key: value for key, value in kosdaq_ohlcv.items() if key != "__meta__"}, orient='index')
            kd_df.index = pd.to_datetime(kd_df.index)
            kd_df = kd_df.sort_index().tail(20)
            kd_close = None
            for col_name in ["Close", "종가"]:
                if col_name in kd_df.columns:
                    kd_close = col_name
                    break
            if kd_close and len(kd_df) >= 10:
                kd_current = float(kd_df[kd_close].iloc[-1])
                kd_prev = float(kd_df[kd_close].iloc[-10])
                kd_change = ((kd_current - kd_prev) / kd_prev) * 100
                if kd_change > 2:
                    kosdaq_trend = "up"
                elif kd_change < -2:
                    kosdaq_trend = "down"
        except Exception:
            pass

    index_summary = {
        "kospi_20d_trend": kospi_trend,
        "kospi_vs_20d_ma": "above" if above_ma else "below",
        "kospi_2w_change_pct": round(change_2w_pct, 2),
        "kospi_current": round(current_price, 2),
        "kospi_20d_ma": round(ma_20d, 2),
        "kosdaq_20d_trend": kosdaq_trend,
    }
    # Trend MA fields (additive — present only when enough history)
    if ma_60 is not None:
        index_summary["kospi_60d_ma"] = round(ma_60, 2)
        index_summary["kospi_vs_60d_ma"] = "above" if above_60 else "below"
    if ma_120 is not None:
        index_summary["kospi_120d_ma"] = round(ma_120, 2)
        index_summary["kospi_vs_120d_ma"] = "above" if above_120 else "below"
    if golden is not None:
        index_summary["kospi_ma_60_120_cross"] = "golden" if golden else "dead"

    # O'Neil 분산일 결정론 카운트를 index_summary에 정보로 주입(강등 없음 — LLM이 프롬프트에서 판단)
    _inject_distribution_days(index_summary, df, close_col)

    # 고변동·낙폭 override (모드: active[기본]/shadow/off).
    #   shadow = 강등 '판단'만 계산·로깅하고 regime 은 그대로(긴급 관찰용).
    #   active = 실제 강등 적용.  off = 완전 비활성.
    # active 전환은 급락형 고변동 오판을 신규매수 레짐에 반영한다.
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
                logger.info(f"[regime] KR HIVOL override ACTIVE: {_reason}")
                regime, confidence = _new_regime, _new_conf
            else:
                logger.info(f"[regime] KR HIVOL override SHADOW(관찰,미적용): would {_reason}")

    return {
        "market_regime": regime,
        "regime_confidence": confidence,
        "simple_ma_regime": simple_ma_regime,
        "index_summary": index_summary,
    }


# Window prefetch_macro_intelligence_data hands _compute_kr_regime (calendar days ending on the session).
KR_REGIME_WINDOW_DAYS = 250


def kr_regime_labels_before(today=None) -> list:
    """KR regime labels of the completed sessions before ``today`` (KST), oldest first.

    Each label is _compute_kr_regime on that session's own production window, walked back only as
    far as prism_core.sideways_from_bull needs. A session whose window the fetch cannot fully cover
    gets None (unknown), never a label from a shorter history. The list also carries the last
    session's date (``last_session``) for the narrow-bull gate's breadth lookup.
    """
    from cores.market_data import get_index_ohlcv_by_date
    from prism_core.deceptive_bull import SessionLabels
    from prism_core.sideways_from_bull import LOOKBACK_SESSIONS, walk_back_labels

    today = today or datetime.now(ZoneInfo("Asia/Seoul")).date()
    start = today - timedelta(days=KR_REGIME_WINDOW_DAYS + 2 * LOOKBACK_SESSIONS)
    frame = get_index_ohlcv_by_date(start.strftime("%Y%m%d"), today.strftime("%Y%m%d"), "1001")
    if frame is None or frame.empty or "Close" not in frame.columns:
        return SessionLabels()
    closes = frame["Close"].dropna().sort_index()
    closes = closes[closes.index.date < today]   # today's bar is still forming

    def label_at(i):
        day = closes.index[i]
        window_start = day - pd.Timedelta(days=KR_REGIME_WINDOW_DAYS)
        if closes.index[0] > window_start + pd.Timedelta(days=7):
            return None
        window = closes[(closes.index >= window_start) & (closes.index <= day)]
        return _compute_kr_regime({d.strftime("%Y-%m-%d"): {"Close": float(v)} for d, v in window.items()}
                                  ).get("market_regime")

    labels = SessionLabels(walk_back_labels(label_at, len(closes)))
    if len(closes):
        labels.last_session = closes.index[-1].date()
    return labels


def _prefetch_corporate_action_flags(company_code: str, reference_date: str):
    """KIS per-session 락구분 flags covering the 30-session flow window, or None (unknown)."""
    # Same provider module as the other prefetch reads; a module without the
    # capability (e.g. a test double) simply leaves the check unknown.
    fetch = getattr(_get_mcp_server_module(), "get_corporate_action_flags", None)
    if fetch is None:
        return None
    try:
        end = datetime.strptime(str(reference_date), "%Y%m%d")
        # 70 calendar days comfortably cover 30 sessions plus holidays.
        flags = fetch(
            (end - timedelta(days=70)).strftime("%Y%m%d"), end.strftime("%Y%m%d"), company_code)
    except Exception as e:  # noqa: BLE001 - optional evidence; unknown stays unknown
        logger.warning(f"Corporate-action flags unavailable for {company_code}: {type(e).__name__}")
        return None
    return flags if isinstance(flags, pd.DataFrame) and not flags.empty else None


def prefetch_kr_analysis_data(company_code: str, reference_date: str, max_years_ago: str, *, asof_utc=None) -> dict:
    """Prefetch all data needed for KR stock analysis agents.

    Calls kospi_kosdaq MCP server's library functions directly (not via MCP protocol).
    If the library is unavailable, returns empty dict and agents fall back to MCP tool calls.

    Args:
        company_code: 6-digit stock code
        reference_date: Analysis reference date (YYYYMMDD)
        max_years_ago: Start date for data collection (YYYYMMDD)

    Returns:
        Dictionary with prefetched data:
        - "stock_ohlcv": OHLCV data as markdown
        - "trading_volume": Investor trading volume as markdown
        - "kospi_index": KOSPI index data as markdown
        - "kosdaq_index": KOSDAQ index data as markdown
        Returns empty dict on total failure.
    """
    result = {}

    # Retain existing responses locally; derived facts add no network calls.
    captured = {}
    # 1. Stock OHLCV data
    stock_ohlcv = prefetch_stock_ohlcv(company_code, max_years_ago, reference_date, _capture=captured)
    if stock_ohlcv:
        result["stock_ohlcv"] = stock_ohlcv

    # 2. Investor trading volume data
    trading_volume = prefetch_stock_trading_volume(company_code, max_years_ago, reference_date, _capture=captured)
    if trading_volume:
        result["trading_volume"] = trading_volume

    # 3. KOSPI index data
    kospi_index = prefetch_index_ohlcv("1001", max_years_ago, reference_date, _capture=captured)
    if kospi_index:
        result["kospi_index"] = kospi_index

    # 4. KOSDAQ index data
    kosdaq_index = prefetch_index_ohlcv("2001", max_years_ago, reference_date, _capture=captured)
    if kosdaq_index:
        result["kosdaq_index"] = kosdaq_index

    if captured:
        from cores.report_calculations import (
            compute_prefetched_report_metrics,
            render_report_metrics,
        )
        from prism_core.kr_flow_evidence import (
            compute_kr_flow_evidence,
            render_kr_flow_evidence,
        )

        calculation_time = pd.Timestamp.now(tz="UTC") if asof_utc is None else asof_utc
        evidence = compute_kr_flow_evidence(
            captured.get("trading_volume"), captured.get("stock_ohlcv"),
            captured.get("index_1001"),
            asof_utc=calculation_time,
            corporate_actions=_prefetch_corporate_action_flags(company_code, reference_date))
        result["flow_evidence"] = render_kr_flow_evidence(evidence)
        from prism_core.kr_report_context import render_flow_reference
        result['flow_evidence_public'] = render_flow_reference(evidence)
        if trading_volume:
            result["trading_volume"] += result["flow_evidence"]
        calculations = compute_prefetched_report_metrics(
            captured, ticker=company_code, reference_date=reference_date,
            asof_utc=calculation_time)
        result["report_calculations"] = calculations
        result["report_calculation_reference"] = render_report_metrics(calculations, scope="stock")
        result["market_calculation_reference"] = render_report_metrics(calculations, scope="market")

    if result:
        logger.info(f"Prefetched KR data for {company_code}: {list(result.keys())}")
    else:
        logger.warning(f"Failed to prefetch any KR data for {company_code}")

    return result
