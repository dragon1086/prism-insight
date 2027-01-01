"""Order path of the safe-asset sleeve (docs/SAFE_SLEEVE_LIVE_ko.md).

``rebalance`` runs once a day per account and moves cash back into the band of prism_core/safe_sleeve.py.
``cover_shortage`` runs just before a stock buy: when cash is short it sells parked funds first, and
whatever happens inside it the stock order goes ahead.

The sleeve's own ledger decides what may be sold: units of the same funds the user bought are never
touched. An unknown broker answer never becomes a number; it means no order.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import math
import sqlite3
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from prism_core import safe_sleeve, time_windows
from prism_core.add_plan import is_session

logger = logging.getLogger(__name__)
LEDGER = Path(__file__).resolve().parents[1] / "runtime" / "safe_sleeve_live.sqlite"
TZ = {"KR": ZoneInfo("Asia/Seoul"), "US": ZoneInfo("America/New_York")}
SLIP = 0.001            # limit distance from the last price; bill funds quote a tick or two wide
BUY_FEE = 0.0025        # stock-buy cost kept on top of a US budget
HOOK_SECONDS = 8.0      # longest a stock buy waits for the sleeve
HOOK_CALLS = {"KR": 6, "US": 10}   # broker calls one cover needs, the first cash question included
FINAL = ("DONE", "REJECTED")
SCHEMA = """
CREATE TABLE IF NOT EXISTS sleeve_orders (
    id INTEGER PRIMARY KEY, market TEXT NOT NULL, account TEXT NOT NULL, day TEXT NOT NULL,
    side TEXT NOT NULL, code TEXT NOT NULL, qty INTEGER NOT NULL, price REAL, order_no TEXT,
    filled INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sleeve_runs (
    market TEXT NOT NULL, account TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY (market, account, day));
CREATE TABLE IF NOT EXISTS sleeve_short (   -- units the last daily pass found missing at the broker
    market TEXT NOT NULL, account TEXT NOT NULL, code TEXT NOT NULL, day TEXT NOT NULL, qty INTEGER NOT NULL);
"""


@contextlib.contextmanager
def ledger():
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(LEDGER, timeout=5, isolation_level=None)   # autocommit: a row is on disk before its order
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def _lock(market: str, deadline: float):
    """One sleeve actor per market. Yields False when it stays busy until ``deadline`` (time.monotonic)."""
    import fcntl   # POSIX only; this module is imported wherever orders are

    with open(LEDGER.with_name(f"safe_sleeve_{market.lower()}.lock"), "a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.2)
        yield True   # closing the file releases the lock


def account_ref(trader) -> str:
    return f"{trader.mode}:{trader.account_name}"


def tradable(market: str, now: Optional[dt.datetime] = None) -> bool:
    """Regular session; in Korea without the first 5 and last 15 minutes, when ETF market makers may not quote."""
    now = now or time_windows.now_kst()
    if market == "US":
        return time_windows.us_regular_session(now)
    local = now.astimezone(TZ["KR"])
    start, end = (dt.datetime.combine(local.date(), t, TZ["KR"]) for t in time_windows.regular_session(local.date()))
    return is_session("KR", local.date()) and start + dt.timedelta(minutes=5) <= local < end - dt.timedelta(minutes=15)


def held(conn, market: str, account: str) -> Dict[str, int]:
    """Units the sleeve itself owns: filled buys less sells, a sell still open counted as fully sold."""
    out: Dict[str, int] = {}
    for row in conn.execute("SELECT * FROM sleeve_orders WHERE market=? AND account=?", (market, account)):
        if row["side"] == "buy":
            change = row["filled"]
        else:
            change = -(row["filled"] if row["status"] in FINAL else row["qty"])
        out[row["code"]] = out.get(row["code"], 0) + change
    return {code: qty for code, qty in out.items() if qty > 0}


def _open_orders(conn, market: str, account: str, side: str = "%") -> List[sqlite3.Row]:
    return conn.execute("SELECT * FROM sleeve_orders WHERE market=? AND account=? AND side LIKE ? "
                        "AND status NOT IN ('DONE','REJECTED') ORDER BY id", (market, account, side)).fetchall()


def accounts(market: str) -> List[str]:
    """Accounts the ledger still owns units or has open orders for."""
    if not LEDGER.exists():
        return []
    with ledger() as conn:
        names = [r[0] for r in conn.execute("SELECT DISTINCT account FROM sleeve_orders WHERE market=?", (market,))]
        return [name for name in names if held(conn, market, name) or _open_orders(conn, market, name)]


def _emit(event: str, market: str, severity: str = "INFO", **attributes) -> None:
    """Shares, units and reasons only: no account name, no money."""
    try:
        from observability.events import emit_event

        emit_event(event, service="prism-sleeve", market=market, ticker=attributes.pop("ticker", None),
                   severity=severity, attributes=attributes)
    except Exception as exc:  # observability must never fail an order
        logger.warning("sleeve event not emitted: %s", type(exc).__name__)


# ── broker answers ───────────────────────────────────────────────────────────

def _price(trader, market: str, code: str) -> Optional[float]:
    # strict: without it the US quote falls back to yesterday's close
    quote = trader.get_current_price(code, strict=True) if market == "US" else trader.get_current_price(code)
    price = float((quote or {}).get("current_price") or 0)
    return price if price > 0 else None


def _limit(market: str, side: str, price: float) -> float:
    from prism_inverse.domain.ticks import etf_tick

    tick = etf_tick(market, price)
    steps = max(1, math.floor(price * SLIP / tick))
    limit = price + tick * steps * (1 if side == "buy" else -1)
    # A Korean last price can lie between ticks (midpoint trades); an order there is refused.
    return int(limit // tick * tick) if market == "KR" else round(limit, 2)


def _portfolio(trader, market: str) -> Optional[List[dict]]:
    """Every holding, or None when any part of the answer is missing."""
    if market == "KR":
        ok, rows = trader._get_portfolio_checked()
        return rows if ok else None
    try:
        return trader.get_portfolio(strict="all")
    except RuntimeError as exc:
        logger.warning("portfolio unavailable: %s", type(exc).__name__)
        return None


def _account(trader, market: str, rows: List[dict]):
    """(total, cash), or None when the summary is missing or does not match the listed holdings."""
    summary = trader.get_account_summary() or {}
    if market == "KR":
        total, cash = summary.get("total_eval_amount") or 0.0, summary.get("total_cash") or 0.0
    else:
        if not summary.get("exchange_rate"):   # no USD row in the answer: cash would read as zero
            return None
        total = summary.get("total_asset_usd") or 0.0
        cash = (summary.get("usd_cash") or 0.0) + (summary.get("net_unsettled_usd") or 0.0)
    listed = sum(row.get("eval_amount") or 0 for row in rows)
    if total <= 0 or abs(listed - (total - cash)) > 0.02 * total:
        return None
    return total, cash


# ── orders ───────────────────────────────────────────────────────────────────

def _place(conn, trader, market: str, side: str, code: str, qty: int, price: float, reason: str) -> str:
    """Write the order down, send it, store the answer. Returns the ledger status.

    Only an order that never left is REJECTED here. A refusal, a 5xx or a blank answer is UNKNOWN until the
    broker's execution list explains it (``refresh``).
    """
    limit = _limit(market, side, price)
    day = dt.datetime.now(TZ[market]).date().isoformat()
    row = conn.execute(
        "INSERT INTO sleeve_orders (market, account, day, side, code, qty, price, status, reason, created_at) "
        "VALUES (?,?,?,?,?,?,?,'SENDING',?,?)",
        (market, account_ref(trader), day, side, code, qty, limit, reason, time.time())).lastrowid
    try:
        if side == "buy":
            result = trader.buy_limit_price(code, limit, (qty + 0.5) * limit)   # half a unit spare against rounding down
        elif market == "KR":
            result = trader.sell_all_market_price(code, quantity=qty)
        else:
            result = trader.sell_all_market_price(code, limit_price=limit, quantity=qty)
    except Exception as exc:  # noqa: BLE001 - the order may have left
        logger.warning("sleeve order raised %s", type(exc).__name__)
        result = {}
    order_no = str(result.get("order_no") or "").strip()
    if result.get("success") and order_no:
        status = "SUBMITTED"
    else:   # both traders answer quantity 0 when they stop before sending
        status = "REJECTED" if result.get("quantity") == 0 else "UNKNOWN"
    qty = int(result.get("quantity") or qty)   # a sell is clamped to what the broker still holds
    conn.execute("UPDATE sleeve_orders SET status=?, order_no=?, qty=? WHERE id=?", (status, order_no or None, qty, row))
    _emit("sleeve.order", market, "INFO" if status == "SUBMITTED" else "WARNING",
          ticker=code, side=side, quantity=qty, status=status, reason=reason)
    return status


def refresh(conn, trader, market: str) -> bool:
    """Bring open orders up to date from the broker's execution list. False: at least one is still unexplained."""
    from observability.fill_reconciliation import normalize_rows

    account, today = account_ref(trader), dt.datetime.now(TZ[market]).date().isoformat()
    pending = _open_orders(conn, market, account)
    resolved = True
    for day in sorted({row["day"] for row in pending}):
        start = day.replace("-", "")
        if market == "KR":
            ok, raw = trader.get_daily_executions_checked(start, start, side="00")
        else:   # the next day stays in range: a row may carry the Korean calendar date (tools/reconcile_fills.py)
            end = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).strftime("%Y%m%d")
            ok, raw = trader.get_daily_executions_checked(start, end)
        (buys_ok, rows), (sells_ok, _) = normalize_rows(market, raw, "02"), normalize_rows(market, raw, "01")
        ok = ok and buys_ok and sells_ok
        known = {str(r[0]).lstrip("0") for r in conn.execute(
            "SELECT order_no FROM sleeve_orders WHERE market=? AND account=? AND day=? AND order_no IS NOT NULL",
            (market, account, day))}
        for order in (row for row in pending if row["day"] == day):
            same = [r for r in rows if r["symbol"] == order["code"]
                    and r["side"] == ("02" if order["side"] == "buy" else "01")]
            number = (order["order_no"] or "").lstrip("0")
            if number:
                match = [r for r in same if r["order_no"].lstrip("0") == number]
            else:
                # shortcut: a hand-placed order of the same fund, side and size that day would match too;
                # only possible after an unanswered order. Compare order times if it ever happens.
                match = [r for r in same if r["ordered_qty"] == order["qty"] and not r["orig_order_no"].strip("0")
                         and r["order_no"].lstrip("0") not in known]
            if ok and not match and not number and day < today:   # the session is over and it is not there
                conn.execute("UPDATE sleeve_orders SET status='REJECTED' WHERE id=?", (order["id"],))
                continue
            if not ok or len(match) != 1 or match[0]["filled_qty"] is None:
                resolved = False
                continue
            filled, found = match[0]["filled_qty"], match[0]["order_no"]
            known.add(found.lstrip("0"))
            final = filled >= order["qty"] or day < today   # day orders lapse with the session
            conn.execute("UPDATE sleeve_orders SET order_no=?, filled=?, status=? WHERE id=?",
                         (found, filled, "DONE" if final else "SUBMITTED", order["id"]))
            if final and not conn.in_transaction:   # only a dry run's copy leaves its writes uncommitted
                _emit("sleeve.fill", market, ticker=order["code"], side=order["side"], quantity=order["qty"], filled=filled)
    return resolved


def _cancel_open_buys(conn, trader, market: str) -> None:
    """An unfilled buy would hold cash stocks may need."""
    for order in _open_orders(conn, market, account_ref(trader), "buy"):
        if not order["order_no"]:
            continue
        if market == "KR":
            _, rows = trader.get_revisable_orders_checked(order["code"])
            row = next((r for r in rows if str(r["order_no"]).lstrip("0") == order["order_no"].lstrip("0")), None)
            result = trader.cancel_order(order["code"], row["order_no"],
                                         krx_fwdg_ord_orgno=row["krx_fwdg_ord_orgno"]) if row else {}
        else:
            result = trader.cancel_order(order["code"], order["order_no"], order["qty"] - order["filled"])
        _emit("sleeve.cancel", market, "INFO" if result.get("success") else "WARNING",
              ticker=order["code"], success=bool(result.get("success")))


def _sizes(trader, market: str, side: str, amount: float, pool, limits: Dict[str, int], known_prices: Dict[str, float]):
    """[(code, qty, price)] for ``amount`` over the pool, most traded first, whole units, volume cap kept."""
    orders = []
    for code, value, _ in pool:
        if side == "sell" and not limits.get(code):
            continue
        price = known_prices.get(code) or _price(trader, market, code)
        if not price:
            continue
        cap = safe_sleeve.PARTICIPATION * value / price
        if side == "buy":
            qty = math.floor(min(amount / _limit(market, side, price), cap))
        else:
            qty = min(math.ceil(amount / price), limits[code], math.floor(cap))
        if qty > 0:
            orders.append((code, qty, price))
            amount -= qty * price
        if amount <= 0:
            break
    return orders


def rebalance(trader, market: str, *, live: bool, products, dry_run: bool = False, sleep=time.sleep) -> dict:
    """One daily pass for one account: {'reason', 'resolved', 'short', 'orders'}; ``dry_run`` leaves the ledger as it was.

    ``short``: the broker shows fewer units than the ledger, so nothing is bought.
    ``live`` False (switch off or account out of scope): never buys, sells what the ledger still holds.
    """
    with ledger() as conn:
        with _lock(market, time.monotonic() + 30) as locked:
            if not locked:
                return {"reason": "BUSY", "resolved": True, "short": False, "orders": 0}
            if dry_run:   # decide on a copy: the ledger is neither changed nor locked
                copy = sqlite3.connect(":memory:")
                copy.row_factory = sqlite3.Row
                conn.backup(copy)
                conn = copy
            resolved = refresh(conn, trader, market)
            reason, side, orders, shares, short = _decide(conn, trader, market, live, products, resolved)
            if orders and not dry_run:
                day = dt.datetime.now(TZ[market]).date().isoformat()
                if conn.execute("INSERT OR IGNORE INTO sleeve_runs VALUES (?,?,?)",
                                (market, account_ref(trader), day)).rowcount != 1:
                    reason, orders = "ALREADY_RAN", []
                for code, qty, price in orders:
                    _place(conn, trader, market, side, code, qty, price, "BAND" if live else "WIND_DOWN")
        # Outside the lock: a stock buy may need the sleeve while these orders settle.
        settle = 6 if orders and not dry_run else 0
        for _ in range(settle):
            sleep(10)
            resolved = refresh(conn, trader, market)
            if not _open_orders(conn, market, account_ref(trader)):
                break
        if settle and _open_orders(conn, market, account_ref(trader), "buy"):
            _cancel_open_buys(conn, trader, market)
            sleep(2)
            resolved = refresh(conn, trader, market)
        _emit("sleeve.rebalance", market, "INFO" if resolved and not short else "WARNING", reason=reason, live=live,
              dry_run=dry_run, side=side, orders=len(orders), resolved=resolved, short=short, **shares)
        return {"reason": reason, "resolved": resolved, "short": short, "orders": len(orders)}


def _parked_rows(market: str, rows: List[dict]) -> Dict[str, dict]:
    return {str(r.get("ticker") or r.get("stock_code")).upper(): r for r in safe_sleeve.split_rows(market, rows)[1]}


def _shrink_to_broker(conn, market: str, account: str, owned: Dict[str, int], broker: Dict[str, dict]) -> bool:
    """True when the broker shows fewer units than the ledger; ``owned`` is edited down to what it shows.

    Units sold by hand must leave the ledger, or it would later sell units the owner buys. But one "ok" answer can
    lack a row, so the ledger is cut only by what was also missing in the previous pass, on an earlier session.
    """
    today = dt.datetime.now(TZ[market]).date().isoformat()
    before = {row["code"]: row["qty"] for row in conn.execute(
        "SELECT * FROM sleeve_short WHERE market=? AND account=? AND day<?", (market, account, today))}
    conn.execute("DELETE FROM sleeve_short WHERE market=? AND account=?", (market, account))
    short = False
    for code, qty in list(owned.items()):
        shown = int(broker.get(code, {}).get("quantity") or 0)
        gone = qty - shown
        if gone <= 0:
            continue
        short = True
        owned.pop(code)
        if shown:
            owned[code] = shown
        cut = min(gone, before.get(code, 0))
        conn.execute("INSERT INTO sleeve_short VALUES (?,?,?,?,?)", (market, account, code, today, gone - cut))
        if cut:
            conn.execute("INSERT INTO sleeve_orders (market, account, day, side, code, qty, filled, status, reason, "
                         "created_at) VALUES (?,?,?,'sell',?,?,?,'DONE','BROKER_HAS_LESS',?)",
                         (market, account, today, code, cut, cut, time.time()))
            if not conn.in_transaction:   # not in a dry run
                _emit("sleeve.adjust", market, "WARNING", ticker=code, quantity=cut)
    return short


def _decide(conn, trader, market: str, live: bool, products, resolved: bool):
    """(reason, side, [(code, qty, price)], shares for the event, broker shows fewer units than the ledger)."""
    owned = held(conn, market, account_ref(trader))
    if not live and not owned:
        return "NOTHING_PARKED", None, [], {}, False
    rows = _portfolio(trader, market)
    if rows is None:
        return "PORTFOLIO_UNAVAILABLE", None, [], {}, False
    broker = _parked_rows(market, rows)
    short = _shrink_to_broker(conn, market, account_ref(trader), owned, broker)
    prices = {code: row["current_price"] for code, row in broker.items() if row.get("current_price")}
    if not live:
        if not owned:
            return "BROKER_HAS_LESS", None, [], {}, short
        liquid = [p for p in products if p[1]]
        return ("WIND_DOWN" if liquid else "MISSING_LIQUIDITY"), "sell", _sizes(
            trader, market, "sell", 1e15, liquid, owned, prices), {}, short
    if len(prices) < len(broker):
        return "MISSING_PRICE", None, [], {}, short
    account = _account(trader, market, rows)
    if account is None:
        return "ACCOUNT_UNREADABLE", None, [], {}, short
    total, cash = account
    parked = sum(qty * prices[code] for code, qty in owned.items())
    # The ceiling counts every unit of these funds in the account, so a lost ledger or order cannot exceed it.
    ceiling = safe_sleeve.max_share(market) * total
    everything = sum(int(row["quantity"]) * prices[code] for code, row in broker.items())
    plan = safe_sleeve.plan(total, cash, parked, products, min_yield=safe_sleeve.MIN_YIELD[market],
                            room=ceiling - everything)
    shares = {"cash_share": cash / total, "parked_share": parked / total, "target_share": plan["target"] / total}
    if not plan["trade"]:
        return plan["reason"] if ceiling else "NO_CEILING", None, [], shares, short
    first = plan["pool"][0][0]
    quote = prices.get(first) or _price(trader, market, first)
    orderable = trader.get_orderable_checked(first, quote) if quote else None
    if orderable is None or not math.isfinite(orderable["amount"]):
        return "ORDERABLE_UNKNOWN", None, [], shares, short
    room = orderable["amount"] - safe_sleeve.BUFFER * total
    amount = plan["target"] - parked
    if amount < 0:
        if room >= 0:   # the summary says cash is short, the broker says it is not: trust neither
            return "CASH_MISMATCH", None, [], shares, short
        orders = _sizes(trader, market, "sell", -amount, plan["pool"], owned, prices)
        return plan["reason"], "sell", orders, shares, short
    if short:
        return "BROKER_HAS_LESS", None, [], shares, short
    if not resolved:
        return "UNRESOLVED_ORDER", None, [], shares, short
    amount = min(amount, room)
    if amount < safe_sleeve.MIN_TRADE * total:
        return "ORDERABLE_SHORT", None, [], shares, short
    orders = _sizes(trader, market, "buy", amount, plan["pool"], {}, prices)
    return (plan["reason"] if orders else "BELOW_ONE_UNIT"), "buy", orders, shares, short


# ── before a stock buy ───────────────────────────────────────────────────────

async def cover_shortage(trader, order: dict) -> None:
    """Sell parked funds when the account cannot pay for this stock buy. Never raises, never blocks the buy."""
    try:
        market = "KR" if "stock_code" in order else "US" if "ticker" in order else None
        if market is None or getattr(trader, "account_name", None) not in safe_sleeve.live_accounts(market):
            return   # switched off: only the daily job sells
        if not LEDGER.exists():
            return
        deadline = time.monotonic() + HOOK_SECONDS
        await asyncio.wait_for(asyncio.to_thread(_cover, trader, market, dict(order), deadline), HOOK_SECONDS)
    except Exception as exc:  # noqa: BLE001 - the stock order goes ahead as if there were no sleeve
        logger.warning("[SLEEVE] cash cover skipped: %s", type(exc).__name__)


def _shortage(trader, market: str, order: dict) -> Optional[float]:
    """Cash missing for the stock order; None when the broker's answer or the order size is unknown."""
    code = order["stock_code"] if market == "KR" else order["ticker"]
    budget, limit = order.get("buy_amount") or trader.buy_amount, order.get("limit_price") or _price(trader, market, code)
    if not budget or not limit:
        return None
    orderable = trader.get_orderable_checked(code, limit)
    if orderable is None:
        return None
    if market == "US":
        return budget * (1 + BUY_FEE) - orderable["amount"]
    # A plain Korean buy goes out at market, for which KIS reserves cash at a higher price than the quote.
    unit = limit if order.get("strict_budget") else max(limit, orderable["unit_price"])
    return budget // limit * unit * 1.001 - orderable["amount"]


def _cover(trader, market: str, order: dict, deadline: float) -> None:
    broker_auth = getattr(sys.modules.get(type(trader).__module__), "ka", None)
    if hasattr(broker_auth, "REQUEST_DEADLINE"):   # this thread's own context: no broker call of ours outlives it
        broker_auth.REQUEST_DEADLINE.set(deadline)
    with ledger() as conn:
        account = account_ref(trader)
        if not held(conn, market, account) or not tradable(market):
            return
        asked = time.monotonic()
        if (_shortage(trader, market, order) or 0) <= 0:
            return
        if asked + HOOK_CALLS[market] * (time.monotonic() - asked) > deadline:
            logger.warning("[SLEEVE] broker too slow to raise cash in time")
            return
        with _lock(market, deadline) as locked:
            short = _shortage(trader, market, order) if locked else None   # another buy may have raised cash meanwhile
            rows = _portfolio(trader, market) if short and short > 0 else None
            if not rows:
                return
            broker, sent = _parked_rows(market, rows), 0
            for code, owned in held(conn, market, account).items():
                row = broker.get(code, {})
                price = row.get("current_price")
                # Fewer units than the ledger: some were sold by hand, so whose the rest are is for the daily pass.
                if short <= 0 or not price or int(row["quantity"]) < owned or time.monotonic() >= deadline:
                    continue
                # 2 % spare: right after a sale the broker counts only part of the proceeds as orderable cash.
                qty = min(owned, math.ceil(short * 1.02 / (price * (1 - SLIP))))
                status = _place(conn, trader, market, "sell", code, qty, price, "STOCK_BUY")
                if status != "REJECTED":
                    short -= qty * price
                sent += status == "SUBMITTED"
        covered = False
        while sent and not covered and time.monotonic() < deadline:
            left = _shortage(trader, market, order)
            covered = left is not None and left <= 0
            if not covered:
                time.sleep(0.5)
        _emit("sleeve.shortage", market, "INFO" if covered else "WARNING", orders=sent, covered=covered)
