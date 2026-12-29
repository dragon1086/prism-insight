"""Intraday all-stock snapshot from KIS's 30-stock quote endpoint."""

from __future__ import annotations

from collections import deque
from io import BytesIO
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_FLOOR
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import json
import logging
import math
import os
import struct
import tempfile
import time
from typing import Iterable
import zipfile

import pandas as pd
import requests

from prism_core.safe_sleeve import PRODUCTS as SLEEVE_PRODUCTS

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MarketSnapshotBundle:
    snapshot: pd.DataFrame
    prev_snapshot: pd.DataFrame
    cap_df: pd.DataFrame
    prev_date: str
    source: str


@dataclass(frozen=True)
class KisMasterData:
    names: dict[str, str]
    cap_df: pd.DataFrame
    listed_dates: dict[str, str]
    observed_date: str
    markets: dict[str, str]
    industry_codes: dict[str, str]
    previous_volumes: dict[str, float]
    base_prices: dict[str, str] = field(default_factory=dict)
    action_flags: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    etp_names: dict[str, str] = field(default_factory=dict)


_MASTER_CACHE: KisMasterData | None = None


def _today_kst() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d")


_URL = "/uapi/domestic-stock/v1/quotations/intstock-multprice"
_TR_ID = "FHKST11300006"
_CHUNK_SIZE = 30
_UNKNOWN_CAP_LIMIT = 3
# KIS header 락구분 (flng_cls_code): 02 배당락, 04 권배락.
_EX_DIVIDEND_FLAGS = frozenset({"02", "04"})
# Year-end ex-dividend day 2026-12-29 had 10; 3x that (~1% of the universe) means a broken master.
_EX_DIVIDEND_MISMATCH_LIMIT = 30
_KOSPI_WIDTHS = [
    2, 1, 4, 4, 4, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
    1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 9, 5, 5, 1, 1,
    1, 2, 1, 1, 1, 2, 2, 2, 3, 1, 3, 12, 12, 8, 15, 21,
    2, 7, 1, 1, 1, 1, 1, 9, 9, 9, 5, 9, 8, 9, 3, 1, 1, 1,
]
_KOSDAQ_WIDTHS = [
    2, 1, 4, 4, 4, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
    1, 1, 1, 1, 1, 1, 1, 1, 9, 5, 5, 1, 1, 1, 2, 1, 1, 1,
    2, 2, 2, 3, 1, 3, 12, 12, 8, 15, 21, 2, 7, 1, 1, 1,
    1, 9, 9, 9, 5, 9, 8, 9, 3, 1, 1, 1,
]
_MASTER_SPECS = (
    ("https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip", _KOSPI_WIDTHS, 12),
    ("https://new.real.download.dws.co.kr/common/master/kosdaq_code.mst.zip", _KOSDAQ_WIDTHS, 8),
)
# KIS master ETP code: 2 ETF, 8 single-stock leveraged ETF, 3/4/9 ETN (5 is an X-class fund, not an ETP).
_ETP_KINDS = frozenset({"2", "8", "3", "4", "9"})
_COLUMNS = {
    "inter2_oprc": "Open",
    "inter2_hgpr": "High",
    "inter2_lwpr": "Low",
    "inter2_prpr": "Close",
    "acml_vol": "Volume",
    "acml_tr_pbmn": "Amount",
}


class KisSnapshotError(RuntimeError):
    """KIS could not return a complete, schema-valid intraday universe."""


def fetch_kis_master_universe(
    *, request_get=requests.get, timeout: float = 30.0, min_stock_count: int = 2500
) -> dict[str, str]:
    """Return KIS stock names, sharing the same day's master download."""
    return dict(fetch_kis_master_data(
        request_get=request_get, timeout=timeout, min_stock_count=min_stock_count,
    ).names)


def fetch_kis_master_etps() -> dict[str, str]:
    """ETF/ETN code -> name from the same day's master download."""
    return dict(fetch_kis_master_data().etp_names)


def fetch_kis_master_data(
    *, request_get=requests.get, timeout: float = 30.0, min_stock_count: int = 2500,
) -> KisMasterData:
    """Official KIS master: names and previous-session cap (100 million KRW).

    Field definitions: KIS stocks_info/종목마스터정보(코스피).h and
    종목마스터정보(코스닥).h, prdy_avls_scal. This is not current market cap.
    """
    global _MASTER_CACHE
    today = _today_kst()
    if request_get is requests.get and _MASTER_CACHE is not None:
        if _MASTER_CACHE.observed_date == today and len(_MASTER_CACHE.names) >= min_stock_count:
            return _MASTER_CACHE
    universe: dict[str, str] = {}
    caps: dict[str, float] = {}
    listings: dict[str, str] = {}
    markets: dict[str, str] = {}
    industry_codes: dict[str, str] = {}
    previous_volumes: dict[str, float] = {}
    base_prices: dict[str, str] = {}
    action_flags: dict[str, tuple[str, str, str]] = {}
    etp_names: dict[str, str] = {}
    try:
        for url, widths, etp_index in _MASTER_SPECS:
            response = request_get(url, timeout=timeout)
            response.raise_for_status()
            with zipfile.ZipFile(BytesIO(response.content)) as archive:
                names = archive.namelist()
                if not names:
                    raise KisSnapshotError(f"KIS master archive is empty: {url}")
                content = archive.read(names[0])
            tail_size = sum(widths)
            etp_offset = sum(widths[:etp_index])
            etp_width = widths[etp_index]
            for line in content.splitlines():
                if len(line) < 61:
                    continue
                code = line[0:9].decode("euc-kr", errors="ignore").strip()
                name = line[21:61].decode("euc-kr", errors="ignore").strip()
                tail = line[-tail_size:]
                etp = tail[etp_offset : etp_offset + etp_width].decode(
                    "ascii", errors="ignore"
                ).strip()
                if etp in _ETP_KINDS and name:
                    # Report lookup only; ETFs/ETNs stay out of the screening universe.
                    etp_names[code] = name
                if len(code) == 6 and code.isdigit() and name and etp != "2":
                    universe[code] = name
                    def field(index):
                        offset = sum(widths[:index])
                        return tail[offset:offset + widths[index]].decode("ascii", errors="ignore").strip()
                    cap_index, listing_index = (65, 49) if etp_index == 12 else (59, 44)
                    cap = pd.to_numeric(field(cap_index), errors="coerce")
                    caps[code] = float(cap) * 100_000_000
                    listings[code] = field(listing_index)
                    markets[code] = "KOSPI" if etp_index == 12 else "KOSDAQ"
                    # Official index-industry small -> medium -> large.
                    # The caller resolves the exact code using KIS idxcode.mst;
                    # a missing code remains unknown, never a guessed sector.
                    industry_codes[code] = next(
                        (field(index) for index in (4, 3, 2)
                         if field(index).isdigit() and int(field(index)) > 0),
                        "",
                    )
                    previous_volumes[code] = float(pd.to_numeric(field(47 if etp_index == 12 else 42), errors="coerce"))
                    base_prices[code] = field(31 if etp_index == 12 else 26)
                    action_flags[code] = tuple(field(index) for index in
                                               ((41, 42, 43) if etp_index == 12 else (36, 37, 38)))
    except KisSnapshotError:
        raise
    except Exception as exc:
        raise KisSnapshotError(f"KIS master download failed: {exc}") from exc

    if len(universe) < min_stock_count:
        raise KisSnapshotError(
            f"KIS master universe too small ({len(universe)}/{min_stock_count})"
        )
    cap_df = pd.DataFrame.from_dict(caps, orient="index", columns=["시가총액"]).sort_index()
    cap_df.attrs.update(source="kis_master", observed_date=today, basis="previous_session", unit="KRW", precision_krw=100_000_000)
    result = KisMasterData(dict(sorted(universe.items())), cap_df, listings, today, markets, industry_codes, previous_volumes, base_prices, action_flags, etp_names)
    if request_get is requests.get:
        _MASTER_CACHE = result
    return result


def _trading_client():
    from trading.domestic_stock_trading import DomesticStockTrading

    return DomesticStockTrading(auto_trading=False)


def _params(codes: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for position, code in enumerate(codes, 1):
        params[f"FID_COND_MRKT_DIV_CODE_{position}"] = "J"
        params[f"FID_INPUT_ISCD_{position}"] = code
    return params


def fetch_kis_intraday_snapshot(
    tickers: Iterable[str],
    *,
    client=None,
    min_stock_count: int = 2500,
    max_attempts: int = 3,
    retry_wait_sec: float = 1.0,
    request_interval_sec: float = 0.1,
) -> pd.DataFrame:
    """Return a complete OHLCV/amount snapshot, 30 tickers per KIS call."""
    codes = sorted({str(code).strip().zfill(6) for code in tickers})
    if len(codes) < min_stock_count:
        raise KisSnapshotError(
            f"KIS requested universe too small ({len(codes)}/{min_stock_count})"
        )

    trading = client or _trading_client()
    rows: dict[str, dict] = {}

    for offset in range(0, len(codes), _CHUNK_SIZE):
        chunk = codes[offset : offset + _CHUNK_SIZE]
        last_reason = "no response"
        for attempt in range(1, max_attempts + 1):
            try:
                response = trading._request(_URL, _TR_ID, _params(chunk))
            except (requests.exceptions.RequestException, OSError) as error:
                # A dropped connection or read timeout is as transient as a
                # rejected chunk; one blip must not abort the whole batch.
                response = None
                last_reason = type(error).__name__
                if attempt < max_attempts and retry_wait_sec:
                    time.sleep(retry_wait_sec * attempt)
                continue
            if response and response.isOK():
                for row in list(getattr(response.getBody(), "output", None) or []):
                    code = str(row.get("inter_shrn_iscd", "")).strip().zfill(6)
                    if code:
                        rows[code] = dict(row)
                break
            last_reason = (
                str(response.getErrorMessage()) if response else "no response"
            )
            if attempt < max_attempts and retry_wait_sec:
                time.sleep(retry_wait_sec * attempt)
        else:
            raise KisSnapshotError(
                f"KIS multi-price chunk {offset // _CHUNK_SIZE + 1} failed: {last_reason}"
            )
        if request_interval_sec:
            time.sleep(request_interval_sec)

    missing = sorted(set(codes) - set(rows))
    if missing:
        raise KisSnapshotError(
            f"KIS multi-price response missing {len(missing)} tickers; sample={missing[:10]}"
        )

    frame = pd.DataFrame.from_dict(rows, orient="index")
    absent = set(_COLUMNS) - set(frame.columns)
    if absent:
        raise KisSnapshotError(f"KIS multi-price missing fields: {sorted(absent)}")

    out = frame[list(_COLUMNS)].rename(columns=_COLUMNS)
    out = out.apply(pd.to_numeric, errors="coerce").sort_index()
    if out.isna().any().any() or not out.map(math.isfinite).all().all() or (out < 0).any().any():
        raise KisSnapshotError("KIS multi-price returned incomplete or invalid numeric snapshot data")
    return out


def previous_session(trade_date: str) -> str:
    """Local calendar only. No web login and no guessed fallback session."""
    from check_market_day import is_market_day

    day = datetime.strptime(trade_date, "%Y%m%d").date()
    for _ in range(20):
        day -= timedelta(days=1)
        if is_market_day(day):
            return day.strftime("%Y%m%d")
    raise KisSnapshotError(f"No previous session found before {trade_date}")


def _valid_history_row(row) -> bool:
    if not isinstance(row, dict) or set(row) != set(_COLUMNS.values()):
        return False
    try:
        values = {key: float(value) for key, value in row.items()}
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(value) and value >= 0 for value in values.values()):
        return False
    if all(value == 0 for value in values.values()):
        return True  # Preserve an explicitly dated zero-activity provider row.
    if values["Close"] <= 0:
        return False
    if values["Volume"] == 0 and values["Open"] == values["High"] == values["Low"] == 0:
        return True  # Suspended session: zero OHLC is actual KIS data, not fabricated.
    return (0 < values["Low"] <= min(values["Open"], values["Close"])
            <= max(values["Open"], values["Close"]) <= values["High"])


def _master_volume_match_kind(master_volume, daily_volume) -> str | None:
    """Compare exact counts, with the observed KIS master binary32 rendering.

    On 2026-09-11 six raw 12-character master volumes were exactly the
    IEEE-754 binary32 rounding of the corresponding integer daily volumes.
    This is observed compatibility, not a documented provider guarantee and
    not a percentage tolerance. Never round or replace the actual daily bars.
    """
    if isinstance(master_volume, bool) or isinstance(daily_volume, bool):
        return None
    try:
        master, daily = float(master_volume), float(daily_volume)
    except (ValueError, TypeError):
        return None
    # Official master field is 12 decimal characters. Integers in this range
    # are represented exactly by Python binary64, before the explicit cast.
    if not all(math.isfinite(value) and value.is_integer() and 0 <= value <= 999_999_999_999
               for value in (master, daily)):
        return None
    if master == daily:
        return "exact"
    rounded = float(struct.unpack("!f", struct.pack("!f", daily))[0])
    return "float32_master_observed" if master == rounded else None


def fetch_kis_previous_history(
    tickers: Iterable[str], previous_date: str, *, source=None, cache_dir=None,
    request_interval_sec: float = 0.12, max_duration_sec: float = 1500,
) -> pd.DataFrame:
    """Complete dated OHLCV; at most two sequential KIS calls per cold ticker.

    Verified per-ticker cache is shared across AM/PM, and partial successful
    rows survive a failed run. Never accept a missing date, fake bars, or a
    previous provider's cache. Retry only failed tickers after the first pass,
    within the original acceptance deadline and consecutive-failure breaker.
    Cold 2,685 symbols cost at least ~322s plus I/O; in production the cold
    morning fetch of ~2,671 symbols took 780-900s (2026-12-14..17) and missed
    the old 900s deadline on 2026-12-18 (coverage 2573/2671), so the deadline
    keeps ~1.6x headroom over the observed ~0.35s per cold ticker.
    """
    from cores.market_data.kis_source import KisSource

    datetime.strptime(previous_date, "%Y%m%d")
    codes = sorted(set(tickers))
    if not codes:
        raise KisSnapshotError("KIS history requested universe is empty")
    directory = Path(cache_dir) if cache_dir is not None else Path(__file__).resolve().parents[1] / "runtime" / "kis_previous_history_v1"
    directory = directory / previous_date
    directory.mkdir(parents=True, exist_ok=True)
    history_source = source or KisSource()
    started = time.monotonic()
    rows = {}
    missing = []
    failures = 0
    pending = deque(codes)
    retried = set()
    error_types = {}
    while pending:
        code = pending.popleft()
        if len(code) != 6 or not code.isdigit():
            raise KisSnapshotError("Invalid history ticker")
        path = directory / f"{code}.json"
        try:
            saved = json.loads(path.read_text())
            if (saved.get("schema") == 1 and saved.get("source") == "kis"
                    and saved.get("date") == previous_date and saved.get("ticker") == code
                    and saved.get("adjusted") is False and _valid_history_row(saved.get("row"))):
                rows[code] = saved["row"]
                continue
        except (OSError, ValueError, AttributeError):
            pass
        if time.monotonic() - started > max_duration_sec:
            raise KisSnapshotError(f"KIS history deadline; coverage={len(rows)}/{len(codes)}")
        try:
            frame = history_source.price_history(code, previous_date, previous_date, adjusted=False)
            # This is an acceptance deadline, not cancellation of a blocking
            # transport request. A late response must not enter the cache.
            if time.monotonic() - started > max_duration_sec:
                raise KisSnapshotError(f"KIS history deadline after response; coverage={len(rows)}/{len(codes)}")
            exact = frame.loc[frame.index == pd.Timestamp(previous_date)]
            if len(exact) != 1:
                raise ValueError("exact session missing or duplicated")
            row = {column: float(exact.iloc[0][column]) for column in _COLUMNS.values()}
            if not _valid_history_row(row):
                raise ValueError("incomplete or invalid OHLCV/amount")
            payload = {"schema": 1, "source": "kis", "date": previous_date,
                       "ticker": code, "adjusted": False, "row": row}
            with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(payload, handle, allow_nan=False)
            try:
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            rows[code] = row
            failures = 0
        except KisSnapshotError:
            raise
        except Exception as error:
            error_name = type(error).__name__
            error_types[error_name] = error_types.get(error_name, 0) + 1
            failures += 1
            if failures >= 5:
                raise KisSnapshotError(
                    f"KIS history repeated failure; coverage={len(rows)}/{len(codes)}; error_types={error_types}"
                ) from None
            if code not in retried:
                retried.add(code)
                pending.append(code)
            else:
                missing.append(code)
        finally:
            if request_interval_sec:
                time.sleep(request_interval_sec)
    if missing or set(rows) != set(codes):
        raise KisSnapshotError(
            f"KIS history incomplete coverage={len(rows)}/{len(codes)}; missing={missing[:10]}; error_types={error_types}"
        )
    if time.monotonic() - started > max_duration_sec:
        raise KisSnapshotError(f"KIS history deadline before acceptance; coverage={len(rows)}/{len(codes)}")
    result = pd.DataFrame.from_dict(rows, orient="index").reindex(columns=list(_COLUMNS.values())).astype(float).sort_index()
    result.attrs.update(source="kis", trade_date=previous_date, adjusted=False, coverage="complete")
    return result


def fetch_kis_corporate_action_views(code: str, previous_date: str, *, source=None):
    """Three bounded-by-transport GETs, never cached adjusted bars or orders."""
    from cores.market_data.kis_source import KisSource

    source = source or KisSource()
    raw = source.price_history(code, previous_date, previous_date, adjusted=False)
    adjusted = source.price_history(code, previous_date, previous_date, adjusted=True)
    body = source._fetch(
        "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code},
    )
    output = getattr(body, "output", None)
    if not isinstance(output, dict):
        raise KisSnapshotError("KIS corporate-action quote missing")
    return raw, adjusted, output.get("stck_sdpr")


def _rights_action_row(code, previous_date, cached, master, fetcher):
    """Narrow observed paid/bonus-rights compatibility, not a general split model.

    Keep the dated raw cache immutable. Only the comparison view uses official
    adjusted OHLCV. Integer volume identities are exact, never a tolerance.
    """
    try:
        raw, adjusted, quoted_base = fetcher(code, previous_date)
        rows = []
        for frame in (raw, adjusted):
            exact = frame.loc[frame.index == pd.Timestamp(previous_date)]
            if len(exact) != 1:
                raise ValueError("exact action session missing or duplicated")
            row = {column: float(exact.iloc[0][column]) for column in _COLUMNS.values()}
            if not _valid_history_row(row):
                raise ValueError("invalid action OHLCV/amount")
            rows.append(row)
        raw_row, adjusted_row = rows
        if adjusted_row["Close"] <= 0:
            raise ValueError("adjusted action close must be positive")
        if any(raw_row[column] != cached[column] for column in _COLUMNS.values()):
            raise ValueError("fresh raw history differs from cached session")

        def integer(value):
            if isinstance(value, bool):
                raise TypeError("boolean action value")
            number = Decimal(str(value))
            if not number.is_finite() or number < 0 or number != number.to_integral_value():
                raise ValueError("non-integer action value")
            return number

        base = integer(master.base_prices.get(code))
        close = integer(raw_row["Close"])
        volume = integer(raw_row["Volume"])
        if not 0 < base < close or integer(quoted_base) != base:
            raise ValueError("independent action reference price mismatch")
        expected_master = (volume * base / close).to_integral_value(rounding=ROUND_FLOOR)
        expected_adjusted = (volume * close / base).to_integral_value(rounding=ROUND_FLOOR)
        if (integer(master.previous_volumes.get(code)) != expected_master
                or integer(adjusted_row["Volume"]) != expected_adjusted
                or adjusted_row["Amount"] != raw_row["Amount"]):
            raise ValueError("action volume/amount reconciliation failed")
        if volume > 0:
            vwap = Decimal(str(adjusted_row["Amount"])) / expected_adjusted
            if not Decimal(str(adjusted_row["Low"])) <= vwap <= Decimal(str(adjusted_row["High"])):
                raise ValueError("adjusted action VWAP outside daily range")
        elif raw_row["Amount"] != 0:
            raise ValueError("zero-volume action has turnover")
        return adjusted_row
    except Exception as exc:
        raise KisSnapshotError(f"KIS corporate-action validation failed for {code}: {type(exc).__name__}") from exc


def warm_kis_previous_history(
    trade_date: str | None = None, *, master_fetcher=fetch_kis_master_data,
    history_fetcher=fetch_kis_previous_history,
) -> int:
    """Fill the shared previous-session cache when the KR morning batch rests.

    Otherwise the afternoon batch starts cold and a slow KIS day can miss the
    acceptance deadline (2026-10-15: coverage 2319/2674). Same universe as
    build_kis_snapshot_bundle; zero-cap issues are excluded there as well.
    """
    trade_date = trade_date or _today_kst()
    master = master_fetcher()
    if master.observed_date != trade_date:
        raise KisSnapshotError("Stale KIS master")
    caps = master.cap_df["시가총액"]
    codes = sorted(code for code in master.names
                   if master.listed_dates.get(code, "") != trade_date and caps.get(code, 0) > 0)
    return len(history_fetcher(codes, previous_session(trade_date)))


def build_kis_snapshot_bundle(
    trade_date: str, *, master_fetcher=fetch_kis_master_data,
    snapshot_fetcher=fetch_kis_intraday_snapshot, history_fetcher=fetch_kis_previous_history,
    corporate_action_fetcher=fetch_kis_corporate_action_views,
) -> MarketSnapshotBundle:
    """All inputs from KIS. Current master cap is explicitly previous-session cap."""
    if trade_date != _today_kst():
        raise KisSnapshotError("Current KIS quotes/master cannot serve a historical trade_date")
    master = master_fetcher()
    if master.observed_date != trade_date:
        raise KisSnapshotError("Stale KIS master")
    prev_date = previous_session(trade_date)
    # IPOs without a previous session cannot participate in existing two-day
    # triggers. Exclusion is supported by the official listing date, not a
    # catch-all tolerance for failed data requests.
    # Safe-asset sleeve funds hold waiting money and are never stock candidates.
    codes = sorted(code for code in master.names
                   if master.listed_dates.get(code, "") != trade_date and code not in SLEEVE_PRODUCTS["KR"])
    cap = master.cap_df.reindex(codes).copy()
    if cap["시가총액"].isna().any() or (cap["시가총액"] < 0).any():
        raise KisSnapshotError("KIS master previous-cap coverage incomplete")
    zero_cap = cap.index[cap["시가총액"] == 0].tolist()
    unknown_cap = []
    if zero_cap:
        # A published zero-cap, zero-activity issue (e.g. a suspended SPAC)
        # cannot pass ANY existing liquidity trigger. Verify it is nontrading
        # rather than fabricating a dated bar if history is no longer served.
        probe = snapshot_fetcher(codes)
        if set(probe.index) != set(codes):
            raise KisSnapshotError("KIS current snapshot coverage incomplete")
        unknown_cap = [code for code in zero_cap
                       if master.previous_volumes.get(code) != 0
                       or (probe.loc[code, ["Volume", "Amount"]] != 0).any()]
        # A trading issue published with cap 0 has an unknown cap, so it cannot pass any
        # trigger's 5000억 floor: drop it rather than stop the batch (032685, 2026-10-27).
        # More than a handful means a broken master, not one odd row.
        if len(unknown_cap) > _UNKNOWN_CAP_LIMIT:
            raise KisSnapshotError("Active stock has zero KIS master market cap")
        zero_cap = [code for code in zero_cap if code not in unknown_cap]
        codes = [code for code in codes if code not in zero_cap and code not in unknown_cap]
        cap = cap.loc[codes].copy()
        if not codes:
            raise KisSnapshotError("No eligible two-session KIS universe")
    previous = history_fetcher(codes, prev_date)
    if set(previous.index) != set(codes):
        raise KisSnapshotError("KIS previous history coverage incomplete")
    # Master has no per-row date. Its explicitly previous-session volume must
    # agree with the dated bars before assigning that same date to its cap.
    volume_matches = {
        code: _master_volume_match_kind(master.previous_volumes.get(code), previous.at[code, "Volume"])
        for code in codes
    }
    action_types = {
        code: ("paid_rights" if master.action_flags.get(code) == ("01", "00", "01")
               else "bonus_rights")
        for code in codes
        if master.action_flags.get(code) in {("01", "00", "01"), ("01", "00", "02")}
    }
    action_codes = sorted(action_types)
    if len(action_codes) > 10:
        raise KisSnapshotError("KIS corporate-action validation count limit")
    # Do not mutate the raw history object returned by a cache-aware fetcher.
    if action_codes:
        previous = previous.copy(deep=True)
    started = time.monotonic()
    action_unverified = []
    for code in action_codes:
        if time.monotonic() - started > 60:
            raise KisSnapshotError("KIS corporate-action validation deadline")
        try:
            row = _rights_action_row(code, prev_date, previous.loc[code], master, corporate_action_fetcher)
        except KisSnapshotError as exc:
            # One unverifiable rights issue must not void the whole session.
            # Drop only that issue (no fabricated bar), like an IPO exclusion.
            if len(action_unverified) + 1 >= len(codes):
                raise
            logger.warning("Excluding %s from KIS snapshot: %s (cause: %r)", code, exc, exc.__cause__)
            action_unverified.append(code)
            continue
        if time.monotonic() - started > 60:
            raise KisSnapshotError("KIS corporate-action validation deadline after response")
        previous.loc[code, list(_COLUMNS.values())] = [row[column] for column in _COLUMNS.values()]
        volume_matches[code] = f"{action_types[code]}_official_adjusted_observed"
    # The master volume of some ex-dividend issues disagrees with the dated bar (2026-12-29).
    # Their cap date is unverified, so drop only those; an unflagged mismatch still stops the batch.
    ex_dividend_mismatch = [code for code in codes if volume_matches[code] is None
                            and master.action_flags.get(code, ("",))[0] in _EX_DIVIDEND_FLAGS]
    excluded = {*action_unverified, *ex_dividend_mismatch}
    if ex_dividend_mismatch:
        if len(ex_dividend_mismatch) > _EX_DIVIDEND_MISMATCH_LIMIT or len(excluded) == len(codes):
            raise KisSnapshotError(
                f"KIS master previous-volume/session mismatch on {len(ex_dividend_mismatch)} ex-dividend issues; cap date unverified")
        logger.warning("Excluding %d ex-dividend issues from KIS snapshot (master/daily volume mismatch): %s",
                       len(ex_dividend_mismatch), ex_dividend_mismatch)
    if excluded:
        codes = [code for code in codes if code not in excluded]
        cap = cap.loc[codes].copy()
        previous_attrs = dict(previous.attrs)
        previous = previous.loc[codes].copy()
        previous.attrs.update(previous_attrs)
        action_codes = [code for code in action_codes if code not in action_unverified]
        for code in excluded:
            volume_matches.pop(code, None)
    if any(kind is None for kind in volume_matches.values()):
        raise KisSnapshotError("KIS master previous-volume/session mismatch; cap date unverified")
    rounded_volume_codes = sorted(code for code, kind in volume_matches.items()
                                  if kind == "float32_master_observed")
    # Do slow cold history first; current quotes must not age by several minutes.
    if _today_kst() != trade_date:
        raise KisSnapshotError("KIS snapshot collection crossed the requested session date")
    snapshot = snapshot_fetcher(sorted([*codes, *zero_cap]))
    if _today_kst() != trade_date:
        raise KisSnapshotError("KIS quote response crossed the requested session date")
    if set(snapshot.index) != set(codes) | set(zero_cap):
        raise KisSnapshotError("KIS current snapshot coverage incomplete")
    if zero_cap:
        if (snapshot.loc[zero_cap, ["Volume", "Amount"]] != 0).any().any():
            raise KisSnapshotError("Excluded zero-cap issue became active during history collection")
        snapshot = snapshot.loc[codes].copy()
    cap.attrs.update(source="kis_master", trade_date=prev_date, unit="KRW", precision_krw=100_000_000)
    cap.attrs.update(master_volume_validation="exact_or_observed_binary32_rendering",
                     master_volume_binary32_compatibility=rounded_volume_codes)
    cap.attrs["master_rights_compatibility"] = action_codes
    cap.attrs["master_paid_rights_compatibility"] = sorted(
        code for code in action_codes if action_types[code] == "paid_rights")
    cap.attrs["master_bonus_rights_compatibility"] = sorted(
        code for code in action_codes if action_types[code] == "bonus_rights")
    if action_codes:
        cap.attrs["master_volume_validation"] = "exact_or_observed_binary32_or_verified_rights"
    previous.attrs.update(
        corporate_action_adjusted_codes=action_codes,
        corporate_action_basis="official_adjusted_OHLCV_with_fresh_raw_quote_and_exact_volume_reconciliation",
        raw_cache_preserved=True,
    )
    if action_codes:
        previous.attrs.update(adjusted="mixed_raw_and_official_action_adjusted", adjusted_as_of=trade_date)
    snapshot.attrs.update(
        source="kis", observed_date=trade_date,
        requested_universe=len(master.names), eligible_coverage=len(codes),
        ipo_excluded=sum(master.listed_dates.get(code) == trade_date for code in master.names),
        nontrading_zero_cap_excluded=zero_cap,
        unknown_cap_excluded=unknown_cap,
        corporate_action_unverified_excluded=action_unverified,
        ex_dividend_volume_excluded=ex_dividend_mismatch,
    )
    return MarketSnapshotBundle(snapshot, previous, cap, prev_date, "kis")
