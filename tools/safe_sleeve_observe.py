#!/usr/bin/env python3
"""Safe-asset sleeve, stage 1: record what would be parked in short-term bill funds. Places no order.

Reads the latest daily account snapshot (tools/account_nav_snapshot.py), the allow-listed funds' daily
bars, and yesterday's virtual sleeve; writes one row to runtime/safe_sleeve.sqlite and one
``sleeve.observe`` event. Off unless SAFE_SLEEVE_MODE=observe.

    python tools/safe_sleeve_observe.py --market kr [--dry-run]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sqlite3
import statistics
import sys
from pathlib import Path
from typing import List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from prism_core import safe_sleeve  # noqa: E402

logger = logging.getLogger("safe_sleeve_observe")
NAV_DB = PROJECT_ROOT / "stock_tracking_db.sqlite"
STATE_DB = PROJECT_ROOT / "runtime" / "safe_sleeve.sqlite"
SCHEMA = """CREATE TABLE IF NOT EXISTS sleeve_observe (
    market TEXT NOT NULL, date TEXT NOT NULL, total REAL, cash REAL, parked_before REAL, target REAL,
    trade REAL, parked_after REAL, deferred REAL, reason TEXT, detail_json TEXT, captured_at TEXT,
    PRIMARY KEY (market, date))"""


def stats(bars: List[Tuple[float, Optional[float]]]) -> Tuple[Optional[float], Optional[float]]:
    """(20-session median traded value, annualised 60-session return) from (close, volume) rows; None = unknown."""
    values = [c * v for c, v in bars[-20:] if v is not None]
    value = statistics.median(values) if len(values) == 20 else None
    yld = (bars[-1][0] / bars[-61][0] - 1) * 252 / 60 if len(bars) >= 61 and bars[-61][0] > 0 else None
    return value, yld


def fetch_bars(market: str, code: str, day: dt.date) -> List[Tuple[float, Optional[float]]]:
    start = day - dt.timedelta(days=130)
    if market == "KR":
        from prism_inverse.adapters.kis_data import KisKrData
        from prism_inverse.domain.models import Instrument

        return [(b.close, b.volume) for b in KisKrData().daily_bars(Instrument("KR", code, "etf"), start, day)]
    from prism_core import us_market_data

    frame = us_market_data.daily_history(code, start, day)
    return [(float(c), float(v)) for c, v in zip(frame["Close"], frame["Volume"])]


def product_rows(market: str, day: dt.date):
    rows = []
    for code in safe_sleeve.PRODUCTS[market]:
        try:
            value, yld = stats(fetch_bars(market, code, day))
        except Exception as exc:  # an unavailable quote stays unknown, never a guess
            logger.warning("bars unavailable for %s: %s", code, type(exc).__name__)
            value, yld = None, None
        if market == "US":
            # shortcut: US bill funds pay the yield as monthly distributions and the bars are not
            # dividend-adjusted, so the operator states the yield; replace with a total-return series before live.
            raw = os.environ.get("SAFE_SLEEVE_YIELD_US", "").strip()
            yld = float(raw) if raw else None
        rows.append((code, value, yld))
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--market", choices=["kr", "us"], required=True)
    parser.add_argument("--nav-db", default=str(NAV_DB))
    parser.add_argument("--state-db", default=str(STATE_DB))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    market = args.market.upper()
    if safe_sleeve.mode() != "observe" or market not in safe_sleeve.markets():
        logger.info("safe sleeve is off for %s", market)
        return 0
    with sqlite3.connect(f"file:{args.nav_db}?mode=ro", uri=True) as nav:
        row = nav.execute("SELECT date, total_assets, cash FROM account_nav_daily WHERE market=? ORDER BY date DESC LIMIT 1",
                          (args.market,)).fetchone()
    if row is None:
        logger.warning("no account snapshot for %s yet", market)
        return 0
    date, total, cash = row[0], float(row[1]), float(row[2])
    Path(args.state_db).parent.mkdir(parents=True, exist_ok=True)
    state = sqlite3.connect(args.state_db)
    state.execute(SCHEMA)
    prev = state.execute("SELECT parked_after FROM sleeve_observe WHERE market=? AND date<? ORDER BY date DESC LIMIT 1",
                         (market, date)).fetchone()
    parked = float(prev[0]) if prev else 0.0   # shortcut: the virtual sleeve is not marked to price; fine while observing
    products = product_rows(market, dt.date.fromisoformat(date))
    plan = safe_sleeve.plan(total, cash - parked, parked, products)
    detail = {"legs": plan["legs"], "products": [{"code": c, "value_20d": v, "yield": y} for c, v, y in products],
              "buffer": plan["buffer"]}
    logger.info("%s %s reason=%s legs=%d", market, date, plan["reason"], len(plan["legs"]))
    if args.dry_run:
        return 0
    state.execute("INSERT OR REPLACE INTO sleeve_observe VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (market, date, total, cash, parked, plan["target"], plan["trade"], parked + plan["trade"],
                   plan["deferred"], plan["reason"], json.dumps(detail),
                   dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")))
    state.commit()
    try:
        from observability.events import emit_event

        emit_event("sleeve.observe", service="prism-sleeve", market=market, attributes={
            "date": date, "reason": plan["reason"], "target_share": plan["target"] / total if total else None,
            "trade_share": plan["trade"] / total if total else None,
            "deferred_share": plan["deferred"] / total if total else None, "legs": len(plan["legs"])})
    except Exception as exc:  # observability must never fail the job
        logger.warning("sleeve event not emitted: %s", type(exc).__name__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
