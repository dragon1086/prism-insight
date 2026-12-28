"""Selling part of a holding row while the row stays open (strategy ledger, KR/US shared).

Called by the weight cap (prism_core.weight_cap) and by the late add's own stop (prism_core.rail_add).

The strategy ledger decides and records the sale; broker accounts only mirror it with orders. The row's
micro_split block keeps what was bought and lists what was sold since in ``sold``
(prism_core.micro_split_live.held). Each sale is also one row of ``partial_sales``. It is never a
trading_history row: the readers of that table count one row per closed position.

Size (user decision 2026-12-28): a sale is a share of what the row holds NOW, in whole shares rounded
down, so the ledger weight and the shares leave together. Under one share nothing is sold or recorded and
the rule judges again on the next session.
"""
from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from decimal import ROUND_FLOOR, Decimal

from prism_core.loop_row_split import _micro_block, row_ledger_quantity
from prism_core.micro_split_live import _UPDATE_SQL, _dec, held, record

MAX_FRACTION = Decimal("0.95")  # one sale never empties a row; closing a row is the ordinary sell
_SIX = Decimal("0.000001")

TABLE = """
CREATE TABLE IF NOT EXISTS partial_sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_key TEXT NOT NULL UNIQUE,     -- market:row id:session:reason = one sale of a row per session and rule
    market TEXT NOT NULL,
    holding_id INTEGER NOT NULL,
    account_key TEXT NOT NULL,
    ticker TEXT NOT NULL,
    session TEXT NOT NULL,
    reason TEXT NOT NULL,
    allocation REAL NOT NULL,          -- slot weight sold, at cost
    entry_price REAL NOT NULL,         -- cost-weighted entry of what the row held
    sell_price REAL NOT NULL,
    profit_rate REAL NOT NULL,         -- percent, on the sold part
    shares INTEGER NOT NULL,           -- shares the sale ordered (0 = the order was not sent or was rejected)
    sold_at TEXT NOT NULL
)
"""
_ROW_SQL = {"KR": "SELECT ticker, account_key, scenario, company_name FROM stock_holdings WHERE id=?",
            "US": "SELECT ticker, account_key, scenario, company_name FROM us_stock_holdings WHERE id=?"}
SIGNAL = "TRIM"  # its own signal type: a subscriber that does not know it holds on instead of selling all


def sale_key(market, row_id, session, reason):
    return f"{str(market).upper()}:{int(row_id)}:{session}:{reason}"


def row_value(scenario, price):
    """Market value of what the row holds, in slots of its own unit amount; None without a ledger record."""
    block = _micro_block(scenario)
    try:
        return float(held(block)[1] * _dec(price)) if block is not None else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def whole_shares(scenario, fraction):
    """Shares that ``fraction`` of the row's ledger shares sells: rounded down, 0 when unknown."""
    return int((Decimal(row_ledger_quantity(scenario) or 0) * _dec(fraction)).to_integral_value(rounding=ROUND_FLOOR))


def apply(scenario, *, key, fraction, price, at, reason):
    """(new scenario, sale) after selling ``fraction`` of what the row holds now at ``price``, in whole shares."""
    updated = deepcopy(scenario)
    block = record(updated)
    if block is None:
        raise ValueError("not a micro-split holding")
    fraction = _dec(fraction)
    if fraction > MAX_FRACTION:
        raise ValueError("a partial sale leaves part of the row open")
    if any(sale.get("key") == key for sale in block.get("sold") or []):
        raise ValueError("sale already recorded")
    shares = whole_shares(updated, fraction)
    if shares <= 0:
        raise ValueError("less than one share")
    weight, units = held(block)
    sold = weight * shares / row_ledger_quantity(updated)  # the weight leaves with the shares
    sale = {"key": key, "at": at, "reason": reason, "allocation": str(sold.quantize(_SIX)),
            "entry_price": str((weight / units).quantize(_SIX)), "price": str(_dec(price)), "shares": shares}
    block.setdefault("sold", []).append(sale)
    return updated, sale


def record_sale(conn, *, market, row_id, session, fraction, price, at, reason):
    """Write one partial sale to the row and to ``partial_sales`` in one transaction and return the sale.

    None when there is nothing to sell: the row is gone, has no micro-split record, the share is under one
    share, or this row was already sold for this session and reason (the caller then sends no order). Any
    other failure rolls back and raises.
    """
    market = str(market).upper()
    key = sale_key(market, row_id, session, reason)
    conn.commit()
    conn.execute(TABLE)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(_ROW_SQL[market], (int(row_id),)).fetchone()
        scenario = json.loads(row[2]) if row and row[2] else None
        block = record(scenario)
        if (block is None or any(sale.get("key") == key for sale in block.get("sold") or [])
                or (_dec(fraction) <= MAX_FRACTION and whole_shares(scenario, fraction) <= 0)):
            conn.rollback()
            return None
        updated, sale = apply(scenario, key=key, fraction=fraction, price=price, at=at, reason=reason)
        entry, sold = float(sale["entry_price"]), float(sale["price"])
        conn.execute(
            "INSERT INTO partial_sales (sale_key, market, holding_id, account_key, ticker, session, reason, allocation,"
            " entry_price, sell_price, profit_rate, shares, sold_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, market, int(row_id), row[1], row[0], session, reason, float(sale["allocation"]), entry, sold,
             (sold / entry - 1) * 100, sale["shares"], at))
        conn.execute(_UPDATE_SQL[market], (json.dumps(updated, ensure_ascii=False), int(row_id)))
        conn.commit()
        return sale
    except sqlite3.IntegrityError:  # the same sale written by another process in between
        conn.rollback()
        return None
    except Exception:
        conn.rollback()
        raise


def set_order_shares(conn, *, market, row_id, key, shares):
    """Write what the broker order of a recorded sale sold; a sale that ordered nothing keeps its shares in the row.

    Like an add leg's ``order_cash``: the ledger weight stays sold, and the shares the account still holds leave
    with the row's ordinary sell (prism_core.loop_row_split.row_ledger_quantity).
    """
    market = str(market).upper()
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(_ROW_SQL[market], (int(row_id),)).fetchone()
        scenario = json.loads(row[2]) if row and row[2] else None
        for sale in (record(scenario) or {}).get("sold") or []:
            if sale.get("key") == key:
                sale["shares"] = int(shares)
                conn.execute(_UPDATE_SQL[market], (json.dumps(scenario, ensure_ascii=False), int(row_id)))
                conn.execute("UPDATE partial_sales SET shares=? WHERE sale_key=?", (int(shares), key))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def order_status(result):
    """Plain order status for the message (reason codes stay in logs and the event)."""
    if result.get("success"):
        return "주문 접수(체결은 별도 확인)"
    if result.get("reason_code") == "partial_sale_market_closed":
        return "정규장이 아니라 주문하지 않았습니다(전략 원장에는 반영, 남은 주식은 최종 매도 때 함께 매도)"
    return "주문이 접수되지 않았습니다(전략 원장에는 반영, 남은 주식은 최종 매도 때 함께 매도)"


def message(*, market, company_name, ticker, fraction, sale, after, status, why=None):
    """Telegram text of one partial sale, in Korean for both markets."""
    entry, price = float(sale["entry_price"]), float(sale["price"])
    money = (lambda v: f"${v:,.2f}") if str(market).upper() == "US" else (lambda v: f"{v:,.0f}원")
    return (f"✂️ 일부 매도(계속 보유): {company_name}({ticker})\n"
            f"매도 수량: 보유 주식의 {fraction * 100:.1f}%\n"
            f"매도가: {money(price)} (평균 매수가 {money(entry)} 대비 {(price / entry - 1) * 100:+.1f}%)\n"
            f"남은 비중: {round(after * 100)}% (1슬롯 기준, 매수 원가)\n"
            + (f"사유: {why}\n" if why else "") + f"주문: {status}\n")


def signal_fields(*, market, position_id, sale, sell_fraction, result, signal_id):
    """Payload of the TRIM signal. A subscriber sells floor(its holding of the ticker x ``sell_fraction``),
    nothing under one share, once per ``signal_id``; the position stays open."""
    return {"market": str(market).upper(), "signal_id": signal_id, "position_id": position_id,
            "sell_fraction": round(float(sell_fraction), 4), "reason": sale["reason"],
            "limit_price": float(sale["price"]), "trade_success": bool(result.get("success")),
            "trade_message": result.get("message")}


async def publish_signal(*, ticker, company_name, price, fields):
    """Publish the TRIM on Redis Streams and GCP Pub/Sub; best effort, never raises."""
    import logging

    for name in ("redis", "gcp_pubsub"):
        try:
            if name == "redis":
                from messaging import redis_signal_publisher as module
            else:
                from messaging import gcp_pubsub_signal_publisher as module
            publisher = await module.get_signal_publisher()
            await publisher.publish_signal(signal_type=SIGNAL, ticker=ticker, company_name=company_name,
                                           price=price, source="Partial sale", extra_data=dict(fields))
        except Exception as error:  # noqa: BLE001 - a signal failure never affects the recorded sale
            logging.getLogger(__name__).warning("[PARTIAL_SALE] signal via %s failed (non-critical): %s", name, error)


async def execute(agent, *, market, row_id, fraction, price, session, now, reason, why=None, chat_id=None,
                  signal_extra=None):
    """Sell ``fraction`` of one open row: strategy ledger -> market order on the row's account -> message/event.

    The ledger sale is recorded first and stands whatever the broker does, like an add. The order sells the
    recorded whole shares (the trader clamps to the account's holding) and is sent in the regular session
    only: a closed US market would queue it for a later open at another price. ``signal_extra`` is added to
    the TRIM payload (e.g. the ADD a late-leg stop sells, so a subscriber that did not buy it holds on).
    """
    from observability.events import emit_event
    from prism_core.execution_service import ExecutionService, OrderOutcomeUnknown
    from prism_core.loop_row_split import _ROWS_SQL
    from prism_core.micro_split_live import primary_account_key
    from prism_core.oneil_adaptive_policy import _hash
    from prism_core.order_intents import OrderIntent
    from prism_core.positions import legacy_position_id
    from prism_core.slot_weight import slot_fraction
    from prism_core.trace_ids import decision_of, trade_trace

    market = str(market).upper()
    row = agent.conn.execute(_ROW_SQL[market], (int(row_id),)).fetchone()
    if row is None:
        return {"status": "ROW_MISSING"}
    ticker, account_key, company = row[0], row[1], row[3] or row[0]
    account = next((a for a in agent.account_configs if a.get("account_key") == account_key), None)
    if account is None:
        return {"status": "ACCOUNT_UNKNOWN"}
    sale = record_sale(agent.conn, market=market, row_id=row_id, session=session, fraction=fraction, price=price,
                       at=now, reason=reason)
    if sale is None:
        return {"status": "NOTHING_TO_SELL"}
    rows = agent.conn.execute(_ROWS_SQL[market], (ticker, account_key)).fetchall()
    scenario = next(json.loads(r[1]) for r in rows if int(r[0]) == int(row_id))
    left = sum(row_ledger_quantity(r[1]) or 0 for r in rows)  # the ticker's ledger shares after the sale
    position_id = legacy_position_id(market, row_id)
    # No position id on the intent: a SELL keyed by position is the row's one closing order.
    signal_id = _hash(["partial-sale", sale["key"]])
    intent = OrderIntent.create(market=market, account_id=account_key, symbol=ticker, side="sell",
                                order_style="market", source="partial_sale", source_decision_id=signal_id,
                                quantity=sale["shares"], reason=reason)
    agent._set_active_account(account)
    service = ExecutionService.domestic if market == "KR" else ExecutionService.us
    async with service(account_name=account["name"], db_path=agent.db_path) as trading:
        if market == "US" and not trading.is_market_open():
            result = {"success": False, "reason_code": "partial_sale_market_closed", "message": "market closed"}
        else:
            try:
                result = await trading.execute_sell(ticker, quantity=sale["shares"], intent=intent)
            except OrderOutcomeUnknown as error:  # may have sold: the shares stay sold until a fill check says no
                result = {"success": False, "intent_status": "UNKNOWN", "intent_id": error.intent_id,
                          "message": "order outcome unknown"}
    unknown = result.get("intent_status") == "UNKNOWN"
    ordered = int(result.get("quantity") or sale["shares"]) if result.get("success") or unknown else 0
    if ordered != sale["shares"]:
        set_order_shares(agent.conn, market=market, row_id=row_id, key=sale["key"], shares=ordered)
    after = slot_fraction(scenario)
    # One channel message and one signal per sale: a secondary account's sale of the same position sends none.
    if account_key == (primary_account_key(agent) or account_key):
        agent.message_queue.append(message(
            market=market, company_name=company, ticker=ticker, sale=sale, after=after, why=why,
            fraction=sale["shares"] / (left + sale["shares"]), status=order_status(result)))
        agent._msg_types.append("analysis")
        if chat_id:
            await agent.send_telegram_message(chat_id, await_broadcast=True)
        # Subscribers mirror the strategy ledger, so the TRIM is published whatever our own order did.
        await publish_signal(ticker=ticker, company_name=company, price=float(sale["price"]), fields=dict(signal_fields(
            market=market, position_id=position_id, sale=sale, result=result, signal_id=signal_id,
            sell_fraction=sale["shares"] / (left + sale["shares"])), **(signal_extra or {})))
    decision = decision_of(scenario)
    entry, sold = float(sale["entry_price"]), float(sale["price"])
    emit_event("exit.partial_executed", service=f"prism-{market.lower()}-partial-sale", market=market,
               ticker=ticker, position_id=position_id, decision_id=decision,
               trace_id=trade_trace(market, decision_id=decision, position_id=position_id),
               attributes={"sale_key": sale["key"], "reason": reason, "session": session,
                           "allocation_sold": float(sale["allocation"]), "slot_allocation": after,
                           "entry_price": entry, "sell_price": sold, "profit_rate": (sold / entry - 1) * 100,
                           "shares": sale["shares"], "ordered_shares": ordered, "intent_id": result.get("intent_id"),
                           "broker_success": bool(result.get("success")),
                           "broker_status": result.get("reason_code") or result.get("status")
                           or result.get("intent_status")})
    return {"status": "SOLD", "sale": sale, "ordered_shares": ordered, "order": result}
