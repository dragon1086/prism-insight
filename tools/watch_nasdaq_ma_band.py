#!/usr/bin/env python3
"""Nasdaq moving-average band alert for the user (maintenance chat). Information only: no orders, no trading input.

The user's rule (a market_neuron post, 2026-12-17), judged on the QQQ daily close:
  above the 200-day line            -> buy QQQ
  below the 200-day line            -> buy QLD
  below the 200-day line -15% band  -> buy TQQQ (the post's envelope is 200 days, 15%)
  below the 1000-day line           -> buy TQQQ
  above the 200-day line +15% band  -> switch QLD/TQQQ to QQQ
One message when the zone changes (and on the first run); nothing while it stays.
Cron: 50 16 * * 1-5 America/New_York. Missing data raises, and tools/ops_watchdog.py reports it.
State: runtime/nasdaq_ma_band_state.json.
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.watch_extreme_fear import ET, closes, qqq_closes  # noqa: E402

BAND = 0.15
STATE = ROOT / "runtime" / "nasdaq_ma_band_state.json"
LABELS = {
    "switch": "200일선 +15% 위 → QLD·TQQQ를 QQQ로 전환",
    "qqq": "200일선 위 → QQQ 매수",
    "qld": "200일선 아래 → QLD 매수",
    "tqqq": "200일선 -15% 아래 또는 1000일선 아래 → TQQQ 매수",
}


def zone(close, ma200, ma1000):
    if close < ma1000 or close < ma200 * (1 - BAND):
        return "tqqq"
    if close < ma200:
        return "qld"
    if close > ma200 * (1 + BAND):
        return "switch"
    return "qqq"


def levels(series):
    if len(series) < 1000:
        raise ValueError(f"only {len(series)} QQQ closes, 1000 needed")
    close = float(series.iloc[-1])
    return close, float(series.tail(200).mean()), float(series.tail(1000).mean())


def message(day, now, before, close, ma200, ma1000):
    head = "[나스닥 이평선 신호] 구간 바뀜" if before else "[나스닥 이평선 신호] 현재 구간"
    lines = [f"{head} ({day} 미국 종가)", f"지금: {LABELS[now]}"]
    if before:
        lines.append(f"이전: {LABELS[before]}")
    lines += [f"- QQQ 종가 {close:.2f} (200일선 대비 {close / ma200 - 1:+.1%})",
              f"- 200일선 {ma200:.2f} · +15% {ma200 * (1 + BAND):.2f} · -15% {ma200 * (1 - BAND):.2f}",
              f"- 1000일선 {ma1000:.2f} (종가 대비 {close / ma1000 - 1:+.1%})",
              "정보 알림이며 주문은 없습니다."]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="print the message, send nothing, keep the state")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=False)
    from prism_core.add_plan import is_session
    from prism_core.ops_alert import send_ops_alert_sync

    day = datetime.now(ET).date()
    if not is_session("US", day):
        print(f"{day} not a US session")
        return
    for attempt in range(3):
        try:
            series = qqq_closes(closes("QQQ", "5y"), closes("^NDX"), day)
            break
        except Exception:  # provider lag right after the close; the last failure is raised
            if attempt == 2 or args.dry_run:
                raise
            time.sleep(180)
    close, ma200, ma1000 = levels(series)
    now = zone(close, ma200, ma1000)
    before = json.loads(STATE.read_text())["zone"] if STATE.exists() else None
    changed = now != before
    text = message(day, now, before, close, ma200, ma1000)
    if args.dry_run:
        print(text)
    elif changed:
        if not send_ops_alert_sync(text):
            raise RuntimeError("nasdaq MA band alert was not delivered")
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(json.dumps({"zone": now, "day": day.isoformat()}))
    print(f"{datetime.now(ZoneInfo('Asia/Seoul')):%Y-%m-%d %H:%M:%S} Nasdaq-MA-band US summary: zone={now} "
          f"changed={changed} close={close:.2f} ma200={ma200:.2f} ma1000={ma1000:.2f}")


if __name__ == "__main__":
    main()
