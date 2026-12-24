"""KR/US inverse signal recorder (observe only, no orders). Run after each market's close.

    python tools/run_inverse_signals.py --market kr --dry-run           # compute and print, write nothing
    INVERSE_SIGNALS_MODE=observe python tools/run_inverse_signals.py --market kr   # lane DB + events
    INVERSE_SIGNALS_MODE=observe python tools/run_inverse_signals.py --market us   # 28 sector ETFs, synthetic -2x

``INVERSE_SIGNALS_MODE`` defaults to ``off``. Nothing schedules this; turning observe on is a
separate, user-approved server step.

Live lane (S5): ``INVERSE_LANE_LIVE_MARKETS=KR,US`` (default empty) runs the live cycle after the
recorder in observe mode only: next-open reserved orders on every configured real account, one
account slot (KR one position at a time, US three sectors). ``--dry-run`` never orders.
``INVERSE_LANE_POOL_KR=1`` / ``INVERSE_LANE_POOL_US=1`` (default off) switch a market to the shared pool: each
inverse product takes that many of the stock account's slots, only while the account's holdings leave them free.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("PRISM_DISABLE_SIGNAL_PUBLISH", "1")

KIS_MIN_INTERVAL = 0.4  # seconds between KIS calls
SESSION_TZ = {"kr": "Asia/Seoul", "us": "America/New_York"}


def default_date(market: str, now: datetime | None = None) -> date:
    """The session the run judges: today's date in the market's own zone. At 07:10 KST the US
    session that just closed is still 'yesterday' in New York (the 11/11 first run recorded
    28 MISSING for that reason), and this holds on a server in any time zone."""
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(SESSION_TZ[market])).date()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=("kr", "us"), required=True)
    ap.add_argument("--date", type=date.fromisoformat, default=None, help="session date; default: today in the market's zone")
    ap.add_argument("--dry-run", action="store_true", help="compute and print; write nothing")
    ap.add_argument("--confirm-fills", action="store_true",
                    help="after the open: only record fills the broker already shows (no signals, no orders)")
    ap.add_argument("--export", type=Path, default=None,
                    help="after a live run: also write the lane's display view (JSON for the dashboard card) here")
    ap.add_argument("--post-channel", action="store_true",
                    help="post the messages given as a JSON list on stdin to the market's channel (with --dry-run: send nothing)")
    args = ap.parse_args(argv)
    if args.post_channel:   # before any lane import: this process must load only the market's own agent modules
        import json
        return post_channel(args.market.upper(), json.load(sys.stdin), args.dry_run)
    args.date = args.date or default_date(args.market)

    mode = "dry-run" if args.dry_run else os.environ.get("INVERSE_SIGNALS_MODE", "off").strip().lower()
    if mode == "off":
        print("INVERSE_SIGNALS_MODE=off: nothing to do")
        return 0
    if mode not in ("dry-run", "observe"):
        print(f"unsupported mode {mode!r}: the signal recorder has no order path", file=sys.stderr)
        return 2
    from prism_inverse.adapters.fakes import FakeEvents, MemoryStore
    from prism_inverse.adapters.kis_data import KisKrData, KisUsData
    from prism_inverse.adapters.prism_events import PrismEvents
    from prism_inverse.adapters.registry import load_kr_sectors, load_us_sectors
    from prism_inverse.adapters.sqlite_store import SqliteStore
    from prism_inverse.app.signals_cycle import run_signals, run_us_signals

    observe = mode == "observe"
    if args.confirm_fills:
        if not observe or args.market.upper() not in live_markets():
            print("confirm-fills: the live lane is off for this market")
            return 0
        report_live(args.market.upper(), args.date,
                    run_live_lane(args.market.upper(), args.date, [], SqliteStore(), PrismEvents(), confirm_only=True))
        if args.export:
            export_view(args.market.upper(), args.date, args.export)
        return 0
    store, events = SqliteStore() if observe else MemoryStore(), PrismEvents() if observe else FakeEvents()
    if args.market == "kr":
        sectors, bench = load_kr_sectors()
        result = run_signals(args.date, sectors, bench, KisKrData(min_interval=KIS_MIN_INTERVAL), store, events, mode=mode)
    else:
        result = run_us_signals(args.date, load_us_sectors(), KisUsData(), store, events, mode=mode)
    for fam, (status, inputs, error) in result.days.items():
        extra = {k: inputs[k] for k in ("driver", "corr", "close", "ma50", "atr", "switch", "virtual") if inputs.get(k) is not None}
        print(f"{fam:12} {status:9} {extra}" + (f" error={error}" if error else ""))
    for t in result.trades:
        print(f"VIRTUAL {t.trade_id} {t.status} entry={t.entry_date} {t.entry_open} exit={t.exit_date} "
              f"{t.exit_open} {t.exit_reason or ''} ret={t.ret}" + (f" {t.error}" if t.error else ""))
    for code, err in sorted(result.data_errors.items()):
        print(f"DATA  {code}: {err}")
    if args.market.upper() in live_markets():
        if not observe:
            print("LIVE  skipped (dry-run never orders)")
        else:
            report_live(args.market.upper(), args.date, run_live_lane(args.market.upper(), args.date, result.trades, store, events))
            if args.export:
                export_view(args.market.upper(), args.date, args.export)
    return 0


ROUTINE_KINDS = ("buy_ok", "fill", "sell_ok", "exit")   # the trading channel carries these; the maintenance chat keeps the rest


def report_live(market: str, day: date, res) -> None:
    """Log what the live lane did, post it to the trading channel when that is on, and alert the maintenance chat.
    With the channel on and delivered, the first account's routine steps are not repeated in the maintenance chat."""
    for line in res.actions:
        print(f"LIVE  {line}")
    actions = res.actions
    if os.environ.get("INVERSE_LANE_CHANNEL", "").strip().lower() in ("1", "true", "on"):
        from prism_inverse.app.display import trade_messages

        if publish_channel(market, trade_messages(market, day, res.changes, res.primary)):
            actions = [a for a in actions if not (a.split(" ")[0] in ROUTINE_KINDS and a.split(" ")[1:2] == [res.primary])]
    alert_live_actions(market, day, actions)


def publish_channel(market: str, messages: list) -> bool:
    """Send the lane's messages the way a stock batch does: queued on the market's tracking agent, which adds the
    portfolio summary and the translated channels. Never raises: a failed post must not change the lane's run.

    Posted from a fresh interpreter: the KR and US agents share module names (cores, tracking), and this process
    has already loaded the KR ones for its market data."""
    if not messages:
        return False
    try:
        import json
        import subprocess  # nosec B404 - starts this same script only

        # fixed arguments: this interpreter, this file, a market from the argparse choices
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--market", market.lower(), "--post-channel"],
                              input=json.dumps(messages), text=True, cwd=Path(__file__).resolve().parents[1], timeout=1800,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # nosec B603  # nosemgrep
        sent = proc.returncode == 0
    except Exception as exc:  # noqa: BLE001
        print(f"CHANNEL failed: {type(exc).__name__}: {exc}")
        return False
    print(f"CHANNEL {'sent' if sent else 'NOT sent'} ({len(messages)})")
    return sent


def post_channel(market: str, messages: list, dry_run: bool = False) -> int:
    """The posting process itself (--post-channel, messages as a JSON list on stdin). 0 = delivered.
    ``dry_run`` builds the agent and the portfolio summary and sends nothing."""
    import asyncio
    import importlib

    from tools import hardstop_seller as H

    async def go():
        H._bootstrap_path(market)
        importlib.import_module("cores")   # bind the market's own package before the agent module reorders sys.path
        agent = await H._make_agent(market)
        queue = getattr(agent, "_queue_message", None)   # KR keeps a message type beside the queue; US has the queue only
        for m in messages:
            if queue:
                queue(m, None)
            else:
                agent.message_queue.append(m)
        if dry_run:
            print(f"POST dry-run: {len(messages)} message(s), summary {len(await agent.generate_report_summary())} chars")
            return True
        return await agent.send_telegram_message(H.CHAT_ID, await_broadcast=True)

    return 0 if asyncio.run(go()) else 1


ALERT_KIND = {"buy_ok": "매수 예약", "sell_ok": "매도 예약", "buy_failed": "매수 주문 실패", "sell_failed": "매도 주문 실패",
              "fill": "체결", "reject": "거절", "exit": "청산 확인", "unreconciled": "확인 불가",
              "pending": "체결 미확인(저녁에 다시 확인)"}


def alert_live_actions(market: str, day: date, actions: list, send=None) -> bool:
    """One maintenance-chat message per run, only when the live lane touched a real account (order, fill,
    reject, exit, unreconciled). A month of broker rejections went unnoticed without it (2026-12-17)."""
    if not actions:
        return False
    if send is None:
        from dotenv import load_dotenv   # cron does not source .env; the maintenance-chat settings live there

        load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
        from prism_core.ops_alert import send_ops_alert_sync as send
    lines = []
    for a in actions:
        kind, _, rest = a.partition(" ")
        lines.append(f"- {ALERT_KIND.get(kind, kind)}: {rest}")
    sent = send(f"[인버스 레인 {market} {day.isoformat()}] 실계좌 {len(lines)}건\n" + "\n".join(lines))
    print(f"ALERT {'sent' if sent else 'NOT sent'} ({len(lines)})")   # the sender logs nothing on success
    return sent


def live_markets() -> set[str]:
    return {m.strip().upper() for m in os.environ.get("INVERSE_LANE_LIVE_MARKETS", "").split(",") if m.strip()}


def pool_slots(market: str) -> float:
    """``INVERSE_LANE_POOL_<MARKET>``: slots per inverse product taken from the stock account (0 / unset / invalid = off)."""
    try:
        return max(0.0, float(os.environ.get(f"INVERSE_LANE_POOL_{market}", "") or 0))
    except ValueError:
        return 0.0


def product_bars(market: str, code: str, day: date) -> list:
    """The inverse product's daily bars of the last week up to ``day``; [] when the data source cannot answer."""
    from datetime import timedelta

    from prism_inverse.adapters.kis_data import KisKrData, KisUsData
    from prism_inverse.adapters.registry import load_us_inverse
    from prism_inverse.domain.models import Instrument
    from prism_inverse.ports import Unavailable, Unsupported

    try:
        if market == "KR":
            return KisKrData(min_interval=KIS_MIN_INTERVAL).daily_bars(Instrument("KR", code, "etf"), day - timedelta(days=7), day)
        exchange = next((p.exchange for p in load_us_inverse().values() if p.code == code), None)
        return KisUsData().daily_bars(Instrument("US", code, "etf", exchange), day - timedelta(days=7), day)
    except (Unavailable, Unsupported):
        return []


def export_view(market: str, day: date, out: Path) -> None:
    """Write the lane's display view (what the dashboard card shows) to ``out``, replacing the file in one step."""
    import json

    from prism_inverse.adapters.portfolio_view import dashboard_block

    def last(code):
        bars = product_bars(market, code, day)
        return bars[-1].close if bars else None

    view = {**dashboard_block(market, last), "as_of": day.isoformat(),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(view, ensure_ascii=False), encoding="utf-8")
    tmp.replace(out)
    print(f"EXPORT {out} open={len(view['open'])} closed={len(view['closed'])}")


def run_live_lane(market: str, day: date, trades, store, events, confirm_only: bool = False):
    from datetime import timedelta

    from prism_inverse.adapters.kis_broker import brokers_for
    from prism_inverse.adapters.kis_data import KisUsData
    from prism_inverse.adapters.registry import load_us_inverse
    from prism_inverse.app.live_cycle import kr_product_map, run_live, us_product_map
    from prism_inverse.domain.lane import KR_LANE, KR_POOL_LANE, US_LANE, Pool
    from prism_inverse.domain.models import Instrument
    from prism_inverse.ports import Unavailable, Unsupported

    def open_price(code, on):   # the product's open on the day a sale was confirmed (None = unknown)
        return next((b.open for b in product_bars(market, code, on) if b.day == on), None)

    if market == "KR":
        from prism_core.account_slots import kr_slots
        k = pool_slots("KR")
        if k:   # shared pool (H-1129): stock-account slots, one position per product
            return run_live("KR", day, trades, kr_product_map(), KR_POOL_LANE, brokers_for("KR"), store, events,
                            pool=Pool(k, float(kr_slots().money)), confirm_only=confirm_only, open_price=open_price)
        return run_live("KR", day, trades, kr_product_map(), KR_LANE, brokers_for("KR"), store, events, confirm_only=confirm_only, open_price=open_price)

    def last_close(product):
        try:
            bars = KisUsData().daily_bars(Instrument("US", product.code, "etf", product.exchange), day - timedelta(days=14), day)
        except (Unavailable, Unsupported):
            return None
        return bars[-1].close if bars else None

    k = pool_slots("US")   # shared pool (H-1129): one stock-account slot per sector product, at most three sectors
    return run_live("US", day, trades, us_product_map(load_us_inverse()), US_LANE, brokers_for("US"), store, events, last_close,
                    pool=Pool(k) if k else None, confirm_only=confirm_only, open_price=open_price)


if __name__ == "__main__":
    raise SystemExit(main())
