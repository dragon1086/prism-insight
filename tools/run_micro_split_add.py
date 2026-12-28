#!/usr/bin/env python3
"""Execute one LIVE micro-split add (KR or US) in an isolated process.

Reads {"campaign", "decision", "now"} JSON on stdin, prints one JSON result line.
Called only by tools/run_b3_ae_shadow.py when MICRO_SPLIT_LIVE_ENABLED is on.
With {"late_stop": true, "campaign", "session", "price", "now"} it sells a late-add leg whose own stop
was hit instead (prism_core/rail_add.py), as a partial sale of the row.
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LATE_STOP_WHY = "늦게 더 실은 몫이 그 매수가보다 5% 넘게 내려 마감해 그 몫만 매도했습니다. 나머지는 계속 보유합니다."


async def late_stop(agent, market, payload, chat_id=None):
    """Sell the late leg's share of the row; {"status", "order_success", "order_status"}."""
    from prism_core import partial_sale, rail_add
    from prism_core.micro_split_live import _SCENARIO_SQL, record

    row_id = int(str(payload["campaign"]["position_id"]).rsplit(":", 1)[1])
    row = agent.conn.execute(_SCENARIO_SQL[market], (row_id,)).fetchone()
    if row is None:
        return {"status": "ROW_MISSING"}
    block = record(json.loads(row[0] or "{}"))
    fraction = rail_add.late_leg_fraction(block) if block else None
    if fraction is None:
        return {"status": "NO_LATE_LEG"}
    # The TRIM names the ADD that bought the leg: a subscriber that did not follow that ADD sells nothing.
    result = await partial_sale.execute(
        agent, market=market, row_id=row_id, fraction=str(fraction), price=payload["price"],
        session=payload["session"], now=payload["now"], reason=rail_add.LATE_STOP_REASON, why=LATE_STOP_WHY,
        chat_id=chat_id, signal_extra={"add_signal_id": rail_add.late_leg(block).get("decision_id")})
    order = result.get("order") or {}
    return {"status": result["status"], "order_success": bool(order.get("success")),
            "order_status": order.get("reason_code") or order.get("intent_status") or order.get("status")}


def _bootstrap_path(market):
    """Same isolation as tools/hardstop_seller.py: the market's own `cores` must win."""
    root, us = str(ROOT), str(ROOT / "prism-us")
    for path in ((root, str(ROOT / "prism-us" / "trading"), us) if market == "US" else (us, root)):
        sys.path.insert(0, path)
    if market == "US":
        # Pin the US packages before us_stock_tracking_agent prepends the shared root: otherwise
        # `cores` resolves to the KR package and the import fails (US re-entry orders, 10/14·10/17).
        import cores  # noqa: F401
        import tracking  # noqa: F401
        import trading  # noqa: F401


async def run(market, payload):
    if market == "KR":
        from stock_tracking_agent import StockTrackingAgent as Agent
    else:
        from us_stock_tracking_agent import USStockTrackingAgent as Agent
    from prism_core import micro_split_live

    agent = Agent(db_path=os.getenv("STOCK_TRACKING_DB") or str(ROOT / "stock_tracking_db.sqlite"))
    await agent.initialize(skip_llm_agent=True)
    try:
        from telegram_config import TelegramConfig
        languages = [x.strip() for x in os.getenv("LOOP_BROADCAST_LANGUAGES", "en,ja,zh,es").split(",") if x.strip()]
        agent.telegram_config = TelegramConfig(use_telegram=True, broadcast_languages=languages)
    except Exception as error:  # noqa: BLE001 - broadcast config is optional
        print(f"broadcast config unavailable: {error}", file=sys.stderr)
    try:
        if payload.get("late_stop"):
            return await late_stop(agent, market, payload, chat_id=os.getenv("TELEGRAM_CHANNEL_ID"))
        return await micro_split_live.execute_add(agent, market=market, campaign=payload["campaign"],
                                                  decision=payload["decision"], now=payload["now"],
                                                  chat_id=os.getenv("TELEGRAM_CHANNEL_ID"))
    finally:
        if getattr(agent, "conn", None):
            agent.conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=["kr", "us"], required=True)
    args = parser.parse_args()
    market = args.market.upper()
    _bootstrap_path(market)
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from prism_core import micro_split_live
    if not micro_split_live.live_enabled(market):
        print(json.dumps({"status": "LIVE_OFF"}))
        return 0
    if not micro_split_live.plan_adds_enabled(market):
        print(json.dumps({"status": "ADDS_PAUSED"}))
        return 0
    result = asyncio.run(run(market, json.loads(sys.stdin.read())))
    print(json.dumps(result, default=str, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
