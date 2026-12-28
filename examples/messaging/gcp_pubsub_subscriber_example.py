#!/usr/bin/env python3
"""
PRISM-INSIGHT Trading Signal Subscriber (GCP Pub/Sub Auto-Trading Integration)

Running this script will receive buy/sell signals published by PRISM-INSIGHT
in real-time via GCP Pub/Sub and execute actual auto-trading.

Supported Markets:
    - KR (Korea): 09:00-15:30 KST, using domestic_stock_trading module
    - US (USA): 09:30-16:00 EST, using us_stock_trading module

Usage:
    1. Install google-cloud-pubsub package
       pip install google-cloud-pubsub

    2. Configure .env file (or pass via environment variables/options)
       GCP_PROJECT_ID=your-project-id
       GCP_PUBSUB_SUBSCRIPTION_ID=prism-trading-signals-sub
       GCP_CREDENTIALS_PATH=/path/to/service-account-key.json

    3. Run script
       python examples/messaging/gcp_pubsub_subscriber_example.py

Options:
    --log-file: Specify log file path (default: logs/subscriber_YYYYMMDD.log)
    --dry-run: Run simulation only without actual trading

Signals: BUY (sized by position_fraction of one slot), ADD (micro-split add: buys delta_fraction of
one slot for a ticker already held, capped at PRISM's new allocation and one slot, once per
signal_id; kill switch SUBSCRIBER_FOLLOW_ADDS=false, ledger SUBSCRIBER_ADD_LEDGER, default
runtime/subscriber_add_signals.jsonl; for a pyramid row the target is the ticker total, up to 3
slots), SELL (sell_fraction when sent, else sell_denominator), TRIM (partial sale of a position that
stays open: sells floor(our holding x sell_fraction), once per signal_id), EVENT (log only). Unknown
types are logged and acked without an order. An ADD with above_slot (bought on top of a full slot) buys
delta_fraction of one slot as it is, and a TRIM with add_signal_id sells only when that ADD was bought here.

Note:
    In demo mode, if signals arrive during off-market hours,
    market orders will be automatically executed at the next trading day's market open:
    - KR: Next trading day 09:05 KST
    - US: Next trading day 09:35 EST (23:35 KST)
"""
import os
import sys
import json
import logging
import argparse
import asyncio
import threading
import importlib.util
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

# Project root path
PROJECT_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Load .env file
try:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:
    pass


# ============================================================
# Scheduling Utilities
# ============================================================

def get_trading_mode() -> str:
    """Check trading mode from kis_devlp.yaml (demo/real)"""
    try:
        import yaml
        config_path = PROJECT_ROOT / "trading" / "config" / "kis_devlp.yaml"
        with open(config_path, encoding="UTF-8") as f:
            cfg = yaml.load(f, Loader=yaml.SafeLoader)
        return cfg.get("default_mode", "real")
    except Exception:
        return "real"


def is_market_hours(market: str = "KR") -> bool:
    """
    Check if current time is during regular market hours

    Args:
        market: "KR" (Korea) or "US" (USA)

    Returns:
        bool: Whether market is open
    """
    if market == "US":
        return is_us_market_hours()

    # Korea: 09:00~15:30 KST (KRX_SESSION_OVERRIDE moves it on special days, e.g. exam day)
    from prism_core.time_windows import regular_session
    now = datetime.now()
    market_open, market_close = regular_session(now.date())
    return market_open <= now.time() <= market_close


_US_CMD_MODULE = None


def _us_check_market_day():
    """Load prism-us/check_market_day.py under a distinct module name via importlib,
    WITHOUT inserting prism-us onto sys.path. Inserting it would shadow the
    repo-root `trading` package (prism-us has its own trading/ dir) and break KR
    order execution. There is also a name collision with the repo-root
    check_market_day.py (KR), so we load the US one explicitly by path. Cached."""
    global _US_CMD_MODULE
    if _US_CMD_MODULE is None:
        import importlib.util
        _spec = importlib.util.spec_from_file_location(
            "us_check_market_day", str(PROJECT_ROOT / "prism-us" / "check_market_day.py"))
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _US_CMD_MODULE = _mod
    return _US_CMD_MODULE


def is_us_market_hours() -> bool:
    """Check if current time is during US market hours (09:30~16:00 EST, trading days only)"""
    try:
        # Use prism-us/check_market_day.py via importlib, without polluting sys.path
        # (avoids shadowing the repo-root `trading` package).
        return _us_check_market_day().is_market_open()
    except Exception:
        # fallback: calculate directly with pytz
        try:
            import pytz
            us_eastern = pytz.timezone('US/Eastern')
            now_est = datetime.now(us_eastern)

            # Check weekend (EST timezone)
            if now_est.weekday() >= 5:
                return False

            current_time = now_est.time()
            market_open = time(9, 30)
            market_close = time(16, 0)
            return market_open <= current_time <= market_close
        except ImportError:
            # If pytz is also unavailable, approximate calculation based on KST
            now = datetime.now()
            if now.weekday() >= 5:  # Weekend
                return False
            now_time = now.time()
            return now_time >= time(23, 30) or now_time <= time(6, 0)


def is_market_day_check() -> bool:
    """Check if it's a trading day (using check_market_day.py)"""
    try:
        from check_market_day import is_market_day
        return is_market_day()
    except ImportError:
        # fallback: only check weekends
        return datetime.now().weekday() < 5


def get_next_market_open(market: str = "KR") -> datetime:
    """
    Calculate next trading day's market open time

    Args:
        market: "KR" (Korea) or "US" (USA)

    Returns:
        datetime: Next trading day's market open time
    """
    if market == "US":
        return get_next_us_market_open()

    # Korea: Next trading day 09:05 KST
    now = datetime.now()
    next_day = now + timedelta(days=1)

    # Find next trading day (search up to 7 days)
    for _ in range(7):
        # Skip weekends
        if next_day.weekday() >= 5:
            next_day += timedelta(days=1)
            continue

        # Check holidays (using is_market_day_check)
        try:
            from check_market_day import is_market_day
            from holidays.countries import KR

            # Check if the date is a trading day
            kr_holidays = KR()
            if next_day.date() in kr_holidays:
                next_day += timedelta(days=1)
                continue
            # Check Labor Day
            if next_day.month == 5 and next_day.day == 1:
                next_day += timedelta(days=1)
                continue
        except ImportError:
            pass

        # Found trading day
        break

    # Set to 09:05 (stabilization time after market open)
    return next_day.replace(hour=9, minute=5, second=0, microsecond=0)


def get_next_us_market_open() -> datetime:
    """
    Calculate next US trading day's market open time (09:35 EST -> convert to KST)

    Returns:
        datetime: Next US trading day's market open time (KST)
    """
    try:
        # Use prism-us/check_market_day.py via importlib, without polluting sys.path.
        _cmd = _us_check_market_day()
        get_next_trading_day, EST, KST = _cmd.get_next_trading_day, _cmd.EST, _cmd.KST
        next_trading_day = get_next_trading_day()
        if next_trading_day:
            import pytz
            # Set to 09:35 EST (stabilization time after market open)
            market_open_est = datetime.combine(next_trading_day, time(9, 35))
            market_open_est = EST.localize(market_open_est)

            # Convert to KST
            market_open_kst = market_open_est.astimezone(KST)
            return market_open_kst.replace(tzinfo=None)  # Return naive datetime

    except Exception:
        pass

    # fallback: calculate directly with pytz
    try:
        import pytz
        us_eastern = pytz.timezone('US/Eastern')
        kst = pytz.timezone('Asia/Seoul')

        now_est = datetime.now(us_eastern)
        next_day_est = now_est + timedelta(days=1)

        # Find next trading day (search up to 7 days)
        for _ in range(7):
            if next_day_est.weekday() >= 5:
                next_day_est += timedelta(days=1)
                continue
            break

        # Set to 09:35 EST
        market_open_est = next_day_est.replace(hour=9, minute=35, second=0, microsecond=0)
        market_open_kst = market_open_est.astimezone(kst)
        return market_open_kst.replace(tzinfo=None)

    except ImportError:
        # If pytz is also unavailable, approximate calculation (EST + 14 hours = KST)
        now = datetime.now()
        next_day = now + timedelta(days=1)

        for _ in range(7):
            if next_day.weekday() >= 5:
                next_day += timedelta(days=1)
                continue
            break

        # 23:35 KST (next day 09:35 EST)
        return next_day.replace(hour=23, minute=35, second=0, microsecond=0)


class ScheduledOrderManager:
    """
    Scheduled Order Manager

    Stores signals received during off-market hours in demo mode
    and executes them automatically at the next trading day's market open.
    """

    def __init__(self, storage_path: Path = None, logger: logging.Logger = None):
        self.storage_path = storage_path or (PROJECT_ROOT / "logs" / "scheduled_orders.json")
        self.logger = logger or logging.getLogger("scheduled_orders")
        self.orders: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        # Load saved scheduled orders
        self._load_orders()

    def _load_orders(self):
        """Load scheduled orders from file"""
        try:
            if self.storage_path.exists():
                with open(self.storage_path, 'r', encoding='utf-8') as f:
                    self.orders = json.load(f)
                if self.orders:
                    self.logger.info(f"📋 Loaded {len(self.orders)} scheduled orders")
        except Exception as e:
            self.logger.error(f"Failed to load scheduled orders: {e}")
            self.orders = []

    def _save_orders(self):
        """Save scheduled orders to file"""
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.storage_path, 'w', encoding='utf-8') as f:
                json.dump(self.orders, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.error(f"Failed to save scheduled orders: {e}")

    def add_order(self, signal: Dict[str, Any], signal_type: str = "BUY", market: str = "KR") -> bool:
        """
        Add scheduled order

        Args:
            signal: Signal data dictionary
            signal_type: "BUY" or "SELL" (default: "BUY" - backward compatibility)
            market: "KR" or "US" (default: "KR" - backward compatibility)
        """
        with self._lock:
            order = {
                "signal": signal,
                "signal_type": signal_type,
                "market": market,
                "scheduled_at": datetime.now().isoformat(),
                "execute_after": get_next_market_open(market).isoformat(),
                "status": "pending"
            }
            self.orders.append(order)
            self._save_orders()

            ticker = signal.get("ticker", "")
            company_name = signal.get("company_name", "")
            execute_time = get_next_market_open(market).strftime("%Y-%m-%d %H:%M")

            action_type = "BUY" if signal_type == "BUY" else "SELL"
            market_label = "🇺🇸 US" if market == "US" else "🇰🇷 KR"
            self.logger.info(f"⏰ Scheduled order registered: [{market_label}] {company_name}({ticker}) [{action_type}] -> scheduled for {execute_time}")
            return True

    def get_pending_orders(self) -> List[Dict[str, Any]]:
        """Get pending orders"""
        with self._lock:
            now = datetime.now()
            pending = []
            for order in self.orders:
                if order["status"] == "pending":
                    execute_after = datetime.fromisoformat(order["execute_after"])
                    if now >= execute_after:
                        pending.append(order)
            return pending

    def mark_executed(self, order: Dict[str, Any], success: bool, message: str = ""):
        """Mark order as executed"""
        with self._lock:
            order["status"] = "executed" if success else "failed"
            order["executed_at"] = datetime.now().isoformat()
            order["result_message"] = message
            self._save_orders()

    def clear_old_orders(self, days: int = 7):
        """Clean up old orders"""
        with self._lock:
            cutoff = datetime.now() - timedelta(days=days)
            original_count = len(self.orders)
            self.orders = [
                o for o in self.orders
                if o["status"] == "pending" or
                   datetime.fromisoformat(o.get("executed_at", o["scheduled_at"])) > cutoff
            ]
            removed = original_count - len(self.orders)
            if removed > 0:
                self._save_orders()
                self.logger.info(f"🗑️ Cleaned up {removed} old orders")

    def start_scheduler(self, execute_callback):
        """Start background scheduler"""
        def scheduler_loop():
            self.logger.info("🕐 Scheduled order scheduler started (KR/US markets supported)")
            while not self._stop_event.is_set():
                try:
                    # Check every minute
                    if self._stop_event.wait(60):
                        break

                    # Get pending orders
                    pending_orders = self.get_pending_orders()
                    for order in pending_orders:
                        signal = order["signal"]
                        signal_type = order.get("signal_type", "BUY")
                        market = order.get("market", "KR")
                        ticker = signal.get("ticker", "")
                        company_name = signal.get("company_name", "")

                        # Check if market is open for this market
                        if not is_market_hours(market):
                            continue

                        action_type = "BUY" if signal_type == "BUY" else "SELL"
                        market_label = "🇺🇸 US" if market == "US" else "🇰🇷 KR"
                        self.logger.info(f"🚀 Executing scheduled order: [{market_label}] {company_name}({ticker}) [{action_type}]")

                        try:
                            result = execute_callback(order)
                            success = result.get("success", False)
                            message = result.get("message", "")
                            self.mark_executed(order, success, message)

                            if success:
                                self.logger.info(f"✅ Scheduled order succeeded: [{market_label}] {company_name}({ticker})")
                            else:
                                self.logger.error(f"❌ Scheduled order failed: [{market_label}] {company_name}({ticker}) - {message}")
                        except Exception as e:
                            self.mark_executed(order, False, str(e))
                            self.logger.error(f"❌ Scheduled order execution error: {e}")

                    # Clean up old orders daily at midnight
                    if datetime.now().hour == 0 and datetime.now().minute < 2:
                        self.clear_old_orders()

                except Exception as e:
                    self.logger.error(f"Scheduler error: {e}")

            self.logger.info("🕐 Scheduled order scheduler stopped")

        self._scheduler_thread = threading.Thread(target=scheduler_loop, daemon=True)
        self._scheduler_thread.start()

    def stop_scheduler(self):
        """Stop scheduler"""
        self._stop_event.set()
        if self._scheduler_thread:
            self._scheduler_thread.join(timeout=5)


# Global scheduler manager (will be initialized in main)
scheduled_order_manager: Optional[ScheduledOrderManager] = None


def load_us_stock_trading_class():
    """Load prism-us trading module without colliding with root trading package."""
    module_path = PROJECT_ROOT / "prism-us" / "trading" / "us_stock_trading.py"
    spec = importlib.util.spec_from_file_location("prism_us_stock_trading", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load US trading module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.USStockTrading


def setup_logging(log_file: str = None) -> logging.Logger:
    """Configure logging"""
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(exist_ok=True)

    if log_file:
        log_path = Path(log_file)
    else:
        log_path = log_dir / f"subscriber_{datetime.now().strftime('%Y%m%d')}.log"

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path, encoding='utf-8')
        ]
    )

    logger = logging.getLogger("subscriber")
    logger.info(f"Log file: {log_path}")

    return logger


def _position_fraction(signal: Dict[str, Any]) -> float:
    """Slot fraction of a BUY (micro-split / pilot entries are < 1.0); 1.0 if absent or invalid."""
    try:
        fraction = float(signal.get("position_fraction", 1) or 1)
    except (TypeError, ValueError):
        return 1.0
    return fraction if 0 < fraction <= 1 else 1.0


DEFAULT_MAX_SIGNAL_AGE_MINUTES = 30.0


def _max_signal_age_minutes() -> Optional[float]:
    """Stale-signal cutoff from SUBSCRIBER_MAX_SIGNAL_AGE_MINUTES; None disables the guard."""
    raw = os.getenv("SUBSCRIBER_MAX_SIGNAL_AGE_MINUTES", "").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return None
    try:
        value = float(raw) if raw else DEFAULT_MAX_SIGNAL_AGE_MINUTES
    except ValueError:
        value = DEFAULT_MAX_SIGNAL_AGE_MINUTES
    return value if value > 0 else None


def _stale_signal_age(publish_time, now: Optional[datetime] = None) -> Optional[float]:
    """Minutes since publish when older than the cutoff, else None.

    Pub/Sub keeps unacked messages for days, so a subscriber that was down replays
    old BUY/SELL signals on restart, unordered and at stale prices.
    """
    limit = _max_signal_age_minutes()
    if limit is None or publish_time is None:
        return None
    now = now or datetime.now(publish_time.tzinfo)
    age = (now - publish_time).total_seconds() / 60
    return age if age > limit else None


# ============================================================
# ADD signals (micro-split in-slot adds, 2026-10-05)
# ============================================================
# PRISM starts a micro-split position at 30-80% of one slot (BUY position_fraction) and adds up
# to one slot when an add scenario is confirmed. Each add is published as type "ADD" with
# delta_fraction (of one slot, same basis as position_fraction). We buy up to PRISM's new allocation
# x our own one-slot amount (2026-11-14: the gap, not only the delta, so whole-share rounding of the
# entry is made up), only for a ticker we already hold, never above that allocation, and at most
# once per signal_id (claimed in a local ledger before any order).

ADD_LEDGER_ENV = "SUBSCRIBER_ADD_LEDGER"
_ALLOCATION_TOLERANCE = 0.011  # rounding slack between delta_fraction and after - before
_ABOVE_SLOT_MAX = 1.5  # an above_slot ADD may lift a row over one slot, never over this


def _follow_adds_enabled() -> bool:
    """Kill switch SUBSCRIBER_FOLLOW_ADDS (default on, user decision 2026-10-05)."""
    return os.getenv("SUBSCRIBER_FOLLOW_ADDS", "true").strip().lower() not in ("0", "false", "no", "off")


def _add_ledger_path() -> Path:
    return Path(os.getenv(ADD_LEDGER_ENV) or PROJECT_ROOT / "runtime" / "subscriber_add_signals.jsonl")


def _add_seen(signal_id: str, path: Optional[Path] = None) -> bool:
    """True when this ADD signal id was already claimed (restart / Pub/Sub redelivery)."""
    path = path or _add_ledger_path()
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("signal_id") == signal_id:
            return True
    return False


def _add_bought(signal_id: str, path: Optional[Path] = None) -> bool:
    """True when the ADD with this signal id was ordered here (its result line says success, not skipped)."""
    path = path or _add_ledger_path()
    if not signal_id or not path.exists():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (isinstance(row, dict) and row.get("signal_id") == signal_id and row.get("phase") == "result"
                and row.get("success") and not row.get("skipped")):
            return True
    return False


def _add_record(row: Dict[str, Any], path: Optional[Path] = None) -> None:
    """Append one ledger line durably (fsync) before the order is placed / after it returns."""
    path = path or _add_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _add_fields(signal: Dict[str, Any]):
    """(fields, None) for a well-formed ADD, else (None, reason)."""
    signal_id = str(signal.get("signal_id") or "").strip()
    if not signal_id:
        return None, "missing signal_id"
    try:
        before = float(signal.get("allocation_before"))
        after = float(signal.get("allocation_after"))
        delta = float(signal.get("delta_fraction"))
        limit = float(signal.get("limit_price") or signal.get("price"))
    except (TypeError, ValueError):
        return None, "invalid allocation or price fields"
    above = signal.get("above_slot") is True  # bought on top of the slot (PRISM's late add)
    top = _ABOVE_SLOT_MAX if above else 1.0
    if not (0 < delta <= 1 and 0 <= before < after <= top + 1e-9 and limit > 0):
        return None, f"allocation out of range (before={before}, after={after}, delta={delta}, price={limit})"
    if abs((after - before) - delta) > _ALLOCATION_TOLERANCE:
        return None, f"inconsistent allocation (after-before={after - before:.4f}, delta={delta:.4f})"
    return {"signal_id": signal_id, "before": before, "after": min(after, top), "delta": delta,
            "limit_price": limit, "above_slot": above}, None


def _ticker_target(signal: Dict[str, Any], row_after: float):
    """(PRISM's allocation of the whole ticker after this add, rows held) in slots.

    Since 2026-11-08 a ticker can hold up to 3 pyramid rows, each micro-split, and the broker only
    shows the ticker total. The ADD then carries ticker_allocation_after and ticker_rows; an older
    signal (or an invalid value) falls back to the row itself: (allocation_after, 1).
    """
    try:
        total, rows = float(signal.get("ticker_allocation_after")), int(signal.get("ticker_rows"))
    except (TypeError, ValueError):
        return row_after, 1
    if not (1 <= rows <= 3 and row_after <= total + 1e-9 and total <= rows + 1e-9):
        return row_after, 1
    return total, rows


def plan_add_amount(*, unit_amount: float, allocation_after: float,
                    held_quantity: int, price: float, market: str = "KR", slot_rows: int = 1):
    """(order amount, None) or (0, reason) for an ADD.

    amount = target - held value (the gap, not only delta x slot: since 2026-11-14 an add also
    makes up the whole-share rounding of earlier orders), where slot is our one-slot amount, target =
    min(allocation_after, slot_rows) x slot and the held value (whole ticker) is valued at the add
    price. allocation_after is the ticker total when PRISM holds pyramid rows (slot_rows > 1). A
    holding already at or above PRISM's new allocation (e.g. a legacy full-slot entry) buys nothing.
    """
    slot = float(unit_amount or 0)
    if slot <= 0 or price <= 0:
        return 0, "one-slot amount or price unavailable"
    held_value = max(int(held_quantity or 0), 0) * price
    room = min(allocation_after, max(int(slot_rows), 1)) * slot - held_value
    if room < price:
        return 0, f"holding already at PRISM's allocation (held {held_value:,.2f} of target {allocation_after:.0%})"
    amount = int(room) if market != "US" else int(room * 100) / 100
    return amount, None


def _held_quantity(trading, ticker: str) -> Optional[int]:
    """Broker holding; None when the balance query is not authoritative."""
    checked = getattr(trading, "get_holding_quantity_checked", None)
    if callable(checked):
        status, quantity = checked(ticker)
        return None if status == "UNKNOWN" else int(quantity or 0)
    return int(trading.get_holding_quantity(ticker) or 0)


class _USTradingContext:
    """Async context for the US trader (KR uses trading.domestic_stock_trading.AsyncTradingContext)."""

    async def __aenter__(self):
        return load_us_stock_trading_class()()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _open_trading(market: str):
    if market == "US":
        return _USTradingContext()
    from trading.domestic_stock_trading import AsyncTradingContext
    return AsyncTradingContext()


def _send_alert(text: str) -> None:
    try:
        from tools.subscriber_healthcheck import send_alert
        send_alert(text)
    except Exception as alert_err:  # noqa: BLE001 - alerting never blocks signal handling
        logging.getLogger("subscriber").error(f"[ADD] Could not send alert: {alert_err}")


async def follow_add_signal(signal: Dict[str, Any], logger: logging.Logger, *, dry_run: bool = False,
                            open_trading=None, alert=None, market_open=None,
                            ledger_path: Optional[Path] = None) -> Dict[str, Any]:
    """Mirror one PRISM ADD signal on our account (see the section comment for the rules)."""
    market = signal.get("market", "KR")
    ticker, company_name = signal.get("ticker", ""), signal.get("company_name", "")
    notify = alert or _send_alert

    def skip(reason, *, send=True):
        note = f"[ADD_SKIP] {market} {company_name}({ticker}) {reason} - no order"
        logger.warning(note)
        if send:
            notify(f"⚠️ {note}")
        return {"success": False, "skipped": True, "message": reason}

    if not _follow_adds_enabled():
        return skip("SUBSCRIBER_FOLLOW_ADDS is off", send=False)
    fields, problem = _add_fields(signal)
    if problem:
        return skip(problem)
    if _add_seen(fields["signal_id"], ledger_path):
        logger.info(f"[ADD_DUPLICATE] {market} {company_name}({ticker}) signal {fields['signal_id']} already handled")
        return {"success": True, "skipped": True, "message": "duplicate signal"}
    if not (market_open or is_market_hours)(market):
        return skip("outside regular market hours (adds are intraday only)")
    if dry_run:
        logger.info(f"🔸 [DRY-RUN] Add skipped: {market} {company_name}({ticker}) +{fields['delta']:.0%} of one slot "
                    f"({fields['before']:.0%} -> {fields['after']:.0%}) @ {fields['limit_price']:,.2f}")
        return {"success": True, "skipped": True, "message": "dry-run"}

    # Claim before any broker call: a crash or redelivery after this line never orders twice.
    _add_record({"signal_id": fields["signal_id"], "phase": "claimed", "market": market, "ticker": ticker,
                 "delta": fields["delta"], "at": datetime.now().isoformat()}, ledger_path)
    amount = 0
    try:
        async with (open_trading or _open_trading)(market) as trading:
            held = await asyncio.to_thread(_held_quantity, trading, ticker)
            if held is None:
                result = skip("holding query failed (not authoritative)")
            elif held <= 0:
                result = skip("not held here (an ADD never opens a new position)")
            else:
                if fields["above_slot"]:
                    # On top of the slot: the delta itself. The gap to a target would undercount it, because
                    # the holding is valued at today's price, far above the cost the allocation is counted at.
                    room = float(trading.buy_amount or 0) * fields["delta"]
                    amount = int(room) if market != "US" else int(room * 100) / 100
                    why = None if amount >= fields["limit_price"] else "add below one share"
                    amount = amount if why is None else 0
                else:
                    target, rows = _ticker_target(signal, fields["after"])
                    amount, why = plan_add_amount(unit_amount=trading.buy_amount,
                                                  allocation_after=target, held_quantity=held,
                                                  price=fields["limit_price"], market=market, slot_rows=rows)
                if not amount:
                    result = skip(why)
                elif market == "US":
                    result = await trading.async_buy_stock(ticker=ticker, buy_amount=amount,
                                                           limit_price=fields["limit_price"], strict_budget=True)
                else:
                    result = await trading.async_buy_stock(stock_code=ticker, buy_amount=amount,
                                                           limit_price=int(fields["limit_price"]), strict_budget=True)
                if amount and not result.get("success"):
                    notify(f"❌ [ADD_FAILED] {market} {company_name}({ticker}) {result.get('message', '')}")
                elif amount:
                    logger.info(f"✅ Add order placed: {market} {company_name}({ticker}) amount {amount:,.2f} "
                                f"(+{fields['delta']:.0%} of one slot) - {result.get('message', '')}")
    except Exception as error:  # noqa: BLE001 - one failed add never stops the subscriber
        logger.error(f"Error during add execution: {error}", exc_info=True)
        notify(f"❌ [ADD_FAILED] {market} {company_name}({ticker}) {type(error).__name__}: {error}")
        result = {"success": False, "message": str(error)}
    _add_record({"signal_id": fields["signal_id"], "phase": "result", "success": bool(result.get("success")),
                 "skipped": bool(result.get("skipped")), "message": str(result.get("message", ""))[:200],
                 "at": datetime.now().isoformat()}, ledger_path)
    return result


def _sell_fraction(signal: Dict[str, Any]) -> Optional[float]:
    try:
        value = float(signal.get("sell_fraction"))
    except (TypeError, ValueError):
        return None
    return value if 0 < value < 1 else None


def partial_sell_quantity(holding: int, sell_denominator: int, sell_fraction: Optional[float] = None) -> int:
    """Shares to sell for one row of several: floor(holding x sell_fraction) when PRISM sent its exact
    share (micro-split pyramid rows, 2026-11-08), else holding // sell_denominator (older signals)."""
    if sell_fraction is not None and 0 < sell_fraction < 1:
        return int(holding * sell_fraction + 1e-9)
    return holding // sell_denominator


async def follow_trim_signal(signal: Dict[str, Any], logger: logging.Logger, *, dry_run: bool = False, sell=None,
                             market_open=None, ledger_path: Optional[Path] = None) -> Dict[str, Any]:
    """Mirror one PRISM TRIM: PRISM sold part of a position and keeps the rest.

    Sells floor(our holding x sell_fraction), nothing under one share, in regular hours only and once per
    signal_id (the ADD ledger). A payload without a usable fraction places no order: a TRIM never sells all.
    """
    market = signal.get("market", "KR")
    ticker, company_name = signal.get("ticker", ""), signal.get("company_name", "")
    signal_id, fraction = str(signal.get("signal_id") or "").strip(), _sell_fraction(signal)

    def skip(reason):
        logger.warning(f"[TRIM_SKIP] {market} {company_name}({ticker}) {reason} - no order")
        return {"success": False, "skipped": True, "message": reason}

    if not signal_id or fraction is None:
        return skip("missing signal_id or sell_fraction")
    # A TRIM that sells one ADD's shares (PRISM's late add stopped out) is ours only if we bought that ADD.
    if signal.get("add_signal_id") and not _add_bought(str(signal["add_signal_id"]), ledger_path):
        return skip("the ADD this TRIM sells was not bought here")
    if _add_seen(signal_id, ledger_path):
        logger.info(f"[TRIM_DUPLICATE] {market} {company_name}({ticker}) signal {signal_id} already handled")
        return {"success": True, "skipped": True, "message": "duplicate signal"}
    if not (market_open or is_market_hours)(market):
        return skip("outside regular market hours (the final sell closes the rest)")
    if dry_run:
        logger.info(f"🔸 [DRY-RUN] Trim skipped: {market} {company_name}({ticker}) {fraction:.1%} of the holding")
        return {"success": True, "skipped": True, "message": "dry-run"}
    # Claim before any broker call: a crash or redelivery after this line never sells twice.
    _add_record({"signal_id": signal_id, "phase": "claimed", "type": "TRIM", "market": market, "ticker": ticker,
                 "sell_fraction": fraction, "at": datetime.now().isoformat()}, ledger_path)
    price = signal.get("price")
    # Any denominator above 1 selects the partial path; the fraction sizes the order.
    if market == "US":
        return await (sell or execute_us_sell_trade)(ticker, company_name, logger, sell_denominator=2,
                                                     limit_price=float(price) if price else None,
                                                     sell_fraction=fraction)
    return await (sell or execute_sell_trade)(ticker, company_name, logger, sell_denominator=2,
                                              limit_price=int(price) if price else None, sell_fraction=fraction)


async def execute_buy_trade(ticker: str, company_name: str, logger: logging.Logger, limit_price: Optional[int] = None,
                            position_fraction: float = 1.0) -> Dict[str, Any]:
    """Execute actual buy order (async)

    Args:
        ticker: Stock code
        company_name: Company name for logging
        logger: Logger instance
        limit_price: Limit price for reserved orders (required for off-hours trading)
    """
    try:
        from trading.domestic_stock_trading import AsyncTradingContext

        async with AsyncTradingContext() as trading:
            # Get current price for limit_price if not provided (needed for reserved orders)
            effective_limit_price = limit_price
            if not effective_limit_price:
                price_info = trading.get_current_price(ticker)
                if price_info:
                    effective_limit_price = int(price_info['current_price'])

            buy_amount = int(trading.buy_amount * position_fraction) if position_fraction < 1 else None
            trade_result = await trading.async_buy_stock(stock_code=ticker, buy_amount=buy_amount,
                                                         limit_price=effective_limit_price)

        if trade_result['success']:
            logger.info(f"✅ Actual buy successful: {company_name}({ticker}) - {trade_result['message']}")
        else:
            logger.error(f"❌ Actual buy failed: {company_name}({ticker}) - {trade_result['message']}")

        return trade_result

    except ImportError as e:
        logger.error(f"Trading module import failed: {e}")
        return {"success": False, "message": f"Import error: {e}"}
    except Exception as e:
        logger.error(f"Error during buy execution: {e}", exc_info=True)
        return {"success": False, "message": str(e)}


async def execute_sell_trade(ticker: str, company_name: str, logger: logging.Logger, limit_price: Optional[int] = None, sell_denominator: int = 1,
                             sell_fraction: Optional[float] = None) -> Dict[str, Any]:
    """Execute actual sell order (async)

    Args:
        ticker: Stock code
        company_name: Company name for logging
        logger: Logger instance
        limit_price: Limit price for reserved orders (required for off-hours trading)
        sell_denominator: Portion of the position to sell so a partial
            (pyramiding) exit on the source account is mirrored here. We sell
            floor(our_holding / sell_denominator); 1 (default) sells the whole
            position (unchanged behavior). A larger denominator means the source
            trimmed one lot of several, so we trim the same fraction instead of
            full-liquidating.
    """
    try:
        from trading.domestic_stock_trading import AsyncTradingContext

        async with AsyncTradingContext() as trading:
            # Get current price for limit_price if not provided (needed for reserved orders)
            effective_limit_price = limit_price
            if not effective_limit_price:
                price_info = trading.get_current_price(ticker)
                if price_info:
                    effective_limit_price = int(price_info['current_price'])

            # Mirror a partial (pyramiding) exit: sell only our proportional share.
            sell_quantity = None  # None => full-position sell (unchanged behavior)
            if sell_denominator and sell_denominator > 1:
                holding = await asyncio.to_thread(trading.get_holding_quantity, ticker)
                sell_quantity = partial_sell_quantity(holding, sell_denominator, sell_fraction)
                if sell_quantity < 1:
                    # Our position is too small for this fraction to round to a
                    # share. Keep it — the source's final full sweep (denominator
                    # 1) will close the remainder. Not a failure.
                    logger.info(
                        f"⏭️ Partial sell skipped: {company_name}({ticker}) "
                        f"holding {holding} / denom {sell_denominator} < 1 share; keeping for final sweep"
                    )
                    return {"success": True, "message": f"partial sell skipped (holding {holding}/{sell_denominator} < 1 share)"}
                logger.info(
                    f"➗ Partial (pyramiding) sell: {company_name}({ticker}) "
                    f"{sell_quantity} of {holding} shares (denom {sell_denominator})"
                )

            trade_result = await trading.async_sell_stock(stock_code=ticker, limit_price=effective_limit_price, quantity=sell_quantity)

        if trade_result['success']:
            logger.info(f"✅ Actual sell successful: {company_name}({ticker}) - {trade_result['message']}")
        else:
            logger.error(f"❌ Actual sell failed: {company_name}({ticker}) - {trade_result['message']}")

        return trade_result

    except ImportError as e:
        logger.error(f"Trading module import failed: {e}")
        return {"success": False, "message": f"Import error: {e}"}
    except Exception as e:
        logger.error(f"Error during sell execution: {e}", exc_info=True)
        return {"success": False, "message": str(e)}


async def execute_us_buy_trade(ticker: str, company_name: str, logger: logging.Logger, limit_price: Optional[float] = None,
                               position_fraction: float = 1.0) -> Dict[str, Any]:
    """Execute actual US stock buy order (async)

    Args:
        ticker: Stock ticker symbol
        company_name: Company name for logging
        logger: Logger instance
        limit_price: Limit price in USD for reserved orders (required for off-hours trading)
    """
    try:
        USStockTrading = load_us_stock_trading_class()

        trading = USStockTrading()

        # Get current price for limit_price if not provided (needed for reserved orders)
        effective_limit_price = limit_price
        if not effective_limit_price:
            price_info = trading.get_current_price(ticker)
            if price_info:
                effective_limit_price = price_info['current_price']

        buy_amount = round(trading.buy_amount * position_fraction, 2) if position_fraction < 1 else None
        trade_result = await trading.async_buy_stock(ticker=ticker, buy_amount=buy_amount,
                                                     limit_price=effective_limit_price)

        if trade_result['success']:
            logger.info(f"✅ 🇺🇸 US buy successful: {company_name}({ticker}) - {trade_result['message']}")
        else:
            logger.error(f"❌ 🇺🇸 US buy failed: {company_name}({ticker}) - {trade_result['message']}")

        return trade_result

    except ImportError as e:
        logger.error(f"US Trading module import failed: {e}")
        return {"success": False, "message": f"Import error: {e}"}
    except Exception as e:
        logger.error(f"Error during US buy execution: {e}", exc_info=True)
        return {"success": False, "message": str(e)}


async def execute_us_sell_trade(ticker: str, company_name: str, logger: logging.Logger, limit_price: Optional[float] = None, sell_denominator: int = 1,
                             sell_fraction: Optional[float] = None) -> Dict[str, Any]:
    """Execute actual US stock sell order (async)

    Args:
        ticker: Stock ticker symbol
        company_name: Company name for logging
        logger: Logger instance
        limit_price: Limit price in USD for reserved orders (required for off-hours trading)
        sell_denominator: Portion of the position to sell so a partial
            (pyramiding) exit on the source account is mirrored here. We sell
            floor(our_holding / sell_denominator); 1 (default) sells the whole
            position (unchanged behavior).
    """
    try:
        USStockTrading = load_us_stock_trading_class()

        trading = USStockTrading()

        # Get current price for limit_price if not provided (needed for reserved orders)
        effective_limit_price = limit_price
        if not effective_limit_price:
            price_info = trading.get_current_price(ticker)
            if price_info:
                effective_limit_price = price_info['current_price']

        # Mirror a partial (pyramiding) exit: sell only our proportional share.
        sell_quantity = None  # None => full-position sell (unchanged behavior)
        if sell_denominator and sell_denominator > 1:
            holding = await asyncio.to_thread(trading.get_holding_quantity, ticker)
            sell_quantity = partial_sell_quantity(holding, sell_denominator, sell_fraction)
            if sell_quantity < 1:
                # Position too small for this fraction to round to a share; keep
                # it for the source's final full sweep (denominator 1). Not a failure.
                logger.info(
                    f"⏭️ 🇺🇸 Partial sell skipped: {company_name}({ticker}) "
                    f"holding {holding} / denom {sell_denominator} < 1 share; keeping for final sweep"
                )
                return {"success": True, "message": f"partial sell skipped (holding {holding}/{sell_denominator} < 1 share)"}
            logger.info(
                f"➗ 🇺🇸 Partial (pyramiding) sell: {company_name}({ticker}) "
                f"{sell_quantity} of {holding} shares (denom {sell_denominator})"
            )

        trade_result = await trading.async_sell_stock(ticker=ticker, limit_price=effective_limit_price, quantity=sell_quantity)

        if trade_result['success']:
            logger.info(f"✅ 🇺🇸 US sell successful: {company_name}({ticker}) - {trade_result['message']}")
        else:
            logger.error(f"❌ 🇺🇸 US sell failed: {company_name}({ticker}) - {trade_result['message']}")

        return trade_result

    except ImportError as e:
        logger.error(f"US Trading module import failed: {e}")
        return {"success": False, "message": f"Import error: {e}"}
    except Exception as e:
        logger.error(f"Error during US sell execution: {e}", exc_info=True)
        return {"success": False, "message": str(e)}


def main():
    parser = argparse.ArgumentParser(description="PRISM-INSIGHT GCP Pub/Sub Trading Signal Subscriber")
    parser.add_argument(
        "--project-id",
        default=os.environ.get("GCP_PROJECT_ID"),
        help="GCP Project ID"
    )
    parser.add_argument(
        "--subscription-id",
        default=os.environ.get("GCP_PUBSUB_SUBSCRIPTION_ID", "prism-trading-signals-sub"),
        help="GCP Pub/Sub Subscription ID"
    )
    parser.add_argument(
        "--credentials-path",
        default=os.environ.get("GCP_CREDENTIALS_PATH"),
        help="Path to GCP service account JSON key file"
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Log file path (default: logs/subscriber_YYYYMMDD.log)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run simulation only without actual trading (default: actual trading)"
    )
    args = parser.parse_args()

    # Configure logging
    logger = setup_logging(args.log_file)

    # Display mode
    trading_mode = get_trading_mode()
    if args.dry_run:
        logger.warning("🔸 DRY-RUN mode: No actual trading will be executed.")
    else:
        logger.info("🔹 LIVE mode: Actual trading will be executed!")
        logger.info(f"🔹 Trading mode: {trading_mode.upper()}")

        # --- Startup precondition self-check (LIVE/REAL mode only) ---
        try:
            from trading.domestic_stock_trading import AsyncTradingContext  # noqa: F401
            from Crypto.Cipher import AES  # noqa: F401
            logger.info("[STARTUP_SELFCHECK] OK (trading modules importable)")
        except Exception as _selfcheck_err:
            logger.critical(f"[STARTUP_SELFCHECK] FAILED: {_selfcheck_err}")
            try:
                import sys as _sys
                _sys.path.insert(0, str(PROJECT_ROOT))
                from tools.subscriber_healthcheck import send_alert
                send_alert(f"🔴 [STARTUP_SELFCHECK] FAILED on startup: {_selfcheck_err}")
            except Exception as _alert_err:
                logger.error(f"[STARTUP_SELFCHECK] Could not send alert: {_alert_err}")
            import sys as _sys2
            _sys2.exit(1)

    # Initialize scheduled order manager (for demo mode off-market hours scheduling)
    global scheduled_order_manager
    if not args.dry_run and trading_mode == "demo":
        scheduled_order_manager = ScheduledOrderManager(logger=logger)

        # Define scheduler callback function
        def execute_scheduled_order(order: dict) -> dict:
            """Execute scheduled order (sync wrapper)"""
            signal = order.get("signal", {})
            signal_type = order.get("signal_type", "BUY")
            market = order.get("market", "KR")
            ticker = signal.get("ticker", "")
            company_name = signal.get("company_name", "")
            # Get price from signal for limit orders (signal may contain price info)
            price = signal.get("price", 0)
            # Preserve the source's partial-exit fraction across the demo-mode
            # off-hours queue (the whole signal was stored, so it survives here).
            try:
                sell_denominator = int(signal.get("sell_denominator", 1) or 1)
            except (TypeError, ValueError):
                sell_denominator = 1
            if sell_denominator < 1:
                sell_denominator = 1

            # Call different trading functions based on market
            # Pass price as limit_price for reserved orders
            if market == "US":
                limit_price = float(price) if price else None
                if signal_type == "SELL":
                    return asyncio.run(execute_us_sell_trade(ticker, company_name, logger, limit_price=limit_price, sell_denominator=sell_denominator,
                        sell_fraction=_sell_fraction(signal)))
                else:  # BUY
                    return asyncio.run(execute_us_buy_trade(ticker, company_name, logger, limit_price=limit_price,
                                                            position_fraction=_position_fraction(signal)))
            else:  # KR (default)
                limit_price = int(price) if price else None
                if signal_type == "SELL":
                    return asyncio.run(execute_sell_trade(ticker, company_name, logger, limit_price=limit_price, sell_denominator=sell_denominator,
                        sell_fraction=_sell_fraction(signal)))
                else:  # BUY
                    return asyncio.run(execute_buy_trade(ticker, company_name, logger, limit_price=limit_price,
                                                         position_fraction=_position_fraction(signal)))

        # Start background scheduler
        scheduled_order_manager.start_scheduler(execute_scheduled_order)
        logger.info("📅 Demo mode off-market hours scheduler activated")

    # Check GCP connection info
    if not args.project_id or not args.subscription_id:
        logger.error("GCP connection information is missing.")
        logger.error("Set environment variables or use --project-id, --subscription-id options.")
        logger.error('Example: export GCP_PROJECT_ID="your-project-id"')
        logger.error('         export GCP_PUBSUB_SUBSCRIPTION_ID="prism-trading-signals-sub"')
        return

    try:
        from google.cloud import pubsub_v1
    except ImportError:
        logger.error("google-cloud-pubsub package not installed.")
        logger.error("Install with: pip install google-cloud-pubsub")
        return

    # Set credentials if provided
    if args.credentials_path:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = args.credentials_path

    # Connect to GCP Pub/Sub
    logger.info("Connecting to GCP Pub/Sub...")
    subscriber = pubsub_v1.SubscriberClient()
    subscription_path = subscriber.subscription_path(args.project_id, args.subscription_id)

    logger.info(f"Subscription started: {subscription_path}")
    logger.info("=" * 60)

    # Statistics
    message_count = 0
    trade_count = {"BUY": 0, "SELL": 0, "ADD": 0}

    # Signal handler function
    def handle_signal(signal: dict):
        """Function to process received signals"""
        nonlocal message_count, trade_count

        signal_type = signal.get("type", "UNKNOWN")
        ticker = signal.get("ticker", "")
        company_name = signal.get("company_name", "")
        price = signal.get("price", 0)
        market = signal.get("market", "KR")  # KR (Korea) or US (USA)

        # Emoji by signal type
        emoji = {
            "BUY": "📈",
            "ADD": "➕",
            "SELL": "📉",
            "EVENT": "🔔"
        }.get(signal_type, "📌")

        # Market label
        market_label = "🇺🇸" if market == "US" else "🇰🇷"
        currency = "USD" if market == "US" else "KRW"

        # Log basic signal info
        logger.info(f"{emoji} {market_label} [{signal_type}] {company_name}({ticker}) @ {price:,.2f} {currency}")

        # If buy signal
        if signal_type == "BUY":
            target = signal.get("target_price", 0)
            stop_loss = signal.get("stop_loss", 0)
            rationale = signal.get("rationale", "")
            buy_score = signal.get("buy_score", 0)

            details = []
            if target:
                details.append(f"Target: {target:,.2f} {currency}")
            if stop_loss:
                details.append(f"Stop-loss: {stop_loss:,.2f} {currency}")
            if buy_score:
                details.append(f"Buy score: {buy_score}")
            details.append(f"Allocation: {_position_fraction(signal):.0%} of one slot")
            if signal.get("entry_kind") == "REENTRY":
                reentry = signal.get("reentry") or {}
                details.append(f"Re-entry ({reentry.get('signal')}, attempt {reentry.get('attempt')}/"
                               f"{reentry.get('max_attempts')})")
            if rationale:
                details.append(f"Rationale: {rationale[:100]}...")

            if details:
                logger.info(f"   -> {' | '.join(details)}")

            # Execute actual buy
            if not args.dry_run:
                trading_mode = get_trading_mode()
                in_market_hours = is_market_hours(market)

                # Demo mode + off-market hours: schedule for next trading day
                if trading_mode == "demo" and not in_market_hours:
                    logger.info(f"⏰ [DEMO mode off-hours] Scheduling for next trading day: {market_label} {company_name}({ticker}) [BUY]")
                    if scheduled_order_manager:
                        scheduled_order_manager.add_order(signal, signal_type="BUY", market=market)
                    else:
                        logger.warning("Scheduler not initialized - skipping order")
                else:
                    # Live trading or market hours: execute immediately
                    logger.info(f"🚀 Executing buy order: {market_label} {company_name}({ticker})")
                    if market == "US":
                        asyncio.run(execute_us_buy_trade(ticker, company_name, logger, limit_price=float(price) if price else None,
                                                         position_fraction=_position_fraction(signal)))
                    else:
                        asyncio.run(execute_buy_trade(ticker, company_name, logger, limit_price=int(price) if price else None,
                                                      position_fraction=_position_fraction(signal)))
            else:
                logger.info(f"🔸 [DRY-RUN] Buy skipped: {market_label} {company_name}({ticker})")

            trade_count["BUY"] += 1

        # If sell signal
        elif signal_type == "SELL":
            profit_rate = signal.get("profit_rate", 0)
            sell_reason = signal.get("sell_reason", "")
            buy_price = signal.get("buy_price", 0)
            # Portion of the position the source sold (pyramiding partial exit).
            # Default 1 (full sell) keeps backward compatibility with old signals.
            try:
                sell_denominator = int(signal.get("sell_denominator", 1) or 1)
            except (TypeError, ValueError):
                sell_denominator = 1
            if sell_denominator < 1:
                sell_denominator = 1

            details = []
            if buy_price:
                details.append(f"Buy price: {buy_price:,.2f} {currency}")
            details.append(f"Profit rate: {profit_rate:+.2f}%")
            if sell_reason:
                details.append(f"Sell reason: {sell_reason}")

            logger.info(f"   -> {' | '.join(details)}")

            # Execute actual sell
            if not args.dry_run:
                trading_mode = get_trading_mode()
                in_market_hours = is_market_hours(market)

                # Demo mode + off-market hours: schedule for next trading day (same logic as BUY)
                if trading_mode == "demo" and not in_market_hours:
                    logger.info(f"⏰ [DEMO mode off-hours] Scheduling for next trading day: {market_label} {company_name}({ticker}) [SELL]")
                    if scheduled_order_manager:
                        scheduled_order_manager.add_order(signal, signal_type="SELL", market=market)
                    else:
                        logger.warning("Scheduler not initialized - skipping sell order")
                else:
                    # Live trading or market hours: execute immediately
                    logger.info(f"🚀 Executing sell order: {market_label} {company_name}({ticker})")
                    if market == "US":
                        asyncio.run(execute_us_sell_trade(ticker, company_name, logger, limit_price=float(price) if price else None, sell_denominator=sell_denominator,
                        sell_fraction=_sell_fraction(signal)))
                    else:
                        asyncio.run(execute_sell_trade(ticker, company_name, logger, limit_price=int(price) if price else None, sell_denominator=sell_denominator,
                        sell_fraction=_sell_fraction(signal)))
            else:
                logger.info(f"🔸 [DRY-RUN] Sell skipped: {market_label} {company_name}({ticker})")

            trade_count["SELL"] += 1

        # If add signal (micro-split in-slot add): buy the delta of one slot for a held ticker
        elif signal_type == "ADD":
            logger.info(f"   -> Allocation: {signal.get('allocation_before')} -> {signal.get('allocation_after')} "
                        f"of one slot (delta {signal.get('delta_fraction')}) | signal {signal.get('signal_id')}")
            asyncio.run(follow_add_signal(signal, logger, dry_run=args.dry_run))
            trade_count["ADD"] += 1

        # If trim signal (partial sale, the position stays open): sell our share of the holding
        elif signal_type == "TRIM":
            logger.info(f"   -> Sell {signal.get('sell_fraction')} of the holding ({signal.get('reason')}) "
                        f"| signal {signal.get('signal_id')}")
            asyncio.run(follow_trim_signal(signal, logger, dry_run=args.dry_run))

        # If event signal
        elif signal_type == "EVENT":
            event_type = signal.get("event_type", "")
            event_source = signal.get("source", "")
            event_description = signal.get("event_description", "")

            details = []
            if event_type:
                details.append(f"Event: {event_type}")
            if event_source:
                details.append(f"Source: {event_source}")
            if event_description:
                details.append(f"Description: {event_description[:100]}")

            if details:
                logger.info(f"   -> {' | '.join(details)}")

        message_count += 1
        logger.debug(f"Original signal: {json.dumps(signal, ensure_ascii=False)}")

    # Callback function
    def callback(message):
        """GCP Pub/Sub message callback"""
        try:
            signal = json.loads(message.data.decode("utf-8"))
            stale_age = _stale_signal_age(getattr(message, "publish_time", None))
            if stale_age is not None:
                note = (f"[STALE_SIGNAL] skipped {signal.get('market', 'KR')} {signal.get('type', 'UNKNOWN')} "
                        f"{signal.get('company_name', '')}({signal.get('ticker', '')}) "
                        f"published {stale_age:.0f} min ago (> {_max_signal_age_minutes():.0f} min) - no order")
                logger.warning(note)
                try:
                    from tools.subscriber_healthcheck import send_alert
                    send_alert(f"⚠️ {note}")
                except Exception as alert_err:
                    logger.error(f"[STALE_SIGNAL] Could not send alert: {alert_err}")
                message.ack()
                return
            handle_signal(signal)
            message.ack()
        except Exception as e:
            logger.error(f"Error processing message: {e}", exc_info=True)
            message.nack()

    # Subscribe
    streaming_pull_future = subscriber.subscribe(subscription_path, callback=callback)
    logger.info(f"Listening for messages on {subscription_path}...")

    # Main loop
    try:
        streaming_pull_future.result()
    except KeyboardInterrupt:
        streaming_pull_future.cancel()

        # Clean up scheduler
        if scheduled_order_manager:
            scheduled_order_manager.stop_scheduler()
            pending_count = len([o for o in scheduled_order_manager.orders if o["status"] == "pending"])
            if pending_count > 0:
                logger.info(f"📋 {pending_count} scheduled orders will be processed on next run.")

        logger.info("=" * 60)
        logger.info(f"Subscription ended.")
        logger.info(f"Total {message_count} signals received (Buy: {trade_count['BUY']}, Add: {trade_count['ADD']}, "
                    f"Sell: {trade_count['SELL']})")


if __name__ == "__main__":
    main()
