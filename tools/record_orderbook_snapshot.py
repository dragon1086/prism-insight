#!/usr/bin/env python3
"""Record KIS 10-level quote snapshots for current holdings, today's screening candidates and,
for KR, every stock at or above the screening market-cap floor.

Read-only: one quotation TR per ticker, appended to logs/orderbook/<market>_<YYYYMMDD>.jsonl
(the market's own session date). Nothing here decides, trades or sends. Unknown values stay null.
Not scheduled by this file; see docs/PRISM_OBSERVABILITY.md ("Order book snapshots").

  python tools/record_orderbook_snapshot.py --market kr --dry-run   # list targets only
  python tools/record_orderbook_snapshot.py --market us
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRISM_DISABLE_SIGNAL_PUBLISH", "1")  # the KIS client lives in the trading package

from prism_core import add_plan, time_windows  # noqa: E402
from prism_core.runtime_paths import resolve_us_exchange_cache_read_path  # noqa: E402

logger = logging.getLogger("record_orderbook_snapshot")

# Field names checked against the KIS examples and one live read per market on 2026-12-06.
KR_QUOTE = ("/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn", "FHKST01010200")
US_QUOTE = ("/uapi/overseas-price/v1/quotations/inquire-asking-price", "HHDFS76200100")
US_EXCHANGES = {"NASD": "NAS", "NYSE": "NYS", "AMEX": "AMS"}
HOLDINGS_TABLE = {"kr": "stock_holdings", "us": "us_stock_holdings"}
HOLDINGS_SQL = {"kr": "SELECT DISTINCT ticker FROM stock_holdings ORDER BY ticker",
                "us": "SELECT DISTINCT ticker FROM us_stock_holdings ORDER BY ticker"}
MARKET_TZ = {"kr": time_windows.KST, "us": ZoneInfo("America/New_York")}
# KIS's per-second quota is shared with the trading loops on the same app key: stay far below it.
CALL_INTERVAL_SEC = {"kr": 0.2, "us": 0.5}
UNIVERSE_MIN_CAP_KRW = 500_000_000_000  # the KR screening floor (trigger_batch.py), on the same previous-session cap
UNIVERSE_BUDGET_SEC = 480               # a sweep must end before the next 10-minute run starts
RATE_LIMIT_CODE = "EGW00201"
FIELDS = ("exchange", "quote_date", "quote_time", "feed_symbol", "delayed", "depth_levels",
          "ask_prices", "ask_sizes", "bid_prices", "bid_sizes", "total_ask_size", "total_bid_size",
          "price", "volume", "trade_value", "market_status")


def in_session(market, now):
    """True inside the market's regular session, by the existing calendar and clock helpers."""
    if market == "us":
        return time_windows.us_regular_session(now)
    return (add_plan.is_session("KR", now.astimezone(time_windows.KST).date())
            and time_windows.domestic_order_window(now) == "regular")


def _num(value):
    """KIS sends numbers as strings and '' for unknown: unknown stays None, never 0."""
    try:
        number = float(str(value).replace(",", ""))
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def _text(value):
    return str(value).strip() or None if value is not None else None


def _row(block):
    """KIS answers with an object, some clients with a one-item list."""
    if isinstance(block, list):
        block = block[0] if block else None
    return block if isinstance(block, dict) else {}


def _levels(row, ask_price, ask_size, bid_price, bid_size):
    keys = (ask_price, ask_size, bid_price, bid_size)
    depth = max((n for n in range(1, 11) if any(f"{key}{n}" in row for key in keys)), default=0)
    book = {name: [_num(row.get(f"{key}{n}")) for n in range(1, depth + 1)]
            for name, key in zip(("ask_prices", "ask_sizes", "bid_prices", "bid_sizes"), keys)}
    # Levels that carry a price on either side, so a 1-level or empty feed is visible as such.
    book["depth_levels"] = sum(1 for ask, bid in zip(book["ask_prices"], book["bid_prices"]) if ask or bid)
    return book


def parse_kr(body):
    book, extra = _row(getattr(body, "output1", None)), _row(getattr(body, "output2", None))
    return {
        **_levels(book, "askp", "askp_rsqn", "bidp", "bidp_rsqn"),
        "total_ask_size": _num(book.get("total_askp_rsqn")),
        "total_bid_size": _num(book.get("total_bidp_rsqn")),
        "quote_time": _text(book.get("aspr_acpt_hour")),
        "market_status": _text(book.get("new_mkop_cls_code")),
        "price": _num(extra.get("stck_prpr")),
        # This TR carried no cumulative volume/value on 2026-12-06; kept in case KIS adds them.
        "volume": _num(extra.get("acml_vol")),
        "trade_value": _num(extra.get("acml_tr_pbmn")),
    }


def parse_us(body):
    head, book = _row(getattr(body, "output1", None)), _row(getattr(body, "output2", None))
    return {
        **_levels(book, "pask", "vask", "pbid", "vbid"),
        "total_ask_size": _num(head.get("avol")),
        "total_bid_size": _num(head.get("bvol")),
        "quote_date": _text(head.get("dymd")),
        "quote_time": _text(head.get("dhms")),
        # e.g. DNASAAPL. Whether this feed lags is unverified, so `delayed` stays null;
        # compare quote_date/quote_time with fetched_at to measure it.
        "feed_symbol": _text(head.get("rsym")),
        "price": _num(head.get("last")),
        "volume": _num(head.get("tvol")),
        "trade_value": _num(head.get("tamt")),
    }


def _empty(book):
    return not book["depth_levels"] and book["price"] is None


def fetch_book(fetch, market, ticker, exchange=None):
    """One snapshot. US symbols are tried on the cached exchange first: KIS answers a wrong one with blanks."""
    if market == "kr":
        book = parse_kr(fetch(*KR_QUOTE, {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker}))
        if _empty(book):
            raise LookupError("empty order book")
        return book
    failure = LookupError("empty order book on NAS/NYS/AMS")
    for code in sorted(US_EXCHANGES.values(), key=lambda code: code != US_EXCHANGES.get(exchange)):
        try:
            book = parse_us(fetch(*US_QUOTE, {"AUTH": "", "EXCD": code, "SYMB": ticker}))
        except Exception as error:  # noqa: BLE001 - a refused exchange code still leaves the others to try
            failure = error
            continue
        if not _empty(book):
            return {**book, "exchange": code}
    raise failure


def load_targets(market, *, db_path, root, day, limit):
    """{ticker: reason}: holdings first, then the day's trigger-batch candidates, capped at `limit`."""
    reasons = {}
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            for (ticker,) in conn.execute(HOLDINGS_SQL[market]):
                reasons.setdefault(str(ticker).strip().upper(), []).append("holding")
    except sqlite3.Error as error:
        logger.warning("holdings unavailable (%s): %s", db_path, error)
    # Written by the orchestrators: trigger_results_<mode>_<date>.json (KR, project root) and
    # prism-us/trigger_results_us_<mode>_<date>.json; every non-metadata key is a list of stocks.
    folder, pattern = (root / "prism-us", f"trigger_results_us_*_{day}.json") if market == "us" \
        else (root, f"trigger_results_*_{day}.json")
    for path in sorted(folder.glob(pattern)):
        try:
            groups = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            logger.warning("candidate file unreadable (%s): %s", path.name, error)
            continue
        for stocks in groups.values() if isinstance(groups, dict) else ():
            for stock in stocks if isinstance(stocks, list) else ():
                ticker = str(stock.get("code") or stock.get("ticker") or "").strip().upper() \
                    if isinstance(stock, dict) else ""
                if ticker and "candidate" not in reasons.setdefault(ticker, []):
                    reasons[ticker].append("candidate")
    return {ticker: "+".join(found) for ticker, found in list(reasons.items())[:max(limit, 0)]}


def load_universe(out_dir, day, limit, *, master=None, save=True):
    """KR stocks the screening can pick (previous-session cap at or above its floor), largest first.

    The list is cached per day next to the snapshots, so one run a day downloads the KIS master
    files (public files, no API quota). Unavailable -> [] and the run records holdings/candidates only.
    """
    if limit <= 0:
        return []
    path = Path(out_dir) / f"kr_universe_{day}.json"
    try:
        return [str(ticker) for ticker in json.loads(path.read_text(encoding="utf-8"))][:limit]
    except (OSError, ValueError, TypeError):
        pass
    try:
        if master is None:
            from cores.kis_market_snapshot import fetch_kis_master_data as master
        caps = master().cap_df["시가총액"]
        tickers = [str(ticker) for ticker in
                   caps[caps >= UNIVERSE_MIN_CAP_KRW].sort_values(ascending=False, kind="stable").index]
        if save:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(tickers), encoding="utf-8")
        return tickers[:limit]
    except Exception as error:  # noqa: BLE001 - the wider list is optional
        logger.warning("universe unavailable: %s", error)
        return []


def _us_exchange_hints():
    try:
        hints = json.loads(resolve_us_exchange_cache_read_path().read_text(encoding="utf-8"))
        return {str(key).upper(): value for key, value in hints.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _kis_fetch():
    """The repo's read-only KIS path: saved token, account lock, rate-limit retry."""
    from cores.market_data.kis_source import KisSource
    source = KisSource()
    source._trading()  # authenticate once, so a credential failure ends the run instead of repeating per ticker
    return source._fetch


def run(args, *, now=None, fetch=None, root=ROOT, pause=time.sleep, master=None, clock=time.monotonic):
    market = args.market
    now = now or time_windows.now_kst()
    if not args.dry_run and not in_session(market, now):
        return 0
    day = now.astimezone(MARKET_TZ[market]).strftime("%Y%m%d")
    targets = load_targets(market, db_path=args.db, root=root, day=day, limit=args.max_tickers)
    if market == "kr":
        for ticker in load_universe(args.out_dir, day, args.universe_limit, master=master, save=not args.dry_run):
            targets.setdefault(ticker, "universe")
    summary = {"type": "run_summary", "fetched_at": now.astimezone(time_windows.KST).isoformat(timespec="seconds"),
               "market": market, "targets": len(targets), "ok": 0, "failed": 0, "skipped": 0, "stopped": None,
               "error": None}
    if args.dry_run or not targets:
        for ticker, reason in targets.items():
            print(f"{ticker}\t{reason}")
        print(json.dumps({**summary, "dry_run": args.dry_run}, ensure_ascii=False))
        return 0
    out = Path(args.out_dir) / f"{market}_{day}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    hints = _us_exchange_hints() if market == "us" else {}
    with out.open("a", encoding="utf-8") as handle:
        try:
            fetch = fetch or _kis_fetch()
        except Exception as error:  # noqa: BLE001 - no client: record the miss, never retry auth in a loop
            summary.update(failed=len(targets), error=f"{type(error).__name__}: {str(error)[:200]}")
            targets = {}

        def paced(*call):
            try:
                return fetch(*call)
            finally:
                pause(CALL_INTERVAL_SEC[market])

        started = clock()
        for ticker, reason in targets.items():
            # The wider list gives way: to the trading loops on a quota error, to the next run on time.
            if reason == "universe":
                if not summary["stopped"] and clock() - started > UNIVERSE_BUDGET_SEC:
                    summary["stopped"] = "budget"
                if summary["stopped"]:
                    summary["skipped"] += 1
                    continue
            record = {"type": "snapshot", "fetched_at": time_windows.now_kst().isoformat(timespec="seconds"),
                      "market": market, "ticker": ticker, "reason": reason, **dict.fromkeys(FIELDS), "error": None}
            try:
                record.update(fetch_book(paced, market, ticker, hints.get(ticker)))
                summary["ok"] += 1
            except Exception as error:  # noqa: BLE001 - one ticker never stops the rest
                record["error"] = f"{type(error).__name__}: {str(error)[:200]}"
                summary["failed"] += 1
                if RATE_LIMIT_CODE in str(error):
                    summary["stopped"] = "rate_limit"
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.write(json.dumps(summary, ensure_ascii=False) + "\n")
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if summary["error"] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--market", choices=("kr", "us"), required=True)
    parser.add_argument("--dry-run", action="store_true", help="print the targets; no KIS call, no file")
    parser.add_argument("--max-tickers", type=int, default=40, help="cap on holdings + candidates")
    parser.add_argument("--universe-limit", type=int, default=600,
                        help="KR only: also record stocks at or above the screening cap floor, largest first (0 = off)")
    parser.add_argument("--out-dir", default=str(ROOT / "logs" / "orderbook"))
    parser.add_argument("--db", default=os.getenv("STOCK_TRACKING_DB") or str(ROOT / "stock_tracking_db.sqlite"))
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
