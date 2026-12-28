#!/usr/bin/env python3
"""Safe-asset sleeve, live: one daily pass that moves cash back into its band. PLACES REAL ORDERS when switched on.

Buys only for accounts named in SAFE_SLEEVE_LIVE_ACCOUNTS while SAFE_SLEEVE_MODE=live. For any other
account that still holds sleeve units it only sells, so keep the schedule until the sleeve is empty.
Procedure: docs/SAFE_SLEEVE_LIVE_ko.md

    python tools/safe_sleeve_rebalance.py --market kr|us [--dry-run]
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT_ROOT), str(PROJECT_ROOT / "tools")]

from account_nav_snapshot import make_trader  # noqa: E402
from prism_core import safe_sleeve, safe_sleeve_live  # noqa: E402
from prism_core.ops_alert import send_ops_alert_sync  # noqa: E402
from safe_sleeve_observe import product_rows  # noqa: E402

logger = logging.getLogger("safe_sleeve_rebalance")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--market", choices=["kr", "us"], required=True)
    parser.add_argument("--dry-run", action="store_true", help="read the broker and log the decision; no order")
    args = parser.parse_args(argv)
    # The broker modules log account names and balances: only the sleeve's own loggers reach this job's log.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)
    for handler in logging.getLogger().handlers:
        handler.addFilter(lambda record: "safe_sleeve" in record.name)
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    market = args.market.upper()
    live = safe_sleeve.live_accounts(market)
    owners = [ref.partition(":") for ref in safe_sleeve_live.accounts(market)]   # "<mode>:<account name>"
    names = list(dict.fromkeys([*live, *(name for _, _, name in owners)]))
    if not names:
        logger.info("safe sleeve is off for %s and its ledger holds nothing; "
                    "check the broker app before removing this job", market)
        return 0
    if not safe_sleeve_live.tradable(market):
        logger.info("%s is outside its trading window; nothing done", market)
        return 0
    yesterday = dt.datetime.now(safe_sleeve_live.TZ[market]).date() - dt.timedelta(days=1)   # completed bars only
    products = product_rows(market, yesterday)
    failed = []
    for index, name in enumerate(names, start=1):   # accounts are logged by position, never by name
        try:
            result = safe_sleeve_live.rebalance(make_trader(args.market, name), market, live=name in live,
                                                products=products, dry_run=args.dry_run)
        except Exception as exc:  # one account must not stop the next
            logger.error("%s account %d failed: %s", market, index, type(exc).__name__)
            failed.append(f"계좌 {index}: 실행 오류")
            continue
        logger.info("%s account %d live=%s reason=%s orders=%d resolved=%s short=%s", market, index, name in live,
                    result["reason"], result["orders"], result["resolved"], result["short"])
        if not result["resolved"]:
            failed.append(f"계좌 {index}: 결과를 확인하지 못한 주문이 있어 새로 사지 않습니다")
        if result["short"]:
            failed.append(f"계좌 {index}: 증권사 잔고가 장부보다 적어 새로 사지 않습니다. 이틀 이어지면 장부를 잔고에 맞춥니다. "
                          "작업을 지우기 전에 앱에서 실제 보유 수량을 확인해 주세요")
    if failed and not args.dry_run:
        send_ops_alert_sync(f"⚠️ 대기 자금(단기채) {market} 확인 필요\n" + "\n".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
