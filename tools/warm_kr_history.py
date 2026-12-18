#!/usr/bin/env python3
"""Fill the KR previous-session price cache before the morning batch (read-only KIS calls).

Otherwise the 09:30 batch starts with a cold fetch of about 2,700 daily rows (13-15 minutes) inside
its acceptance deadline. This runs the batch's own warm-up before the open. A failure leaves the
batch as cold as before, and rows already fetched stay cached. Skips non-session days.

  python tools/warm_kr_history.py
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRISM_DISABLE_SIGNAL_PUBLISH", "1")  # the KIS client lives in the trading package

from prism_core import add_plan, time_windows  # noqa: E402


def main(*, now=None, warm=None):
    now = (now or time_windows.now_kst()).astimezone(time_windows.KST)
    if not add_plan.is_session("KR", now.date()):
        return 0
    if warm is None:
        from cores.kis_market_snapshot import warm_kis_previous_history as warm
    started, stamp = time.monotonic(), now.isoformat(timespec="seconds")
    try:
        count = warm()
    except Exception as error:  # noqa: BLE001 - the batch fetches what is missing: report and leave
        print(f"{stamp} KR history warm-up failed after {time.monotonic() - started:.0f}s: "
              f"{type(error).__name__}: {str(error)[:300]}")
        return 1
    print(f"{stamp} KR history warm-up: {count} tickers in {time.monotonic() - started:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
