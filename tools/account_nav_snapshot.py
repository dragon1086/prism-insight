#!/usr/bin/env python3
"""Record the primary account's daily valuation after the close (read-only broker queries).

    python tools/account_nav_snapshot.py --market kr            # after the KRX close
    python tools/account_nav_snapshot.py --market us            # after the US close (New York date)
    python tools/account_nav_snapshot.py --market kr --dry-run  # print, do not write
    python tools/account_nav_snapshot.py --market us --date 2027-01-05 --set-flow 2000   # manual deposit

Rows feed the season time-weighted return (prism_core/account_nav.py). No orders are placed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from prism_core import account_nav as nav  # noqa: E402
from prism_core.add_plan import is_session  # noqa: E402

logger = logging.getLogger("account_nav_snapshot")
DEFAULT_DB = PROJECT_ROOT / "stock_tracking_db.sqlite"
MARKET_TZ = {"kr": "Asia/Seoul", "us": "America/New_York"}
CURRENCY = {"kr": "KRW", "us": "USD"}
EXEC_LOOKBACK_DAYS = 7


def make_trader(market: str, account_name: Optional[str] = None):
    import yaml
    # Same order as trading/portfolio_telegram_reporter.py: the root `trading` package must win.
    for i, sub in enumerate(("trading", "prism-us", "prism-us/trading"), start=1):
        sys.path.insert(i, str(PROJECT_ROOT / sub))
    from trading import kis_auth as ka
    with open(PROJECT_ROOT / "trading" / "config" / "kis_devlp.yaml", encoding="UTF-8") as f:
        mode = yaml.safe_load(f)["default_mode"]
    svr = "vps" if mode == "demo" else "prod"
    account = ka.resolve_account(svr=svr, product="01", market=market, account_name=account_name)
    if market == "kr":
        from trading.domestic_stock_trading import DomesticStockTrading
        return DomesticStockTrading(mode=mode, account_name=account["name"], product_code=account["product"])
    from us_stock_trading import USStockTrading
    return USStockTrading(mode=mode, account_name=account["name"], product_code=account["product"])


def _num(value: Any) -> Optional[float]:
    try:
        text = str(value).strip().replace(",", "")
        return float(text) if text else None
    except (TypeError, ValueError):
        return None


def latest_exec_prices(market: str, rows: List[Dict[str, Any]]) -> Dict[tuple, float]:
    """(code, side) -> price of the most recent filled execution in the window."""
    qty_key, price_key = ("tot_ccld_qty", "avg_prvs") if market == "kr" else ("ft_ccld_qty", "ft_ccld_unpr3")
    best: Dict[tuple, tuple] = {}
    for row in rows:
        qty, price = _num(row.get(qty_key)), _num(row.get(price_key))
        side = {"01": "sell", "02": "buy"}.get(str(row.get("sll_buy_dvsn_cd") or "").strip())
        code = str(row.get("pdno") or "").strip()
        if not code or not side or not qty or not price or qty <= 0 or price <= 0:
            continue
        stamp = (str(row.get("ord_dt") or ""), str(row.get("ord_tmd") or ""))
        key = (code, side)
        if key not in best or stamp > best[key][0]:
            best[key] = (stamp, price)
    return {key: value[1] for key, value in best.items()}


def read_account(market: str, trader) -> Dict[str, Any]:
    summary = trader.get_account_summary()
    if not summary:
        raise RuntimeError("account summary unavailable")
    if market == "kr":
        portfolio = trader.get_portfolio()
        total = float(summary["total_eval_amount"])
        cash = float(summary["total_cash"])
    else:
        portfolio = trader.get_portfolio(strict=True)
        total = float(summary.get("total_asset_usd") or 0) or float(summary["total_eval_amount"]) + float(summary["usd_cash"])
        cash = float(summary.get("usd_cash") or 0) + float(summary.get("net_unsettled_usd") or 0)
    holdings = nav.holdings_from_portfolio(portfolio, "stock_code" if market == "kr" else "ticker")
    holdings_value = total - cash
    listed = sum(h["value"] for h in holdings.values())
    if abs(listed - holdings_value) > max(0.01 * total, 1.0):
        raise RuntimeError(f"holdings {listed:.2f} do not match summary {holdings_value:.2f}")
    return {"total": total, "cash": cash, "holdings_value": holdings_value, "holdings": holdings,
            "unrealized": _num(summary.get("total_profit_amount"))}


def build_row(market: str, date: str, account: Dict[str, Any], prev: Optional[Dict[str, Any]],
              executions: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    row = {"market": market, "date": date, "currency": CURRENCY[market], "total_assets": account["total"],
           "cash": account["cash"], "holdings_value": account["holdings_value"],
           "unrealized_pnl": account["unrealized"], "bought_amount": None, "sold_amount": None,
           "flow_residual": None, "external_flow": None, "note": None,
           "holdings_json": nav.dumps_holdings(account["holdings"]),
           "captured_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    if prev is None:
        row.update(external_flow=0.0, flow_source="base")
        return row
    if executions is None:
        row.update(flow_source="unknown", note="execution inquiry not authoritative")
        return row
    bought, sold, fallbacks = nav.trade_amounts(json.loads(prev["holdings_json"]), account["holdings"],
                                                latest_exec_prices(market, executions))
    residual = account["cash"] - prev["cash"] + bought - sold
    row.update(bought_amount=bought, sold_amount=sold, flow_residual=residual,
               external_flow=nav.classify_flow(residual, prev["total_assets"]), flow_source="inferred",
               note=("close-price fallback: " + ",".join(fallbacks)) if fallbacks else None)
    return row


def upsert(conn: sqlite3.Connection, row: Dict[str, Any]) -> None:
    existing = conn.execute("SELECT external_flow, flow_source FROM account_nav_daily WHERE market=? AND date=?",
                            (row["market"], row["date"])).fetchone()
    if existing and existing[1] == "manual":
        row = {**row, "external_flow": existing[0], "flow_source": "manual"}
    conn.execute(nav.UPSERT_SQL, [row[c] for c in nav.COLUMNS])
    conn.commit()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--market", choices=["kr", "us"], required=True)
    parser.add_argument("--date", help="YYYY-MM-DD in the market's time zone (default today)")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--set-flow", type=float, help="record a manual deposit(+)/withdrawal(-) for --date")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    date = args.date or dt.datetime.now(ZoneInfo(MARKET_TZ[args.market])).date().isoformat()
    # The cron runs every weekday; a holiday row would repeat the last close and pad the day count.
    if not args.date and args.set_flow is None and not is_session(args.market, dt.date.fromisoformat(date)):
        logger.info("%s %s is not a trading session; nothing recorded", args.market, date)
        return 0

    conn = sqlite3.connect(args.db)
    nav.ensure_schema(conn)
    if args.set_flow is not None:
        cur = conn.execute("UPDATE account_nav_daily SET external_flow=?, flow_source='manual' WHERE market=? AND date=?",
                           (args.set_flow, args.market, date))
        conn.commit()
        if not cur.rowcount:
            logger.error("no %s row for %s; run the snapshot for that date first", args.market, date)
            return 2
        logger.info("manual flow %s %s = %+.2f", args.market, date, args.set_flow)
        return 0

    trader = make_trader(args.market)
    account = read_account(args.market, trader)
    prev = conn.execute("SELECT * FROM account_nav_daily WHERE market=? AND date<? ORDER BY date DESC LIMIT 1",
                        (args.market, date))
    cols = [d[0] for d in prev.description]
    prev_row = prev.fetchone()
    prev_row = dict(zip(cols, prev_row)) if prev_row else None

    executions = None
    if prev_row is not None:
        start = (dt.date.fromisoformat(date) - dt.timedelta(days=EXEC_LOOKBACK_DAYS)).strftime("%Y%m%d")
        end = date.replace("-", "")
        call = (trader.get_daily_executions_checked(start, end, side="00") if args.market == "kr"
                else trader.get_daily_executions_checked(start, end))
        ok, rows = call
        executions = rows if ok else None

    row = build_row(args.market, date, account, prev_row, executions)
    logger.info("%s %s total %.2f cash %.2f bought %s sold %s residual %s flow %s (%s)%s", args.market, date,
                row["total_assets"], row["cash"], row["bought_amount"], row["sold_amount"], row["flow_residual"],
                row["external_flow"], row["flow_source"], f" note: {row['note']}" if row["note"] else "")
    if not args.dry_run:
        upsert(conn, row)
    return 0 if row["flow_source"] != "unknown" else 1


if __name__ == "__main__":
    sys.exit(main())
