#!/usr/bin/env python3
"""Virtual large-account ledger: how the real trade decisions would have filled in a far larger book.

SIMULATED ONLY. Every number written here is a hypothetical fill computed from completed daily bars.
None is a broker fill or a realised profit, and none may be added to, averaged with or chained to
real results. Read-only: trade rows from SQLite (mode=ro), daily bars from the existing providers.
Nothing here decides, trades, sends or is scheduled; see docs/PRISM_OBSERVABILITY.md
("Virtual capacity ledger").

  python tools/virtual_capacity_ledger.py --market kr --dry-run   # list the target trades only
  python tools/virtual_capacity_ledger.py --market us --since 2026-10-01
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import statistics
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRISM_DISABLE_SIGNAL_PUBLISH", "1")  # the daily-bar providers live next to trading code

from prism_core import add_plan, micro_split_live, runner_hold, time_windows  # noqa: E402
from prism_core.slot_weight import slot_fraction  # noqa: E402

logger = logging.getLogger("virtual_capacity_ledger")

DISCLAIMER = ("SIMULATED: hypothetical fills of real trade decisions at a virtual book size, from daily bars "
              "and an assumed impact model. Not broker fills, not realised profit; never combine with real results.")
SLOTS = 10                        # MAX_SLOTS in the KR/US tracking agents: one slot = virtual book / 10
SLOT_STAMP = "_account_slots"     # prism_core.account_slots.STAMP: slot count a row was sized under (KR_ACCOUNT_SLOTS)
IMPACT_Y = (1.0, 0.5)             # square-root impact coefficient: an assumption, so both are recorded
SIGMA_WINDOW = 20                 # sessions of daily returns behind the volatility in the impact term
SELL_MAX_SESSIONS = 20            # what is still unsold on the 20th session is sold there regardless of the cap
DEFAULT_AUM = {"kr": (1e10, 1e11, 1e12), "us": (1e8, 1e9, 3e9)}   # KRW / USD
HISTORY_PAD_DAYS = 45             # calendar days before the first buy: 21 sessions plus holidays
CALL_INTERVAL_SEC = 0.5           # the KIS per-second quota is shared with the trading loops
TRADES_SQL = {
    "kr": "SELECT id, account_key, ticker, buy_price, buy_date, sell_price, sell_date, profit_rate, scenario "
          "FROM trading_history WHERE sell_date >= ? ORDER BY id",
    "us": "SELECT id, account_key, ticker, buy_price, buy_date, sell_price, sell_date, profit_rate, scenario "
          "FROM us_trading_history WHERE sell_date >= ? ORDER BY id",
}
HOLDINGS_SQL = {
    "kr": "SELECT id, account_key, ticker, buy_price, buy_date, NULL, NULL, NULL, scenario "
          "FROM stock_holdings ORDER BY id",
    "us": "SELECT id, account_key, ticker, buy_price, buy_date, NULL, NULL, NULL, scenario "
          "FROM us_stock_holdings ORDER BY id",
}


class Missing(Exception):
    """A needed input is unknown: the trade is recorded as MISSING, never filled with 0."""


def _r(value, digits=6):
    return None if value is None else round(value, digits)


def _trade(market, source, row):
    """One real trade: its buy legs as (session, slot fraction, price) and its sell session."""
    row_id, _account, ticker, buy_price, buy_date, sell_price, sell_date, profit_rate, scenario = row
    trade = {"source": source, "row_id": row_id, "ticker": str(ticker).strip().upper(),
             "real_buy_date": buy_date, "real_buy_price": buy_price, "real_sell_date": sell_date,
             "real_sell_price": sell_price, "real_ledger_profit_rate_pct": profit_rate,
             "legs": [], "sell_session": None, "missing": None, "slots": SLOTS}
    upper = market.upper()
    try:
        loaded = runner_hold.load_scenario(scenario)
        stamped = loaded.get(SLOT_STAMP) if isinstance(loaded, dict) else None
        if isinstance(stamped, int) and not isinstance(stamped, bool) and stamped > 0:
            trade["slots"] = stamped   # a row bought while KR_ACCOUNT_SLOTS was on: one slot = virtual book / that count
        block = micro_split_live.record(loaded)
        if block:   # micro-split row: every leg keeps its slot fraction, price and time
            # extra_allocation: bought on top of the first leg by a leader first buy (prism_core.leader_first_buy)
            legs = [(add_plan.entry_session_date(upper, leg["at"]).isoformat(),
                     float(leg["allocation"]) + float(leg.get("extra_allocation") or 0),
                     float(leg["price"])) for leg in block["legs"]]
        else:       # legacy row: one buy of a full slot (or the recorded pilot fraction)
            legs = [(runner_hold.entry_session(upper, buy_date).isoformat(), slot_fraction(loaded), float(buy_price))]
        if not legs or any(not (fraction > 0 and price > 0) for _, fraction, price in legs):
            raise ValueError("leg without a positive size and price")
        trade["legs"] = sorted(legs)
        if source == "history":
            if not float(sell_price) > 0:
                raise ValueError("sell price")
            trade["sell_session"] = runner_hold.entry_session(upper, sell_date).isoformat()
    except (KeyError, TypeError, ValueError) as error:
        trade["missing"] = f"unreadable trade row: {type(error).__name__}"
    return trade


def load_trades(market, db_path, since):
    """(trades, accounts seen): trades closed since ``since`` plus every open holding, of one account."""
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            rows = [("history", row) for row in conn.execute(TRADES_SQL[market], (since,))]
            rows += [("holding", row) for row in conn.execute(HOLDINGS_SQL[market])]
    except sqlite3.Error as error:
        logger.warning("trade rows unavailable: %s", error)
        return [], 0
    # Every configured account repeats the same decision: keep the account with the most rows
    # (ties: lowest key). Account keys hold account numbers, so they are never written or logged.
    accounts = Counter(row[1] for _, row in rows)
    keep = min(accounts, key=lambda key: (-accounts[key], str(key))) if accounts else None
    trades = [_trade(market, source, row) for source, row in rows if row[1] == keep]
    return sorted(trades, key=lambda t: (t["legs"][0][0] if t["legs"] else "", t["source"], t["row_id"])), len(accounts)


def fetch_bars(market, ticker, start, end):
    """Daily bars [{date, close, volume}] from the providers the runner-hold rule reads (blocking, read-only).

    KR prices are unadjusted; US prices and volumes are split-adjusted, so a split after the buy breaks that trade.
    """
    if market == "us":
        from prism_core.us_market_data import daily_history
        frame = daily_history(ticker, start, end)
    else:
        from cores import market_data
        frame = market_data.get_market_ohlcv_by_date(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), ticker,
                                                     adjusted=False)
    if frame is None or frame.empty:
        return []
    columns = {str(column).lower(): column for column in frame.columns}
    close = columns.get("close") or columns.get("종가")
    volume = columns.get("volume") or columns.get("거래량")
    if close is None or volume is None:
        return []
    return [{"date": index.date().isoformat(), "close": float(row[close]), "volume": float(row[volume])}
            for index, row in frame.iterrows()]


def day_table(bars):
    """Per-session close, traded value and 20-session volatility; a bar without a close or volume is dropped."""
    rows = []
    for bar in bars:
        try:
            close, volume = float(bar["close"]), float(bar["volume"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(close) and math.isfinite(volume) and close > 0 and volume >= 0:
            rows.append((str(bar["date"])[:10], close, volume))
    rows.sort()
    closes = [close for _, close, _ in rows]
    returns = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]   # returns[i - 1] is session i's
    # Session i uses the 20 returns that ended the session before it, so the day's own move is not in it.
    sigma = [statistics.stdev(returns[i - 1 - SIGMA_WINDOW:i - 1]) if i > SIGMA_WINDOW else None
             for i in range(len(rows))]
    return {"index": {day: i for i, (day, _, _) in enumerate(rows)}, "dates": [day for day, _, _ in rows],
            "close": closes, "value": [close * volume for _, close, volume in rows], "sigma": sigma}


def simulate(trade, table, slot, participation, y, used):
    """One trade at one slot size and one impact coefficient.

    Buys: each leg orders ``slot x fraction`` and fills at most ``participation`` of the session's traded
    value; the rest carries to later sessions at their closes, up to the session before the real sale.
    Sells: from the real sell session, same cap, at most SELL_MAX_SESSIONS sessions.
    Fill price = base x (1 +/- y x sigma20 x sqrt(fill / traded value)); base is the real price on the
    first session and the close afterwards. ``used`` carries the traded value already taken per session,
    so several rows of one ticker share the same cap. Raises Missing before changing ``used``.
    """
    index, dates, close, value, sigma = (table[key] for key in ("index", "dates", "close", "value", "sigma"))

    def at(day):
        if day not in index:
            raise Missing(f"no completed daily bar for {day}")
        if sigma[index[day]] is None:
            raise Missing(f"fewer than {SIGMA_WINDOW + 1} completed daily bars before {day}")
        return index[day]

    starts = [at(day) for day, _, _ in trade["legs"]]
    exit_at = at(trade["sell_session"]) if trade["sell_session"] else None

    planned = spent = shares = 0.0
    fills, sessions, complete = {}, 0, True
    for first, (_, fraction, price) in zip(starts, trade["legs"]):
        remaining = slot * fraction
        planned += remaining
        last = len(dates) if exit_at is None else max(exit_at, first + 1)   # a same-session sale leaves one session
        for i in range(first, last):
            fill = min(remaining, max(participation * value[i] - used.get(("buy", i), 0.0), 0.0))
            if fill <= 0:
                continue
            paid = (price if i == first else close[i]) * (1 + y * sigma[i] * math.sqrt(fill / value[i]))
            shares += fill / paid
            spent += fill
            remaining -= fill
            used[("buy", i)] = used.get(("buy", i), 0.0) + fill
            fills[dates[i]] = fills.get(dates[i], 0.0) + fill
            sessions = max(sessions, i - first + 1)   # the slowest leg, counted from that leg's own session
            if remaining <= 0:
                break
        complete = complete and remaining <= 0
    result = {"planned": planned, "filled": spent, "buy_fills": sorted(fills.items()),
              "buy_sessions": sessions if complete else None, "avg_buy": spent / shares if shares else None,
              "sell_fills": [], "sell_sessions": None, "avg_sell": None, "pnl_pct": None}
    if exit_at is None or shares <= 0:
        return result

    left, proceeds, sessions = shares, 0.0, 0
    for k in range(min(SELL_MAX_SESSIONS, len(dates) - exit_at)):
        i = exit_at + k
        base = float(trade["real_sell_price"]) if k == 0 else close[i]
        room = max(participation * value[i] - used.get(("sell", i), 0.0), 0.0)
        quantity = left if k == SELL_MAX_SESSIONS - 1 else min(left, room / base)
        if quantity <= 0:
            continue
        gross = quantity * base
        share_of_day = min(gross / value[i], 1.0) if value[i] > 0 else 1.0
        proceeds += gross * (1 - y * sigma[i] * math.sqrt(share_of_day))
        used[("sell", i)] = used.get(("sell", i), 0.0) + gross
        result["sell_fills"].append((dates[i], gross))
        left -= quantity
        sessions = k + 1
        if left <= 0:
            break
    if left <= 0:   # otherwise the sale is still running: its price and return stay unknown
        result.update(sell_sessions=sessions, avg_sell=proceeds / shares, pnl_pct=(proceeds / spent - 1) * 100)
    return result


def ask10_value(orderbook_dir, market, trade):
    """Resting ask value over the recorded levels at the last snapshot before the first buy, else None."""
    if not trade["legs"]:
        return None
    path = Path(orderbook_dir) / f"{market}_{trade['legs'][0][0].replace('-', '')}.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    bought_at, best = str(trade["real_buy_date"]).replace(" ", "T")[:19], None   # both clocks are KST
    for text in lines:
        try:
            record = json.loads(text)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "snapshot" or record.get("ticker") != trade["ticker"]:
            continue
        total = sum(price * size for price, size in zip(record.get("ask_prices") or [], record.get("ask_sizes") or [])
                    if price and size)
        if total and (best is None or str(record.get("fetched_at"))[:19] <= bought_at):
            best = total   # the day's first snapshot when none precedes the buy
    return best


def _fills(pairs):
    return [[day, _r(amount, 2)] for day, amount in pairs]


def ledger_line(market, trade, table, aum, args, books, ask10):
    """One JSONL line: one trade at one virtual book size, base and stress participation."""
    slot = aum / trade.get("slots", SLOTS)
    notional = slot * sum(fraction for _, fraction, _ in trade["legs"]) if trade["legs"] else None
    line = {"simulated": True, "market": market, "ticker": trade["ticker"], "source": trade["source"],
            "row_id": trade["row_id"], "status": None, "missing": trade["missing"],
            **{key: trade[key] for key in ("real_buy_date", "real_buy_price", "real_sell_date", "real_sell_price",
                                           "real_ledger_profit_rate_pct")},
            "real_legs": [{"session": day, "slot_fraction": fraction, "price": price}
                          for day, fraction, price in trade["legs"]],
            "real_sell_session": trade["sell_session"],
            "sim_aum": aum, "sim_slot_value": slot, "sim_order_value": _r(notional, 2),
            "sim_order_to_median_value20": None,
            "sim_order_to_ask10_value": _r(notional / ask10, 4) if notional and ask10 else None,
            "base": None, "stress": None}
    try:
        if trade["missing"]:
            raise Missing(trade["missing"])
        if table is None or not table["dates"]:
            raise Missing("no completed daily bars")
        blocks = {}
        for name, participation in (("base", args.participation), ("stress", args.stress_participation)):
            runs = {y: simulate(trade, table, slot, participation, y,
                                books.setdefault((trade["ticker"], aum, name, y), {})) for y in IMPACT_Y}
            buy = runs[IMPACT_Y[0]]   # the money bought per session does not depend on the impact coefficient
            if not trade["sell_session"]:
                status = "HOLDING"
            elif buy["filled"] <= 0:
                status = "NO_FILL"
            else:
                status = "DONE" if all(run["pnl_pct"] is not None for run in runs.values()) else "SELL_IN_PROGRESS"
            blocks[name] = {
                "participation": participation, "status": status, "filled_value": _r(buy["filled"], 2),
                "fill_ratio": _r(buy["filled"] / buy["planned"], 6), "buy_fills": _fills(buy["buy_fills"]),
                "buy_sessions": buy["buy_sessions"],
                "impact": {str(y): {"avg_buy_price": _r(run["avg_buy"]), "avg_sell_price": _r(run["avg_sell"]),
                                    "sell_fills": _fills(run["sell_fills"]), "sell_sessions": run["sell_sessions"],
                                    "pnl_pct": _r(run["pnl_pct"], 4)} for y, run in runs.items()}}
        first = table["index"][trade["legs"][0][0]]
        median = statistics.median(table["value"][first - SIGMA_WINDOW:first])
        line.update(blocks, status=blocks["base"]["status"],
                    sim_order_to_median_value20=_r(notional / median, 6) if median > 0 else None)
    except Missing as gap:
        line.update(status="MISSING_BARS" if not trade["missing"] else "MISSING_TRADE", missing=str(gap))
    return line


def _stats(returns):
    """Win rate and count, average win, average loss, payoff ratio: never one blended average."""
    wins, losses = [r for r in returns if r > 0], [r for r in returns if r <= 0]
    avg_win = statistics.fmean(wins) if wins else None
    avg_loss = statistics.fmean(losses) if losses else None
    return {"trades": len(returns), "win_rate_pct": _r(len(wins) / len(returns) * 100, 2) if returns else None,
            "avg_win_pct": _r(avg_win, 4), "avg_loss_pct": _r(avg_loss, 4),
            "payoff_ratio": _r(avg_win / abs(avg_loss), 4) if wins and avg_loss else None}


def summarize(lines):
    """Per virtual book size and participation: fills, slow sales, and simulated next to real-ledger results."""
    tiers = []
    for aum in sorted({line["sim_aum"] for line in lines}):
        rows = [line for line in lines if line["sim_aum"] == aum]
        for name in ("base", "stress"):
            closed = [line for line in rows if line[name] and line[name]["status"] != "HOLDING"]
            done = [line for line in closed if line[name]["status"] == "DONE"]
            planned = sum(line["sim_order_value"] for line in closed)
            simulated = {}
            for y in map(str, IMPACT_Y):
                runs = [line[name]["impact"][y] for line in done]
                simulated[y] = {**_stats([run["pnl_pct"] for run in runs]),
                                "sell_2plus_sessions_pct": _r(sum(run["sell_sessions"] >= 2 for run in runs)
                                                              / len(runs) * 100, 2) if runs else None}
            tiers.append({
                "sim_aum": aum, "scenario": name,
                "participation": next((line[name]["participation"] for line in rows if line[name]), None),
                "status_counts": dict(sorted(Counter((line[name] or line)["status"] for line in rows).items())),
                "closed_trades": len(closed),
                "fill_ratio": _r(sum(line[name]["filled_value"] for line in closed) / planned, 6) if planned else None,
                # Same DONE trades on both sides, so the two are comparable; they are never added together.
                "real_ledger": _stats([line["real_ledger_profit_rate_pct"] for line in done]),
                "simulated_by_impact_y": simulated})
    return tiers


def _show(stats):
    def pct(value):
        return "n/a" if value is None else f"{value:+.2f}%"
    ratio = "n/a" if stats["payoff_ratio"] is None else f"{stats['payoff_ratio']:.2f}"
    win = "n/a" if stats["win_rate_pct"] is None else f"{stats['win_rate_pct']:.0f}%"
    return f"win {win} of {stats['trades']} / avg win {pct(stats['avg_win_pct'])} / " \
           f"avg loss {pct(stats['avg_loss_pct'])} / payoff {ratio}"


def run(args, *, now=None, fetch=fetch_bars, pause=time.sleep):
    market = args.market
    now = now or time_windows.now_kst()
    today = now.astimezone(time_windows.KST).date()
    since = args.since or (today - timedelta(days=60)).isoformat()
    trades, accounts = load_trades(market, args.db, since)
    if args.dry_run:
        for trade in trades:
            print("\t".join([trade["ticker"], trade["source"], trade["legs"][0][0] if trade["legs"] else "MISSING",
                             trade["sell_session"] or "HOLDING", f"legs={len(trade['legs'])}"]))
        print(json.dumps({"type": "dry_run", "simulated": True, "market": market, "since": since,
                          "targets": len(trades), "accounts_seen": accounts}))
        return 0

    tables = {}
    for ticker in sorted({trade["ticker"] for trade in trades if trade["legs"]}):
        first = min(trade["legs"][0][0] for trade in trades if trade["ticker"] == ticker and trade["legs"])
        try:
            bars = fetch(market, ticker, date.fromisoformat(first) - timedelta(days=HISTORY_PAD_DAYS), today)
            tables[ticker] = day_table(runner_hold.completed_bars(bars, market=market.upper(), now=now))
        except Exception as error:  # noqa: BLE001 - one ticker never stops the rest; its trades stay MISSING_BARS
            logger.warning("%s daily bars unavailable: %s", ticker, type(error).__name__)
        pause(CALL_INTERVAL_SEC)

    books, lines = {}, []
    for trade in trades:
        ask10 = ask10_value(args.orderbook_dir, market, trade)
        lines += [ledger_line(market, trade, tables.get(trade["ticker"]), aum, args, books, ask10)
                  for aum in args.aum or DEFAULT_AUM[market]]
    summary = {"simulated": True, "disclaimer": DISCLAIMER, "market": market, "run_date": today.isoformat(),
               "since": since, "accounts_seen": accounts, "trades": len(trades), "slots": SLOTS,
               "sell_max_sessions": SELL_MAX_SESSIONS, "tiers": summarize(lines)}

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = today.strftime("%Y%m%d")   # one file per run date: a rerun on the same day overwrites it
    (out / f"ledger_{market}_{stamp}.jsonl").write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    (out / f"summary_{market}_{stamp}.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[SIMULATED] {DISCLAIMER}")
    print(f"[SIMULATED] {market} trades={len(trades)} since={since} accounts_seen={accounts}")
    for tier in summary["tiers"]:
        fill = "n/a" if tier["fill_ratio"] is None else f"{tier['fill_ratio']:.1%}"
        head = f"[SIMULATED] {market} book={tier['sim_aum']:,.0f} {tier['scenario']} " \
               f"participation={tier['participation']} closed={tier['closed_trades']} filled/planned={fill}"
        print(f"{head} | real ledger, same trades (not simulated): {_show(tier['real_ledger'])}")
        for y, stats in tier["simulated_by_impact_y"].items():
            slow = "n/a" if stats["sell_2plus_sessions_pct"] is None else f"{stats['sell_2plus_sessions_pct']:.0f}%"
            print(f"{head} | simulated Y={y}: {_show(stats)} / sales over 2+ sessions {slow}")
    return 0


def _fraction(text):
    value = float(text)
    if not 0 < value <= 1:
        raise argparse.ArgumentTypeError("must be within (0, 1]")
    return value


def _amounts(text):
    values = tuple(float(part) for part in text.split(","))
    if not values or any(not (math.isfinite(value) and value > 0) for value in values):
        raise argparse.ArgumentTypeError("comma-separated positive amounts")
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--market", choices=("kr", "us"), required=True)
    parser.add_argument("--since", type=lambda text: date.fromisoformat(text).isoformat(),
                        help="YYYY-MM-DD: trades sold on or after it (default: 60 days ago); open holdings always")
    parser.add_argument("--out-dir", default=str(ROOT / "logs" / "virtual_capacity"))
    parser.add_argument("--participation", type=_fraction, default=0.10, help="share of a session's traded value")
    parser.add_argument("--stress-participation", type=_fraction, default=0.05)
    parser.add_argument("--aum", type=_amounts, help="virtual book sizes, e.g. 1e10,1e11,1e12 (KRW or USD)")
    parser.add_argument("--dry-run", action="store_true", help="list the target trades; no bar fetch, no file")
    parser.add_argument("--orderbook-dir", default=str(ROOT / "logs" / "orderbook"))
    parser.add_argument("--db", default=os.getenv("STOCK_TRACKING_DB") or str(ROOT / "stock_tracking_db.sqlite"))
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
