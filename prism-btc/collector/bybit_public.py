# collector/bybit_public.py — Bybit v5 public REST client (no API key required)
from __future__ import annotations

import time
import logging
from time import time_ns
from typing import Callable, Iterator

import requests

from engine.config import (
    BYBIT_BASE_URL,
    BYBIT_KLINE_ENDPOINT,
    BYBIT_SYMBOL,
    BYBIT_CATEGORY,
    BYBIT_MAX_LIMIT,
    BYBIT_SLEEP_BETWEEN_REQUESTS,
    TF_INTERVAL_MAP,
    PROTECTION_TF_INTERVAL_MAP,
)

log = logging.getLogger(__name__)

# One row from the Bybit kline API (list[str])
# [startTime, openPrice, highPrice, lowPrice, closePrice, volume, turnover]
KlineRow = list[str]


def _reset_delay_ms(raw: str | None, server_ms: object) -> int | None:
    # Compare both timestamps on the exchange clock. Accept only epoch milliseconds.
    if (type(server_ms) is not int or not 10**12 <= server_ms < 10**13
            or not isinstance(raw, str) or len(raw) != 13 or not raw.isascii() or not raw.isdecimal()):
        return None
    return max(0, int(raw) - server_ms)


class SnapshotBackoff:
    """Share the existing retry and sleep limits across one set of frames."""

    def __init__(self, frames: int, attempts: int):
        self.retries_left = frames * (attempts - 1)
        self.sleep_left_ms = frames * sum(1000 * 2**i for i in range(attempts - 1))
        self.extended = False

    def reserve(self, delay_ms: int, *, extra: bool) -> None:
        if (self.retries_left <= 0 or delay_ms > self.sleep_left_ms
                or (extra and self.extended)):
            raise ValueError("public_rate_limited")
        self.retries_left -= 1
        self.sleep_left_ms -= delay_ms
        self.extended |= extra


def _get_klines(
    interval: str,
    end_ms: int | None = None,
    limit: int = BYBIT_MAX_LIMIT,
    retries: int = 5,
    *,
    retry_rate_limit_only: bool = False,
    time_left: Callable[[], float] | None = None,
    snapshot_backoff: SnapshotBackoff | None = None,
) -> list[KlineRow]:
    """Single paginated request. Returns raw rows (newest first)."""
    params: dict[str, str | int] = {
        "category": BYBIT_CATEGORY,
        "symbol": BYBIT_SYMBOL,
        "interval": interval,
        "limit": limit,
    }
    if end_ms is not None:
        params["end"] = end_ms

    attempts = min(retries, 3) if retry_rate_limit_only else retries
    remaining_ms = sum(1000 * 2**i for i in range(attempts - 1)) if retry_rate_limit_only else 0
    shared = snapshot_backoff if retry_rate_limit_only and time_left is not None else None
    for attempt in range(attempts + int(shared is not None)):
        try:
            timeout = min(15, time_left()) if time_left else 15
            started_ms = time_ns() // 1_000_000
            resp = requests.get(
                BYBIT_BASE_URL + BYBIT_KLINE_ENDPOINT,
                params=params,
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("retCode") != 0:
                if not retry_rate_limit_only:
                    log.warning("Bybit retCode %s: %s", data.get("retCode"), data.get("retMsg"))
                    time.sleep(2 ** attempt)
                    continue
                if data.get("retCode") != 10006:
                    log.warning("Bybit rejected public klines interval=%s retCode=%s", interval, data.get("retCode"))
                    raise RuntimeError("public_request_rejected")
                reset_ms = _reset_delay_ms(resp.headers.get("X-Bapi-Limit-Reset-Timestamp"), data.get("time"))
                log.warning("Bybit retCode 10006 interval=%s attempt=%s reset_ms=%s "
                            "started_ms=%s reset_header_present=%s",
                            interval, attempt + 1, reset_ms, started_ms,
                            "X-Bapi-Limit-Reset-Timestamp" in resp.headers)
                extra = attempt + 1 == attempts
                if attempt >= attempts or (extra and shared is None):
                    raise ValueError("public_rate_limited")
                step_ms = 1000 * 2**attempt
                available_ms = step_ms if extra else remaining_ms
                delay_ms = max(reset_ms or 0, min(available_ms, step_ms))
                if delay_ms < 1000 or delay_ms > available_ms:
                    raise ValueError("public_rate_limited")
                if shared is not None:
                    if extra and time_left() <= delay_ms / 1000:
                        raise ValueError("public_rate_limited")
                    shared.reserve(delay_ms, extra=extra)
                time.sleep(delay_ms / 1000)
                remaining_ms -= delay_ms
                continue
            return data["result"]["list"]
        except requests.RequestException as exc:
            if retry_rate_limit_only:
                raise
            log.warning("Request error attempt %d: %s", attempt + 1, exc)
            time.sleep(2 ** attempt)

    raise RuntimeError(f"Failed to fetch klines after {retries} attempts")


def fetch_klines_page(tf: str, end_ms: int | None = None) -> list[KlineRow]:
    """Fetch one page for given timeframe label (e.g. '30m')."""
    interval = {**TF_INTERVAL_MAP, **PROTECTION_TF_INTERVAL_MAP}[tf]
    time.sleep(BYBIT_SLEEP_BETWEEN_REQUESTS)
    return _get_klines(interval, end_ms=end_ms)


def iter_klines_backwards(
    tf: str,
    start_ms: int,
    end_ms: int | None = None,
) -> Iterator[list[KlineRow]]:
    """
    Yield pages of kline rows going backwards in time until start_ms is reached.
    Each page is a list of raw rows (newest-first from Bybit).
    """
    cursor_ms = end_ms  # None means "latest"
    while True:
        rows = fetch_klines_page(tf, end_ms=cursor_ms)
        if not rows:
            break
        yield rows
        # rows[-1] is the oldest in this page (newest-first order)
        oldest_in_page = int(rows[-1][0])
        if oldest_in_page <= start_ms:
            break
        # move cursor back one ms to avoid overlap
        cursor_ms = oldest_in_page - 1
