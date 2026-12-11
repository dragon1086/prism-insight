"""Refresh the local ETF database used by the Telegram /etf assistant.

    python tools/sync_etf_universe.py --market kr      # every KR ETF/ETN (about 10 minutes)
    python tools/sync_etf_universe.py --market us      # every US ETP + up to 200 SEC N-PORT funds

Read-only quotations only (no orders). A failed or thin run keeps the previous snapshot.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("PRISM_DISABLE_SIGNAL_PUBLISH", "1")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=("kr", "us"), required=True)
    parser.add_argument("--limit", type=int, default=None, help="only the first N products (smoke runs)")
    parser.add_argument("--sec-max", type=int, default=200, help="US: N-PORT lookups per run (0 = skip SEC)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    from dotenv import load_dotenv

    # SEC_USER_AGENT (the declared SEC contact) and KIS settings live in .env, as for the batch jobs.
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    from prism_core import etf_universe

    conn = etf_universe.connect()
    try:
        if args.market == "kr":
            result = etf_universe.sync_kr(conn, limit=args.limit)
        else:
            result = etf_universe.sync_us(conn, limit=args.limit, sec_max=args.sec_max)
    except Exception as e:  # noqa: BLE001 - logged for the ops log; previous snapshot stays
        logging.error("[ETF_SYNC] market=%s failed: %s", args.market, e)
        return 1
    finally:
        conn.close()
    logging.info("[ETF_SYNC] market=%s %s", args.market, result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
