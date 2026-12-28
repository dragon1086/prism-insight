#!/usr/bin/env python3
"""Run the B3 all-entries SHADOW worker for one market (KR or US). No orders.

OFF unless B3_AE_SHADOW_ENABLED=true (.env). Writes runtime/b3-ae-health-<market>.json
after every tick. KR and US run as separate processes (cores package isolation).
"""
import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def write_health(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".b3-ae-health-", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, sort_keys=True, default=str)
    os.replace(temporary, path)


def live_add_provider(market):
    """Each LIVE in-slot add runs in tools/run_micro_split_add.py (own market path isolation)."""
    import subprocess  # nosec B404 - fixed argv below, no shell

    from prism_core import micro_split_live

    argv = {"KR": "kr", "US": "us"}[market]  # only two fixed values reach the child argv
    command = [sys.executable, str(ROOT / "tools/run_micro_split_add.py"), "--market", argv]

    def live_add(campaign, decision, now):
        result = _live_add(campaign, decision, now)
        from prism_core.ops_alert import alert_order_errors, buy_rejection
        failure = (result.get("error") if result.get("status") == "ERROR"
                   else buy_rejection(result.get("broker")) if result.get("status") == "EXECUTED" else None)
        if failure:
            alert_order_errors("증액", market, [(campaign.get("symbol", "?"), failure)],
                               f"journalctl -u prism-b3-ae-shadow@{argv}")
        return result

    def _live_add(campaign, decision, now):
        if not micro_split_live.live_enabled(market):
            return {"status": "LIVE_OFF"}
        if not micro_split_live.plan_adds_enabled(market):
            return {"status": "ADDS_PAUSED"}
        payload = json.dumps({"campaign": campaign, "decision": decision, "now": now}, default=str)
        try:
            done = subprocess.run(  # nosec B603  # nosemgrep - static interpreter/script argv, data via stdin
                command, input=payload, capture_output=True, text=True, timeout=180, cwd=str(ROOT), check=False)
            lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
            return json.loads(lines[-1]) if lines else {"status": "ERROR", "error": done.stderr[-300:]}
        except Exception as error:  # noqa: BLE001 - one failed add never stops the loop
            return {"status": "ERROR", "error": f"{type(error).__name__}: {str(error)[:160]}"}
    return live_add


def late_stop_provider(market):
    """The sale of a stopped late-add leg runs in tools/run_micro_split_add.py, like the add that bought it."""
    import subprocess  # nosec B404 - fixed argv below, no shell

    if market not in ("KR", "US"):
        raise KeyError(market)
    argv = "us" if market == "US" else "kr"  # a constant picked by comparison: no caller data reaches the child argv
    command = [sys.executable, str(ROOT / "tools/run_micro_split_add.py"), "--market", argv]

    def late_stop(campaign, session, price, now):
        payload = json.dumps({"late_stop": True, "campaign": campaign, "session": str(session), "price": price,
                              "now": now}, default=str)
        try:
            done = subprocess.run(  # nosec B603  # nosemgrep - static interpreter/script argv, data via stdin
                command, input=payload, capture_output=True, text=True, timeout=180, cwd=str(ROOT), check=False)
            lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
            result = json.loads(lines[-1]) if lines else {"status": "ERROR", "error": done.stderr[-300:]}
        except Exception as error:  # noqa: BLE001 - one failed sale never stops the loop
            result = {"status": "ERROR", "error": f"{type(error).__name__}: {str(error)[:160]}"}
        if result.get("status") == "ERROR" or (result.get("status") == "SOLD" and not result.get("order_success")):
            from prism_core.ops_alert import alert_order_errors
            alert_order_errors("일부 매도", market,
                               [(campaign.get("symbol", "?"), result.get("order_status") or result.get("error"))],
                               f"journalctl -u prism-b3-ae-shadow@{argv}")
        return result
    return late_stop


def weight_cap_provider(market):
    """The session's weight cap pass runs in tools/run_weight_cap.py (own market path isolation, like an add)."""
    import subprocess  # nosec B404 - fixed argv below, no shell

    if market not in ("KR", "US"):
        raise KeyError(market)
    argv = "us" if market == "US" else "kr"  # a constant picked by comparison: no caller data reaches the child argv
    command = [sys.executable, str(ROOT / "tools/run_weight_cap.py"), "--market", argv]

    def weight_cap(session, now):
        done = subprocess.run(  # nosec B603  # nosemgrep - static interpreter/script argv, data via stdin
            command, input=json.dumps({"session": str(session)}), capture_output=True, text=True, timeout=300,
            cwd=str(ROOT), check=False)
        lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
        result = json.loads(lines[-1]) if lines else {"status": "ERROR", "error": done.stderr[-300:]}
        failed = [(sale.get("ticker", "?"), sale.get("order_status")) for sale in result.get("sales", [])
                  if sale.get("status") == "SOLD" and not sale.get("order_success")]
        if failed or result.get("status") == "ERROR":
            from prism_core.ops_alert import alert_order_errors
            alert_order_errors("일부 매도", market, failed or [("-", result.get("error"))],
                               f"journalctl -u prism-b3-ae-shadow@{argv}")
        return result
    return weight_cap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=["kr", "us"], required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from observability import b3_ae_capture
    from prism_core.b3_ae_shadow import B3AeShadowStore
    from prism_core.b3_ae_worker import B3AeWorker, kr_providers, us_providers, utc_now

    market = args.market.upper()
    health = ROOT / f"runtime/b3-ae-health-{args.market}.json"
    worker = None
    while True:
        try:
            from prism_core import micro_split_live
            if not (b3_ae_capture.enabled() or micro_split_live.live_enabled(market)):
                result = dict(contract="b3-ae-worker-v1", market=market, at=utc_now(), status="OFF", rows=[])
            else:
                if worker is None:
                    path = b3_ae_capture.store_path()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    providers = kr_providers() if market == "KR" else us_providers()
                    providers["live_add"] = live_add_provider(market)
                    providers["weight_cap"] = weight_cap_provider(market)
                    providers["late_stop"] = late_stop_provider(market)
                    worker = B3AeWorker(market, store=B3AeShadowStore(path),
                                        holdings_db=os.getenv("STOCK_TRACKING_DB") or ROOT / "stock_tracking_db.sqlite",
                                        providers=providers)
                result = worker.once()
        except Exception as error:  # noqa: BLE001 - keep the SHADOW loop alive, record the failure
            result = dict(contract="b3-ae-worker-v1", market=market, at=utc_now(), status="ERROR",
                          error_type=type(error).__name__, detail=str(error)[:200], rows=[])
        write_health(health, result)
        print(json.dumps(result, sort_keys=True, default=str), flush=True)
        if args.once:
            return 2 if result["status"] == "ERROR" else 0
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            # systemd stops the unit with SIGINT; between ticks that is a clean stop, not a crash.
            # A stop during a tick still raises, so an interrupted step stays visible.
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
