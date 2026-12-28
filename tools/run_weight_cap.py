#!/usr/bin/env python3
"""One weight cap pass for a session (US): judge every account's strategy ledger and sell what is over the cap.

Prints one JSON line (tickers, weights and statuses only). Called by tools/run_b3_ae_shadow.py in the close
window when WEIGHT_CAP_MARKETS names the market. ``--dry-run`` judges and prints without recording, ordering
or sending anything, with the switch on or off.
"""
import argparse
import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WHY = "한 종목 비중이 전략 원장의 35%를 넘어 넘은 만큼만 매도했습니다. 나머지는 계속 보유합니다."
_OPEN_SQL = {"US": "SELECT id, ticker, scenario, buy_price, buy_date FROM us_stock_holdings WHERE account_key=?"}
_CLOSED_SQL = {"US": "SELECT ticker, scenario, buy_price, buy_date, sell_price FROM us_trading_history "
                     "WHERE account_key=? AND sell_date>=?"}


def fresh_price(symbol):
    """Regular-session USD price printed within the last 120 s (the add worker's freshness rule), else ValueError."""
    from prism_core.oneil_runtime_inputs import fetch_quote

    response = fetch_quote(symbol)
    stamp, price = response.get("regularMarketTime"), response.get("regularMarketPrice")
    if response.get("symbol") != symbol or response.get("currency") != "USD":
        raise ValueError("QUOTE_UNAVAILABLE")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not isinstance(price, (int, float)):
        raise ValueError("QUOTE_UNAVAILABLE")
    if price <= 0 or not 0 <= datetime.now(timezone.utc).timestamp() - stamp <= 120:
        raise ValueError("QUOTE_STALE_OR_FUTURE")
    return float(price)


def start_price(symbol, start):
    """Last daily close before the season start, else ValueError."""
    from tools.collect_trend_replay_data import fetch

    first = date.fromisoformat(start)
    # the fetcher only takes timezone-aware stamps
    response = fetch(dict(market="US", ticker=symbol, interval="1d",
                          start=f"{(first - timedelta(days=10)).isoformat()}T00:00:00Z",
                          end=f"{first.isoformat()}T00:00:00Z"))
    closes = [row["close"] for row in response.get("raw_rows") or []
              if row.get("close") and str(row["provider_timestamp"])[:10] < start]
    if response.get("status") != "received" or not closes:
        raise ValueError("SEASON_START_PRICE_UNAVAILABLE")
    return float(closes[-1])


async def cap_pass(agent, market, session, *, price=fresh_price, season_price=start_price, dry_run=False,
                   now=None, chat_id=None):
    """Judge and sell for every account; {"status": "DONE"|"WAIT", "sales": [...], "orders": n, "accounts": [...]}."""
    from prism_core import partial_sale, weight_cap

    start = weight_cap.season_start(session)
    now = now or datetime.now(timezone.utc).isoformat()
    out = {"status": "DONE", "session": session, "dry_run": dry_run, "sales": [], "orders": 0, "accounts": []}
    prices, starts = {}, {}
    for index, account in enumerate(agent.account_configs):
        cursor = agent.conn.cursor()
        open_rows = [dict(id=r[0], ticker=r[1], scenario=json.loads(r[2] or "{}"), buy_price=r[3], buy_date=r[4])
                     for r in cursor.execute(_OPEN_SQL[market], (account["account_key"],)).fetchall()]
        closed_rows = [dict(ticker=r[0], scenario=json.loads(r[1] or "{}"), buy_price=r[2], buy_date=r[3],
                            sell_price=r[4])
                       for r in cursor.execute(_CLOSED_SQL[market], (account["account_key"], start)).fetchall()]
        if not open_rows:
            continue
        try:
            for row in open_rows:
                if row["ticker"] not in prices:
                    prices[row["ticker"]] = price(row["ticker"])
            for row in open_rows + closed_rows:  # a row carried into the season counts from its start price
                if str(row["buy_date"])[:10] < start and row["ticker"] not in starts:
                    starts[row["ticker"]] = season_price(row["ticker"], start)
        except ValueError as error:  # an input is not ready: the worker retries the whole pass on its next tick
            return dict(out, status="WAIT", reason=str(error))
        unit = account.get("buy_amount_usd")
        known = weight_cap.ledger(open_rows, closed_rows, prices, starts, start=start, unit=unit)
        if known is None:  # unknown never trims
            out["accounts"].append({"account": index, "status": "LEDGER_UNKNOWN"})
            continue
        total, values = known
        heaviest = max((sum(values[r["id"]] for r in open_rows if r["ticker"] == t) for t in prices
                        if any(r["ticker"] == t for r in open_rows)), default=0)
        out["accounts"].append({"account": index, "status": "JUDGED", "ledger_slots": round(float(total), 3),
                                "top_weight": round(float(heaviest / total), 4)})
        for sale in weight_cap.decide(open_rows, closed_rows, prices, starts, start=start, unit=unit):
            line = {"account": index, "ticker": sale["ticker"], "weight": round(sale["weight"], 4),
                    "fraction": round(float(sale["fraction"]), 4)}
            if dry_run:
                out["sales"].append(dict(line, status="DRY_RUN"))
                continue
            result = await partial_sale.execute(
                agent, market=market, row_id=sale["row_id"], fraction=str(sale["fraction"]), price=sale["price"],
                session=session, now=now, reason=weight_cap.REASON, why=WHY, chat_id=chat_id)
            order = result.get("order") or {}
            out["sales"].append(dict(line, status=result["status"], order_success=bool(order.get("success")),
                                     order_status=order.get("reason_code") or order.get("intent_status")
                                     or order.get("status")))
            out["orders"] += int(bool(order.get("success")))
    return out


async def run(market, session, dry_run):
    from us_stock_tracking_agent import USStockTrackingAgent as Agent

    agent = Agent(db_path=os.getenv("STOCK_TRACKING_DB") or str(ROOT / "stock_tracking_db.sqlite"))
    await agent.initialize(skip_llm_agent=True)
    try:
        from telegram_config import TelegramConfig
        languages = [x.strip() for x in os.getenv("LOOP_BROADCAST_LANGUAGES", "en,ja,zh,es").split(",") if x.strip()]
        agent.telegram_config = TelegramConfig(use_telegram=True, broadcast_languages=languages)
    except Exception as error:  # noqa: BLE001 - broadcast config is optional
        print(f"broadcast config unavailable: {error}", file=sys.stderr)
    try:
        return await cap_pass(agent, market, session, dry_run=dry_run,
                              chat_id=None if dry_run else os.getenv("TELEGRAM_CHANNEL_ID"))
    finally:
        if getattr(agent, "conn", None):
            agent.conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=["kr", "us"], required=True)
    parser.add_argument("--session", help="session date, YYYY-MM-DD; without it, read from stdin as {\"session\": ...}")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    market = args.market.upper()
    if market != "US":  # judged for the US only; KR has no price source wired here
        print(json.dumps({"status": "MARKET_NOT_SUPPORTED"}))
        return 0
    from run_micro_split_add import _bootstrap_path
    _bootstrap_path(market)
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from prism_core import weight_cap
    if not args.dry_run and not weight_cap.enabled(market):
        print(json.dumps({"status": "OFF"}))
        return 0
    session = date.fromisoformat(args.session or json.loads(sys.stdin.read())["session"]).isoformat()
    result = asyncio.run(run(market, session, args.dry_run))
    print(json.dumps(result, default=str, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
