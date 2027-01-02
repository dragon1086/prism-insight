#!/usr/bin/env python3
"""Trend-exit — closing-confirmation trend-exit loop (LLM-free).

Runs as a standalone intraday cron, SEPARATE from both the 2-3x/day batch sell
cycle and Hardstop (the high-frequency catastrophic hard-stop). Where Hardstop owns
the fast TIER1 hard stop, Trend-exit owns the *slower* O'Neil trend-exit tiers that
must NOT whipsaw on a single intraday dip:

    TIER1.5_MA50   — price below the 50-day MA while the position is losing
    TIER2_TRAIL    — trailing stop off the post-entry peak (regime-aware band)
    TIER3_TARGET   — target reached in a weak regime (profit-take)

TIER1 (pure catastrophic stop, scenario stop-loss / absolute -7%) is DELIBERATELY
ignored here — Hardstop handles that at higher frequency. Trend-exit matches on the
`evaluate_oneil_sell` reason-string prefix and skips anything starting `TIER1:`
(i.e. `TIER1_STOPLOSS` / `TIER1_ABS7`).

THE CORE OF LOOP B — close-confirmation / consecutive-breach gate (anti-whipsaw):
  The 50-day MA is constant intraday, so one dip below it is noise, not a trend
  break. Trend-exit therefore does NOT act on a single breach. Instead, per ticker:
    - A Loop-B-owned sell signal increments a daily `breach_streak`
      (guarded to once per calendar day per ticker via `last_breach_date`).
    - No signal this cycle  ->  `breach_streak` resets to 0 (recovery).
    - We ACT (run the real sell sequence) only when:
        breach_streak >= TREND_EXIT_CONFIRM_CHECKS            (N consecutive days)
      OR
        TREND_EXIT_CLOSE_WINDOW=true AND a signal exists now  (session-close confirm)
        AND the signal is NOT a TIER3 target take-profit      (see below)
  i.e. "N consecutive checkpoint breaches OR a session-close confirmation."

  EXCEPTION — TIER3_TARGET is excluded from the session-close fast-path.
  That fast-path is damage control: a TIER1.5/TIER2 breach still standing at the
  closing bell is confirmed by the close, and carrying a broken position overnight
  is the larger risk. A target take-profit is the opposite situation — the position
  is at a profit high — so it earns no urgency discount and must clear the full
  N-day confirmation. (The close-window cron runs every session, so before this
  exception CONFIRM_CHECKS was effectively dead for take-profits and winners were
  liquidated on the first touch: 2026-07-29 INCY sold at streak=0, +11% on the day.)

RAISED STOP AT THE CLOSE (SELL_RAISED_STOP_CLOSE_MARKETS, default off): in a listed market the
hard stop keeps the initial stop and -7% intraday, and a stop the holding review raised is sold
here, only on the TREND_EXIT_CLOSE_WINDOW line, when the price is at or below it x 0.995
(reason RAISED_STOP_CLOSE, exit_kind "stop"). A session with no close-window run (early close,
failed run) leaves the row unchanged; the next session's close window judges it again.

On an actual ACT it closes the position the SAME way the batch and Hardstop do, so
the simulator, the real KIS account and the Telegram channel all stay consistent:

    1. agent.sell_stock(stock_data, reason)   # simulator close + queue msg
    2. ExecutionService.execute_sell(ticker)  # real KIS market order
    3. agent.send_telegram_message(chat_id)   # flush the queued sell message
    4. trading journals, at run end           # slow LLM text, never ahead of an order

SAFETY (read before enabling):
  - Live selling is gated behind  TREND_EXIT_LIVE=true . Default = SHADOW: it logs
    what it WOULD sell, touches NO agent and places NO order. The heavy agent is
    only imported/instantiated on an actual LIVE sell.
  - TREND_EXIT_ENABLED=false disables the loop entirely (kill switch).
  - Separate process, so the batch's in-process asyncio locks do NOT apply:
    guards via a SQLite owner_lock (BEGIN IMMEDIATE), an inflight-order
    uniqueness guard, and a fresh KIS holding-qty reconcile before every sell.
  - Pyramided tickers (>1 holding row) are evaluated row by row like the batch:
    an acted row closes only itself and sells floor(snapshot_qty /
    remaining_rows) shares (prism_core.loop_row_split). The breach streak stays
    per ticker; any row's trend signal counts for that day. KR broker-first
    pending exits and closed US markets still leave pyramided tickers to the batch.
  - Trend-exit owns ONLY loop_b_* tables. It never touches existing tables nor
    Hardstop's loop_a_* tables.
  - ma_50 fetch failure / <50 closes -> ma_50=0.0, which makes TIER1.5 dormant
    (safe: only the trailing/target tiers can then fire). regime fetch failure
    -> regime_is_live=False, which makes trailing conservative (-10% band).

Usage:
    python tools/trend_exit_seller.py [--market kr|us|both] [--once]

Intended cron (SHADOW until reviewed) — KR and US as SEPARATE processes
(cores-shadowing isolation; --market both fans out to these two automatically).
Run a periodic checkpoint cadence PLUS a dedicated close-window line that sets
TREND_EXIT_CLOSE_WINDOW=true so a single session-close breach confirms immediately:
    # KR checkpoints (every 10 min during the session)
    */10 9-15 * * 1-5  cd /path/to/prism-insight && python tools/trend_exit_seller.py --market kr
    # KR close-window confirm (~15:10-15:20 KST)
    10-20/5 15 * * 1-5 cd /path/to/prism-insight && TREND_EXIT_CLOSE_WINDOW=true python tools/trend_exit_seller.py --market kr
    # US checkpoints (every 10 min during the session, ET via server tz)
    */10 22-23,0-4 * * 1-5  cd /path/to/prism-insight && python tools/trend_exit_seller.py --market us
    # US close-window confirm (~15:50-16:00 ET)
    50-59/3 4 * * 2-6  cd /path/to/prism-insight && TREND_EXIT_CLOSE_WINDOW=true python tools/trend_exit_seller.py --market us
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent


# ── Market-aware path bootstrap (cores-shadowing safety) ──────────────────────
# The `cores` package is imported once per process and cached, and the US runtime
# resolves `from cores.X` to prism-us/cores while KR resolves to the root cores.
# A single process therefore CANNOT serve both markets without cross-wiring KR/US
# modules. Each market runs in its own process (main(): `both` spawns two
# subprocesses), and we set sys.path so the active market's modules win.
def _bootstrap_path(market: str) -> None:
    root = str(PROJECT_ROOT)
    us = str(PROJECT_ROOT / "prism-us")
    us_trading = str(PROJECT_ROOT / "prism-us" / "trading")
    if market == "US":
        for p in (root, us_trading, us):
            sys.path.insert(0, p)
    else:  # KR
        for p in (us, root):
            sys.path.insert(0, p)


logger = logging.getLogger("trend_exit")

# Load .env so env-driven config below (TELEGRAM_CHANNEL_ID, LOOP_B_*, journal flag)
# is visible — a fresh cron process does not inherit .env otherwise.
try:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
except Exception:
    pass


# ── Configuration (env-driven) ────────────────────────────────────────────────
# Canonical env prefix is TREND_EXIT_ (this is the trend-exit loop). The legacy
# LOOP_B_ prefix is a DEPRECATED alias, still honored so existing prod .env /
# crontab survive the rename; main() warns once for any legacy key in use.
_DEPRECATED_ENV = []


def _env(suffix, default=None):
    """Read TREND_EXIT_<suffix>, falling back to the deprecated LOOP_B_<suffix>."""
    val = os.getenv("TREND_EXIT_" + suffix)
    if val is not None:
        return val
    legacy = os.getenv("LOOP_B_" + suffix)
    if legacy is not None:
        _DEPRECATED_ENV.append("LOOP_B_" + suffix)
        return legacy
    return default


def _env_flag(suffix, default):
    raw = _env(suffix)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


TREND_EXIT_ENABLED = _env_flag("ENABLED", True)             # master kill switch
TREND_EXIT_LIVE = _env_flag("LIVE", False)                  # False => SHADOW (no real orders)
TREND_EXIT_CONFIRM_CHECKS = int(_env("CONFIRM_CHECKS", "2"))   # N consecutive day-breaches to act
TREND_EXIT_CLOSE_WINDOW = _env_flag("CLOSE_WINDOW", False)     # set true on the close-time cron line
LOCK_TTL_SEC = int(_env("LOCK_TTL_SEC", "300"))
# 신규매수 유예(분): buy_date 기준 이보다 어린 포지션은 추세이탈 청산 제외.
# 매수 배치와 loop 청산이 같은 시간대(마감 윈도우 등)에 부딪혀 20초 만에 churn되던 것 방지.
# 추세는 갓 산 포지션에서 판정 불가. 0이면 비활성. KR 마감 15:30 고려해 기본 30분.
MIN_HOLD_MIN = int(_env("MIN_HOLD_MIN", "30"))
DB_PATH = _env("DB") or os.getenv("STOCK_TRACKING_DB") \
    or str(PROJECT_ROOT / "stock_tracking_db.sqlite")
# Reuse the same channel the batch/system already broadcasts to (TELEGRAM_CHANNEL_ID).
# TREND_EXIT_CHAT_ID is only an optional override.
CHAT_ID = _env("CHAT_ID") or os.getenv("TELEGRAM_CHANNEL_ID") or None

_HOLDINGS_TABLE = {"KR": "stock_holdings", "US": "us_stock_holdings"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _today() -> str:
    return _now().date().isoformat()


def _is_trend_exit_signal(reason: str) -> bool:
    """True if `reason` is a Loop-B-owned sell tier (NOT the pure TIER1 hard stop).

    evaluate_oneil_sell returns reasons like:
      TIER1_STOPLOSS:..  TIER1_ABS7:..          -> Hardstop owns these (skip)
      TIER1.5_MA50:..  TIER2_TRAIL:..  TIER3_TARGET:..  -> Trend-exit owns these
    We match on the prefix: anything starting "TIER1:" / "TIER1_" (but NOT
    "TIER1.5") is the catastrophic hard stop and is skipped here.
    """
    r = (reason or "").strip()
    if not r.startswith("TIER"):
        return False  # HOLD / invalid -> not a signal
    if r.startswith("TIER1.5"):
        return True
    if r.startswith("TIER1"):
        return False  # pure TIER1 hard stop -> Hardstop's job
    return True       # TIER2_TRAIL / TIER3_TARGET


def _exit_kind(reason: str) -> str:
    """A raised stop sold in the close window is a stop exit (it enters the stop-exit re-entry watch)."""
    return "stop" if str(reason or "").startswith("RAISED_STOP_CLOSE") else "trend_exit"


# ── SQLite state (loop_b_* tables; legacy names kept for state continuity; never touches existing tables) ─────────
def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS loop_b_position_state (
            ticker          TEXT NOT NULL,
            market          TEXT NOT NULL,
            state           TEXT NOT NULL DEFAULT 'HOLDING',  -- HOLDING/SELLING/SOLD
            owner_lock      TEXT,
            lock_expires_at TEXT,
            last_eval_ts    TEXT,
            breach_streak   INTEGER NOT NULL DEFAULT 0,
            last_breach_date TEXT,
            last_eval_date  TEXT,
            PRIMARY KEY (ticker, market)
        );
        CREATE TABLE IF NOT EXISTS loop_b_inflight_orders (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker       TEXT NOT NULL,
            market       TEXT NOT NULL,
            side         TEXT NOT NULL DEFAULT 'SELL',
            loop_run_id  TEXT NOT NULL,
            order_no     TEXT,
            qty          INTEGER,
            status       TEXT NOT NULL,    -- SHADOW/OPEN/FILLED/REJECTED
            reason       TEXT,
            submitted_ts TEXT NOT NULL,
            UNIQUE (ticker, market, side, loop_run_id)
        );
        """
    )
    conn.commit()


def load_holdings_by_ticker(conn: sqlite3.Connection, market: str) -> Dict[str, List[Dict[str, Any]]]:
    """All holding rows (full dicts) grouped by ticker. Empty on error."""
    table = _HOLDINGS_TABLE[market]
    out: Dict[str, List[Dict[str, Any]]] = {}
    try:
        for row in conn.execute(f"SELECT * FROM {table}"):
            d = dict(row)
            ticker = str(d.get("ticker") or "").strip()
            if ticker:
                out.setdefault(ticker, []).append(d)
    except sqlite3.Error as e:
        logger.warning("holdings load failed (%s): %s", market, e)
    return out


def holding_highest_price(holding: Dict[str, Any]) -> float:
    """Post-entry peak for TIER2 trailing.

    Production holdings tables have no highest_price column: the SELL agents keep the
    peak inside the scenario JSON (the same place oneil_fallback.from_stock_data reads).
    Reading only the column returned 0, so TIER2 never fired (2026-06-24..09-27).
    """
    scenario = holding.get("scenario")
    if isinstance(scenario, str):
        try:
            scenario = json.loads(scenario)
        except ValueError:
            scenario = {}
    peak = (scenario or {}).get("highest_price") if isinstance(scenario, dict) else None
    for value in (peak, holding.get("highest_price")):
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return 0.0


def has_open_inflight(conn: sqlite3.Connection, ticker: str, market: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM loop_b_inflight_orders "
        "WHERE ticker=? AND market=? AND side='SELL' AND status IN ('OPEN','SHADOW') LIMIT 1",
        (ticker, market),
    ).fetchone()
    return row is not None


def claim_lock(conn: sqlite3.Connection, ticker: str, market: str, run_id: str) -> bool:
    """Atomically claim the position owner_lock. Returns True if acquired."""
    now = _now()
    expires = _iso(now + timedelta(seconds=LOCK_TTL_SEC))
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO loop_b_position_state (ticker, market, state) VALUES (?,?, 'HOLDING')",
            (ticker, market),
        )
        cur = conn.execute(
            "UPDATE loop_b_position_state SET owner_lock=?, lock_expires_at=?, last_eval_ts=? "
            "WHERE ticker=? AND market=? "
            "AND state != 'QUARANTINED' "
            "AND (owner_lock IS NULL OR lock_expires_at IS NULL OR lock_expires_at < ?)",
            (run_id, expires, _iso(now), ticker, market, _iso(now)),
        )
        conn.commit()
        return cur.rowcount == 1
    except sqlite3.Error as e:
        conn.rollback()
        logger.warning("lock claim failed %s/%s: %s", ticker, market, e)
        return False


def release_lock(conn: sqlite3.Connection, ticker: str, market: str, run_id: str,
                 new_state: Optional[str] = None) -> None:
    try:
        if new_state:
            conn.execute(
                "UPDATE loop_b_position_state SET owner_lock=NULL, lock_expires_at=NULL, state=? "
                "WHERE ticker=? AND market=? AND owner_lock=?",
                (new_state, ticker, market, run_id),
            )
        else:
            conn.execute(
                "UPDATE loop_b_position_state SET owner_lock=NULL, lock_expires_at=NULL "
                "WHERE ticker=? AND market=? AND owner_lock=?",
                (ticker, market, run_id),
            )
        conn.commit()
    except sqlite3.Error as e:
        logger.warning("lock release failed %s/%s: %s", ticker, market, e)


def record_inflight(conn: sqlite3.Connection, ticker: str, market: str, run_id: str,
                    qty: int, status: str, reason: str, order_no: Optional[str]) -> None:
    try:
        conn.execute(
            "INSERT OR IGNORE INTO loop_b_inflight_orders "
            "(ticker, market, side, loop_run_id, order_no, qty, status, reason, submitted_ts) "
            "VALUES (?,?, 'SELL', ?,?,?,?,?,?)",
            (ticker, market, run_id, order_no, qty, status, reason, _iso(_now())),
        )
        conn.commit()
    except sqlite3.Error as e:
        logger.warning("inflight record failed %s/%s: %s", ticker, market, e)


def get_breach_streak(conn: sqlite3.Connection, ticker: str, market: str) -> int:
    row = conn.execute(
        "SELECT breach_streak FROM loop_b_position_state WHERE ticker=? AND market=?",
        (ticker, market),
    ).fetchone()
    return int(row["breach_streak"]) if row and row["breach_streak"] is not None else 0


def update_breach_streak(conn: sqlite3.Connection, ticker: str, market: str,
                         had_signal: bool) -> int:
    """Update and return the breach_streak for one ticker/market this cycle.

    On a Loop-B signal: increment, but at most once per calendar day (guarded by
    last_breach_date) so multiple intraday checkpoints in the same day count once.
    On NO signal: reset to 0 (recovery).
    """
    today = _today()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO loop_b_position_state (ticker, market, state) VALUES (?,?, 'HOLDING')",
            (ticker, market),
        )
        row = conn.execute(
            "SELECT breach_streak, last_breach_date FROM loop_b_position_state "
            "WHERE ticker=? AND market=?",
            (ticker, market),
        ).fetchone()
        streak = int(row["breach_streak"] or 0) if row else 0
        last_breach_date = (row["last_breach_date"] if row else None) or ""

        if not had_signal:
            streak = 0
        elif last_breach_date != today:
            streak += 1  # first breach of a new calendar day

        conn.execute(
            "UPDATE loop_b_position_state SET breach_streak=?, last_breach_date=?, last_eval_date=? "
            "WHERE ticker=? AND market=?",
            (streak, today if had_signal else last_breach_date, today, ticker, market),
        )
        conn.commit()
        return streak
    except sqlite3.Error as e:
        logger.warning("breach streak update failed %s/%s: %s", ticker, market, e)
        return 0


# ── Per-ticker 50-day MA + per-cycle LIVE regime (Trend-exit decision inputs) ──────
def _fetch_ma50(market: str, ticker: str) -> float:
    """50-day simple MA of daily CLOSES for one ticker. 0.0 on any failure /
    <50 closes (-> TIER1.5 stays dormant, which is the safe default).

    Network-bound; isolated in its own function so tests monkeypatch it cleanly.
    """
    try:
        closes: List[float] = []
        if market == "US":
            from prism_core.us_market_data import daily_history
            end = _now().date()
            # Same window and dividend-adjusted basis as the former yfinance history(period="4mo").
            hist = daily_history(ticker, end - timedelta(days=122), end, adjusted=True)
            series = hist["Close"].dropna()
            closes = [float(x) for x in series.tolist()]
        else:  # KR via repository KIS market data
            from cores import market_data as stock
            end = _now().date()
            start = end - timedelta(days=80)  # ~80 calendar days -> >=50 trading closes
            df = stock.get_market_ohlcv_by_date(
                start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), ticker
            )
            if df is not None and not df.empty:
                col = "종가" if "종가" in df.columns else ("Close" if "Close" in df.columns else None)
                if col is not None:
                    closes = [float(x) for x in df[col].dropna().tolist()]
        if len(closes) < 50:
            return 0.0
        last50 = closes[-50:]
        return sum(last50) / 50.0
    except Exception as e:
        logger.warning("[%s] %s ma_50 fetch failed: %s", market, ticker, e)
        return 0.0


def _fetch_daily_bars(market: str, ticker: str) -> List[Dict[str, Any]]:
    """Daily closes for the entry-below-MA50 check; [] on failure (TIER1.5 then applies as before)."""
    from prism_core import runner_hold_live
    return runner_hold_live.fetch_bars_safe(market, ticker)


def on_entry_session(market: str, holding: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """Whether the position was bought in the session that is still trading (no close since entry).

    TIER1.5 is a daily-close rule; on the entry day it can only sell an intraday wiggle at the
    50-day line the entry was bought next to (2026-10-29 108490 50MA -3.3% and 2026-10-30 LITE
    50MA +1.0%, both re-entries sold at -0.6%/-1.5% within hours). The stop_loss and -7% stop
    still apply that day. Unknown buy_date keeps TIER1.5 armed.
    """
    from prism_core import runner_hold
    try:
        entry = runner_hold.entry_session(market, holding.get("buy_date"))
    except (TypeError, ValueError):
        return False
    tz = runner_hold._sessions()[str(market).upper()][0]
    return entry >= (now or _now()).astimezone(tz).date()


def ma50_exit_armed(market: str, holding: Dict[str, Any], bars: List[Dict[str, Any]],
                    now: Optional[datetime] = None) -> bool:
    """Whether TIER1.5 (below the 50-day MA while losing) applies to this position.

    A position bought below its 50-day MA (a re-entry retest/rebreak may buy there) gets no
    new information from being below the line, so TIER1.5 would sell it on any loss the same
    day (2026-10-29 108490 bought 14:00 at 50MA -3.3%, sold 15:10 at -0.6%). It is managed by
    its stop_loss and the -7% stop until a completed daily close above the 50-day MA after entry.
    Unknown history (fewer than 50 closes before entry, no buy_date) keeps TIER1.5 armed.
    """
    from prism_core import runner_hold
    try:
        entry = runner_hold.entry_session(market, holding.get("buy_date")).isoformat()
        buy_price = float(holding.get("buy_price") or 0)
    except (TypeError, ValueError):
        return True
    closes = [(b["date"], float(b["close"]))
              for b in runner_hold.completed_bars(bars, market=market, now=now or _now())]
    before = [c for d, c in closes if d < entry]
    if len(before) < 50 or buy_price <= 0:
        return True
    if buy_price >= sum(before[-50:]) / 50.0:
        return True
    for i, (day, close) in enumerate(closes):
        if day >= entry and i >= 49 and close > sum(c for _, c in closes[i - 49:i + 1]) / 50.0:
            return True
    return False


def _compute_live_regime(market: str) -> Optional[str]:
    """Compute the LIVE market regime ONCE per market per cycle, the same way the
    batch does. Returns a regime string (e.g. 'moderate_bull') or None on failure.

    None -> callers pass regime_is_live=False, making trailing conservative
    (-10% band). This is acceptable and documented; it never over-sells.
    """
    try:
        if market == "US":
            from cores.data_prefetch import _compute_us_regime
            from prism_core.us_market_data import daily_history
            end = _now().date()
            # 400 days + NASDAQ: the K8b regime needs ~252 sessions of both indexes, same as the batch.
            sp = daily_history("^GSPC", end - timedelta(days=400), end)
            try:
                ndx = daily_history("^IXIC", end - timedelta(days=400), end)
            except Exception as e:
                logger.warning("[US] NASDAQ history for live regime failed: %s", e)
                ndx = None
            computed = _compute_us_regime(sp, ndx)
        else:
            from cores import market_data as stock
            from cores.data_prefetch import _compute_kr_regime
            end = _now().date()
            start = end - timedelta(days=400)  # ~250 trading days for 120MA
            kospi = stock.get_index_ohlcv_by_date(
                start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), "1001"
            )
            ohlcv = {idx.strftime("%Y-%m-%d"): row.to_dict() for idx, row in kospi.iterrows()}
            computed = _compute_kr_regime(ohlcv)
        regime = (computed or {}).get("market_regime")
        return str(regime) if regime else None
    except Exception as e:
        logger.warning("[%s] live regime compute failed: %s", market, e)
        return None


# ── Trader context + agent factories (KR / US) ────────────────────────────────
def _open_context(market: str, account_name: Optional[str] = None):
    from prism_core.execution_service import ExecutionService

    if market == "KR":
        return ExecutionService.domestic(account_name=account_name, db_path=DB_PATH)
    return ExecutionService.us(account_name=account_name, db_path=DB_PATH)


async def _make_agent(market: str):
    """Instantiate + lightweight-init the tracking agent (LLM agent skipped).

    Only called for a LIVE sell, so SHADOW runs never pull in the agent deps.
    """
    if market == "KR":
        from stock_tracking_agent import StockTrackingAgent
        agent = StockTrackingAgent(db_path=DB_PATH)
    else:
        from us_stock_tracking_agent import USStockTrackingAgent
        agent = USStockTrackingAgent(db_path=DB_PATH)
    await agent.initialize(skip_llm_agent=True)
    # 루프 매도 메시지도 배치와 동일하게 다국어 채널로 브로드캐스트되게 config 주입.
    # (미설정 시 send_telegram_message가 KR 채널로만 발송.) 채널ID는 TelegramConfig가
    # env TELEGRAM_CHANNEL_ID_{LANG}에서 자동 로드. send 시 await_broadcast=True로 완결.
    try:
        _langs = [x.strip() for x in os.getenv("LOOP_BROADCAST_LANGUAGES", "en,ja,zh,es").split(",") if x.strip()]
        if _langs:
            from telegram_config import TelegramConfig
            agent.telegram_config = TelegramConfig(use_telegram=True, broadcast_languages=_langs)
    except Exception as e:
        logger.warning("loop broadcast config init failed (non-critical): %s", e)
    return agent


# ── Core evaluation for one market ─────────────────────────────────────────────
async def run_market(market: str, run_id: str) -> Dict[str, Any]:
    from observability.oneil_capture import defer_exit_capture
    return await defer_exit_capture(_run_market)(market, run_id)


async def _run_market(market: str, run_id: str) -> Dict[str, Any]:
    """Evaluate the O'Neil trend-exit tiers (TIER1.5/2/3) for every holding row
    (pyramided rows per row), applying the close-confirmation / consecutive-breach gate.

    Never raises: any failure degrades to a no-op for that ticker/market.
    """
    summary = {"market": market, "checked": 0, "signaled": 0, "acted": 0,
               "sold": 0, "shadow": 0, "skipped": 0, "pyramided_skipped": 0,
               "gated": 0, "runner_held": 0, "entry_below_ma50": 0,
               "entry_day_ma50": 0}
    from cores.oneil_fallback import (SellInputs, entry_regime_of, evaluate_oneil_sell, intraday_stop,
                                      raised_stop_close_exit)
    from prism_core import runner_hold, runner_hold_live
    from prism_core.loop_row_split import (
        group_rows_by_account,
        new_split_state,
        pyramid_protectable,
    )
    from prism_core import time_windows
    if market == "US" and not time_windows.us_regular_session():
        summary["skipped_outside_session"] = True
        logger.info("[US] outside the regular session -> skip (extended-hours prices are not a close)")
        return summary
    conn = _connect()
    agent = {"ref": None, "journals": []}  # ref: lazily created on first LIVE sell
    ma50_cache: Dict[str, float] = {}  # one fetch per ticker per cycle
    daily_bars: Dict[str, List[Dict[str, Any]]] = {}  # only fetched when TIER1.5 fires
    regime: Dict[str, Any] = {"value": None, "computed": False}
    # Runner hold rule (prism_core/runner_hold.py), read-only here: the batch persists
    # the runner block and raises the stop; this loop only skips TIER1.5/2/3 for a
    # protected runner and acts on its close-confirmed 50-day-MA / breakeven exit.
    # A LIVE core holding (prism_core/core_hold_live.py) is protected the same way: view_for_row returns
    # its view first and the hard stop (its stop_loss) executes the core exits.
    from prism_core import core_hold_live
    runner_on = runner_hold_live.enabled(market) or core_hold_live.enabled(market)
    runner_bars: Dict[str, List[Dict[str, Any]]] = {}

    def _runner_bars(symbol):
        if symbol not in runner_bars:
            runner_bars[symbol] = runner_hold_live.fetch_bars_safe(market, symbol)
        return runner_bars[symbol]

    try:
        _ensure_schema(conn)
        by_ticker = load_holdings_by_ticker(conn, market)
        if not by_ticker:
            return summary
        try:
            async with _open_context(market) as trader:  # primary ctx, prices only (account-agnostic)
                for ticker, ticker_rows in by_ticker.items():
                    row_scoped = len(ticker_rows) > 1
                    positions = []
                    for rows in group_rows_by_account(ticker_rows):
                        if len(rows) > 1 and not pyramid_protectable(market, trader):
                            # Pyramided position the loop cannot split now -> batch handles.
                            summary["pyramided_skipped"] += 1
                            logger.info("[%s] %s pyramided (%d rows) -> skip (batch handles)",
                                        market, ticker, len(rows))
                            continue
                        valid = []
                        for h in rows:
                            try:
                                if float(h.get("buy_price", 0) or 0) > 0:
                                    valid.append(h)
                            except (TypeError, ValueError):
                                continue
                        if valid:
                            positions.append((rows, valid))
                    if not positions:
                        continue
                    try:
                        info = await asyncio.to_thread(trader.get_current_price, ticker)
                        cur_price = float((info or {}).get("current_price", 0) or 0)
                    except Exception as e:
                        logger.warning("[%s] %s price fetch failed: %s", market, ticker, e)
                        continue
                    if cur_price <= 0:
                        continue

                    # Compute LIVE regime once per market per cycle (lazy, best-effort).
                    if not regime["computed"]:
                        regime["value"] = await asyncio.to_thread(_compute_live_regime, market)
                        regime["computed"] = True
                    # Per-ticker 50MA, cached for the cycle.
                    if ticker not in ma50_cache:
                        ma50_cache[ticker] = await asyncio.to_thread(_fetch_ma50, market, ticker)
                    ma_50 = ma50_cache[ticker]

                    signals = []  # (all rows of the position, row, reason, close-confirmed runner exit)
                    for rows, valid in positions:
                        for h in valid:
                            summary["checked"] += 1
                            view = None
                            if runner_on:
                                try:
                                    view = await asyncio.to_thread(
                                        runner_hold_live.view_for_row, market, h, cur_price, _runner_bars)
                                except Exception as runner_err:  # noqa: BLE001 — keep the pass going
                                    logger.warning("[RUNNER_HOLD] view failed market=%s ticker=%s: %s",
                                                   market, ticker, runner_err)
                                    block = runner_hold.record(h.get("scenario"))
                                    if block and block.get("status") == runner_hold.RUNNER:
                                        view = {"record": block, "phase": runner_hold.HOLD, "exit": None}
                            inp = SellInputs(
                                buy_price=float(h.get("buy_price", 0) or 0),
                                current_price=cur_price,
                                # a raised stop waiting for the close must not mask TIER1.5/TIER2 as TIER1
                                stop_loss=intraday_stop(h.get("stop_loss"), h.get("scenario"), market),
                                target_price=float(h.get("target_price", 0) or 0),
                                highest_price=holding_highest_price(h),
                                market_condition=str(regime["value"] or ""),
                                regime_is_live=bool(regime["value"]),
                                ma_50=ma_50,
                                entry_regime=entry_regime_of(h.get("scenario"), market),
                                market=market,
                            )
                            should_sell, reason = evaluate_oneil_sell(inp)
                            if should_sell and reason.startswith("TIER1.5_MA50") and on_entry_session(market, h):
                                summary["entry_day_ma50"] += 1
                                logger.info("[%s] %s bought this session -> TIER1.5 waits for a close, "
                                            "stop_loss/-7%% manage it (%s)", market, ticker, reason)
                                should_sell, reason = evaluate_oneil_sell(replace(inp, ma_50=0.0))
                            if should_sell and reason.startswith("TIER1.5_MA50"):
                                if ticker not in daily_bars:
                                    daily_bars[ticker] = await asyncio.to_thread(
                                        _fetch_daily_bars, market, ticker)
                                if not ma50_exit_armed(market, h, daily_bars[ticker]):
                                    summary["entry_below_ma50"] += 1
                                    logger.info("[%s] %s bought below 50MA and no close above it since "
                                                "-> TIER1.5 off, stop_loss/-7%% manage it (%s)",
                                                market, ticker, reason)
                                    should_sell, reason = evaluate_oneil_sell(replace(inp, ma_50=0.0))
                            if view is not None and view.get("phase"):
                                if view.get("exit"):
                                    language = "en" if market == "US" else "ko"
                                    reason_text = (core_hold_live.exit_reason(view, market, language)
                                                   if view.get("kind") == "core"
                                                   else runner_hold.exit_reason(view, market, language))
                                    signals.append((rows, h, reason_text, True))
                                elif bool(should_sell) and _is_trend_exit_signal(reason):
                                    summary["runner_held"] += 1
                                    _log_runner_hold(market, ticker, h, reason, cur_price, view)
                                continue
                            if TREND_EXIT_CLOSE_WINDOW:
                                # SELL_RAISED_STOP_CLOSE_MARKETS: the raised stop is judged here, once near the close.
                                raised, raised_reason = raised_stop_close_exit(
                                    h.get("stop_loss"), h.get("scenario"), market, cur_price)
                                if raised:
                                    signals.append((rows, h, raised_reason, True))
                                    continue
                            if bool(should_sell) and _is_trend_exit_signal(reason):
                                signals.append((rows, h, reason, False))

                    # Update the daily breach streak (increment once/day or reset).
                    streak = update_breach_streak(conn, ticker, market, bool(signals))
                    if not signals:
                        continue
                    summary["signaled"] += 1

                    splits = {}
                    for rows, h, reason, confirmed in signals:
                        # Close-confirmation / consecutive-breach gate.
                        # The close-window fast-path is DAMAGE CONTROL: "a breach still
                        # standing at the closing bell is confirmed by the close — don't
                        # carry a broken position overnight." A TIER3 target take-profit
                        # is not damage control (the position is at a profit high), so it
                        # is excluded from the fast-path and must earn the full N-day
                        # confirmation. Without this, the close-window line (which runs
                        # EVERY session) made CONFIRM_CHECKS dead for target take-profits
                        # and liquidated winners same-day (2026-07-29 INCY, streak=0).
                        is_target_take = reason.startswith("TIER3_TARGET")
                        # A runner exit is already confirmed by a completed daily close.
                        gate_open = confirmed or (streak >= TREND_EXIT_CONFIRM_CHECKS) or (
                            TREND_EXIT_CLOSE_WINDOW and not is_target_take)
                        if not gate_open:
                            summary["gated"] += 1
                            logger.info("[%s] %s signal (%s) streak=%d < %d, close_window=%s, "
                                        "target_take=%s -> gated",
                                        market, ticker, reason, streak, TREND_EXIT_CONFIRM_CHECKS,
                                        TREND_EXIT_CLOSE_WINDOW, is_target_take)
                            continue
                        summary["acted"] += 1
                        split = None
                        if len(rows) > 1:
                            split = splits.setdefault(id(rows), new_split_state(len(rows), rows))
                        h = dict(h)
                        h["current_price"] = cur_price
                        await _act_on_trigger(conn, market, ticker, h, reason, streak,
                                              run_id, agent, summary, split=split, row_scoped=row_scoped)
        except Exception as e:  # context/credential failure -> skip whole market safely
            logger.warning("%s trading context failed: %s", market, e)
    finally:
        # Run-end: if anything sold this run, send ONE realtime portfolio summary
        # (matches the batch flow). Done at run-end — NOT inside the per-sell
        # action — so generate_report_summary's DB reads never corrupt the
        # per-sell cursor state (the bug behind the reverted #372). Sent exactly
        # once per run. Fully wrapped; never breaks the loop.
        if summary.get("sold", 0) > 0 and agent["ref"] is not None:
            try:
                # send_telegram_message() itself appends the (de-duplicated)
                # portfolio summary, so do NOT generate+append it here as well —
                # doing both queued the portfolio twice (the double-send bug). Flush
                # the queue once; cross-run de-dup lives in portfolio_broadcast.
                await agent["ref"].send_telegram_message(CHAT_ID, await_broadcast=True)
            except Exception as _e:
                logger.warning("[%s] run-end portfolio summary failed: %s", market, _e)
        for write_journal in agent["journals"]:  # every order of this run is already out
            await write_journal()
        conn.close()
        if agent["ref"] is not None:
            try:
                if getattr(agent["ref"], "conn", None):
                    agent["ref"].conn.close()
            except Exception:
                pass
    return summary


def _log_runner_hold(market: str, ticker: str, holding: Dict[str, Any], reason: str,
                     current_price: Optional[float] = None, view: Optional[Dict[str, Any]] = None) -> None:
    """Stable reason code for a trend-exit tier skipped on a protected runner.

    The price at block time and the runner block are recorded so a later close can
    show whether holding helped.
    """
    from prism_core.runner_hold import classify_reason
    from prism_core.runner_hold_live import _price_facts
    code = classify_reason(reason)
    view = view or {}
    core = view.get("kind") == "core"
    logger.info("[%s] blocked sell reason=%s source=trend_exit market=%s ticker=%s price=%s detail=%s",
                "CORE_HOLD" if core else "RUNNER_HOLD", code, market, ticker, current_price, reason)
    from observability.events import emit_event
    emit_event("core_hold.sell_blocked" if core else "runner.sell_blocked",
               service=f"prism-{market.lower()}-{'core-hold' if core else 'runner-hold'}", market=market,
               ticker=ticker, position_id=f"legacy:{market}:{holding.get('id')}",
               attributes={"code": code, "source": "trend_exit", "sell_reason": str(reason)[:300],
                           "phase": view.get("phase"),
                           **_price_facts(dict(holding, current_price=current_price), view.get("record"))})


def _holding_age_min(buy_date) -> Optional[float]:
    """보유 나이(분). buy_date='YYYY-MM-DD HH:MM:SS'(KST naive). 실패 시 None(fail-open=제외 안 함)."""
    if not buy_date:
        return None
    try:
        bd = datetime.strptime(str(buy_date)[:19], "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - bd).total_seconds() / 60.0
    except Exception:
        return None


async def _act_on_pending_kr_trigger(
    conn: sqlite3.Connection,
    ticker: str,
    stock_data: Dict[str, Any],
    reason: str,
    run_id: str,
    ag: Any,
    summary: Dict[str, Any],
) -> None:
    """Run one gate-enabled KR trend exit without early legacy effects."""

    from prism_core.execution_service import (
        OrderOutcomeUnknown,
        normalize_checked_holding,
    )

    prepared = None
    sold_qty = 0
    order_no = None
    completed = False

    def quarantine_if_allowed() -> None:
        if prepared is None:
            return
        try:
            ag._quarantine_pending_kr_exit(prepared)
        except Exception as quarantine_error:
            logger.critical(
                "[POSITION-PENDING][KR] trend-exit quarantine failed "
                "symbol=%s intent=%s error=%s",
                ticker,
                prepared.intent.id,
                type(quarantine_error).__name__,
            )

    def finish_uncertain(status: str = "UNKNOWN") -> None:
        record_inflight(
            conn, ticker, "KR", run_id, sold_qty, status, reason,
            str(order_no) if order_no else None,
        )
        release_lock(conn, ticker, "KR", run_id, new_state="QUARANTINED")

    try:
        async with _open_context(
            "KR", account_name=stock_data.get("account_name")
        ) as seller:
            checked_holding = await asyncio.to_thread(
                seller.get_holding_quantity_checked, ticker
            )
        holding_state, checked_qty = normalize_checked_holding(checked_holding)
        if holding_state == "UNKNOWN":
            logger.critical(
                "[POSITION-PENDING][KR] trend-exit balance UNKNOWN "
                "symbol=%s action=retry", ticker,
            )
            release_lock(conn, ticker, "KR", run_id, new_state="HOLDING")
            return
        if holding_state == "HELD":
            sold_qty = int(checked_qty or 0)
            if sold_qty <= 0:
                logger.critical(
                    "[POSITION-PENDING][KR] trend-exit invalid HELD quantity "
                    "symbol=%s quantity=%s action=retry", ticker, checked_qty,
                )
                release_lock(conn, ticker, "KR", run_id, new_state="HOLDING")
                return
            prepared = ag._prepare_pending_kr_exit(
                stock_data=stock_data,
                sell_reason=reason,
                exit_kind=_exit_kind(reason),
                source="trend_exit",
                quantity=sold_qty,
                order_style="market",
                limit_price=None,
            )
            result = await ag._execute_pending_kr_exit(prepared)
        elif holding_state == "FLAT":
            prepared = ag._prepare_pending_kr_exit(
                stock_data=stock_data,
                sell_reason=reason,
                exit_kind=_exit_kind(reason),
                source="trend_exit",
                quantity=None,
                order_style="market",
                limit_price=None,
            )
            result = await ag._execute_pending_kr_local_flat_exit(prepared)
        else:
            logger.critical(
                "[POSITION-PENDING][KR] trend-exit invalid balance state "
                "symbol=%s state=%s action=retry", ticker, holding_state,
            )
            release_lock(conn, ticker, "KR", run_id, new_state="HOLDING")
            return

        result_intent_id = str((result or {}).get("intent_id") or "")
        intent_status = str(
            (result or {}).get("intent_status") or "UNKNOWN"
        ).upper()
        order_no = (result or {}).get("order_no")
        if result_intent_id != prepared.intent.id:
            logger.critical(
                "[POSITION-PENDING][KR] trend-exit intent mismatch "
                "symbol=%s expected=%s actual=%s action=quarantine",
                ticker, prepared.intent.id, result_intent_id or "missing",
            )
            quarantine_if_allowed()
            finish_uncertain()
            return
        logger.warning(
            "[POSITION-PENDING][KR] trend-exit result "
            "symbol=%s intent=%s status=%s",
            ticker, prepared.intent.id, intent_status,
        )
        if intent_status == "SUBMITTED":
            ag._complete_pending_kr_exit(prepared)
            record_inflight(
                conn, ticker, "KR", run_id, sold_qty, "FILLED", reason,
                str(order_no) if order_no else None,
            )
            release_lock(conn, ticker, "KR", run_id, new_state="SOLD")
            summary["sold"] += 1
            completed = True
            try:
                await ag._run_pending_kr_exit_post_commit(prepared)
            except Exception as post_commit_error:
                logger.warning(
                    "[KR] %s post-CLOSED effects failed: %s",
                    ticker,
                    post_commit_error,
                )
            try:
                await ag.send_telegram_message(CHAT_ID, await_broadcast=True)
            except Exception as telegram_error:
                logger.warning(
                    "[KR] %s telegram flush failed: %s", ticker, telegram_error
                )
            try:
                await ag._deliver_pending_kr_exit_publish_effects(
                    prepared, result
                )
            except Exception as publish_error:
                logger.warning(
                    "[KR] %s durable sell effects failed (non-critical): %s",
                    ticker, publish_error,
                )
            return
        if intent_status == "FAILED":
            ag._fail_pending_kr_exit(prepared)
            record_inflight(
                conn, ticker, "KR", run_id, sold_qty, "REJECTED", reason,
                str(order_no) if order_no else None,
            )
            release_lock(conn, ticker, "KR", run_id, new_state="HOLDING")
            logger.critical(
                "[POSITION-PENDING][KR] trend-exit rejected symbol=%s "
                "intent=%s status=FAILED action=manual_review",
                ticker,
                prepared.intent.id,
            )
            return
        if intent_status == "QUEUED":
            finish_uncertain("QUEUED")
            return

        quarantine_if_allowed()
        finish_uncertain()
    except asyncio.CancelledError:
        if completed:
            raise
        quarantine_if_allowed()
        finish_uncertain()
        raise
    except OrderOutcomeUnknown as error:
        broker_result = (
            error.broker_result
            if isinstance(error.broker_result, dict)
            else {}
        )
        order_no = broker_result.get("order_no")
        quarantine_if_allowed()
        logger.critical(
            "[POSITION-PENDING][KR] trend-exit outcome UNKNOWN "
            "symbol=%s intent=%s", ticker, error.intent_id,
        )
        finish_uncertain()
    except Exception as error:
        if completed:
            logger.critical(
                "[POSITION-PENDING][KR] trend-exit post-CLOSED failure "
                "symbol=%s error=%s",
                ticker,
                type(error).__name__,
            )
            return
        if prepared is None:
            logger.error(
                "[POSITION-PENDING][KR] trend-exit prepare failed "
                "symbol=%s error=%s", ticker, type(error).__name__,
            )
            release_lock(conn, ticker, "KR", run_id, new_state="HOLDING")
            return
        quarantine_if_allowed()
        logger.critical(
            "[POSITION-PENDING][KR] trend-exit unresolved "
            "symbol=%s intent=%s error=%s",
            ticker, prepared.intent.id, type(error).__name__,
        )
        finish_uncertain()


async def _act_on_trigger(conn, market: str, ticker: str, stock_data: Dict[str, Any],
                          reason: str, streak: int, run_id: str, agent: Dict[str, Any],
                          summary: Dict[str, Any], split: Optional[Dict[str, Any]] = None,
                          row_scoped: bool = False) -> None:
    if split is not None or row_scoped:
        # One lock/inflight token per closed row so later rows of the same ticker
        # (pyramided or another account) can still be claimed in this run.
        run_id = f"{run_id}:{stock_data.get('id')}"
    # Grace: 방금 산 포지션은 추세이탈 청산 제외(매수 배치 vs loop 청산 시간대 충돌로
    # 20초 만에 churn되던 것 방지). buy_date 기준 나이 < MIN_HOLD_MIN 이면 skip.
    if MIN_HOLD_MIN > 0:
        _age = _holding_age_min(stock_data.get("buy_date"))
        if _age is not None and _age < MIN_HOLD_MIN:
            summary["skipped"] += 1
            logger.info("[%s] %s gate open but fresh buy (age %.1fm < %dm grace) -> skip (%s)",
                        market, ticker, _age, MIN_HOLD_MIN, reason)
            return
    # Guard 1: an inflight SELL for this ticker already exists -> leave it alone.
    if has_open_inflight(conn, ticker, market):
        summary["skipped"] += 1
        logger.info("[%s] %s gate open but inflight order exists -> skip (%s)", market, ticker, reason)
        return
    # Guard 2: claim the owner_lock (serialises against other loop processes).
    if not claim_lock(conn, ticker, market, run_id):
        summary["skipped"] += 1
        logger.info("[%s] %s gate open but owner_lock held -> skip (%s)", market, ticker, reason)
        return
    try:
        if not TREND_EXIT_LIVE:
            # SHADOW: log intended sell; touch no agent, place no order.
            summary["shadow"] += 1
            logger.info("[SHADOW][%s] WOULD SELL %s streak=%d reason=%s (buy=%.4f cur=%.4f)",
                        market, ticker, streak, reason, stock_data.get("buy_price", 0),
                        stock_data.get("current_price", 0))
            record_inflight(conn, ticker, market, run_id, 0, "SHADOW", reason, None)
            release_lock(conn, ticker, market, run_id, new_state="HOLDING")
            return

        # LIVE: 1) simulator close (+telegram queue) via the SAME path as batch; the journal waits for run end.
        if agent["ref"] is None:
            agent["ref"] = await _make_agent(market)
        ag = agent["ref"]
        logger.warning("[LIVE][%s] SELLING %s streak=%d reason=%s", market, ticker, streak, reason)
        if market == "KR" and ag._position_pending_kr_enabled():
            await _act_on_pending_kr_trigger(
                conn,
                ticker,
                stock_data,
                reason,
                run_id,
                ag,
                summary,
            )
            return
        # A trend tier is a 'trend_exit' exit (recorded in trading_history.exit_kind so the
        # re-entry cooldown treats it as churn-risk regardless of realised P&L sign); a raised
        # stop sold in the close window is a 'stop' exit (_exit_kind).
        sim_ok = await ag.sell_stock(stock_data, reason, exit_kind=_exit_kind(reason),
                                     deferred_journals=agent.setdefault("journals", []))
        if not sim_ok:
            logger.error("[%s] %s sell_stock (sim) failed -> aborting, no KIS order", market, ticker)
            release_lock(conn, ticker, market, run_id, new_state="HOLDING")
            return
        sell_denominator = split["remaining"] if split is not None else 1
        sell_fraction = None

        if market == "US" and stock_data.get("_oneil_owned_exit") is True:
            # Ownership-specific cancellation/reconciliation belongs to the
            # shared execution journal, not a second whole-account SELL.
            record_inflight(conn, ticker, market, run_id, 0, "OWNED_EXIT_PENDING", reason, None)
            release_lock(conn, ticker, market, run_id, new_state="SOLD")
            summary["sold"] += 1
            summary["owned_exit_delegated"] = summary.get("owned_exit_delegated", 0) + 1
            try:
                await ag.send_telegram_message(CHAT_ID, await_broadcast=True)
            except Exception:
                logger.warning("owned strategy exit notification unavailable")
            return

        # 2) real KIS market order on the holding's own account; reconcile qty first.
        order_no, ok, sold_qty = None, False, 0
        outcome_unknown = False
        intent_status = None
        from prism_core.execution_service import OrderOutcomeUnknown

        try:
            async with _open_context(market, account_name=stock_data.get("account_name")) as seller:
                live_qty = await asyncio.to_thread(seller.get_holding_quantity, ticker)
                sold_qty = int(live_qty or 0)
                if split is not None:
                    from prism_core.loop_row_split import split_sell_quantity
                    sold_qty = split_sell_quantity(split, sold_qty, row_id=stock_data.get("id"))
                    sell_denominator = split.pop("last_denominator", sell_denominator)
                    sell_fraction = split.pop("last_fraction", None)
                    logger.info("[%s] %s pyramided row sell: %d shares (snapshot %s, remaining rows=%d, reason=%s)",
                                market, ticker, sold_qty, split["snapshot"], split["remaining"],
                                split.pop("last_reason", "LEGACY_EQUAL_SPLIT"))
                if sold_qty <= 0:
                    logger.info("[%s] %s already flat at KIS (qty=0); sim closed", market, ticker)
                else:
                    from prism_core.order_intents import OrderIntent
                    from prism_core.positions import legacy_position_id

                    closed_legacy_id = stock_data.get("id")
                    order_intent = OrderIntent.create(
                        market=market,
                        account_id=stock_data.get("account_key") or stock_data.get("account_name") or "default",
                        symbol=ticker,
                        side="sell",
                        order_style="market",
                        source="trend_exit",
                        source_position_id=legacy_position_id(
                            market, closed_legacy_id
                        ),
                        quantity=sold_qty,
                        reason=reason,
                        decision_price=stock_data.get("current_price"),
                    )
                    result = await seller.execute_sell(
                        ticker,
                        quantity=sold_qty,
                        intent=order_intent,
                    )
                    intent_status = (result or {}).get("intent_status")
                    persisted_intent_id = (result or {}).get("intent_id")
                    if persisted_intent_id:
                        ag._link_position_exit_intent(
                            legacy_holding_id=closed_legacy_id,
                            account_key=stock_data.get("account_key"),
                            intent_id=persisted_intent_id,
                        )
                    if intent_status in {"UNKNOWN", "QUEUED"}:
                        outcome_unknown = intent_status == "UNKNOWN"
                    ok = bool(result and result.get("success"))
                    order_no = (result or {}).get("order_no")
                    logger.warning("[LIVE][%s] %s KIS sell success=%s order_no=%s msg=%s",
                                   market, ticker, ok, order_no, (result or {}).get("message"))
        except OrderOutcomeUnknown as e:
            outcome_unknown = True
            order_no = (e.broker_result or {}).get("order_no")
            ag._link_position_exit_intent(
                legacy_holding_id=stock_data.get("id"),
                account_key=stock_data.get("account_key"),
                intent_id=e.intent_id,
            )
            logger.critical(
                "[%s] %s KIS sell outcome UNKNOWN after sim close: intent=%s",
                market, ticker, e.intent_id,
            )
        except Exception as e:
            logger.error("[%s] %s KIS sell failed after sim close: %s", market, ticker, e)
        if split is not None:
            split["remaining"] -= 1  # this row is closed in the simulator

        # 3) flush the queued telegram message (instant notification).
        try:
            await ag.send_telegram_message(CHAT_ID, await_broadcast=True)
        except Exception as e:
            logger.warning("[%s] %s telegram flush failed: %s", market, ticker, e)

        # 4) Broadcast the sell to subscribers (Redis/GCP). sim close is the source
        # of truth so we publish on sim_ok even if our own KIS leg failed; loop sells
        # were previously batch-only and never broadcast (subscribers diverged).
        try:
            from sell_broadcast import publish_loop_sell
            await publish_loop_sell(
                market=market, ticker=ticker,
                company_name=stock_data.get("company_name", ticker),
                price=float(stock_data.get("current_price", 0) or 0),
                buy_price=float(stock_data.get("buy_price", 0) or 0),
                sell_reason=reason,
                trade_result={"success": bool(ok or sold_qty == 0), "order_no": order_no},
                sell_denominator=sell_denominator,
                sell_fraction=sell_fraction,
            )
        except Exception as e:
            logger.warning("[%s] %s sell signal publish failed (non-critical): %s", market, ticker, e)

        record_inflight(conn, ticker, market, run_id, sold_qty,
                        "UNKNOWN" if outcome_unknown else (
                            "QUEUED" if intent_status == "QUEUED" else
                            "FILLED" if (ok or sold_qty == 0) else "REJECTED"
                        ),
                        reason, str(order_no) if order_no else None)
        release_lock(conn, ticker, market, run_id, new_state="SOLD")
        summary["sold"] += 1
    except Exception as e:
        logger.error("[%s] %s sell action failed: %s", market, ticker, e)
        release_lock(conn, ticker, market, run_id, new_state="HOLDING")


def _record_run(market, mode, run_id, status, started, summary=None, error=None) -> None:
    """Run heartbeat for the ledger timeline (observability.job_runs); fail-open."""
    try:
        from observability.job_runs import emit_job_run
        emit_job_run("trend-exit", market=market, mode=mode, run_id=run_id, status=status,
                     started=started, summary=summary, error=error)
    except Exception:  # noqa: BLE001 - observation must never affect the loop
        logger.debug("job run event skipped")


async def main_async(markets: List[str]) -> int:
    if not TREND_EXIT_ENABLED:
        logger.info("TREND_EXIT_ENABLED=false -> loop disabled, exiting.")
        for market in markets:
            _record_run(market, "DISABLED", None, "DISABLED", None)
        return 0
    run_id = uuid.uuid4().hex[:12]
    mode = "LIVE" if TREND_EXIT_LIVE else "SHADOW"
    logger.info("Trend-exit start (legacy: Loop B) run_id=%s mode=%s markets=%s confirm=%d close_window=%s db=%s",
                run_id, mode, markets, TREND_EXIT_CONFIRM_CHECKS, TREND_EXIT_CLOSE_WINDOW, DB_PATH)
    totals: Dict[str, int] = {}
    for market in markets:
        started = time.monotonic()
        try:
            s = await run_market(market, run_id)
        except Exception as exc:
            _record_run(market, mode, run_id, "ERROR", started, error=exc)
            raise
        _record_run(market, mode, run_id, "OK", started, summary=s)
        for k, v in s.items():
            if isinstance(v, int):
                totals[k] = totals.get(k, 0) + v
        logger.info("Trend-exit %s summary: %s", market, s)
    logger.info("Trend-exit done run_id=%s mode=%s totals=%s", run_id, mode, totals)
    return 0


def _setup_logging() -> None:
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(log_dir / "trend_exit_seller.log"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=handlers,
    )
    if _DEPRECATED_ENV:
        logger.warning(
            "deprecated env keys in use (rename to TREND_EXIT_*): %s",
            ", ".join(sorted(set(_DEPRECATED_ENV))),
        )


def _run_both_isolated() -> int:
    """Run KR and US as SEPARATE subprocesses (cores-shadowing isolation)."""
    import subprocess
    rc = 0
    for m in ("kr", "us"):
        try:
            proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--market", m])
            rc = rc or proc.returncode
        except Exception as e:
            logger.error("subprocess for market=%s failed: %s", m, e)
            rc = rc or 1
    return rc


def main() -> int:
    parser = argparse.ArgumentParser(description="Trend-exit closing-confirmation trend-exit loop")
    parser.add_argument("--market", choices=["kr", "us", "both"], default="both")
    parser.add_argument("--once", action="store_true", help="(default) run a single cycle")
    args = parser.parse_args()
    _setup_logging()
    if args.market == "both":
        return _run_both_isolated()
    market = {"kr": "KR", "us": "US"}[args.market]
    _bootstrap_path(market)
    return asyncio.run(main_async([market]))


if __name__ == "__main__":
    raise SystemExit(main())
