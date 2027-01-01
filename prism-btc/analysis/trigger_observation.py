"""Read-only BTCUSDT trigger diagnostics. No credentials, orders or scheduled jobs.

From prism-btc, record a bounded public stream with websocket-client installed:
    python -m analysis.trigger_observation record ticks.jsonl --seconds 60
Replay the JSONL against one recorded conditional entry (exchange timestamps):
    python -m analysis.trigger_observation review ticks.jsonl --db account.sqlite --slot SLOT --max-gap-ms GAP
The first sampled MarkPrice crossing is not the exchange activation time.
"""

import argparse
import json
import math
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

TICKER = "tickers.BTCUSDT"
FRAMES = {"1h": 60, "30m": 30}
TOPICS = {f"kline.{n}.BTCUSDT": tf for tf, n in FRAMES.items()}
FIELDS = ("bid1Price", "bid1Size", "ask1Price", "ask1Size", "markPrice")


def record(path, seconds):

    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid_duration")
    with path.open("x", encoding="utf-8") as output:
        from websocket import WebSocketTimeoutException, create_connection

        ws = create_connection("wss://stream.bybit.com/v5/public/linear", timeout=10)
        try:
            ws.send(json.dumps({"op": "subscribe", "args": [TICKER, *TOPICS]}))
            end = time.monotonic() + seconds
            ping = time.monotonic() + 15
            subscribed = snapshot_seen = False
            while (left := end - time.monotonic()) > 0:
                if time.monotonic() >= ping:
                    ws.send('{"op":"ping"}')
                    ping = time.monotonic() + 15
                ws.settimeout(min(left, 5))
                try:
                    packet = json.loads(ws.recv())
                except WebSocketTimeoutException:
                    continue
                received = time.time_ns() // 1_000_000
                if packet.get("op") == "subscribe":
                    if packet.get("success") is not True:
                        raise RuntimeError("subscription_failed")
                    subscribed = True
                topic = packet.get("topic")
                if topic == TICKER:
                    snapshot_seen |= packet.get("type") == "snapshot"
                    data = packet["data"]
                    packet["data"] = {k: data[k] for k in ("symbol", *FIELDS) if k in data}
                elif topic in TOPICS:
                    if not any(bar.get("confirm") is True for bar in packet["data"]):
                        continue
                else:
                    continue
                print(json.dumps([received, packet], separators=(",", ":")), file=output, flush=True)
            if not subscribed or not snapshot_seen:
                raise RuntimeError("missing_subscription_or_data")
        finally:
            ws.close()


def number(value):
    x = Decimal(str(value))
    if not x.is_finite() or x <= 0:
        raise ValueError("invalid_market_value")
    return x


def ticks(records, closes):
    book = {}
    last = 0
    last_received = 0
    for received, packet in records:
        topic = packet["topic"]
        ts = packet["ts"]
        if (
            type(ts) is not int
            or ts <= 0
            or type(received) is not int
            or received <= 0
            or received < last_received
        ):
            raise ValueError("invalid_timestamp")
        last_received = received
        if topic in TOPICS:
            tf = TOPICS[topic]
            width = FRAMES[tf] * 60_000
            for bar in packet["data"]:
                if bar.get("confirm") is not True:
                    continue
                close = bar["end"] + 1
                if close > ts or close % width or bar["start"] != close - width:
                    raise ValueError("invalid_candle_boundary")
                value = number(bar["close"])
                if closes[tf].setdefault(close, value) != value:
                    raise ValueError("conflicting_close")
            continue
        data = packet["data"]
        if topic != TICKER or data.get("symbol") != "BTCUSDT" or ts < last:
            raise ValueError("invalid_ticker_stream")
        if packet["type"] == "snapshot":
            if book:
                raise ValueError("stream_restarted")
        elif packet["type"] != "delta" or not book:
            raise ValueError("snapshot_required")
        book.update({k: data[k] for k in FIELDS if k in data})
        if not all(k in book for k in FIELDS):
            raise ValueError("incomplete_quote")
        bid, _, ask, _, _ = map(number, (book[k] for k in FIELDS))
        if bid >= ask:
            raise ValueError("crossed_book")
        last = ts
        yield dict(book, ts=ts, received_ms=received)


def trend(closes, at, direction):
    result = {}
    for tf, minutes in FRAMES.items():
        width = minutes * 60_000
        end = at // width * width
        now, prev = (closes[tf].get(t) for t in (end, end - width))
        result[tf] = (
            None
            if now is None or prev is None
            else ("flat" if now == prev else "aligned" if direction * (now - prev) > 0 else "opposed")
        )
    return result


def review(records, snapshot, order, executions, max_gap_ms):
    if (
        type(max_gap_ms) is not int
        or order["symbol"] != "BTCUSDT"
        or order["triggerBy"] != "MarkPrice"
        or order["side"] not in ("Buy", "Sell")
        or order["orderType"] != "Limit"
        or order.get("reduceOnly") is not False
        or max_gap_ms <= 0
    ):
        raise ValueError("conditional_entry_required")
    d = 1 if order["side"] == "Buy" else -1
    if int(order["triggerDirection"]) != (1 if d == 1 else 2):
        raise ValueError("wrong_trigger_direction")
    trigger, limit, size = map(number, (order["triggerPrice"], order["price"], order["qty"]))
    start = int(order["createdTime"])
    if not 0 < snapshot["as_of_ms"] <= start or snapshot.get("valid") is not True:
        raise ValueError("invalid_initial_snapshot")
    if not order.get("orderId") or int(order["updatedTime"]) < start:
        raise ValueError("invalid_order_time")
    if order.get("orderStatus") not in ("Filled", "Cancelled", "Deactivated", "PartiallyFilledCanceled"):
        raise ValueError("terminal_order_required")
    quantity = sum(number(v["execQty"]) for v in executions)
    if (
        quantity != Decimal(str(order["cumExecQty"]))
        or quantity > size
        or (order["orderStatus"] == "Filled" and quantity != size)
        or len({v["execId"] for v in executions}) != len(executions)
    ):
        raise ValueError("incomplete_fills")
    if any(
        v["orderId"] != order["orderId"] or v["side"] != order["side"] or int(v["execTime"]) < start
        for v in executions
    ):
        raise ValueError("unrelated_execution")
    fill = min((int(v["execTime"]) for v in executions), default=None)
    stop = fill if fill is not None else int(order["updatedTime"])
    closes = {tf: {} for tf in FRAMES}
    for tf in FRAMES:
        frame = snapshot["timeframes"].get(tf) or {}
        for bar in (frame.get("ma_path") or {}).get("confirmed_points", []):
            if bar.get("is_confirmed") is True and bar["close_time_ms"] <= snapshot["as_of_ms"]:
                closes[tf][bar["close_time_ms"]] = number(bar["close"])
    result = dict(
        status="missing",
        source="public_linear",
        side=order["side"],
        registered_ms=start,
        trigger_price=str(trigger),
        limit_price=str(limit),
        quantity=str(size),
        initial=trend(closes, snapshot["as_of_ms"], d),
        first_fill_ms=fill,
        before=None,
        crossing=None,
        after=None,
    )
    previous = None
    for tick in ticks(records, closes):
        ts = tick["ts"]
        if result["crossing"]:
            if ts > result["crossing"]["ts"]:
                if (
                    ts - result["crossing"]["ts"] <= max_gap_ms
                    and tick["received_ms"] - result["crossing"]["received_ms"] <= max_gap_ms
                ):
                    result["after"] = tick
                break
            continue
        if ts >= stop:
            break
        if ts >= start and (
            abs(tick["received_ms"] - ts) > max_gap_ms
            or (previous and abs(previous["received_ms"] - previous["ts"]) > max_gap_ms)
        ):
            result["status"] = "clock_gap"
            break
        if ts >= start and (
            not previous
            or ts - previous["ts"] > max_gap_ms
            or tick["received_ms"] - previous["received_ms"] > max_gap_ms
        ):
            result["status"] = "gap"
            break
        if ts >= start and d * (number(tick["markPrice"]) - trigger) >= 0:
            if previous["ts"] >= ts or d * (number(previous["markPrice"]) - trigger) >= 0:
                result["status"] = "unbracketed"
                break
            if tick["received_ms"] >= stop:
                result["status"] = "late_observation"
                break
            prefix = "ask1" if d == 1 else "bid1"
            result.update(
                status="sampled_cross",
                before=previous,
                crossing=tick,
                observed=trend(closes, ts, d),
                within_limit=d * (limit - number(tick[prefix + "Price"])) >= 0,
                sufficient_top_size=number(tick[prefix + "Size"]) >= size,
            )
        previous = tick
    return result


def review_slot(db, slot, records, max_gap_ms):
    from live.scenario_review_storage import review_text

    row = db.execute("SELECT snapshot,proposal FROM llm_scenario_decisions WHERE slot=?", (slot,)).fetchone()
    if not row or not all(row):
        raise ValueError("missing_decision")
    snapshot, plan = (json.loads(review_text(value)) for value in row)
    children = db.execute(
        "SELECT order_id,request,evidence FROM llm_scenario_children "
        "WHERE scenario_id=? AND intent_id=? AND kind='entry'",
        (plan["scenario_id"], plan["action_id"]),
    ).fetchall()
    if len(children) != 1 or not children[0][2]:
        raise ValueError("one_verified_entry_required")
    order_id, request, body = children[0]
    evidence = json.loads(review_text(body))
    order = evidence["order"]
    req = json.loads(review_text(request))
    if (
        not order_id
        or order["orderId"] != order_id
        or order["side"] != req["side"]
        or any(number(order[k]) != number(req[k]) for k in ("price", "qty", "triggerPrice"))
    ):
        raise ValueError("order_mismatch")
    return review(records, snapshot, order, evidence["executions"], max_gap_ms)


def main():
    from contextlib import closing

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("record")
    capture.add_argument("path", type=Path)
    capture.add_argument("--seconds", type=float, required=True)
    replay = commands.add_parser("review")
    replay.add_argument("path", type=Path)
    replay.add_argument("--db", type=Path, required=True)
    replay.add_argument("--slot", type=int, required=True)
    replay.add_argument("--max-gap-ms", type=int, required=True)
    args = parser.parse_args()
    if args.command == "record":
        record(args.path, args.seconds)
        return
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        with args.path.open(encoding="utf-8") as stream:
            print(json.dumps(review_slot(db, args.slot, map(json.loads, stream), args.max_gap_ms)))


if __name__ == "__main__":
    main()
