"""KR market breadth, once per session: share of screening-universe stocks above their 200-session average.

Read-only quotes; it never trades. The narrow-bull buy gate (prism_core/deceptive_bull.py) reads the
value of the previous session from runtime/market_breadth_kr.json and stays unknown without it.

    python tools/run_market_breadth.py                      # cron, the morning of a session day
    python tools/run_market_breadth.py --dry-run            # compute and print, write nothing
    python tools/run_market_breadth.py --date 2026-12-04    # one given session
    python tools/run_market_breadth.py --backfill-days 60   # also the 60 sessions before it (observation)

Universe: today's KIS master, previous-session market cap at or above the screening floor (the same
master and floor trigger_batch.py screens with). Each stock's adjusted daily closes come from the
shared KIS market-data chain. The default session is the last completed KOSPI session before today,
whose bars are settled by the morning. A backfill applies today's universe to past sessions, so those
entries are marked ``backfill`` and never replace a value computed at the time.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from prism_core import market_breadth as B  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
HISTORY_DAYS = 310        # calendar days before a session: at least 200 sessions
PAUSE_SEC = 0.35          # per stock (about three daily-chart calls): the KIS quota is shared with the loops
MAX_CONSECUTIVE_FAILURES = 20


def universe():
    """Codes the KR screening can pick: KIS master previous-session cap >= the trigger floor."""
    from cores.kis_market_snapshot import fetch_kis_master_data
    from trigger_batch import STEADY_LEADER_MIN_MARKET_CAP   # the 5000억 floor of every trigger
    caps = fetch_kis_master_data().cap_df["시가총액"]
    return sorted(caps.index[caps >= STEADY_LEADER_MIN_MARKET_CAP])


def completed_sessions(end, count):
    """The last ``count`` KOSPI session dates on or before ``end``, oldest first."""
    from cores.market_data import get_index_ohlcv_by_date
    start = end - timedelta(days=count * 2 + 14)
    frame = get_index_ohlcv_by_date(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), "1001")
    if frame is None or frame.empty or "Close" not in frame.columns:
        return []
    days = sorted(d.date() for d in frame["Close"].dropna().index)
    return [d for d in days if d <= end][-count:]


def fetch_closes(code, start, end):
    """{date: adjusted close} or {} when the provider has nothing."""
    from cores.market_data import get_market_ohlcv_by_date
    frame = get_market_ohlcv_by_date(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), code, adjusted=True)
    if frame is None or frame.empty or "Close" not in frame.columns:
        return {}
    return {d.date(): float(v) for d, v in frame["Close"].dropna().sort_index().items()}


def compute(codes, sessions, fetch, pause=PAUSE_SEC):
    """{session: {share, above, total} or None}. A stock answers a session only with a bar on that day."""
    flags = {day: [] for day in sessions}
    failures = 0
    for code in codes:
        try:
            closes = fetch(code, sessions[0] - timedelta(days=HISTORY_DAYS), sessions[-1])
        except Exception as error:  # noqa: BLE001 - one stock's failure is skipped and counted
            print(f"[market_breadth] {code} failed: {type(error).__name__}")
            closes = {}
        failures = 0 if closes else failures + 1
        if failures >= MAX_CONSECUTIVE_FAILURES:
            print(f"[market_breadth] stopped after {failures} consecutive failures")
            break
        days = sorted(closes)
        for day in sessions:
            if day in closes:
                flags[day].append(B.above_average([closes[d] for d in days if d <= day]))
        if pause:
            time.sleep(pause)
    return {day: B.summarize(flags[day], len(codes)) for day in sessions}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", type=date.fromisoformat, help="session to compute (default: last completed session)")
    parser.add_argument("--backfill-days", type=int, default=0, help="also compute this many earlier sessions")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    except Exception as error:  # noqa: BLE001 - the environment may already carry the settings
        print(f".env not loaded: {type(error).__name__}", file=sys.stderr)
    os.environ.setdefault("PRISM_DISABLE_SIGNAL_PUBLISH", "1")
    now = datetime.now(KST)
    if args.date is None and not args.backfill_days:
        from prism_core.add_plan import is_session
        if not is_session("KR", now.date()):
            print(f"Market-breadth KR summary: no session {now.date()}")
            return 0
    yesterday = now.date() - timedelta(days=1)
    sessions = completed_sessions(args.date or yesterday, args.backfill_days + 1)
    # Today's master carries the cap of the last completed session only: every other day is a backfill.
    latest = sessions[-1:] if args.date is None else completed_sessions(yesterday, 1)
    if not sessions or (args.date and sessions[-1] != args.date):
        print(f"Market-breadth KR failed: no completed session for {args.date or now.date()}")
        return 1
    codes = universe()
    results = compute(codes, sessions, fetch_closes)
    stamp = datetime.now(KST).isoformat(timespec="seconds")
    entries = {day.isoformat(): {**value, "computed_at": stamp, **({} if [day] == latest else {"backfill": True})}
               for day, value in results.items() if value is not None}
    if not args.dry_run and entries:
        B.save(entries)
    for day in sessions:
        print(f"[market_breadth] {day} {entries.get(day.isoformat(), 'unknown')}")
    last = results[sessions[-1]]
    if last is None:
        print(f"Market-breadth KR failed: {sessions[-1]} unknown (universe={len(codes)})")
        return 1
    print(f"Market-breadth KR summary: session={sessions[-1]} share={last['share']} above={last['above']} "
          f"total={last['total']} universe={len(codes)} written={0 if args.dry_run else len(entries)}"
          + (" (dry run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
