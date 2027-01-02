#!/usr/bin/env python3
"""
Stock Tracking and Trading Agent

This module performs buy/sell decisions using AI-based stock analysis reports
and manages trading records.

Main Features:
1. Generate trading scenarios based on analysis reports
2. Manage stock purchases/sales (maximum 10 slots)
3. Track trading history and returns
4. Share results through Telegram channel
"""
from dotenv import load_dotenv
load_dotenv()  # Load environment variables from .env file

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import math
import time
import os
import sqlite3
import sys
import traceback
from dataclasses import dataclass
from datetime import datetime
from typing import List, Dict, Any, Tuple, Optional

import cores.openai_debug  # noqa: F401 — OpenAI 400/429 request metadata logging
from telegram import Bot
from telegram.error import TelegramError

# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(f"stock_tracking_{datetime.now().strftime('%Y%m%d')}.log")
    ]
)
logger = logging.getLogger(__name__)

# MCP related imports
from mcp_agent.app import MCPApp
from mcp_agent.workflows.llm.augmented_llm import RequestParams
from cores.llm.openai_responses_llm import OpenAIResponsesLLM as OpenAIAugmentedLLM
from cores.llm.codex_oauth_fast_backend import codex_service_tier, generate_codex_fast_async
from prism_core.buy_model_shadow import drain_buy_model_shadows, schedule_buy_model_shadow
from prism_core.codex_config import resolve_buy_codex_settings
from prism_core.isolated_agent_runtime import (
    prepare_isolated_runtime, configured_mcp_app, attach_isolated_llm,
    virtual_account_label, require_execution_runtime,
)
from prism_core.trading_scenario_contract import apply_buy_scenario_contract
from prism_core.slot_weight import weighted_profit_sum
from prism_core.sector_trading_criteria import buy_sector_block, f2_rule, f4_rule, sector_f2_mode, sector_profile_stamp
from prism_core.isolated_strategy_effects import effects_for, EffectsFailure, observe_or_emit  # noqa: E402 - existing agent path bootstrap

# Core agent imports
from cores.openai_error_logging import log_openai_error
from cores.agents.trading_agents import create_trading_scenario_agent
from cores.utils import parse_llm_json
from report_model_config import REPORT_AUX_EFFORT, REPORT_AUX_MODEL
from prism_core.execution_service import (
    ExecutionService,
    OrderOutcomeUnknown,
    normalize_checked_holding,
)
from prism_core.exit_effects import ExitEffectStore
from prism_core.exit_effect_replay import deliver_exit_effect_once
from prism_core.order_intents import IntentStore, OrderIntent
from prism_core.positions import (
    LegacyPositionWriteResult,
    PositionStore,
    bounded_link_write_fail_open,
    legacy_position_id,
    mirror_write_fail_open,
)
from observability.journal_influence import (
    attach_deterministic_score_effect,
    build_journal_influence_context,
)
from observability.trading_context import emit_trading_context, latest_regime_snapshot, execution_profile_ref
from observability.micro_split import emit_initial_shadow as emit_micro_split_shadow
from observability.entry_quality import (
    build_entry_quality_context,
    capture_enabled as entry_quality_capture_enabled,
)

# O'Neil 룰베이스 매도 (2026-06-04 US quota 사고 동일 룰 결함 KR에도 적용).
# 방어적 import: 실패 시 _ONEIL_FALLBACK_AVAILABLE=False 로 기존 레거시 룰 유지.
try:
    from cores.oneil_fallback import (
        evaluate_oneil_sell as _oneil_eval,
        from_stock_data as _oneil_from,
    )
    _ONEIL_FALLBACK_AVAILABLE = True
except Exception:  # pragma: no cover - defensive
    _ONEIL_FALLBACK_AVAILABLE = False

# Tracking package imports (refactored helpers)
from tracking import (
    create_all_tables,
    create_indexes,
    add_scope_column_if_missing,
    add_trigger_columns_if_missing,
    add_sector_column_if_missing,
    extract_ticker_info,
    get_current_stock_price,
    get_trading_value_rank_change,
    is_ticker_in_holdings,
    get_current_slots_count,
    check_sector_diversity,
    parse_price_value,
    default_scenario,
    get_existing_position_for_ticker,
    evaluate_pyramid_add_gate,
    pyramid_add_possible_ignoring_regime,
    compute_fractional_sell_quantity,
    JournalManager,
    CompressionManager,
    TelegramSender,
)
from prism_core.log_redaction import install as _install_log_redaction  # noqa: E402
_install_log_redaction()

# Delay MCPApp construction so a successful Codex+MCP path never nests two
# MCP hosts in one process. Legacy mode still constructs the same app at run().
class _LazyMCPApp:
    def __init__(self, name: str, settings_factory=None):
        self.name = name
        self.settings_factory = settings_factory
        self.context = None
        self._run_reserved = False

    @asynccontextmanager
    async def run(self):
        if self.settings_factory is None:
            instance = MCPApp(name=self.name)
            async with instance.run():
                yield
            return
        if self._run_reserved or self.context is not None:
            raise RuntimeError("Isolated MCP context is already active")
        self._run_reserved = True  # Reserve before the first startup await.
        try:
            instance = configured_mcp_app(MCPApp, self.name, self.settings_factory)
            async with instance.run():
                if instance.context is None:
                    raise RuntimeError("Isolated MCP context unavailable")
                self.context = instance.context
                yield
        finally:
            self.context = None
            self._run_reserved = False


app = _LazyMCPApp(name="stock_tracking")
_DEFAULT_KR_EXIT_LIMIT = object()


def _env_flag_enabled(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _kr_codex_runtime_enabled() -> bool:
    """Whether Codex MCP must run without an outer mcp-agent host."""
    return _env_flag_enabled("PRISM_KR_CODEX_FAST_TRADING") or _env_flag_enabled(
        "PRISM_KR_CODEX_FAST_SELL"
    )


@dataclass(frozen=True)
class _PreparedKrEntry:
    legacy_holding_id: int
    account_id: str
    account_name: str
    symbol: str
    intent: OrderIntent
    intent_store: IntentStore
    reservation: Any
    message: str
    company_name: str
    current_price: float
    scenario: Dict[str, Any]
    trigger_type: str
    trigger_mode: str
    is_add: bool
    slots_before: int


@dataclass(frozen=True)
class _PreparedKrExit:
    legacy_holding_id: int
    position_ids: tuple[str, ...]
    account_id: str
    account_name: str
    symbol: str
    intent: OrderIntent
    intent_store: IntentStore
    reservation: Any
    order_style: str
    quantity: int | None
    limit_price: float | None
    sell_price: float
    sell_date: str
    profit_rate: float
    holding_days: int
    exit_kind: str | None
    sell_reason: str
    delete_by_id: bool
    company_name: str
    buy_price: float
    buy_date: str
    scenario_json: str
    trigger_type: str
    trigger_mode: str
    sector: str | None
    message: str
    journal_stock_data: Dict[str, Any]


async def _generate_trading_scenario_json(
    llm,
    prompt_message: str,
    *,
    attempts: int = 3,
    retry_delay_seconds: float = 1.0,
) -> Optional[Dict[str, Any]]:
    """Generate and parse a trading scenario without silently accepting empties.

    The ChatGPT OAuth proxy occasionally returns an empty completion after a
    transient MCP/tool failure. Treating that as a valid ``No Entry`` scenario
    produces misleading score-0 Telegram messages. Two primary-model attempts
    are followed by one bounded auxiliary-model attempt. Callers still receive
    an explicitly failed fallback if all three responses are unusable.
    """
    last_response = ""
    bounded_attempts = max(1, attempts)
    for attempt in range(1, bounded_attempts + 1):
        final_auxiliary_attempt = attempt == bounded_attempts and bounded_attempts >= 3
        model = REPORT_AUX_MODEL if final_auxiliary_attempt else "gpt-6.1-sol"
        effort = REPORT_AUX_EFFORT if final_auxiliary_attempt else "high"
        try:
            last_response = await llm.generate_str(
                message=prompt_message,
                request_params=RequestParams(
                    model=model,
                    reasoning_effort=effort,
                    maxTokens=30000,
                ),
            ) or ""
        except Exception as exc:  # noqa: BLE001 — retry transient LLM failures
            logger.warning(
                "Trading scenario LLM call failed (attempt %s/%s): %s",
                attempt,
                bounded_attempts,
                type(exc).__name__,
            )
            last_response = ""

        scenario_json = parse_llm_json(last_response, context="trading scenario")
        if scenario_json is not None:
            return scenario_json

        logger.warning(
            "Trading scenario response empty or invalid "
            "(attempt %s/%s, model=%s, effort=%s, chars=%s)",
            attempt,
            bounded_attempts,
            model,
            effort,
            len(last_response),
        )
        if attempt < bounded_attempts:
            await asyncio.sleep(retry_delay_seconds)

    logger.error(
        "Trading scenario parse failed after %s attempt(s); using explicit failure fallback",
        bounded_attempts,
    )
    return None


def _capture_entry_quality_context(*, cursor, scenario, current_price, trigger_type):
    """Attach structured KR facts only; capture must never affect a decision."""
    if not entry_quality_capture_enabled():
        return None
    try:
        return build_entry_quality_context(
            market="KR", cursor=cursor, scenario=scenario,
            current_price=current_price, trigger_type=trigger_type,
        )
    except Exception as error:  # noqa: BLE001 - observation must remain fail-open
        logger.warning("[ENTRY_QUALITY_CAPTURE][KR] context skipped: %s", type(error).__name__)
        return None


def _reentry_rule_approved(scenario):
    """Rule-approved re-entry: the final gate skips its score floor and the T1 (50-day line) block."""
    from prism_core.reentry_v3_live import deterministic_approval
    return deterministic_approval(scenario)


def _micro_split_gate_score(scenario):
    """Relaxed required score of a verified micro-split entry (None keeps the regime floor)."""
    try:
        from prism_core.micro_split_live import gate_score_override
        return gate_score_override(scenario)
    except Exception as error:  # noqa: BLE001 - fail closed: the regular floor applies
        logger.warning("[MICRO_SPLIT_SCORE] gate override unavailable: %s", error)
        return None


def _account_slots_of(agent):
    """prism_core.account_slots.Slots while KR_ACCOUNT_SLOTS is on, else None (also for test doubles)."""
    return getattr(agent, "account_slots", None)


def _row_limit(agent) -> int:
    """Row limit outside the bull money-slot mode: MAX_SLOTS, or the count base while KR_ACCOUNT_SLOTS is on."""
    slots = _account_slots_of(agent)
    return slots.count if slots else agent.max_slots


def _sector_ratio_min_holdings(agent) -> int:
    """Holdings from which the one-sector share cap applies (4, or 4 x count base // 10)."""
    from tracking.helpers import MIN_HOLDINGS_FOR_RATIO_CHECK
    slots = _account_slots_of(agent)
    return slots.sector[1] if slots else MIN_HOLDINGS_FOR_RATIO_CHECK


class StockTrackingAgent:
    """Stock Tracking and Trading Agent"""

    # Constants
    MAX_SLOTS = 10  # Maximum number of stocks to hold
    MAX_SAME_SECTOR = 3  # Maximum holdings in same sector
    SECTOR_CONCENTRATION_RATIO = 0.3  # Sector concentration limit ratio
    account_slots = None  # prism_core.account_slots.Slots while KR_ACCOUNT_SLOTS is on (set in __init__)

    # Investment period constants
    PERIOD_SHORT = "short_term"  # Within 1 month
    PERIOD_MEDIUM = "medium_term"  # 1-3 months
    PERIOD_LONG = "long_term"  # 3+ months

    # Buy score thresholds
    SCORE_STRONG_BUY = 8  # Strong buy
    SCORE_CONSIDER = 7  # Consider buying
    SCORE_UNSUITABLE = 6  # Unsuitable for buying

    def __init__(self, db_path: str = "stock_tracking_db.sqlite", telegram_token: str = None, enable_journal: bool = None,
                 *, virtual_accounts=None, isolated_db_root=None, mcp_settings_factory=None):
        """
        Initialize agent

        Args:
            db_path: SQLite database file path
            telegram_token: Telegram bot token
            enable_journal: Enable trading journal feature (default: False, reads from ENABLE_TRADING_JOURNAL env)
            virtual_accounts: Explicit SHADOW identities; requires a private marked DB root.
            isolated_db_root: Opt-in private root, never an existing unmarked DB.
            mcp_settings_factory: Lazy explicit openai+mcp mapping, not a capability-safety guarantee.
        """
        self._isolated_runtime = prepare_isolated_runtime(
            db_path, virtual_accounts, isolated_db_root, mcp_settings_factory, "KR",
        )
        if self._isolated_runtime is not None and telegram_token is not None:
            raise ValueError("Virtual runtime forbids direct Telegram credentials")
        self._instance_mcp_app = (
            _LazyMCPApp("stock_tracking_isolated", mcp_settings_factory)
            if mcp_settings_factory is not None else None
        )
        self.max_slots = self.MAX_SLOTS
        from prism_core import account_slots as _account_slots
        _slots = _account_slots.kr_slots()
        if _slots != _account_slots.DEFAULT:  # KR_ACCOUNT_SLOTS on: money slots, count base and their derived caps
            self.account_slots, self.max_slots, self.MAX_SAME_SECTOR = _slots, _slots.money, _slots.sector[0]
        self.message_queue = []  # For storing Telegram messages
        self._msg_types = []  # msg_type for each message in queue
        self._msg_effect_ids = []  # durable effect id for each queued message
        self.last_batch_messages: list[tuple[str | None, str]] = []
        self._broadcast_task = None  # Track broadcast translation task
        self.trading_agent = None
        self.db_path = self._isolated_runtime.db_path if self._isolated_runtime is not None else db_path
        self.conn = None
        self.cursor = None
        self.account_configs: list[dict[str, Any]] = []
        self.active_account: dict[str, Any] | None = None
        self.position_ledger_shadow_enabled = os.environ.get(
            "POSITION_LEDGER_SHADOW_ENABLED", "true"
        ).strip().lower() not in {"0", "false", "no", "off"}
        try:
            from cores.shadow_lifecycle import feature_mode
            self.position_ledger_shadow_enabled = (
                self.position_ledger_shadow_enabled
                and feature_mode("position_ledger") != "off"
            )
        except Exception:
            pass
        self._position_pending_kr_ready = False

        # Set trading journal feature flag
        # Priority: parameter > environment variable > default (False)
        if enable_journal is not None:
            self.enable_journal = enable_journal
        else:
            env_value = os.environ.get("ENABLE_TRADING_JOURNAL", "false").lower()
            self.enable_journal = env_value in ("true", "1", "yes")

        # Set Telegram bot token
        self.telegram_token = None if self._isolated_runtime is not None else (telegram_token or os.environ.get("TELEGRAM_BOT_TOKEN"))
        self.telegram_bot = None
        if self.telegram_token:
            self.telegram_bot = Bot(token=self.telegram_token)

    async def initialize(self, language: str = "ko", sector_names: list = None,
                         skip_llm_agent: bool = False):
        """
        Create necessary tables and initialize

        Args:
            language: Language code for agents (default: "ko")
            sector_names: List of valid sector names for trading agent (optional)
            skip_llm_agent: When True, skip creating the LLM trading-scenario agent.
                The sell path (sell_stock / send_telegram_message) does NOT use
                self.trading_agent, so lightweight consumers (e.g. the LLM-free
                Hardstop (구 Loop A) hard-stop loop) can reuse the sell/journal/telegram plumbing
                without pulling in the heavy LLM agent. Default False keeps the
                batch behaviour byte-for-byte unchanged.
        """
        logger.info("Starting tracking agent initialization")
        logger.info(f"Trading journal feature: {'enabled' if self.enable_journal else 'disabled'}")

        # Store language for later use
        self.language = language

        # Initialize SQLite connection
        isolated = getattr(self, "_isolated_runtime", None)
        self.conn = isolated.connect() if isolated is not None else sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row  # Return results as dictionary
        self.cursor = self.conn.cursor()

        # Initialize trading scenario generation agent with language and sector names.
        # Skipped for lightweight sell-only consumers (see skip_llm_agent docstring).
        self.trading_agent = None if skip_llm_agent else \
            create_trading_scenario_agent(language=language, sector_names=sector_names)

        # Create database tables
        await self._create_tables()
        self._initialize_position_ledger()

        # Initialize helper managers (delegates to tracking/ package)
        self.journal_manager = JournalManager(
            self.cursor, self.conn, language, self.enable_journal
        )
        self.compression_manager = CompressionManager(
            self.cursor, self.conn, language, self.enable_journal
        )
        self.telegram_sender = TelegramSender(self.telegram_bot)
        self.account_configs = self._get_trading_accounts()
        if self.account_configs:
            self._set_active_account(self.account_configs[0])
        else:
            logger.warning("No trading accounts configured - skipping trade execution")

        logger.info("Tracking agent initialization complete")
        return True

    async def _create_tables(self):
        """Create necessary database tables (delegates to tracking.db_schema)"""
        create_all_tables(self.cursor, self.conn)
        add_scope_column_if_missing(self.cursor, self.conn)  # Must run before indexes
        add_trigger_columns_if_missing(self.cursor, self.conn)  # v1.16.5 migration
        add_sector_column_if_missing(self.cursor, self.conn)  # v1.17 migration for AI agent sector queries
        create_indexes(self.cursor, self.conn)

    def _position_ledger_enabled(self) -> bool:
        return getattr(
            self,
            "position_ledger_shadow_enabled",
            os.environ.get("POSITION_LEDGER_SHADOW_ENABLED", "true")
            .strip()
            .lower()
            not in {"0", "false", "no", "off"},
        )

    def _initialize_position_ledger(self) -> None:
        """Create/backfill the additive KR shadow ledger without blocking startup."""
        self._position_pending_kr_ready = False
        if not self._position_ledger_enabled():
            logger.warning("[POSITION-SHADOW][KR] disabled by kill switch")
            return

        self.conn.commit()
        store = PositionStore(self.cursor)
        effect_store = ExitEffectStore(self.cursor)
        try:
            store.ensure_schema()
            effect_store.ensure_schema()
            self.conn.commit()
        except Exception as error:
            self.conn.rollback()
            logger.critical(
                "[POSITION-SHADOW][KR] schema initialization failed (%s)",
                type(error).__name__,
            )
            return

        self.conn.execute("BEGIN")
        self.conn.execute("SAVEPOINT position_shadow_init")
        try:
            result = store.backfill_legacy_positions("KR")
        except Exception as error:
            self.conn.execute("ROLLBACK TO position_shadow_init")
            self.conn.execute("RELEASE position_shadow_init")
            logger.critical(
                "[POSITION-SHADOW][KR] initialization failed (%s)",
                type(error).__name__,
            )
            try:
                store.record_mirror_error(
                    market="KR",
                    legacy_holding_id=None,
                    account_id=None,
                    operation="initialize",
                    error=error,
                )
            except Exception as audit_error:
                logger.critical(
                    "[POSITION-SHADOW][KR] initialization audit failed (%s)",
                    type(audit_error).__name__,
                )
            self.conn.commit()
            return
        self.conn.execute("RELEASE position_shadow_init")
        self.conn.commit()
        self._position_pending_kr_ready = True
        logger.info(
            "[POSITION-SHADOW][KR] initialized inserted=%s existing=%s skipped=%s",
            result["inserted"],
            result["existing"],
            result["skipped"],
        )

    def _mirror_position_open(
        self,
        *,
        legacy_holding_id: int,
        account_key: str,
        account_name: str,
        ticker: str,
        entry_price: float,
        opened_at: str,
    ) -> bool:
        if not self._position_ledger_enabled():
            return True
        return mirror_write_fail_open(
            self.cursor,
            logger=logger,
            market="KR",
            legacy_holding_id=legacy_holding_id,
            account_id=account_key,
            operation="open",
            write=lambda store: store.open_legacy_position(
                market="KR",
                legacy_holding_id=legacy_holding_id,
                account_id=account_key,
                account_name=account_name,
                symbol=ticker,
                entry_price=entry_price,
                opened_at=opened_at,
            ),
        )

    def _mirror_position_closed(
        self,
        *,
        legacy_holding_id: int,
        account_key: str,
        exit_price: float,
        realized_pnl_pct: float,
        exit_kind: str | None,
        closed_at: str,
    ) -> bool:
        if not self._position_ledger_enabled():
            return True
        return mirror_write_fail_open(
            self.cursor,
            logger=logger,
            market="KR",
            legacy_holding_id=legacy_holding_id,
            account_id=account_key,
            operation="close",
            write=lambda store: store.close_legacy_position(
                market="KR",
                legacy_holding_id=legacy_holding_id,
                account_id=account_key,
                exit_price=exit_price,
                realized_pnl_pct=realized_pnl_pct,
                exit_kind=exit_kind,
                closed_at=closed_at,
            ),
        )

    def _link_position_entry_intent(
        self, *, legacy_holding_id: int, account_key: str, intent_id: str
    ) -> bool:
        if not self._position_ledger_enabled():
            return True
        try:
            self.conn.commit()
            linked = bounded_link_write_fail_open(
                self.db_path,
                logger=logger,
                market="KR",
                legacy_holding_id=legacy_holding_id,
                account_id=account_key,
                operation="link_entry_intent",
                write=lambda store: store.link_entry_intent(
                    market="KR",
                    legacy_holding_id=legacy_holding_id,
                    account_id=account_key,
                    intent_id=intent_id,
                ),
            )
            self.conn.commit()
            return linked
        except Exception as error:
            if self.conn.in_transaction:
                self.conn.rollback()
            logger.critical(
                "[POSITION-LINK][KR] entry linkage failed for legacy_id=%s (%s)",
                legacy_holding_id,
                type(error).__name__,
            )
            return False

    def _link_position_exit_intent(
        self,
        *,
        legacy_holding_id: int,
        account_key: str,
        intent_id: str,
        expected_position_ids: list[str] | None = None,
    ) -> bool:
        if not self._position_ledger_enabled():
            return True
        try:
            self.conn.commit()
            linked = bounded_link_write_fail_open(
                self.db_path,
                logger=logger,
                market="KR",
                legacy_holding_id=legacy_holding_id,
                account_id=account_key,
                operation="link_exit_intent",
                write=lambda store: store.link_exit_intent(
                    market="KR",
                    legacy_holding_id=legacy_holding_id,
                    account_id=account_key,
                    intent_id=intent_id,
                    expected_position_ids=expected_position_ids,
                ),
            )
            self.conn.commit()
            return linked
        except Exception as error:
            if self.conn.in_transaction:
                self.conn.rollback()
            logger.critical(
                "[POSITION-LINK][KR] exit linkage failed for legacy_id=%s (%s)",
                legacy_holding_id,
                type(error).__name__,
            )
            return False

    def _get_trading_accounts(self) -> List[Dict[str, Any]]:
        isolated = getattr(self, "_isolated_runtime", None)
        if isolated is not None:
            return isolated.accounts()
        from trading import kis_auth as ka

        default_mode = str(ka.getEnv().get("default_mode", "demo")).strip().lower()
        svr = "vps" if default_mode == "demo" else "prod"
        return ka.get_configured_accounts(svr=svr, market="kr")

    def _set_active_account(self, account: Dict[str, Any]) -> None:
        self.active_account = account

    def _require_active_account(self) -> Dict[str, Any]:
        if not self.active_account:
            raise RuntimeError("No active KR trading account is set")
        return self.active_account

    def _account_scope(self) -> Tuple[str, str]:
        account = self._require_active_account()
        return account["account_key"], account["name"]

    @staticmethod
    def _safe_account_log_label(account: Dict[str, Any]) -> str:
        """Format account identity for logs without exposing raw account numbers."""
        if account.get("virtual") is True:
            return virtual_account_label(account)
        account_name = account.get("name", "unknown")
        account_key = str(account.get("account_key", "") or "")
        if not account_key:
            return account_name

        from trading import kis_auth as ka

        parts = account_key.split(":")
        if len(parts) == 3:
            scope, account_number, product = parts
            return f"{account_name} ({scope}:{ka.mask_account_number(account_number)}:{product})"

        return f"{account_name} ({ka.mask_account_number(account_key)})"

    async def _extract_ticker_info(self, report_path: str) -> Tuple[str, str]:
        """Extract ticker code and company name (delegates to tracking.helpers)"""
        return extract_ticker_info(report_path)

    async def _get_current_stock_price(self, ticker: str) -> float:
        """Get current stock price (delegates to tracking.helpers)"""
        account_key, _ = self._account_scope()
        return await get_current_stock_price(self.cursor, ticker, account_key=account_key)

    async def _get_trading_value_rank_change(self, ticker: str) -> Tuple[float | None, str]:
        """Calculate trading value ranking change (delegates to tracking.helpers)"""
        return await get_trading_value_rank_change(ticker)

    async def _is_ticker_in_holdings(self, ticker: str) -> bool:
        """Check if stock is already in holdings (delegates to tracking.helpers)"""
        account_key, _ = self._account_scope()
        return is_ticker_in_holdings(self.cursor, ticker, account_key=account_key)

    async def _get_current_slots_count(self) -> int:
        """Get current number of holdings (delegates to tracking.helpers)"""
        account_key, _ = self._account_scope()
        return get_current_slots_count(self.cursor, account_key=account_key)

    def _holding_scenarios(self) -> list:
        """Stored scenarios of the current account's holdings (for slot-weighted usage)."""
        self.cursor.execute("SELECT scenario FROM stock_holdings WHERE account_key = ?", (self._account_scope()[0],))
        return [row[0] for row in self.cursor.fetchall()]

    def _rows_full(self, current_slots: int, scenario) -> bool:
        """Hard new-entry cap: MAX_SLOTS rows, or in a bull regime with BULL_MONEY_SLOT_MARKETS on,
        invested weight + one slot <= MAX_SLOTS under 16 rows (prism_core.micro_split_live.rows_full)."""
        from prism_core.micro_split_live import rows_full
        return rows_full(current_slots, self.max_slots, market="KR",
                         regime=(scenario or {}).get("_deterministic_market_regime"),
                         scenarios=self._holding_scenarios, slots=_account_slots_of(self))

    def _row_cap_now(self) -> int:
        """Row limit to show in the BUY prompt and portfolio message (16 in money mode, else MAX_SLOTS)."""
        from prism_core.micro_split_live import row_cap
        try:
            regime = self._stamp_scenario_market_regime({}).get("_deterministic_market_regime")
        except Exception:  # noqa: BLE001 - display only
            regime = None
        slots = _account_slots_of(self)
        if slots:
            return row_cap("KR", regime, slots.count, slots.row_cap)
        return row_cap("KR", regime, self.max_slots)

    def _capacity_now(self) -> Dict[str, Any]:
        """Money slots and holding-count limits for the portfolio message (display only, same regime source
        as _row_cap_now)."""
        from prism_core.micro_split_live import capacity
        try:
            regime = self._stamp_scenario_market_regime({}).get("_deterministic_market_regime")
        except Exception:  # noqa: BLE001 - display only
            regime = None
        slots = _account_slots_of(self)
        return capacity("KR", regime, self.max_slots, *((slots.count, slots.row_cap) if slots else ()))

    def _weighted_slots_if_capped(self, current_slots: int, slot_limit) -> float:
        """Slot-weighted usage, read only when the row count already reaches the AI cap.

        Each row weighs at most 1 slot (prism_core.slot_weight), so weighted usage never exceeds the
        row count and a count below the cap needs no read. A failed read keeps the row count (the
        previous, stricter comparison)."""
        # KR_ACCOUNT_SLOTS on: a row bought under another slot count can weigh more than 1, so always read
        if current_slots < slot_limit and not getattr(self, "account_slots", None):
            return float(current_slots)
        try:
            from prism_core.micro_split_live import used_slots
            return float(used_slots(self._holding_scenarios(),
                                    self.max_slots if getattr(self, "account_slots", None) else None))
        except Exception as error:  # noqa: BLE001 - fall back to the row count
            logger.warning("[PORTFOLIO_CAP] weighted usage read failed (%s); using row count",
                           type(error).__name__)
            return float(current_slots)

    async def _buy_risk_facts_block(self, ticker: str, sector, trend_facts: str, holdings: list) -> str:
        """BUY risk facts (prism_core.buy_risk_facts): the prompt block while PRISM_BUY_RISK_FACTS is on,
        the decision-ledger copy while decision-input capture is on, '' otherwise. Fail-open, read-only."""
        from observability.decision_inputs import enabled as decision_inputs_enabled
        from prism_core import buy_risk_facts
        if not (buy_risk_facts.enabled() or decision_inputs_enabled()):
            return ""
        try:
            from prism_core.sector_names import sectors_overlap
            # The regime the final gate reads: the scenario stamp (trigger-batch regime, then the live one).
            regime = self._stamp_scenario_market_regime({}).get("_deterministic_market_regime")
            allowed = await self._check_sector_diversity(sector) if sector else None
            return buy_risk_facts.collect(
                self, ticker, market="KR", language=self.language, regime=regime, trend_facts=trend_facts,
                sector=sector, holding_scenarios=[h.get("scenario") for h in holdings], sector_allowed=allowed,
                same_sector=sectors_overlap, ratio_min_holdings=_sector_ratio_min_holdings(self))
        except Exception as error:  # noqa: BLE001 - optional input must never fail a BUY decision
            logger.warning("[BUY_RISK_FACTS][KR] %s unavailable: %s", ticker, type(error).__name__)
            return ""

    def _buy_growth_facts_block(self, ticker: str) -> str:
        """BUY growth facts (prism_core.buy_growth_facts) from the report step's frames: the prompt block while
        PRISM_BUY_GROWTH_FACTS is on, the decision-ledger copy while decision-input capture is on, '' otherwise."""
        from observability.decision_inputs import enabled as decision_inputs_enabled
        from prism_core import buy_growth_facts
        if not (buy_growth_facts.enabled() or decision_inputs_enabled()):
            return ""
        return buy_growth_facts.collect(self, ticker, language=self.language)

    async def _check_sector_diversity(self, sector: str, is_pyramiding_add: bool = False) -> bool:
        """Check for over-concentration in same sector (delegates to tracking.helpers).

        With PYRAMID_ROWS_MICRO_SPLIT_ENABLED a pyramid row of a held ticker adds no new name to
        the sector, so it is exempt (same as US). Flag off: unchanged.
        """
        from prism_core.micro_split_live import pyramid_rows_enabled
        if is_pyramiding_add and pyramid_rows_enabled():
            return True
        account_key, _ = self._account_scope()
        return check_sector_diversity(
            self.cursor, sector,
            self.MAX_SAME_SECTOR, self.SECTOR_CONCENTRATION_RATIO, account_key=account_key,
            **({"min_holdings": _sector_ratio_min_holdings(self)} if _account_slots_of(self) else {})
        )

    def _get_db_lock(self) -> asyncio.Lock:
        """Lazily create the shared-sqlite serialization lock.

        `self.cursor`/`self.conn` are a single shared connection. When multiple
        `_analyze_report_core` tasks run concurrently (parallel buy-analysis
        pre-pass), interleaving cursor.execute()/fetch across await points would
        corrupt result sets ("recursive use of cursor"). This lock serializes the
        DB-read sections only; it is released around the LLM call so scenario
        analyses still overlap. Created lazily because the agent may be built in a
        context without a running event loop.
        """
        lock = getattr(self, "_db_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._db_lock = lock
        return lock

    def _get_legacy_fallback_lock(self) -> asyncio.Lock:
        """Serialize the complete legacy MCP host lifecycle, not database reads."""
        lock = getattr(self, "_legacy_fallback_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._legacy_fallback_lock = lock
        return lock

    async def _get_fresh_buy_quote(self, ticker: str) -> Dict[str, Any]:
        """Read-only quote retrieval; never use a persisted holding/analysis price."""
        try:
            account = getattr(self, "active_account", None) or {}
            async with ExecutionService.domestic(account_name=account.get("name")) as trading:
                info = await asyncio.to_thread(trading.get_current_price, ticker)
            price = float((info or {}).get("current_price") or 0)
            if math.isfinite(price) and price > 0:
                return {"price": price, "source": "kis_quote", "provider_date": None,
                        "retrieved_at_monotonic": time.monotonic()}
        except Exception as exc:
            logger.warning("[BUY_QUOTE][KR] %s KIS unavailable: %s", ticker, type(exc).__name__)

        # Independent market data keeps simulator BUYs independent of broker
        # initialization/order success. Only today's row is accepted, not the
        # nearest prior session or the database fallback used during analysis.
        from zoneinfo import ZoneInfo
        from cores.market_data import get_market_ohlcv_by_date
        day = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d")
        frame = await asyncio.to_thread(get_market_ohlcv_by_date, day, day, ticker)
        if frame.empty or frame.index[-1].strftime("%Y%m%d") != day:
            raise ValueError("fresh BUY quote provider date is not today")
        provider_day = frame.index[-1].strftime("%Y%m%d")
        price = float(frame.iloc[-1]["Close"])
        if not math.isfinite(price) or price <= 0:
            raise ValueError("fresh BUY quote invalid")
        return {"price": price, "source": "kis_same_day_close", "provider_date": provider_day,
                "retrieved_at_monotonic": time.monotonic()}

    def _record_broker_entry_observation(self, ticker, decision_id, position_id, intent_id, result=None, *, outcome_unknown=False):
        """Link observed execution to strategy evidence without changing either."""
        try:
            from observability.entry_quality import emit_fill_reconciliation
            emit_fill_reconciliation(
                market="KR", ticker=ticker, decision_id=decision_id,
                position_id=position_id, intent_id=intent_id, result=result,
                outcome_unknown=outcome_unknown,
                execution_profile_ref=execution_profile_ref(self._account_scope()[0]),
            )
        except Exception:  # noqa: BLE001 - observation cannot change order handling
            logger.debug("Broker observation unavailable")

    def _assert_legacy_pyramid_allowed(self, ticker, *, is_add=False, account_key=None):
        """Fresh account-scoped read; not a cross-process order ownership claim."""
        if not is_add:
            return
        if not ticker:
            raise ValueError("LEGACY_PYRAMID_OWNERSHIP_UNKNOWN")
        if not account_key:
            raise ValueError("LEGACY_PYRAMID_OWNERSHIP_UNKNOWN")
        cursor = self.conn.cursor()
        try:
            existing = get_existing_position_for_ticker(cursor, ticker, account_key=account_key)
        finally:
            cursor.close()
        ownership = existing.get("pyramid_ownership", "UNKNOWN")
        if ownership == "SPLIT_PILOT":
            raise ValueError("LEGACY_PYRAMID_BLOCKED_SPLIT_PILOT")
        if ownership == "UNKNOWN":
            raise ValueError("LEGACY_PYRAMID_OWNERSHIP_UNKNOWN")

    def _buy_quote_validator(self, scenario, *, is_add=False, ticker=None, account_key=None):
        """Revalidate the broker's final sizing quote without changing ledger state."""
        # Callers bind the immutable prepared/intent account before broker awaits.
        pyramid_account_key = account_key
        def validate(price):
            self._assert_legacy_pyramid_allowed(ticker, is_add=is_add, account_key=pyramid_account_key)
            normalized = apply_buy_scenario_contract(scenario, market="KR", entry_price=price)
            gate = self._evaluate_production_buy_gate(
                normalized, price, score_override=scenario.get("buy_score"), is_add=is_add
            )
            if not gate.get("allowed"):
                raise ValueError(f"broker quote gate: {gate.get('reason', 'blocked')}")
        return validate

    async def _refresh_buy_boundary(self, ticker, scenario, analysis_result, *, buy_score, is_add=False):
        """Refresh price and rerun existing checks immediately before entry effects."""
        effects = effects_for(self, "process_reports") if getattr(self, "_no_order_effects", None) is not None else None
        quote = ({"price": effects.quote(ticker), "source": "isolated_registered_source",
                  "retrieved_at_monotonic": time.monotonic()} if effects is not None
                 else await self._get_fresh_buy_quote(ticker))
        price = float(quote["price"])
        if not math.isfinite(price) or price <= 0:
            raise ValueError("fresh BUY quote invalid")
        now = time.monotonic()
        captured = analysis_result.get("quote_captured_at_monotonic")
        logger.info(
            "[BUY_QUOTE][KR] ticker=%s source=%s provider_date=%s "
            "analysis_context_age_s=%s retrieval_age_s=%.3f exchange_age_s=unknown",
            ticker, quote["source"], quote.get("provider_date"),
            round(now - captured, 3) if captured is not None else "unknown",
            now - quote["retrieved_at_monotonic"],
        )
        # Validate the same scenario levels against the refreshed entry price;
        # do not move stops/targets or introduce a slippage threshold.
        normalized = apply_buy_scenario_contract(scenario, market="KR", entry_price=price)
        gate = self._evaluate_production_buy_gate(
            normalized, price, score_override=buy_score, is_add=is_add
        )
        if not gate.get("allowed"):
            raise ValueError(f"fresh BUY quote gate: {gate.get('reason', 'blocked')}")
        scenario.update(normalized)
        analysis_result["current_price"] = price
        return price

    def _get_trend_facts(self, ticker: str) -> str:
        """Compute deterministic individual-stock trend facts for the buy prompt's trend gate.

        Fail-open: on ANY error returns "" and logs a warning; never raises into the buy path.
        Reuses the resilient cores.stock_chart wrappers (data provider backed).
        """
        try:
            from datetime import timedelta
            from cores.stock_chart import (
                get_market_ohlcv_by_date,
                get_index_ohlcv_by_date,
                _detect_index_ticker,
            )

            end_dt = datetime.now()
            # 400 calendar days ≈ 270 sessions: enough for MA200 with room to spare.
            # It was 120 days (~82 sessions), which cannot produce a 200-day average
            # at all — so the facts block simply had no MA200 line, and the agent
            # filled the silence itself. On 2026-08-04 a PLTR skip cited "200일선
            # 저항" while the close sat 6.6% *above* its 200-day. O'Neil's own
            # criterion is price above the 200-day, so this was not a minor detail.
            start_dt = end_dt - timedelta(days=400)
            end = end_dt.strftime("%Y%m%d")
            start = start_dt.strftime("%Y%m%d")

            df = get_market_ohlcv_by_date(start, end, ticker, adjusted=True)
            if df is None or len(df) < 25 or 'Close' not in df.columns:
                logger.warning(f"[TrendFacts] {ticker} insufficient OHLCV rows; skipping")
                return ""

            close_s = df['Close'].astype(float)
            close = float(close_s.iloc[-1])

            ma20_s = close_s.rolling(window=20).mean()
            ma50_s = close_s.rolling(window=50).mean()
            ma60_s = close_s.rolling(window=60).mean()
            ma200_s = close_s.rolling(window=200).mean()

            def _val(s):
                try:
                    v = s.iloc[-1]
                    return float(v) if v == v else None  # NaN check
                except Exception:
                    return None

            def _slope_up(s, lookback=5):
                # rising if MA today > MA ~lookback trading days ago
                try:
                    if len(s) <= lookback:
                        return None
                    cur = s.iloc[-1]
                    prev = s.iloc[-1 - lookback]
                    if cur != cur or prev != prev:
                        return None
                    return bool(cur > prev)
                except Exception:
                    return None

            ma20 = _val(ma20_s)
            ma50 = _val(ma50_s)
            ma60 = _val(ma60_s)
            ma200 = _val(ma200_s)
            ma20_up = _slope_up(ma20_s)
            ma50_up = _slope_up(ma50_s)
            ma60_up = _slope_up(ma60_s)
            ma200_up = _slope_up(ma200_s)

            # 50일선 우선, 없으면 60일선 fallback (T1용)
            ma_mid = ma50 if ma50 is not None else ma60
            ma_mid_up = ma50_up if ma50 is not None else ma60_up
            ma_mid_label = "MA50" if ma50 is not None else "MA60"

            def _pct(a, b):
                if a is None or b is None or b == 0:
                    return None
                return (a - b) / b * 100.0

            # RS proxy: 60거래일 종목 수익률 - 지수 60거래일 수익률
            rs = None
            stock_ret = None
            idx_ret = None
            n = min(60, len(close_s) - 1)
            if n > 0:
                base = float(close_s.iloc[-1 - n])
                if base:
                    stock_ret = (close / base - 1.0) * 100.0
                try:
                    index_ticker = _detect_index_ticker(ticker)
                    idf = get_index_ohlcv_by_date(start, end, index_ticker)
                    if idf is not None and len(idf) > 1:
                        icol = "종가" if "종가" in idf.columns else (
                            "Close" if "Close" in idf.columns else None)
                        if icol:
                            iclose = idf[icol].astype(float)
                            m = min(n, len(iclose) - 1)
                            ibase = float(iclose.iloc[-1 - m])
                            if ibase:
                                idx_ret = (float(iclose.iloc[-1]) / ibase - 1.0) * 100.0
                except Exception as _ie:
                    logger.warning(f"[TrendFacts] {ticker} index return failed: {_ie}")
                if stock_ret is not None and idx_ret is not None:
                    rs = stock_ret - idx_ret

            # Observe existing inputs only, without inserting research into prompts.
            from observability.trend_research import cache_snapshot
            cache_snapshot(self, ticker, df, locals().get("idf"), market="KR", source="existing_adjusted_kr_trend_frames")
            from observability.decision_inputs import capture_frame
            capture_frame(self, ticker, df, market="KR", index_frame=locals().get("idf"))

            # 게이트 판정 (deterministic)
            # T1: 종가가 50일선(오닐 10주선) 아래 = 핵심 라인 이탈. 기울기 무관 —
            #     라인 아래면 정당한 눌림이 아니라 추세 훼손으로 본다.
            t1_hit = bool(ma_mid is not None and close < ma_mid)
            # T2: 20일선 하향 + 종가가 20일선 대비 5% 이상 아래 = 급격한 초기 붕괴.
            #     (RS 60일은 직전 급등 잔상으로 stale → 게이트 조건에서 제외, 정보로만 표기)
            t2_hit = bool(ma20 is not None and ma20_up is not None
                          and ma20_up is False and close <= ma20 * 0.95)

            # Volatility facts for the stop-width shadow check.  These are
            # descriptive only; the final gate does not veto on this signal yet.
            atr20_pct = None
            adr20_pct = None
            try:
                high_col = next((c for c in ("High", "고가") if c in df.columns), None)
                low_col = next((c for c in ("Low", "저가") if c in df.columns), None)
                if high_col and low_col:
                    highs = [float(v) for v in df[high_col].tail(21)]
                    lows = [float(v) for v in df[low_col].tail(21)]
                    closes = [float(v) for v in close_s.tail(21)]
                    adr_values = [((h / l) - 1.0) * 100.0 for h, l in zip(highs[-20:], lows[-20:]) if l > 0]
                    tr_values = [
                        max(h - l, abs(h - prev), abs(l - prev))
                        for h, l, prev in zip(highs[1:], lows[1:], closes[:-1])
                    ]
                    if adr_values:
                        adr20_pct = sum(adr_values[-20:]) / len(adr_values[-20:])
                    if tr_values and close > 0:
                        atr20_pct = (sum(tr_values[-20:]) / len(tr_values[-20:])) / close * 100.0
            except Exception as _ve:
                logger.debug("[TrendFacts] %s volatility facts unavailable: %s", ticker, _ve)

            def _above(a, b):
                if a is None or b is None:
                    return "n/a"
                return "위" if a >= b else "아래"

            def _dir(up):
                return "n/a" if up is None else ("상승" if up else "하락")

            def _fmt(v, suffix=""):
                return f"{v:+.1f}{suffix}" if v is not None else "n/a"

            def _ma200_line():
                """State the 200-day, or state plainly that there isn't one.

                Omitting it is what caused the invention this fixes: the agent is
                told to reason from this block, and a missing line reads as
                "unmentioned" rather than "unknown". Newly listed names will
                always land here, so the absence has to say so out loud.
                """
                if ma200 is None:
                    return (
                        f"- vs MA200: **데이터 없음** — 확보 {len(close_s)}거래일로 "
                        "200일 이동평균을 계산할 수 없습니다. "
                        "200일선을 근거로 서술하지 마십시오."
                    )
                return (
                    f"- vs MA200: {_above(close, ma200)} "
                    f"({_fmt(_pct(close, ma200), '%')}), MA200 기울기: {_dir(ma200_up)}"
                )

            lines = [
                "### 📉 개별 추세 팩트 (추세 게이트용 · as-of 오늘)",
                f"- 현재가(판단 시점 · 장중이면 오늘 미완성 봉): {close:,.0f}",
                f"- vs MA20: {_above(close, ma20)} ({_fmt(_pct(close, ma20), '%')}), MA20 기울기: {_dir(ma20_up)}",
                f"- vs MA50: {_above(close, ma50)} ({_fmt(_pct(close, ma50), '%')}), MA50 기울기: {_dir(ma50_up)}",
                f"- vs MA60: {_above(close, ma60)} ({_fmt(_pct(close, ma60), '%')}), MA60 기울기: {_dir(ma60_up)}",
                _ma200_line(),
                f"- RS(60일, 종목-지수): {_fmt(rs, '%p')} (종목 {_fmt(stock_ret, '%')} / 지수 {_fmt(idx_ret, '%')})",
                f"- Volatility: ATR20={_fmt(atr20_pct, '%')} / ADR20={_fmt(adr20_pct, '%')} (손절폭 shadow 검증)",
                f"- T1_hit(현재가<{ma_mid_label}, 오닐 10주선 이탈): {t1_hit} / "
                f"T2_hit(MA20 하락 and 현재가 MA20 대비 -5%↓): {t2_hit}",
            ]
            # Momentum signal 1 volume facts. Today's bar is always open during
            # KR batches; a partial bar that already reaches 200% proves it.
            try:
                from datetime import time as dt_time
                from zoneinfo import ZoneInfo
                from prism_core.volume_surge_facts import (
                    compute_volume_surge_facts, render_prev_day_volume_fact, render_volume_surge_facts,
                )
                _vf = compute_volume_surge_facts(
                    [ts.date() for ts in df.index], list(df['Volume']),
                    now_local=datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None),
                    session_close=dt_time(15, 30),
                )
                lines.append(render_volume_surge_facts(_vf))
                # Morning runs only: reference fact, signal 1 verdict unchanged (H3(c), 2026-10-01).
                _mode = ((getattr(self, "trigger_info_map", {}) or {}).get(ticker) or {}).get("trigger_mode") \
                    or getattr(self, "trigger_mode", "")
                _prev_day_fact = render_prev_day_volume_fact(_vf) if _mode == "morning" else ""
                if _prev_day_fact:
                    lines.append(_prev_day_fact)
                logger.info(
                    f"[VolumeFacts] {ticker} signal1={_vf['signal1']} "
                    f"partial={(_vf['partial_session'] or {}).get('ratio')} "
                    f"prev_day_fact={'shown' if _prev_day_fact else 'off'}"
                )
            except Exception as _vfe:
                logger.warning(f"[VolumeFacts] {ticker} failed, fail-open: {_vfe}")
                lines.append("- 거래량(모멘텀 신호 1 판정용): 계산 불가 → 미확정")
            try:
                from datetime import time as dt_time
                from zoneinfo import ZoneInfo
                from prism_core.breakout_facts import compute_high52_facts, render_high52_facts
                _hf = compute_high52_facts(
                    [ts.date() for ts in df.index], list(df['High']), price=close,
                    now_local=datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None),
                    session_close=dt_time(15, 30),
                )
                lines.append(render_high52_facts(_hf))
            except Exception as _hfe:
                logger.warning(f"[BreakoutFacts] {ticker} failed, fail-open: {_hfe}")
                lines.append("- 52주 확정 최고가: 계산 불가 → 2a (a)·(c) 미확정")
            # The BUY risk facts repeat these verdicts instead of recomputing them (never raises).
            from prism_core.buy_risk_facts import remember_trend_inputs
            remember_trend_inputs(self, ticker, price=close, volume=locals().get("_vf"),
                                  high52=locals().get("_hf"), dates=df.index)
            # Market Pulse (O'Neil M) 상태 + 분산일 카운트를 프롬프트 정보로 주입.
            # 프로세스당 1회 계산(regime_policy 모듈 캐시); fail-open.
            try:
                from cores.regime_policy import get_market_pulse_detail
                _mp_detail = get_market_pulse_detail("kr")
                if _mp_detail:
                    _dd = _mp_detail.distribution_days
                    lines.append(
                        f"- Market Pulse: {_mp_detail.state} "
                        f"| 분산일(distribution days, 최근 {_mp_detail.window}세션): {_dd} "
                        "(오닐 M 상태; CORRECTION=신중, 반등대박도 이 구간에서 나옴)"
                    )
            except Exception as _mpe:
                logger.warning(f"[TrendFacts] market pulse inject failed, fail-open: {_mpe}")
            trend_facts = "\n".join(lines)
            logger.info(f"[TrendFacts] {ticker} T1={t1_hit} T2={t2_hit}")
            return trend_facts
        except Exception as e:
            logger.warning(f"[TrendFacts] {ticker} failed, fail-open: {e}")
            return ""

    async def _extract_trading_scenario(
        self,
        report_content: str,
        rank_change_msg: str = "",
        ticker: str = None,
        sector: str = None,
        trigger_type: str = "",
        trigger_mode: str = "",
        db_lock: "asyncio.Lock" = None,
        sector_profile: Dict[str, Any] = None,
    ) -> Dict[str, Any]:
        """
        Extract trading scenario from report

        Args:
            report_content: Analysis report content
            rank_change_msg: Trading value ranking change info (kept for callers; not sent to the LLM since the KR helper only returns UNKNOWN)
            ticker: Stock ticker code (for journal context lookup)
            sector: Stock sector (for journal context lookup)
            trigger_type: Trigger type that activated this analysis (e.g., 'Volume Surge Top Stocks')
            trigger_mode: Trigger mode ('morning' or 'afternoon')
            sector_profile: Issuer profile from report generation (None = unknown, general)

        Returns:
            Dict: Trading scenario information
        """
        # Serialize shared-sqlite access. Held only around the DB reads below and
        # released before the LLM call so concurrent scenario analyses overlap.
        if db_lock is None:
            db_lock = self._get_db_lock()
        _lock_held = False
        try:
            await db_lock.acquire()
            _lock_held = True

            # Get current holdings info and sector distribution
            current_slots = await self._get_current_slots_count()

            # Collect current portfolio information
            self.cursor.execute("""
                SELECT ticker, company_name, buy_price, current_price, scenario
                FROM stock_holdings
                WHERE account_key = ?
            """, (self._account_scope()[0],))
            holdings = [dict(row) for row in self.cursor.fetchall()]

            # Analyze sector distribution
            sector_distribution = {}
            investment_periods = {"short_term": 0, "medium_term": 0, "long_term": 0}

            for holding in holdings:
                scenario_str = holding.get('scenario', '{}')
                try:
                    if isinstance(scenario_str, str):
                        scenario_data = json.loads(scenario_str)

                        # Collect sector info
                        sector_name = scenario_data.get('sector', 'Unknown')
                        sector_distribution[sector_name] = sector_distribution.get(sector_name, 0) + 1

                        # Collect investment period info
                        period = scenario_data.get('investment_period', 'medium_term')
                        investment_periods[period] = investment_periods.get(period, 0) + 1
                except:
                    pass

            # Portfolio info string (2026-10-19: slot-weighted usage is what max_portfolio_size is compared with)
            from prism_core.micro_split_live import usage_line
            _usage = usage_line(current_slots, [h.get("scenario") for h in holdings], self.max_slots, self.language,
                                money=self.max_slots if _account_slots_of(self) else None)
            portfolio_info = f"""
            Current holdings: {current_slots}/{self._row_cap_now()}
            {_usage}
            Sector distribution: {json.dumps(sector_distribution, ensure_ascii=False)}
            Investment period distribution: {json.dumps(investment_periods, ensure_ascii=False)}
            """

            # Get trading journal context for informed decisions
            journal_context = ""
            trend_facts = ""
            decision_facts = ""
            risk_facts = ""
            growth_facts = ""
            score_adjustment_info = ""
            adjustment, reasons = 0, []
            if ticker:
                # Deterministic individual-stock trend facts for the 1.5단계 trend gate (fail-open)
                trend_facts = self._get_trend_facts(ticker)
                from observability.decision_inputs import prompt_facts
                decision_facts = prompt_facts(self, ticker, market="KR", language=self.language)
                risk_facts = await self._buy_risk_facts_block(ticker, sector, trend_facts, holdings)
                growth_facts = self._buy_growth_facts_block(ticker)
                journal_context = self._get_relevant_journal_context(
                    ticker=ticker,
                    sector=sector,
                    market_condition=self._journal_regime(),
                    trigger_type=trigger_type
                )
                if journal_context:
                    logger.info(f"[Journal] Injected context for {ticker} ({len(journal_context)} chars)")
                    logger.debug(f"[Journal] Context preview: {journal_context[:500]}")
                elif self.enable_journal:
                    logger.warning(f"[Journal] Empty context for {ticker} despite journal being enabled")
                else:
                    logger.debug(f"[Journal] Journal disabled, no context for {ticker}")
                # Get score adjustment suggestion
                adjustment, reasons = self._get_score_adjustment_from_context(ticker, sector, trigger_type)
                if adjustment != 0 or reasons:
                    if self.language == "ko":
                        score_adjustment_info = f"""
                ### 📊 Score Adjustment Suggestion (Experience-Based)
                - Recommended Adjustment: {'+' if adjustment > 0 else ''}{adjustment} points
                - Reason: {', '.join(reasons) if reasons else 'N/A'}
                - ⚠️ This adjustment is a reference based on past experience.
                - 참고용입니다. buy_score·effective_score에 더하지 마십시오(시스템도 점수에 반영하지 않고 기록만 합니다).
                """

                    else:
                        score_adjustment_info = f"""
                ### 📊 Score Adjustment Suggestion (Experience-Based)
                - Recommended Adjustment: {'+' if adjustment > 0 else ''}{adjustment} points
                - Reason: {', '.join(reasons) if reasons else 'N/A'}
                - ⚠️ This adjustment is a reference based on past experience.
                - Reference only: do not add it to buy_score or effective_score (the system records it and does not apply it).
                """

            journal_influence_context = build_journal_influence_context(
                enabled=bool(self.enable_journal),
                journal_context=journal_context,
                score_adjustment=adjustment,
                adjustment_reasons=reasons,
            )

            # Release the DB lock before the LLM call so concurrent analyses
            # actually run in parallel (the LLM step touches no shared sqlite state).
            db_lock.release()
            _lock_held = False

            # Build trigger info section if available
            trigger_info_section = ""
            if trigger_type:
                if self.language == "ko":
                    trigger_info_section = f"""
                ### 📡 Trigger Info (Apply Trigger-Based Entry Criteria)
                - **Triggered By**: {trigger_type}
                - **Trigger Mode**: {trigger_mode or 'unknown'}
                """
                else:
                    trigger_info_section = f"""
                ### 📡 Trigger Info (Apply Trigger-Based Entry Criteria)
                - **Triggered By**: {trigger_type}
                - **Trigger Mode**: {trigger_mode or 'unknown'}
                """

            # Prepare prompt based on language
            if self.language == "ko":
                prompt_message = f"""
                This is an AI analysis report for a stock. Please generate a trading scenario based on this report.

                ### Current Portfolio Status:
                {portfolio_info}
                {trigger_info_section}
                {score_adjustment_info}
                {trend_facts}
                {decision_facts}{risk_facts}{growth_facts}
                {journal_context}

                ### Report Content:
                {report_content}
                """
            else:  # English
                prompt_message = f"""
                This is an AI analysis report for a stock. Please generate a trading scenario based on this report.

                ### Current Portfolio Status:
                {portfolio_info}
                {trigger_info_section}
                {score_adjustment_info}
                {trend_facts}
                {decision_facts}{risk_facts}{growth_facts}
                {journal_context}

                ### Report Content:
                {report_content}
                """

            from prism_core.report_research_context import market_context_for_buy
            prompt_message += market_context_for_buy(getattr(self, "_pipeline_market_context", None))
            # Sector-specific rules (financial F2, holding F1/F4); '' keeps every other prompt byte-identical.
            sector_mode = sector_f2_mode()
            sector_stamp = sector_profile_stamp(sector_profile)
            prompt_message += buy_sector_block(sector_profile, self.language, sector_mode)
            # Micro-split LIVE: entry threshold 5 in every regime ('' when off -> byte-identical).
            from prism_core.micro_split_live import buy_prompt_block as _micro_split_buy_block
            prompt_message += _micro_split_buy_block("KR", self.language)
            # Micro-split add scenarios (add_plan); '' unless micro-split LIVE is on for KR.
            from prism_core.micro_split_live import add_plan_buy_block
            prompt_message += add_plan_buy_block(self, market="KR", ticker=ticker, language=self.language)
            # Official disclosures: do not enter a stock under a control tender offer or delisting.
            from prism_core.corporate_filings import official_event_block_async
            prompt_message += await official_event_block_async(
                "KR", ticker, language=self.language, purpose="buy")
            logger.info(
                "[SECTOR_BUY][KR] ticker=%s kind=%s subtype=%s basis=%s mode=%s f2_rule=%s f4_rule=%s",
                ticker or "?", sector_stamp["kind"], sector_stamp["subtype"], sector_stamp["basis"],
                sector_mode, f2_rule(sector_profile, sector_mode), f4_rule(sector_profile, sector_mode),
            )
            from prism_core.buy_report_depth_evidence import report_depth_evidence_active
            depth_on = report_depth_evidence_active(getattr(self.trading_agent, "instruction", ""))
            logger.info(f"[BUY_REPORT_DEPTH] enabled={str(depth_on).lower()} ticker={ticker or '?'}")
            scenario_json = None
            codex_enabled = os.environ.get(
                "PRISM_KR_CODEX_FAST_TRADING", "0"
            ).strip().lower() in {"1", "true", "yes", "on"}
            if codex_enabled:
                settings = None
                try:
                    instruction = str(
                        getattr(self.trading_agent, "instruction", "") or ""
                    )
                    if not instruction:
                        raise RuntimeError("trading agent instruction unavailable")
                    settings = resolve_buy_codex_settings()
                    codex_result = await generate_codex_fast_async(
                        system_prompt=instruction,
                        user_prompt=prompt_message,
                        model=settings.model,
                        reasoning_effort=settings.reasoning_effort,
                        timeout=settings.timeout,
                        mcp_profile="kr_trading",
                        require_mcp_calls=True,
                    )
                    from prism_core.tool_evidence_log import record as record_tool_evidence
                    record_tool_evidence(market="KR", ticker=ticker, decision="buy",
                                         result=codex_result, model=settings.model)
                    scenario_json = parse_llm_json(
                        codex_result.text,
                        context="KR Codex Fast trading scenario",
                    )
                    logger.info(
                        "[CODEX_FAST] KR scenario ticker=%s model=%s effort=%s "
                        "service_tier=%s timeout=%s latency_s=%.2f "
                        "parse_ok=%s mcp_calls=%s",
                        ticker or "?",
                        settings.model,
                        settings.reasoning_effort or "model_default",
                        codex_service_tier(),
                        settings.timeout,
                        codex_result.latency_s,
                        scenario_json is not None,
                        len(codex_result.mcp_calls),
                    )
                    if scenario_json is None:
                        from observability.fallbacks import note_codex_fallback
                        await note_codex_fallback("KR", "buy", ticker, "parse_failed",
                                                  timeout_s=settings.timeout)
                    if scenario_json is not None:
                        schedule_buy_model_shadow(
                            market="KR", ticker=ticker or "?",
                            system_prompt=instruction, user_prompt=prompt_message,
                            mcp_profile="kr_trading", live_model=settings.model,
                            live_effort=settings.reasoning_effort,
                            live_result=codex_result, live_scenario=scenario_json,
                            generate=generate_codex_fast_async,
                            parse=lambda text: parse_llm_json(
                                text, context="KR buy model shadow"),
                            service_tier=codex_service_tier,
                        )
                except Exception as codex_err:  # noqa: BLE001 — fallback required
                    logger.warning(
                        "[%s] Codex Fast unavailable (%s); falling back to mcp-agent",
                        ticker or "?",
                        type(codex_err).__name__,
                    )
                    from observability.fallbacks import note_codex_fallback
                    await note_codex_fallback("KR", "buy", ticker, codex_err,
                                              timeout_s=settings.timeout if settings else None)
                    scenario_json = None

            if scenario_json is None:
                async def _legacy_scenario():
                    isolated_app = getattr(self, "_instance_mcp_app", None)
                    if isolated_app is not None:
                        llm = await attach_isolated_llm(self.trading_agent, OpenAIAugmentedLLM, isolated_app.context)
                    else:
                        llm = await self.trading_agent.attach_llm(OpenAIAugmentedLLM)
                    return await _generate_trading_scenario_json(
                        llm,
                        prompt_message,
                    )

                legacy_app = getattr(self, "_instance_mcp_app", None) or app
                if _kr_codex_runtime_enabled() or getattr(self, "_instance_mcp_app", None) is not None:
                    async with self._get_legacy_fallback_lock():
                        async with legacy_app.run():
                            scenario_json = await _legacy_scenario()
                else:
                    scenario_json = await _legacy_scenario()
            if scenario_json is not None:
                scenario_json = self._stamp_scenario_market_regime(scenario_json)
                # Preserve the deterministic facts used in the prompt so the
                # final pre-buy gate validates the exact same as-of snapshot.
                if trend_facts:
                    scenario_json["_deterministic_trend_facts"] = trend_facts
                if decision_facts:
                    scenario_json["_decision_input_facts"] = decision_facts
                if isinstance(sector_profile, dict):
                    scenario_json["_sector_profile"] = {
                        **sector_stamp, "f2_rule": f2_rule(sector_profile, sector_mode),
                        "f4_rule": f4_rule(sector_profile, sector_mode)}
                # Persist the experience-based score adjustment alongside the scenario.
                # It rides inside the scenario JSON, which is stored in
                # stock_holdings.scenario and copied to trading_history.scenario on sell —
                # giving the weekly influence report a journal-impact signal for free (#280).
                if adjustment != 0 or reasons:
                    scenario_json["score_adjustment"] = {"value": adjustment, "reasons": reasons}
                scenario_json["_journal_influence_context"] = journal_influence_context
                logger.info(f"Scenario parsed: {json.dumps(scenario_json, ensure_ascii=False)[:200]}")
                return scenario_json

            return self._default_scenario("scenario_llm_empty_or_invalid")

        except Exception as e:
            log_openai_error(logger, e, "KR trading scenario extraction")
            logger.error(f"Error extracting trading scenario: {str(e)}")
            logger.error(traceback.format_exc())
            return self._default_scenario("scenario_llm_exception")
        finally:
            # Guard against holding the lock past an exception in the DB phase,
            # which would deadlock the remaining concurrent pre-pass tasks.
            if _lock_held:
                db_lock.release()

    def _default_scenario(self, error: str = "trading_scenario_unavailable") -> Dict[str, Any]:
        """Return an explicitly marked incomplete trading scenario."""
        return default_scenario(error)

    def _report_sector_profile(self, ticker: str) -> Optional[Dict[str, Any]]:
        """Sector profile handed over from report generation; None means general."""
        meta = (getattr(self, "_report_meta", None) or {}).get(ticker)
        profile = meta.get("sector_profile") if isinstance(meta, dict) else None
        return profile if isinstance(profile, dict) else None

    async def _analyze_report_core(self, pdf_report_path: str) -> Dict[str, Any]:
        """Analyze a report once before per-account execution checks.

        Note:
            `_extract_trading_scenario()` includes the currently active account's
            portfolio state in the LLM context. In multi-account mode this means
            the primary account shapes the shared report analysis, while actual
            buy eligibility is still re-checked per account in `process_reports()`.
            This keeps LLM cost flat instead of multiplying per account.
        """
        try:
            logger.info(f"Starting report analysis: {pdf_report_path}")

            db_lock = self._get_db_lock()

            ticker, company_name = await self._extract_ticker_info(pdf_report_path)
            if not ticker or not company_name:
                logger.error(f"Failed to extract ticker info: {pdf_report_path}")
                return {"success": False, "error": "Failed to extract ticker info"}
            from prism_core.safe_sleeve import PRODUCTS as SLEEVE_PRODUCTS
            if ticker.upper() in SLEEVE_PRODUCTS["KR"]:
                return {"success": False, "error": "Safe-asset sleeve fund, not a stock candidate"}

            # Shared-sqlite read: serialize against concurrent pre-pass tasks.
            async with db_lock:
                current_price = await self._get_current_stock_price(ticker)
            quote_captured_at = time.monotonic()
            if not math.isfinite(current_price) or current_price <= 0:
                logger.error(f"{ticker} current price query failed")
                return {"success": False, "error": "Current price query failed"}

            # Network-only (no shared cursor) — safe to run outside the lock.
            rank_change_percentage, rank_change_msg = await self._get_trading_value_rank_change(ticker)

            from pdf_converter import pdf_to_markdown_text

            report_content = pdf_to_markdown_text(pdf_report_path)
            trigger_info = getattr(self, 'trigger_info_map', {}).get(ticker, {})
            trigger_type = trigger_info.get('trigger_type', '')
            trigger_mode = trigger_info.get('trigger_mode', '')

            scenario = await self._extract_trading_scenario(
                report_content,
                rank_change_msg,
                ticker=ticker,
                sector=None,
                trigger_type=trigger_type,
                trigger_mode=trigger_mode,
                db_lock=db_lock,
                sector_profile=self._report_sector_profile(ticker),
            )
            from prism_core.reentry_v3_live import kis_master_sector
            from prism_core.sector_names import fill_missing_sector, normalize_kr_sector
            scenario = await fill_missing_sector(
                scenario, lambda: normalize_kr_sector(kis_master_sector(ticker) or ""))

            scenario = apply_buy_scenario_contract(
                scenario, market="KR", entry_price=current_price
            )
            raw_decision = scenario.get("decision", "No entry")
            sector = scenario.get("sector", "Unknown")

            return {
                "success": True,
                "ticker": ticker,
                "company_name": company_name,
                "current_price": current_price,
                "quote_captured_at_monotonic": quote_captured_at,
                "scenario": scenario,
                "decision": self._normalize_decision(raw_decision),
                "raw_decision": raw_decision,
                "sector": sector,
                "rank_change_percentage": rank_change_percentage,
                "rank_change_msg": rank_change_msg,
            }

        except Exception as e:
            logger.error(f"Error analyzing report: {str(e)}")
            logger.error(traceback.format_exc())
            return {"success": False, "error": str(e)}

    async def analyze_report(
        self,
        pdf_report_path: str,
        precomputed_core: Dict[str, Any] = None,
    ) -> Dict[str, Any]:
        """
        Analyze stock analysis report and make trading decision

        Args:
            pdf_report_path: PDF analysis report file path
            precomputed_core: Optional result of `_analyze_report_core` computed
                ahead of time (e.g. by the parallel buy-analysis pre-pass in
                `process_reports`). When provided it is used instead of paying the
                heavy scenario LLM call again. All holdings-dependent, order-
                sensitive gates below still run sequentially and unchanged.

        Returns:
            Dict: Trading decision result
        """
        # Cheap pre-gate: skip the per-stock scenario LLM for a held stock that
        # cannot pyramid-add (#288) regardless of regime. The full add-gate requires
        # (row_count < max) AND (profit >= min) — both regime-independent and computed
        # from DB + price only. When they fail, the full path returns "Already holding"
        # anyway, so we return that here without paying for the ~2.5min scenario LLM.
        # Winners with room fall through to full analysis (the LLM supplies
        # market_condition for the regime check), so pyramiding is fully preserved.
        # Fail-open: any error in the cheap check falls back to full analysis.
        try:
            pre_ticker, pre_company = await self._extract_ticker_info(pdf_report_path)
        except Exception:
            pre_ticker, pre_company = None, None
        if pre_ticker and await self._is_ticker_in_holdings(pre_ticker):
            try:
                account_key, _ = self._account_scope()
                existing = get_existing_position_for_ticker(self.cursor, pre_ticker, account_key=account_key)
                pre_price = await self._get_current_stock_price(pre_ticker)
                can_add, why = pyramid_add_possible_ignoring_regime(
                    existing_avg_buy_price=existing.get("avg_buy_price", 0.0),
                    current_price=pre_price,
                    existing_row_count=existing.get("row_count", 0),
                    ownership=existing.get("pyramid_ownership"),
                )
            except Exception as e:
                logger.warning(
                    f"{pre_ticker} pyramid pre-gate check failed ({e}); running full analysis"
                )
                can_add = True  # fail-open: never skip analysis on uncertainty
            if not can_add:
                logger.info(
                    f"{pre_ticker}({pre_company}) already in holdings — pyramid pre-gate "
                    f"blocked ({why}); skipping scenario LLM"
                )
                from prism_core import pyramid_ledger
                pyramid_ledger.emit_gate(self, market="KR", ticker=pre_ticker, stage="pre_gate", allowed=False,
                                         reason=why, existing=existing, current_price=pre_price,
                                         decision_id=f"report:{os.path.basename(pdf_report_path)}")
                return {
                    "success": True,
                    "decision": "Already holding",
                    "ticker": pre_ticker,
                    "company_name": pre_company,
                    "current_price": pre_price,
                }

        # Use the precomputed core analysis from the parallel pre-pass when
        # available; otherwise compute it now (fallback preserves old behavior).
        if precomputed_core is not None:
            analysis_result = precomputed_core
        else:
            analysis_result = await self._analyze_report_core(pdf_report_path)
        if not analysis_result.get("success", False):
            return analysis_result

        ticker = analysis_result.get("ticker")
        company_name = analysis_result.get("company_name")

        is_holding = await self._is_ticker_in_holdings(ticker)
        if is_holding:
            # Post-FTD 파일럿 윈도우: 중복매수(피라미딩) 동결. 이미 보유 종목에 추가 진입을
            # 금지한다(신규 정찰 진입만 허용). sim/real 공통 결정 경로에서 매수 전에 차단해
            # 시뮬레이터와 실주문이 동일하게 스킵된다. fail-open: 판정 예외 시 기존 로직 유지.
            try:
                from cores.regime_policy import pilot_reexposure_active
                _pilot_freeze = pilot_reexposure_active("kr")
            except Exception:
                _pilot_freeze = False
            if _pilot_freeze:
                logger.info(f"[PULSE_PILOT] 중복매수 동결: {ticker}({company_name}) already in holdings")
                from prism_core import pyramid_ledger
                pyramid_ledger.emit_gate(self, market="KR", ticker=ticker, stage="gate", allowed=False,
                                         reason="PILOT_FREEZE", current_price=analysis_result.get("current_price"),
                                         decision_id=f"report:{os.path.basename(pdf_report_path)}")
                return {
                    "success": True,
                    "decision": "Already holding",
                    "ticker": ticker,
                    "company_name": company_name,
                    "current_price": analysis_result.get("current_price", 0),
                }
            # Pyramiding (#288): allow an additional independent entry only when the
            # strong-bull add-gate passes. Otherwise keep the legacy hard block.
            scenario = analysis_result.get("scenario", {}) or {}
            current_price = analysis_result.get("current_price", 0)
            account_key, _ = self._account_scope()
            existing = get_existing_position_for_ticker(self.cursor, ticker, account_key=account_key)
            allowed, reason = evaluate_pyramid_add_gate(
                market_condition=scenario.get("market_condition", ""),
                existing_avg_buy_price=existing.get("avg_buy_price", 0.0),
                current_price=current_price,
                existing_row_count=existing.get("row_count", 0),
                ownership=existing.get("pyramid_ownership"),
            )
            from prism_core import pyramid_ledger
            pyramid_ledger.emit_gate(self, market="KR", ticker=ticker, stage="gate", allowed=allowed, reason=reason,
                                     existing=existing, current_price=current_price,
                                     regime=scenario.get("_deterministic_market_regime"),
                                     decision_id=f"report:{os.path.basename(pdf_report_path)}")
            if not allowed:
                logger.info(f"{ticker}({company_name}) already in holdings — add gate blocked: {reason}")
                return {
                    "success": True,
                    "decision": "Already holding",
                    "ticker": ticker,
                    "company_name": company_name,
                    "current_price": current_price,
                }

            logger.info(f"{ticker}({company_name}) pyramiding add gate passed: {reason}")
            # Tag as an add and pass through to the normal buy path (which still
            # independently gates on Enter/score/sector_diverse).
            analysis_result["is_add"] = True
            analysis_result["existing_avg_buy_price"] = existing.get("avg_buy_price", 0.0)
            analysis_result["existing_row_count"] = existing.get("row_count", 0)

        sector = analysis_result.get("sector", "Unknown")
        analysis_result["sector_diverse"] = (
            await self._check_sector_diversity(sector, is_pyramiding_add=True) if analysis_result.get("is_add")
            else await self._check_sector_diversity(sector))
        return analysis_result

    @staticmethod
    def _normalize_decision(decision: str) -> str:
        """Normalize AI decision string to canonical English form.

        Delegates to prism_core.parsing.normalize_decision_kr (issue #412 Phase 1).
        Behavior unchanged: maps variants to {'Enter', 'Watch', 'Skip'}.
        """
        from prism_core.parsing import normalize_decision_kr
        return normalize_decision_kr(decision)

    def _parse_price_value(self, value: Any) -> float:
        """Parse price value and convert to number (delegates to tracking.helpers)"""
        return parse_price_value(value)

    def _get_trigger_win_rate(self, trigger_type: str) -> str:
        """Return clearly separated actual-trade and Candidate trigger stats."""
        if not trigger_type or not self.conn:
            return ""
        try:
            from tracking.performance_feedback import (
                format_trigger_feedback,
                get_trigger_feedback,
            )

            feedback = get_trigger_feedback(self.conn.cursor(), "KR", trigger_type)
            lines = format_trigger_feedback(feedback, language="ko")
            return f"📡 {' / '.join(lines)}" if lines else ""
        except Exception:
            return ""

    async def _save_watchlist_item(
        self,
        ticker: str,
        company_name: str,
        current_price: float,
        buy_score: int,
        min_score: int,
        decision: str,
        skip_reason: str,
        scenario: Dict[str, Any],
        sector: str,
        was_traded: bool = False,
        skip_detail: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Save deferred KR analyses for watchlist and performance tracking."""
        try:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            target_price = scenario.get("target_price", 0)
            stop_loss = scenario.get("stop_loss", 0)
            investment_period = scenario.get("investment_period", self.PERIOD_SHORT)
            portfolio_analysis = scenario.get("portfolio_analysis", "")
            valuation_analysis = scenario.get("valuation_analysis", "")
            sector_outlook = scenario.get("sector_outlook", "")
            market_condition = scenario.get("market_condition", "")
            rationale = scenario.get("rationale", "")

            trigger_info = getattr(self, "trigger_info_map", {}).get(ticker, {})
            trigger_type = trigger_info.get("trigger_type", "")
            trigger_mode = trigger_info.get("trigger_mode", "")
            # This row stores scenario target/stop, never the screening proxy.
            risk_reward_ratio = scenario.get("risk_reward_ratio")

            self.cursor.execute(
                """
                INSERT INTO watchlist_history
                (ticker, company_name, current_price, analyzed_date, buy_score, min_score,
                 decision, skip_reason, target_price, stop_loss, investment_period, sector,
                 scenario, portfolio_analysis, valuation_analysis, sector_outlook,
                 market_condition, rationale, trigger_type, trigger_mode, risk_reward_ratio, was_traded)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticker,
                    company_name,
                    current_price,
                    now,
                    buy_score,
                    min_score,
                    decision,
                    skip_reason,
                    target_price,
                    stop_loss,
                    investment_period,
                    sector,
                    json.dumps(scenario, ensure_ascii=False),
                    portfolio_analysis,
                    valuation_analysis,
                    sector_outlook,
                    market_condition,
                    rationale,
                    trigger_type,
                    trigger_mode,
                    risk_reward_ratio,
                    1 if was_traded else 0,
                ),
            )
            watchlist_id = self.cursor.lastrowid
            decision_id = scenario.get("_decision_id") or f"watchlist:KR:{watchlist_id}"

            self.cursor.execute(
                """
                INSERT INTO analysis_performance_tracker
                (watchlist_id, decision_id, ticker, company_name, trigger_type, trigger_mode,
                 analyzed_date, analyzed_price, decision, was_traded, skip_reason,
                 buy_score, min_score, target_price, stop_loss, risk_reward_ratio,
                 tracking_status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    watchlist_id,
                    decision_id,
                    ticker,
                    company_name,
                    trigger_type,
                    trigger_mode,
                    now,
                    current_price,
                    decision,
                    1 if was_traded else 0,
                    skip_reason,
                    buy_score,
                    min_score,
                    target_price,
                    stop_loss,
                    risk_reward_ratio,
                    now,
                    now,
                ),
            )
            self.conn.commit()
            try:
                slots_used = await self._get_current_slots_count()
                decision_context = {
                    "decision": decision,
                    "skip_reason": skip_reason,
                    "was_traded": bool(was_traded),
                    "price": current_price,
                    "buy_score": buy_score,
                    "min_score": min_score,
                    "rationale": rationale,
                    "watchlist_id": watchlist_id,
                }
                stored_decision_context = scenario.get("_decision_context")
                if isinstance(stored_decision_context, dict):
                    decision_context.update(stored_decision_context)
                if isinstance(skip_detail, dict):   # stable skip codes + gate numbers (prism_core.skip_reasons)
                    decision_context.update(skip_detail)
                observe_or_emit(self, emit_trading_context,
                    "candidate.evaluated",
                    market="KR",
                    ticker=ticker,
                    company_name=company_name,
                    decision_id=decision_id,
                    position_id=scenario.get("_position_id"),
                    trigger_type=trigger_type,
                    trigger_mode=trigger_mode,
                    scenario=scenario,
                    decision_context=decision_context,
                    portfolio_context={"slots_used": slots_used, "slots_max": getattr(self, "max_slots", 10)},
                    entry_quality_context=_capture_entry_quality_context(
                        cursor=getattr(self, "cursor", None), scenario=scenario,
                        current_price=current_price, trigger_type=trigger_type,
                    ),
                    source="kr_batch_watchlist",
                    research_context=getattr(self, "_trend_research_snapshots", {}).get(ticker),
                )
                from observability.decision_inputs import emit_decision_inputs
                emit_decision_inputs(self, market="KR", ticker=ticker, decision_id=decision_id, scenario=scenario,
                                     current_price=current_price, decision=decision, source="kr_batch_watchlist")
            except EffectsFailure:
                raise
            except Exception as context_error:
                logger.warning("[CONTEXT_LEDGER][KR] candidate snapshot skipped: %s", context_error)
            logger.info(
                f"{ticker}({company_name}) watchlist save complete - "
                f"Score: {buy_score}/{min_score}, Reason: {skip_reason}, Trigger: {trigger_type}"
            )
            return True
        except Exception as e:
            logger.error(f"{ticker} Error saving watchlist: {str(e)}")
            if getattr(self, "_no_order_effects", None) is not None:
                raise EffectsFailure("Isolated watchlist write failed") from None
            logger.error(traceback.format_exc())
            return False

    @staticmethod
    def _position_pending_kr_enabled() -> bool:
        return os.environ.get("POSITION_PENDING_KR_ENABLED", "false").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    def _require_pending_entry_ready(self) -> IntentStore:
        """Validate the opt-in KR pending dependencies before any entry write."""

        if not self._position_ledger_enabled():
            raise RuntimeError("KR pending entry requires the position ledger")
        if getattr(self, "_position_pending_kr_ready", None) is not True:
            raise RuntimeError("KR pending entry ledger initialization is not ready")
        if not isinstance(self.conn, sqlite3.Connection) or self.conn.in_transaction:
            raise RuntimeError("KR pending entry requires an idle agent connection")

        try:
            intent_store = IntentStore(self.db_path)
            PositionStore(self.conn).ensure_schema()
            ExitEffectStore(self.conn).ensure_schema()
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        return intent_store

    def _build_pending_kr_entry_message(
        self,
        *,
        ticker: str,
        company_name: str,
        current_price: float,
        scenario: Dict[str, Any],
        rank_change_msg: str,
        trigger_type: str,
    ) -> str:
        """Build the existing first-entry message without enqueueing it."""
        from prism_core.buy_message import render_buy_message

        return render_buy_message(
            market="KR", company_name=company_name, ticker=ticker, current_price=current_price,
            scenario=scenario, rank_change_msg=rank_change_msg,
            trigger_win_rate=self._get_trigger_win_rate(trigger_type),
            parse_price=self._parse_price_value)

    def _prepare_pending_kr_entry(
        self,
        *,
        ticker: str,
        company_name: str,
        current_price: float,
        scenario: Dict[str, Any],
        rank_change_msg: str,
        source_decision_id: str,
        source: str = "kr_batch",
        is_add: bool = False,
        expected_open_count: int | None = None,
        cash_amount: int | None = None,
    ) -> _PreparedKrEntry:
        """Atomically persist the legacy holding, intent, and PENDING_ENTRY."""

        intent_store = self._require_pending_entry_ready()
        account_id, account_name = self._account_scope()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        trigger_info = getattr(self, "trigger_info_map", {}).get(ticker, {})
        trigger_type = trigger_info.get("trigger_type", "AI Analysis")
        trigger_mode = trigger_info.get(
            "trigger_mode", getattr(self, "trigger_mode", "unknown")
        )
        scenario = dict(scenario)
        scenario.setdefault("_decision_id", source_decision_id)
        if _account_slots_of(self):  # the row remembers the slot count it is sized under
            from prism_core.account_slots import stamp
            stamp(scenario, self.max_slots)
        try:
            slots_before = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM stock_holdings WHERE account_key=?",
                    (account_id,),
                ).fetchone()[0]
            )
        except Exception:
            slots_before = 0

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._assert_legacy_pyramid_allowed(ticker, is_add=is_add, account_key=account_id)
            position_store = PositionStore(self.conn)
            position_store.assert_entry_attempt_allowed(
                market="KR",
                account_id=account_id,
                symbol=ticker,
                allow_existing_open=is_add,
                expected_open_count=expected_open_count,
            )
            cursor = self.conn.execute(
                """
                INSERT INTO stock_holdings
                (account_key, account_name, ticker, company_name, buy_price,
                 buy_date, current_price, last_updated, scenario, target_price,
                 stop_loss, trigger_type, trigger_mode, sector)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    account_name,
                    ticker,
                    company_name,
                    current_price,
                    now,
                    current_price,
                    now,
                    json.dumps(scenario, ensure_ascii=False),
                    scenario.get("target_price", 0),
                    scenario.get("stop_loss", 0),
                    trigger_type,
                    trigger_mode,
                    scenario.get("sector", "알 수 없음"),
                ),
            )
            legacy_holding_id = int(cursor.lastrowid)
            position_id = legacy_position_id("KR", legacy_holding_id)
            scenario["_position_id"] = position_id
            intent = OrderIntent.create(
                market="KR",
                account_id=account_id,
                symbol=ticker,
                side="buy",
                order_style="smart",
                source=source,
                source_decision_id=source_decision_id,
                source_position_id=legacy_position_id("KR", legacy_holding_id),
                cash_amount=cash_amount,
                limit_price=current_price,
                reason="AI analysis entry",
            )
            created, reservation = intent_store.reserve_in_transaction(
                self.conn, intent
            )
            if not created:
                raise RuntimeError("KR pending entry intent already exists")
            position_store.prepare_entry(
                market="KR",
                legacy_holding_id=legacy_holding_id,
                account_id=account_id,
                account_name=account_name,
                symbol=ticker,
                intent_id=intent.id,
                entry_price=current_price,
                opened_at=now,
            )
            message = self._build_pending_kr_entry_message(
                ticker=ticker,
                company_name=company_name,
                current_price=current_price,
                scenario=scenario,
                rank_change_msg=rank_change_msg,
                trigger_type=trigger_type,
            )
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

        return _PreparedKrEntry(
            legacy_holding_id=legacy_holding_id,
            account_id=account_id,
            account_name=account_name,
            symbol=ticker,
            intent=intent,
            intent_store=intent_store,
            reservation=reservation,
            message=message,
            company_name=company_name,
            current_price=current_price,
            scenario=scenario,
            trigger_type=trigger_type,
            trigger_mode=trigger_mode,
            is_add=is_add,
            slots_before=slots_before,
        )

    async def _execute_pending_kr_entry(
        self, prepared: _PreparedKrEntry, *, current_price: float
    ) -> Dict[str, Any]:
        blocked = self._pilot_broker_budget_block(
            prepared.scenario,
            float(prepared.intent.cash_amount) if prepared.intent.cash_amount is not None else None,
            current_price,
        )
        if blocked is not None:
            return blocked
        async with ExecutionService.domestic(
            account_name=prepared.account_name,
            intent_store=prepared.intent_store,
        ) as trading:
            return await trading.execute_pre_reserved_buy(
                stock_code=prepared.symbol,
                buy_amount=(float(prepared.intent.cash_amount) if prepared.intent.cash_amount is not None else None),
                limit_price=current_price,
                intent=prepared.intent,
                reservation=prepared.reservation,
                quote_validator=self._buy_quote_validator(prepared.scenario, is_add=prepared.is_add, ticker=prepared.symbol, account_key=prepared.account_id),
                **({"strict_budget": True} if ((prepared.scenario.get("regime_entry_policy") or {}).get("mode") == "rebound_pilot" or prepared.scenario.get("micro_split")) else {}),
            )

    def _queue_message(
        self,
        message: str,
        msg_type: str | None,
        *,
        effect_id: str | None = None,
    ) -> None:
        """Append a message while preserving optional durable-effect linkage."""

        self.message_queue.append(message)
        self._msg_types.append(msg_type)
        effect_ids = getattr(self, "_msg_effect_ids", None)
        if not isinstance(effect_ids, list):
            effect_ids = []
            self._msg_effect_ids = effect_ids
        while len(effect_ids) < len(self.message_queue) - 1:
            effect_ids.append(None)
        effect_ids.append(effect_id)

    def _message_effect_id(self, index: int) -> str | None:
        effect_ids = getattr(self, "_msg_effect_ids", None)
        if isinstance(effect_ids, list) and index < len(effect_ids):
            value = effect_ids[index]
            return str(value) if value else None
        return None

    def _clear_message_queue(self) -> None:
        self.message_queue = []
        self._msg_types = []
        self._msg_effect_ids = []

    def _complete_pending_kr_entry(self, prepared: _PreparedKrEntry) -> None:
        """Commit OPEN before making the prebuilt message externally visible."""

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            PositionStore(self.conn).complete_entry(
                market="KR",
                legacy_holding_id=prepared.legacy_holding_id,
                account_id=prepared.account_id,
                symbol=prepared.symbol,
                intent_id=prepared.intent.id,
            )
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        decision_context = {
            "decision": "entry",
            "price": prepared.current_price,
            "buy_score": prepared.scenario.get("buy_score"),
            "min_score": prepared.scenario.get("min_score"),
            "rationale": prepared.scenario.get("rationale"),
            "is_add": prepared.is_add,
        }
        stored_decision_context = prepared.scenario.get("_decision_context")
        if isinstance(stored_decision_context, dict):
            decision_context.update(stored_decision_context)
        observe_or_emit(self, emit_trading_context,
            "entry.executed",
            market="KR",
            ticker=prepared.symbol,
            company_name=prepared.company_name,
            decision_id=prepared.intent.source_decision_id,
            position_id=prepared.intent.source_position_id,
            trigger_type=prepared.trigger_type,
            trigger_mode=prepared.trigger_mode,
            scenario=prepared.scenario,
            decision_context=decision_context,
            portfolio_context={
                "slots_before": prepared.slots_before,
                "slots_after": prepared.slots_before + 1,
                "slots_max": getattr(self, "max_slots", 10),
            },
            execution_context={
                "simulator_recorded": True,
                "entry_price": prepared.current_price,
                "execution_profile_ref": execution_profile_ref(prepared.account_id),
                "legacy_holding_id": prepared.legacy_holding_id,
                "intent_id": prepared.intent.id,
            },
            source="kr_pending_entry",
        )
        self._queue_message(prepared.message, "analysis")

    def _fail_pending_kr_entry(self, prepared: _PreparedKrEntry) -> None:
        """Atomically remove the legacy holding and tombstone a rejected entry."""

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            deleted = self.conn.execute(
                "DELETE FROM stock_holdings "
                "WHERE id=? AND account_key=? AND ticker=?",
                (
                    prepared.legacy_holding_id,
                    prepared.account_id,
                    prepared.symbol,
                ),
            ).rowcount
            if deleted != 1:
                raise RuntimeError("pending entry holding changed before compensation")
            PositionStore(self.conn).fail_entry(
                market="KR",
                legacy_holding_id=prepared.legacy_holding_id,
                account_id=prepared.account_id,
                symbol=prepared.symbol,
                intent_id=prepared.intent.id,
            )
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def _build_pending_kr_exit_message(
        self,
        *,
        ticker: str,
        company_name: str,
        buy_price: float,
        sell_price: float,
        profit_rate: float,
        holding_days: int,
        sell_reason: str,
        trigger_type: str,
    ) -> str:
        """Build the existing KR sell message without making it visible."""

        arrow = "⬆️" if profit_rate > 0 else "⬇️" if profit_rate < 0 else "➖"
        message = (
            f"📉 매도: {company_name}({ticker})\n"
            f"매수가: {buy_price:,.0f}원\n"
            f"매도가: {sell_price:,.0f}원\n"
            f"수익률: {arrow} {abs(profit_rate):.2f}%\n"
            f"보유기간: {holding_days}일\n"
            f"매도이유: {sell_reason}"
        )
        trigger_win_rate = self._get_trigger_win_rate(trigger_type)
        if trigger_win_rate:
            message += f"\n{trigger_win_rate}"
        return message

    def _prepare_pending_kr_exit(
        self,
        *,
        stock_data: Dict[str, Any],
        sell_reason: str,
        exit_kind: Optional[str] = None,
        source: str = "kr_batch",
        source_decision_id: str | None = None,
        quantity: int | None = None,
        order_style: str = "smart",
        limit_price: Any = _DEFAULT_KR_EXIT_LIMIT,
    ) -> _PreparedKrExit:
        """Atomically reserve one live KR holding and mark it PENDING_EXIT."""

        intent_store = self._require_pending_entry_ready()
        symbol = str(stock_data.get("ticker") or "").strip().upper()
        if not symbol:
            raise ValueError("ticker is required for KR pending exit")
        account_id = str(
            stock_data.get("account_key") or self._account_scope()[0]
        ).strip()
        account_name = str(
            stock_data.get("account_name") or self._account_scope()[1]
        )
        requested_id = stock_data.get("id")

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            position_store = PositionStore(self.conn)
            position_store.assert_exit_attempt_allowed(
                market="KR", account_id=account_id, symbol=symbol
            )
            if requested_id is None:
                rows = self.conn.execute(
                    "SELECT * FROM stock_holdings "
                    "WHERE ticker=? AND account_key=? ORDER BY id",
                    (symbol, account_id),
                ).fetchall()
                if len(rows) != 1:
                    raise RuntimeError(
                        "KR pending exit requires one exact legacy holding id"
                    )
                row = rows[0]
                ticker_row_count = 1
            else:
                row = self.conn.execute(
                    "SELECT * FROM stock_holdings "
                    "WHERE id=? AND ticker=? AND account_key=? LIMIT 1",
                    (requested_id, symbol, account_id),
                ).fetchone()
                if row is None:
                    raise RuntimeError("KR pending exit legacy holding is not live")
                ticker_row_count = int(
                    self.conn.execute(
                        "SELECT COUNT(*) FROM stock_holdings "
                        "WHERE ticker=? AND account_key=?",
                        (symbol, account_id),
                    ).fetchone()[0]
                )

            live = dict(row)
            legacy_holding_id = int(live["id"])
            position_id = legacy_position_id("KR", legacy_holding_id)
            sell_price = float(stock_data.get("current_price") or 0)
            buy_price = float(live.get("buy_price") or 0)
            try:
                from prism_core.micro_split_live import exit_basis
                _micro = exit_basis(self.cursor, "KR", [legacy_holding_id], live.get("scenario"))
                if _micro is not None:
                    # Micro-split row keeps the initial price; record the cost-weighted entry.
                    buy_price, live["scenario"] = _micro
                    live["buy_price"] = buy_price
            except Exception as micro_error:  # noqa: BLE001 - never block a protective exit
                logger.warning("[MICRO_SPLIT][KR] pending exit basis unavailable: %s", micro_error)
            from prism_core.journal_facts import stop_changes
            _stop_changes = stop_changes(  # read while the holding row and its log exist
                self.cursor, market="KR", holding_ids=[legacy_holding_id], scenario=live.get("scenario"),
                account_key=account_id, ticker=symbol, buy_date=live.get("buy_date"))
            if buy_price <= 0 or sell_price <= 0:
                raise ValueError("buy_price and current_price must be positive")
            buy_date = str(live.get("buy_date") or "")
            buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S")
            now_datetime = datetime.now()
            sell_date = now_datetime.strftime("%Y-%m-%d %H:%M:%S")
            profit_rate = ((sell_price - buy_price) / buy_price) * 100
            # a row that sold parts earlier closes as one position (prism_core.micro_split_live)
            from prism_core.micro_split_live import position_profit_rate
            profit_rate = position_profit_rate(profit_rate, live.get("scenario"))
            holding_days = (now_datetime - buy_datetime).days
            normalized_order_style = str(order_style).strip().lower()
            if normalized_order_style not in {"smart", "market"}:
                raise ValueError("KR pending exit order_style must be smart or market")
            resolved_limit_price = (
                sell_price
                if limit_price is _DEFAULT_KR_EXIT_LIMIT
                else None if limit_price is None else float(limit_price)
            )
            try:
                from prism_core import core_hold_live
                from reentry_cooldown import classify_exit_kind

                # a LIVE core holding's sale is a core exit, not a stop-out (re-entry watch)
                exit_kind = core_hold_live.exit_kind(stock_data, "KR") or exit_kind
                classified_exit_kind = classify_exit_kind(sell_reason, exit_kind)
            except Exception:
                classified_exit_kind = exit_kind

            intent = OrderIntent.create(
                market="KR",
                account_id=account_id,
                symbol=symbol,
                side="sell",
                order_style=normalized_order_style,
                source=source,
                source_decision_id=source_decision_id,
                source_position_id=position_id,
                quantity=quantity,
                limit_price=resolved_limit_price,
                reason=sell_reason,
            )
            created, reservation = intent_store.reserve_in_transaction(
                self.conn, intent
            )
            if not created:
                raise RuntimeError("KR pending exit intent already exists")
            position_store.prepare_exit_many(
                market="KR",
                account_id=account_id,
                symbol=symbol,
                position_ids=(position_id,),
                intent_id=intent.id,
            )
            company_name = str(live.get("company_name") or "")
            trigger_type = str(live.get("trigger_type") or "AI Analysis")
            message = self._build_pending_kr_exit_message(
                ticker=symbol,
                company_name=company_name,
                buy_price=buy_price,
                sell_price=sell_price,
                profit_rate=profit_rate,
                holding_days=holding_days,
                sell_reason=sell_reason,
                trigger_type=trigger_type,
            )
            journal_stock_data = dict(live)
            journal_stock_data["current_price"] = sell_price
            journal_stock_data["stop_changes"] = _stop_changes
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

        return _PreparedKrExit(
            legacy_holding_id=legacy_holding_id,
            position_ids=(position_id,),
            account_id=account_id,
            account_name=account_name,
            symbol=symbol,
            intent=intent,
            intent_store=intent_store,
            reservation=reservation,
            order_style=normalized_order_style,
            quantity=quantity,
            limit_price=resolved_limit_price,
            sell_price=sell_price,
            sell_date=sell_date,
            profit_rate=profit_rate,
            holding_days=holding_days,
            exit_kind=classified_exit_kind,
            sell_reason=sell_reason,
            delete_by_id=requested_id is not None and ticker_row_count > 1,
            company_name=company_name,
            buy_price=buy_price,
            buy_date=buy_date,
            scenario_json=str(live.get("scenario") or "{}"),
            trigger_type=trigger_type,
            trigger_mode=str(live.get("trigger_mode") or "unknown"),
            sector=live.get("sector"),
            message=message,
            journal_stock_data=journal_stock_data,
        )

    async def _execute_pending_kr_exit(
        self, prepared: _PreparedKrExit
    ) -> Dict[str, Any]:
        """Execute one committed pre-reserved KR exit through its originating store."""

        async with ExecutionService.domestic(
            account_name=prepared.account_name,
            intent_store=prepared.intent_store,
        ) as trading:
            order_kwargs = {
                "stock_code": prepared.symbol,
                "quantity": prepared.quantity,
                "intent": prepared.intent,
                "reservation": prepared.reservation,
            }
            if prepared.limit_price is not None:
                order_kwargs["limit_price"] = prepared.limit_price
            return await trading.execute_pre_reserved_sell(**order_kwargs)

    async def _execute_pending_kr_local_flat_exit(
        self, prepared: _PreparedKrExit
    ) -> Dict[str, Any]:
        """Consume the reservation as an audited local-flat reconciliation."""

        async with ExecutionService.domestic(
            account_name=prepared.account_name,
            intent_store=prepared.intent_store,
        ) as trading:
            return await trading.execute_pre_reserved_local_flat_sell(
                intent=prepared.intent,
                reservation=prepared.reservation,
            )

    def _complete_pending_kr_exit(self, prepared: _PreparedKrExit) -> None:
        """Atomically close legacy/ledger state and persist effect candidates."""

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                INSERT INTO trading_history
                (account_key, account_name, ticker, company_name, buy_price,
                 buy_date, sell_price, sell_date, profit_rate, holding_days,
                 scenario, trigger_type, trigger_mode, sector, exit_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prepared.account_id,
                    prepared.account_name,
                    prepared.symbol,
                    prepared.company_name,
                    prepared.buy_price,
                    prepared.buy_date,
                    prepared.sell_price,
                    prepared.sell_date,
                    prepared.profit_rate,
                    prepared.holding_days,
                    prepared.scenario_json,
                    prepared.trigger_type,
                    prepared.trigger_mode,
                    prepared.sector,
                    prepared.exit_kind,
                ),
            )
            if prepared.delete_by_id:
                deleted = self.conn.execute(
                    "DELETE FROM stock_holdings "
                    "WHERE id=? AND ticker=? AND account_key=?",
                    (
                        prepared.legacy_holding_id,
                        prepared.symbol,
                        prepared.account_id,
                    ),
                ).rowcount
            else:
                deleted = self.conn.execute(
                    "DELETE FROM stock_holdings "
                    "WHERE ticker=? AND account_key=?",
                    (prepared.symbol, prepared.account_id),
                ).rowcount
            if deleted != 1:
                raise RuntimeError(
                    "pending exit legacy holding changed before completion"
                )
            PositionStore(self.conn).complete_exit_many(
                market="KR",
                account_id=prepared.account_id,
                symbol=prepared.symbol,
                position_ids=prepared.position_ids,
                intent_id=prepared.intent.id,
                exit_price=prepared.sell_price,
                realized_pnl_pct=prepared.profit_rate,
                exit_kind=prepared.exit_kind,
                closed_at=prepared.sell_date,
            )
            ExitEffectStore(self.conn).enqueue_exit_effects(
                intent_id=prepared.intent.id,
                market="KR",
                account_id=prepared.account_id,
                symbol=prepared.symbol,
                source=prepared.intent.source,
                payload={
                    "version": 1,
                    "event_id": prepared.intent.id,
                    "market": "KR",
                    "source": prepared.intent.source,
                    "account_id": prepared.account_id,
                    "account_name": prepared.account_name,
                    "symbol": prepared.symbol,
                    "company_name": prepared.company_name,
                    "sell_price": prepared.sell_price,
                    "buy_price": prepared.buy_price,
                    "profit_rate": prepared.profit_rate,
                    "holding_days": prepared.holding_days,
                    "sell_reason": prepared.sell_reason,
                    "exit_kind": prepared.exit_kind,
                    "message": prepared.message,
                    "journal_stock_data": prepared.journal_stock_data,
                },
            )
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

        try:
            self._emit_exit_context_snapshot(
                ticker=prepared.symbol,
                company_name=prepared.company_name,
                scenario_json=prepared.scenario_json,
                legacy_holding_ids=(prepared.legacy_holding_id,),
                trigger_type=prepared.trigger_type,
                trigger_mode=prepared.trigger_mode,
                sell_reason=prepared.sell_reason,
                exit_kind=prepared.exit_kind,
                buy_price=prepared.buy_price,
                sell_price=prepared.sell_price,
                profit_rate=prepared.profit_rate,
                holding_days=prepared.holding_days,
                account_key=prepared.account_id,
                decision_id=prepared.intent.source_decision_id,
                intent_id=prepared.intent.id,
                source="kr_pending_exit",
            )
        except Exception as context_error:
            logger.warning(
                "[CONTEXT_LEDGER][KR] pending exit snapshot skipped: %s",
                context_error,
            )

        self._queue_message(
            prepared.message,
            "analysis",
            effect_id=f"{prepared.intent.id}:telegram",
        )
        logger.info(
            "%s(%s) pending exit complete (return: %.2f%%)",
            prepared.symbol,
            prepared.company_name,
            prepared.profit_rate,
        )

    def _fail_pending_kr_exit(self, prepared: _PreparedKrExit) -> None:
        """Return an explicitly rejected exit to OPEN without legacy effects."""

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            PositionStore(self.conn).fail_exit_many(
                market="KR",
                account_id=prepared.account_id,
                symbol=prepared.symbol,
                position_ids=prepared.position_ids,
                intent_id=prepared.intent.id,
            )
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def _quarantine_pending_kr_exit(self, prepared: _PreparedKrExit) -> None:
        """Quarantine an uncertain broker outcome without legacy effects."""

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            PositionStore(self.conn).quarantine_pending_exit_many(
                market="KR",
                account_id=prepared.account_id,
                symbol=prepared.symbol,
                position_ids=prepared.position_ids,
                intent_id=prepared.intent.id,
            )
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    async def _after_pending_kr_exit_closed(
        self, prepared: _PreparedKrExit
    ) -> None:
        """Post-CLOSED extension point for enhanced-agent deferred cleanup."""

    async def _run_pending_kr_exit_post_commit(
        self, prepared: _PreparedKrExit
    ) -> None:
        """Run journal and subclass cleanup only after durable CLOSED state."""

        row = self.conn.execute(
            "SELECT status, exit_intent_id FROM positions "
            "WHERE id=? AND market='KR' AND account_id=?",
            (prepared.position_ids[0], prepared.account_id),
        ).fetchone()
        if (
            row is None
            or str(row[0]) != "CLOSED"
            or str(row[1]) != prepared.intent.id
        ):
            raise RuntimeError("KR pending exit post-commit requires durable CLOSED")
        async def deliver_journal(_payload: dict[str, Any]):
            if getattr(self, "enable_journal", True) is False:
                return "disabled-by-config"
            return await self._create_journal_entry(
                stock_data=prepared.journal_stock_data,
                sell_price=prepared.sell_price,
                profit_rate=prepared.profit_rate,
                holding_days=prepared.holding_days,
                sell_reason=prepared.sell_reason,
                exit_intent_id=prepared.intent.id,
            )

        try:
            outcome = await deliver_exit_effect_once(
                self.db_path,
                effect_id=f"{prepared.intent.id}:journal",
                effect_type="JOURNAL",
                handler=deliver_journal,
                owner=(
                    f"stock-agent:{os.getpid()}:journal:"
                    f"{prepared.intent.id[:12]}"
                ),
            )
            if outcome.status not in {"delivered", "already_delivered"}:
                logger.warning(
                    "Journal effect remains unresolved: intent=%s status=%s",
                    prepared.intent.id,
                    outcome.status,
                )
        except asyncio.CancelledError:
            raise
        except Exception as journal_err:
            logger.warning(
                "Journal effect delivery failed (non-critical): %s",
                type(journal_err).__name__,
            )
        await self._after_pending_kr_exit_closed(prepared)

    async def _deliver_pending_kr_exit_publish_effects(
        self,
        prepared: _PreparedKrExit,
        trade_result: Dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Deliver Redis/GCP independently after the exit is durably CLOSED."""

        publish_kwargs = {
            "ticker": prepared.symbol,
            "company_name": prepared.company_name,
            "price": prepared.sell_price,
            "buy_price": prepared.buy_price,
            "profit_rate": prepared.profit_rate,
            "sell_reason": prepared.sell_reason,
            "trade_result": trade_result,
            "market": "KR",
            "event_id": prepared.intent.id,
        }

        async def deliver_redis(_payload: dict[str, Any]):
            from messaging.redis_signal_publisher import publish_sell_signal

            return await publish_sell_signal(**publish_kwargs)

        async def deliver_gcp(_payload: dict[str, Any]):
            from messaging.gcp_pubsub_signal_publisher import publish_sell_signal

            return await publish_sell_signal(**publish_kwargs)

        outcomes = {}
        for effect_type, handler in (
            ("REDIS", deliver_redis),
            ("GCP", deliver_gcp),
        ):
            outcome = await deliver_exit_effect_once(
                self.db_path,
                effect_id=f"{prepared.intent.id}:{effect_type.lower()}",
                effect_type=effect_type,
                handler=handler,
                owner=(
                    f"stock-agent:{os.getpid()}:{effect_type.lower()}:"
                    f"{prepared.intent.id[:12]}"
                ),
            )
            outcomes[effect_type] = outcome.status
            if outcome.status not in {"delivered", "already_delivered"}:
                logger.warning(
                    "%s effect remains unresolved: intent=%s status=%s",
                    effect_type,
                    prepared.intent.id,
                    outcome.status,
                )
        return outcomes

    async def buy_stock(self, ticker: str, company_name: str, current_price: float, scenario: Dict[str, Any], rank_change_msg: str = "", is_add: bool = False) -> bool:
        """Preserve the public bool contract while exposing an internal typed result."""

        require_execution_runtime(self)
        result = await self._buy_stock_with_position(
            ticker,
            company_name,
            current_price,
            scenario,
            rank_change_msg,
            is_add=is_add,
        )
        return result.success

    async def _buy_stock_with_position(self, ticker: str, company_name: str, current_price: float, scenario: Dict[str, Any], rank_change_msg: str = "", is_add: bool = False) -> LegacyPositionWriteResult:
        """
        Process stock purchase

        Args:
            ticker: Stock code
            company_name: Company name
            current_price: Current stock price
            scenario: Trading scenario information
            rank_change_msg: Trading value ranking change info
            is_add: Pyramiding add (#288) — bypass the already-holding re-check and
                    insert an independent additional row instead of a first entry.

        Returns:
            Internal success result with the inserted legacy holding id.
        """
        require_execution_runtime(self)
        try:
            # Check if already holding (skipped for a pyramiding add)
            if not is_add and await self._is_ticker_in_holdings(ticker):
                logger.warning(f"{ticker}({company_name}) already in holdings")
                return LegacyPositionWriteResult(False, None)

            # Check available slots
            current_slots = await self._get_current_slots_count()
            if self._rows_full(current_slots, scenario):
                logger.warning(f"Holdings already at maximum ({self.max_slots})")
                if not is_add:  # a new name crowded out (ledger only)
                    from prism_core import pyramid_ledger
                    pyramid_ledger.emit_slot_blocked(self, market="KR", ticker=ticker, score=scenario.get("buy_score"),
                                                     price=current_price, decision_id=scenario.get("_decision_id"),
                                                     limit="MAX_SLOTS")
                return LegacyPositionWriteResult(False, None)

            # Check market-based maximum portfolio size
            max_portfolio_size = scenario.get('max_portfolio_size', self.max_slots)
            _ai_answered = 'max_portfolio_size' in scenario
            # Convert to int if stored as string
            if isinstance(max_portfolio_size, str):
                try:
                    max_portfolio_size = int(max_portfolio_size)
                except (ValueError, TypeError):
                    max_portfolio_size = self.max_slots
                    _ai_answered = False
            if _account_slots_of(self) and _ai_answered:
                # The AI answers on the 10-slot scale (6~10); the stored answer and the prompt stay as they are.
                from prism_core.account_slots import ai_cap
                max_portfolio_size = ai_cap(max_portfolio_size, self.max_slots)
            # 2026-10-19: the AI cap is compared with slot-weighted usage (legacy rows = 1), not row count.
            _weighted = self._weighted_slots_if_capped(current_slots, max_portfolio_size)
            if _weighted >= max_portfolio_size:
                logger.warning(f"Reached market-based max portfolio size ({max_portfolio_size}). "
                               f"Slot-weighted usage: {_weighted:.2f} ({current_slots} holdings)")
                if not is_add:
                    from prism_core import pyramid_ledger
                    pyramid_ledger.emit_slot_blocked(self, market="KR", ticker=ticker, score=scenario.get("buy_score"),
                                                     price=current_price, decision_id=scenario.get("_decision_id"),
                                                     limit="AI_CAP")
                return LegacyPositionWriteResult(False, None)

            if _account_slots_of(self):  # the row remembers the slot count it is sized under
                from prism_core.account_slots import stamp
                stamp(scenario, self.max_slots)

            # Current time
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            account_key, account_name = self._account_scope()

            # Get trigger info from trigger_info_map (loaded from trigger_results file)
            trigger_info = getattr(self, 'trigger_info_map', {}).get(ticker, {})
            trigger_type = trigger_info.get('trigger_type', 'AI Analysis')
            trigger_mode = trigger_info.get('trigger_mode', getattr(self, 'trigger_mode', 'unknown'))

            async with self._get_db_lock():
                self._assert_legacy_pyramid_allowed(ticker, is_add=is_add, account_key=account_key)
                # Add to holdings table
                self.cursor.execute(
                    """
                    INSERT INTO stock_holdings
                    (account_key, account_name, ticker, company_name, buy_price, buy_date, current_price, last_updated, scenario, target_price, stop_loss, trigger_type, trigger_mode, sector)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_key,
                        account_name,
                        ticker,
                        company_name,
                        current_price,
                        now,
                        current_price,
                        now,
                        json.dumps(scenario, ensure_ascii=False),
                        scenario.get('target_price', 0),
                        scenario.get('stop_loss', 0),
                        trigger_type,
                        trigger_mode,
                        scenario.get('sector', '알 수 없음'),
                    )
                )
                legacy_holding_id = self.cursor.lastrowid
                position_id = legacy_position_id("KR", legacy_holding_id)
                scenario = dict(scenario)
                scenario["_position_id"] = position_id
                self._mirror_position_open(
                    legacy_holding_id=legacy_holding_id,
                    account_key=account_key,
                    account_name=account_name,
                    ticker=ticker,
                    entry_price=current_price,
                    opened_at=now,
                )
                self.conn.commit()
            decision_context = {
                "decision": "entry",
                "price": current_price,
                "buy_score": scenario.get("buy_score"),
                "min_score": scenario.get("min_score"),
                "rationale": scenario.get("rationale"),
                "is_add": bool(is_add),
            }
            stored_decision_context = scenario.get("_decision_context")
            if isinstance(stored_decision_context, dict):
                decision_context.update(stored_decision_context)
            observe_or_emit(self, emit_trading_context,
                "entry.executed",
                market="KR",
                ticker=ticker,
                company_name=company_name,
                decision_id=scenario.get("_decision_id"),
                position_id=position_id,
                trigger_type=trigger_type,
                trigger_mode=trigger_mode,
                scenario=scenario,
                decision_context=decision_context,
                portfolio_context={
                    "slots_before": current_slots,
                    "slots_after": current_slots + 1,
                    "slots_max": self.max_slots,
                },
                execution_context={
                    "simulator_recorded": True,
                    "entry_price": current_price,
                    "execution_profile_ref": execution_profile_ref(account_key),
                    "legacy_holding_id": legacy_holding_id,
                },
                source="kr_batch_entry",
            )

            # Shared KR/US buy message; pyramiding adds (#288) carry the entry number and new average.
            from prism_core.buy_message import render_buy_message
            add_entry = None
            if is_add:
                agg = get_existing_position_for_ticker(self.cursor, ticker, account_key=account_key)
                add_entry = (agg.get("row_count", 1), agg.get("avg_buy_price", current_price))
            message = render_buy_message(
                market="KR", company_name=company_name, ticker=ticker, current_price=current_price,
                scenario=scenario, rank_change_msg=rank_change_msg,
                trigger_win_rate=self._get_trigger_win_rate(trigger_type),
                parse_price=self._parse_price_value, add_entry=add_entry)

            self._queue_message(message, "analysis")
            logger.info(f"{ticker}({company_name}) strategy entry recorded")

            return LegacyPositionWriteResult(True, int(legacy_holding_id))

        except Exception as e:
            logger.error(f"{ticker} Error during purchase processing: {str(e)}")
            logger.error(traceback.format_exc())
            return LegacyPositionWriteResult(False, None)

    def _get_live_regime_safe(self) -> Optional[str]:
        """매도 판단용 '현재' KOSPI 레짐을 1회 계산(OpenAI 무관). 실패 시 None → stale 폴백."""
        if getattr(self, "_no_order_effects", None) is not None:
            return effects_for(self, "update_holdings").market_regime()
        self._live_market_context = None
        try:
            from cores.data_prefetch import prefetch_macro_intelligence_data
            reference_date = datetime.now().strftime("%Y%m%d")
            data = prefetch_macro_intelligence_data(reference_date) or {}
            computed = data.get("computed_regime") or {}
            self._live_market_context = computed
            regime = computed.get("market_regime")
            if regime:
                logger.info(f"[sell] live KR market regime: {regime}")
            return regime or None
        except Exception as e:
            logger.warning(f"[sell] live regime fetch failed, using stale market_condition: {e}")
            return None

    def _buy_floor_regime(self) -> Optional[str]:
        """레짐 하한선 게이트(REGIME_MIN_SCORE_FLOOR)용 '현재' 시장 레짐을 프로세스당 1회
        캐시한다. _get_live_regime_safe 재사용(OpenAI 무관, fail-open None → 하한 0)."""
        if getattr(self, "_no_order_effects", None) is not None:
            return effects_for(self, "process_reports").market_regime()
        _c = getattr(self, "_buy_floor_regime_cache", "__UNSET__")
        if _c == "__UNSET__":
            _c = self._get_live_regime_safe()
            self._buy_floor_regime_cache = _c
        return _c

    def _regime_labels_before(self):
        """KR regime labels of the completed sessions, fetched once per process for the first-buy gates."""
        labels = getattr(self, "_regime_labels_cache", None)
        if labels is None:
            from cores.data_prefetch import kr_regime_labels_before
            labels = self._regime_labels_cache = kr_regime_labels_before()
        return labels

    def _narrow_bull_state(self) -> Dict[str, Any]:
        """Previous KR session a bull label with low market breadth (buy gate), once per process; None = unknown."""
        if getattr(self, "_no_order_effects", None) is not None:
            return {}   # the isolated runtime registers no label history
        cached = getattr(self, "_narrow_bull_cache", None)
        if cached is not None:
            return cached
        state = {"narrow_bull": None, "market_breadth": None}
        try:
            from cores.buy_gate import narrow_bull_markets
            if "KR" in narrow_bull_markets():
                from prism_core.deceptive_bull import narrow_bull, narrow_bull_max_breadth
                from prism_core.market_breadth import breadth_on
                labels = self._regime_labels_before()
                breadth = breadth_on(getattr(labels, "last_session", None))
                state = {"narrow_bull": narrow_bull(labels[-1] if labels else None, breadth, narrow_bull_max_breadth()),
                         "market_breadth": breadth}
        except Exception as exc:  # noqa: BLE001 - unknown stays unknown and does not block
            logger.warning("[BUY_GATE][KR] narrow-bull inputs unavailable: %s", type(exc).__name__)
        logger.info("[BUY_GATE][KR] narrow_bull=%s market_breadth=%s", state["narrow_bull"], state["market_breadth"])
        self._narrow_bull_cache = state
        return state

    def _sideways_from_bull_flag(self) -> Optional[bool]:
        """Previous KR session sideways right after a bull run (buy gate), once per process; None = unknown."""
        if getattr(self, "_no_order_effects", None) is not None:
            return None   # the isolated runtime registers no label history
        cached = getattr(self, "_sideways_from_bull_cache", "__UNSET__")
        if cached != "__UNSET__":
            return cached
        flag, labels = None, []
        try:
            from cores.buy_gate import sideways_from_bull_markets
            if "KR" in sideways_from_bull_markets():
                from prism_core.sideways_from_bull import sideways_from_bull
                labels = self._regime_labels_before()
                flag = sideways_from_bull(labels)
        except Exception as exc:  # noqa: BLE001 - unknown stays unknown and does not block
            logger.warning("[BUY_GATE][KR] sideways-from-bull labels unavailable: %s", type(exc).__name__)
        logger.info("[BUY_GATE][KR] sideways_from_bull=%s labels=%s", flag, labels[-6:])
        self._sideways_from_bull_cache = flag
        return flag

    def _leader_first_buy_input(self, ticker: str) -> Optional[tuple]:
        """(leader, rank) of prism_core.leader_first_buy for a KR regular first buy, from the KIS master's
        previous-session caps (one fetch per process); None when the switch or micro-split LIVE is off for KR.
        An unreadable master is (None, None): unknown, so the buy keeps its usual size."""
        from prism_core import leader_first_buy, micro_split_live
        if "KR" not in leader_first_buy.markets() or not micro_split_live.live_enabled("KR"):
            return None
        if not hasattr(self, "_leader_master_cache"):
            try:
                from cores.kis_market_snapshot import fetch_kis_master_data
                self._leader_master_cache = fetch_kis_master_data(timeout=10)
            except Exception as exc:  # noqa: BLE001 - unknown stays unknown and never resizes the buy
                logger.warning("[LEADER_FIRST_BUY][KR] KIS master unavailable: %s", type(exc).__name__)
                self._leader_master_cache = None
        master = self._leader_master_cache
        if master is None:
            return None, None
        state = leader_first_buy.leader_rank(ticker, master.cap_df["시가총액"], master.markets, leader_first_buy.top_n())
        logger.info("[LEADER_FIRST_BUY][KR] %s leader=%s rank=%s", ticker, *state)
        return state

    @staticmethod
    def _pilot_broker_budget_block(scenario, amount, price):
        """Keep account funding failures outside strategy eligibility."""
        from prism_core.order_budget import whole_share_quantity

        micro_split = bool(scenario.get("micro_split"))
        if (scenario.get("regime_entry_policy") or {}).get("mode") != "rebound_pilot" and not micro_split:
            return None
        if whole_share_quantity(amount, price) > 0:
            return None
        return {
            "success": False,
            "status": "blocked_budget",
            "reason_code": ("micro_split_budget_below_one_share" if micro_split
                            else "pilot_budget_unavailable_or_below_one_share"),
            "message": ("Micro-split budget below one share; strategy entry preserved" if micro_split
                        else "Pilot broker budget unavailable or below one share; strategy entry preserved"),
            "quantity": 0,
        }

    def _evaluate_production_buy_gate(
        self,
        scenario: Dict[str, Any],
        current_price: float,
        *,
        score_override: Optional[float] = None,
        is_add: bool = False,
    ) -> Dict[str, Any]:
        """Run the deterministic final KR new-entry underwriting gate.

        A missing computed market regime is intentionally fail-closed here. The
        older score-floor helper was fail-open because it was advisory; this is
        now the last line before a simulator entry and must not silently vanish
        during a macro-data failure.
        """
        try:
            from cores.buy_gate import evaluate_production_buy_gate, normalize_regime
            from cores.regime_policy import get_market_pulse_state

            computed_regime = scenario.get("_deterministic_market_regime") or self._buy_floor_regime()
            effects = effects_for(self, "process_reports") if getattr(self, "_no_order_effects", None) is not None else None
            if effects is not None:
                computed_regime = effects.market_regime()
            pulse = (effects.market_pulse() if effects is not None else get_market_pulse_state("kr")) if normalize_regime(computed_regime) == "sideways" else None
            policy = scenario.get("regime_entry_policy") or {}
            # Historical gate argument names strategy half-slot permission;
            # account cash is checked only at the broker boundary below.
            pilot_budget_available = (
                isinstance(policy, dict)
                and policy.get("mode") == "rebound_pilot"
                and policy.get("position_fraction") == 0.5
            )

            result = evaluate_production_buy_gate(
                {**scenario, "decision": self._normalize_decision(scenario.get("decision", "Skip"))},
                current_price=current_price,
                market_regime=computed_regime,
                market_pulse=pulse,
                pilot_budget_available=pilot_budget_available,
                score_override=score_override,
                trend_facts=str(scenario.get("_deterministic_trend_facts") or ""),
                is_add=is_add,
                required_score_override=_micro_split_gate_score(scenario),
                score_exempt=_reentry_rule_approved(scenario),
                t1_exempt=_reentry_rule_approved(scenario),
                market="KR",
                sideways_from_bull=self._sideways_from_bull_flag(),
                **self._narrow_bull_state(),
            )
            if result.get("score_policy"):
                logger.info("[ENTRY_SCORE_POLICY][KR] regime=%s pulse=%s policy=%s", computed_regime, pulse, result["score_policy"])
            if result.get("shadow_findings"):
                logger.info(
                    "[BUY_GATE][KR][SHADOW] %s",
                    "; ".join(item["message"] for item in result["shadow_findings"]),
                )
            return result
        except EffectsFailure:
            raise
        except Exception as exc:  # noqa: BLE001 - new buys fail closed on gate errors
            logger.error("[BUY_GATE][KR] deterministic gate failed closed: %s", exc)
            return {
                "allowed": False,
                "would_block": True,
                "effective_regime": None,
                "findings": [{
                    "code": "buy_gate_error",
                    "message": f"deterministic buy gate unavailable: {type(exc).__name__}",
                    "hard": True,
                }],
                "hard_findings": [{
                    "code": "buy_gate_error",
                    "message": f"deterministic buy gate unavailable: {type(exc).__name__}",
                    "hard": True,
                }],
                "reason": f"deterministic buy gate unavailable: {type(exc).__name__}",
            }

    def _journal_regime(self):
        """Trigger-batch regime enum (as the scenario stamp), for recalling regime-specific memory."""
        try:
            return getattr(self, "_pipeline_market_regime", None) or self._buy_floor_regime()
        except Exception:  # noqa: BLE001 - unknown regime only narrows recall
            return None

    def _stamp_scenario_market_regime(self, scenario: Dict[str, Any]) -> Dict[str, Any]:
        """Use the trigger-batch regime for gates and user-facing text."""
        try:
            from cores.regime_policy import stamp_scenario_market_regime
            context = getattr(self, "_pipeline_market_context", None)
            regime = context or getattr(self, "_pipeline_market_regime", None) or self._buy_floor_regime()
            return stamp_scenario_market_regime(scenario, regime)
        except Exception as exc:  # noqa: BLE001 - visible unknown + gate fail-closed
            logger.error("[REGIME_SNAPSHOT][KR] scenario stamp failed: %s", exc)
            merged = dict(scenario or {})
            merged.update({
                "market_condition": "unknown",
                "market_regime": None,
                "_deterministic_market_regime": None,
                "market_regime_source": "unavailable",
            })
            return merged

    async def _analyze_sell_decision(self, stock_data: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Sell decision analysis

        1차: O'Neil 추세추종 룰(cores.oneil_fallback) — 승자 보유/손실 차단.
        2차(안전망): O'Neil 모듈 불가/예외 시에만 기존 레거시 룰.

        Args:
            stock_data: Stock information

        Returns:
            Tuple[bool, str]: Whether to sell, sell reason
        """
        # ── TIER0: 법인 이벤트 강제청산 (가격/레짐 무관, 최우선) ──────
        # KIS 종목상태코드(관리종목 51) 결정론 자동탐지. 상폐/공개매수 등 뉴스성
        # 이벤트는 매도 AI 프롬프트(핵심-0)의 perplexity 뉴스 점검이 자율 처리.
        # 여기서 True면 시뮬+KIS 양쪽이 다음 사이클에 시장가 자동 청산(정규장 기준).
        try:
            from cores.corporate_status import check_event_exit
            ev_sell, ev_reason = check_event_exit(
                stock_data.get("ticker", ""),
                kis_status_code=stock_data.get("_kis_stat_code"),
                market="KR",
            )
            if ev_sell:
                logger.warning(
                    f"{stock_data.get('ticker','')} TIER0 event force-exit: {ev_reason}"
                )
                return True, ev_reason
        except Exception as e:
            logger.warning(f"{stock_data.get('ticker','')} TIER0 event check skipped: {e}")

        # ── O'Neil 룰베이스 (live regime 주입) ───────────────────
        if _ONEIL_FALLBACK_AVAILABLE:
            try:
                live_regime = getattr(self, "_live_regime_cache", None)
                inp = _oneil_from(stock_data, live_regime=live_regime, market="KR")
                should_sell, reason = _oneil_eval(inp)
                logger.info(
                    f"{stock_data.get('ticker','')} O'Neil rule-based sell: "
                    f"{'Sell' if should_sell else 'Hold'} | {reason}"
                )
                return should_sell, reason
            except Exception as e:
                logger.error(f"O'Neil sell rule error, using legacy rules: {e}")

        # ── 레거시 안전망 (O'Neil 모듈 불가/예외 시에만) ─────────
        try:
            ticker = stock_data.get('ticker', '')
            buy_price = stock_data.get('buy_price', 0)
            buy_date = stock_data.get('buy_date', '')
            current_price = stock_data.get('current_price', 0)
            target_price = stock_data.get('target_price', 0)
            stop_loss = stock_data.get('stop_loss', 0)

            # Calculate profit rate
            profit_rate = ((current_price - buy_price) / buy_price) * 100

            # Days elapsed from buy date
            buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S")
            days_passed = (datetime.now() - buy_datetime).days

            # Extract scenario information
            scenario_str = stock_data.get('scenario', '{}')
            investment_period = "medium_term"  # Default value

            try:
                if isinstance(scenario_str, str):
                    scenario_data = json.loads(scenario_str)
                    investment_period = scenario_data.get('investment_period', 'medium_term')
            except:
                pass

            # Check stop-loss condition
            if stop_loss > 0 and current_price <= stop_loss:
                return True, f"손절 조건 도달 (손절가: {stop_loss:,.0f}원)"

            # Check target price reached
            if target_price > 0 and current_price >= target_price:
                return True, f"목표가 달성 (목표가: {target_price:,.0f}원)"

            # Sell conditions by investment period
            if investment_period == "short_term":
                # Short-term investment: quicker sell (15+ days holding + 5%+ profit)
                if days_passed >= 15 and profit_rate >= 5:
                    return True, f"단기 투자 목표 달성 (보유: {days_passed}일, 수익률: {profit_rate:.2f}%)"

                # Short-term investment loss protection (10+ days + 3%+ loss)
                if days_passed >= 10 and profit_rate <= -3:
                    return True, f"단기 투자 손실 방어 (보유: {days_passed}일, 수익률: {profit_rate:.2f}%)"

            # Existing sell conditions
            # Sell if profit >= 10%
            if profit_rate >= 10:
                return True, f"수익률 10% 이상 달성 (현재 수익률: {profit_rate:.2f}%)"

            # Sell if loss >= 5%
            if profit_rate <= -5:
                return True, f"손실 -5% 이상 발생 (현재 수익률: {profit_rate:.2f}%)"

            # Sell if holding 30+ days with loss
            if days_passed >= 30 and profit_rate < 0:
                return True, f"30일 이상 보유 중 손실 (보유: {days_passed}일, 수익률: {profit_rate:.2f}%)"

            # Sell if holding 60+ days with 3%+ profit
            if days_passed >= 60 and profit_rate >= 3:
                return True, f"60일 이상 보유 중 3% 이상 수익 (보유: {days_passed}일, 수익률: {profit_rate:.2f}%)"

            # Long-term investment case (90+ days holding + loss)
            if investment_period == "long_term" and days_passed >= 90 and profit_rate < 0:
                return True, f"장기 투자 손실 정리 (보유: {days_passed}일, 수익률: {profit_rate:.2f}%)"

            # Continue holding by default
            return False, "보유 지속"

        except Exception as e:
            logger.error(f"{stock_data.get('ticker', '') if 'ticker' in locals() else 'Unknown stock'} Error analyzing sell: {str(e)}")
            return False, "Analysis error"

    def _emit_exit_context_snapshot(
        self,
        *,
        ticker: str,
        company_name: str,
        scenario_json: Any,
        legacy_holding_ids: list[int] | tuple[int, ...],
        trigger_type: str,
        trigger_mode: str,
        sell_reason: str,
        exit_kind: str | None,
        buy_price: float,
        sell_price: float,
        profit_rate: float,
        holding_days: int,
        account_key: str,
        decision_id: str | None = None,
        intent_id: str | None = None,
        source: str = "kr_exit",
    ) -> None:
        """Record a committed KR exit without allowing telemetry to escape."""
        try:
            if isinstance(scenario_json, str):
                entry_scenario = json.loads(scenario_json)
            else:
                entry_scenario = dict(scenario_json or {})
        except (TypeError, ValueError, json.JSONDecodeError):
            entry_scenario = {}
        try:
            slots_after = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM stock_holdings WHERE account_key=?",
                    (account_key,),
                ).fetchone()[0]
            )
        except Exception:
            slots_after = None
        for legacy_holding_id in legacy_holding_ids:
            observe_or_emit(self, emit_trading_context,
                "exit.executed",
                market="KR",
                ticker=ticker,
                company_name=company_name,
                decision_id=entry_scenario.get("_decision_id") or decision_id,
                position_id=f"legacy:KR:{legacy_holding_id}",
                trigger_type=trigger_type,
                trigger_mode=trigger_mode,
                scenario=entry_scenario,
                market_context=getattr(self, "_live_market_context", None)
                or latest_regime_snapshot("KR"),
                decision_context={
                    "decision": "exit",
                    "sell_reason": sell_reason,
                    "exit_kind": exit_kind,
                    "buy_price": buy_price,
                    "sell_price": sell_price,
                    "profit_rate_pct": profit_rate,
                    "holding_days": holding_days,
                },
                portfolio_context={
                    "slots_after": slots_after,
                    "slots_max": getattr(self, "max_slots", 10),
                },
                execution_context={
                    "simulator_recorded": True,
                    "legacy_holding_id": legacy_holding_id,
                    "execution_profile_ref": execution_profile_ref(account_key),
                    "intent_id": intent_id,
                },
                source=source,
            )

    async def sell_stock(self, stock_data: Dict[str, Any], sell_reason: str,
                         exit_kind: Optional[str] = None,
                         deferred_journals: Optional[list] = None) -> bool:
        """
        Stock sell processing

        Args:
            stock_data: Stock information to sell
            sell_reason: Sell reason
            exit_kind: Optional explicit exit classification (stop | trend_exit |
                target | ai). Loops pass it deterministically (hardstop→'stop',
                trend_exit→'trend_exit' (구 loop_a/loop_b)); when None it is inferred from sell_reason. Stored
                in trading_history so the re-entry cooldown treats a stop-out at a
                marginal profit as churn-risk.
            deferred_journals: When given, the (slow, LLM-written) journal is appended here as
                an async callable instead of awaited, so the caller can send the order first.

        Returns:
            bool: Sell success status
        """
        require_execution_runtime(self)
        try:
            ticker = stock_data.get('ticker', '')
            company_name = stock_data.get('company_name', '')
            buy_price = stock_data.get('buy_price', 0)
            buy_date = stock_data.get('buy_date', '')
            current_price = stock_data.get('current_price', 0)
            scenario_json = stock_data.get('scenario', '{}')
            trigger_type = stock_data.get('trigger_type', 'AI Analysis')
            trigger_mode = stock_data.get('trigger_mode', 'unknown')
            account_key = stock_data.get('account_key') or self._account_scope()[0]
            account_name = stock_data.get('account_name') or self._account_scope()[1]

            # ── Cross-cycle sell guard (single source of truth) ──────────────
            # EVERY sell path routes its real order + signal publish through
            # sell_stock and gates on this bool return: the batch update_holdings,
            # hardstop_seller, and trend_exit_seller (구 loop_a_hardstop/loop_b_trend_exit) (KR + US). A concurrent cycle
            # may have already closed this position seconds/minutes ago, so refresh
            # the connection snapshot (commit ends any stale WAL read-txn so other
            # processes' commits are visible) and abort if the row is gone — no
            # trading_history row, no delete, no journal, no queued message — so the
            # caller publishes NO duplicate/ghost SELL and P&L is not double-counted.
            # Incident 2026-07-01 (MU): hardstop (구 loop_a) stop-sold 23:50 (+published SELL),
            # the batch re-hit the same stop off a stale snapshot and re-published a
            # 2nd SELL 23:55. sell_stock is the chokepoint that closes this for all
            # paths in both markets.
            self.conn.commit()
            # Acquire the SQLite writer lock BEFORE the authoritative guard read.
            # Without this, two processes can both observe the row, both write a
            # history record, and both return True (TOCTOU duplicate SELL).
            # The transaction contains synchronous DB work only and commits before
            # journal/publish/order continuations, so the lock is held briefly.
            self.conn.execute("BEGIN IMMEDIATE")
            row_id = stock_data.get('id')
            if row_id is not None:
                self.cursor.execute(
                    "SELECT id FROM stock_holdings "
                    "WHERE id = ? AND ticker = ? AND account_key = ? LIMIT 1",
                    (row_id, ticker, account_key),
                )
                matched = self.cursor.fetchone()
                legacy_holding_ids = [matched[0]] if matched is not None else []
            else:
                self.cursor.execute(
                    "SELECT id FROM stock_holdings "
                    "WHERE ticker = ? AND account_key = ? ORDER BY id",
                    (ticker, account_key),
                )
                legacy_holding_ids = [row[0] for row in self.cursor.fetchall()]
            position_exists = bool(legacy_holding_ids)
            if not position_exists:
                logger.warning(
                    f"[SELL-GUARD][KR] {ticker}({company_name}) already closed by "
                    f"another cycle — sell_stock aborting (no duplicate record/signal)"
                )
                self.conn.rollback()
                return False
            # ─────────────────────────────────────────────────────────────────

            try:
                from prism_core.micro_split_live import exit_basis
                _micro = exit_basis(self.cursor, "KR", legacy_holding_ids, scenario_json)
                if _micro is not None:
                    # Micro-split row keeps the initial price; record the cost-weighted entry.
                    buy_price, scenario_json = _micro
            except Exception as micro_error:  # noqa: BLE001 - never block a protective exit
                logger.warning("[MICRO_SPLIT][KR] exit basis unavailable; recording row price: %s", micro_error)
            from prism_core.journal_facts import stop_changes
            _stop_changes = stop_changes(  # read while the holding row and its log exist
                self.cursor, market="KR", holding_ids=legacy_holding_ids, scenario=scenario_json,
                account_key=account_key, ticker=ticker, buy_date=buy_date)

            # Calculate profit rate
            profit_rate = ((current_price - buy_price) / buy_price) * 100
            # a row that sold parts earlier closes as one position (prism_core.micro_split_live)
            from prism_core.micro_split_live import position_profit_rate
            profit_rate = position_profit_rate(profit_rate, scenario_json)

            # Calculate holding period (days)
            buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S")
            now_datetime = datetime.now()
            holding_days = (now_datetime - buy_datetime).days

            # Current time
            now = now_datetime.strftime("%Y-%m-%d %H:%M:%S")

            # Classify the exit (stop/trend_exit/target/ai) for the churn guard.
            try:
                from prism_core import core_hold_live
                from reentry_cooldown import classify_exit_kind
                # a LIVE core holding's sale is a core exit, not a stop-out (re-entry watch)
                exit_kind = core_hold_live.exit_kind(stock_data, "KR") or exit_kind
                _exit_kind = classify_exit_kind(sell_reason, exit_kind)
            except Exception:
                _exit_kind = exit_kind  # fail-open: store caller hint or None

            # Add to trading history table
            self.cursor.execute(
                """
                INSERT INTO trading_history
                (account_key, account_name, ticker, company_name, buy_price, buy_date, sell_price, sell_date, profit_rate, holding_days, scenario, trigger_type, trigger_mode, sector, exit_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_key,
                    account_name,
                    ticker,
                    company_name,
                    buy_price,
                    buy_date,
                    current_price,
                    now,
                    profit_rate,
                    holding_days,
                    scenario_json,
                    trigger_type,
                    trigger_mode,
                    stock_data.get('sector'),
                    _exit_kind,
                )
            )

            # Remove from holdings.
            # Pyramiding (#288): when the row carries an id AND the ticker has more
            # than one row for this account, delete ONLY that row so the remaining
            # independent entries are preserved. Single-row tickers keep the legacy
            # ticker-scoped delete (zero behavior change).
            existing = get_existing_position_for_ticker(self.cursor, ticker, account_key=account_key)
            if row_id is not None and existing.get("row_count", 0) > 1:
                self.cursor.execute(
                    "DELETE FROM stock_holdings WHERE id = ?",
                    (row_id,)
                )
            else:
                self.cursor.execute(
                    "DELETE FROM stock_holdings WHERE ticker = ? AND account_key = ?",
                    (ticker, account_key)
                )

            for legacy_holding_id in legacy_holding_ids:
                self._mirror_position_closed(
                    legacy_holding_id=legacy_holding_id,
                    account_key=account_key,
                    exit_price=current_price,
                    realized_pnl_pct=profit_rate,
                    exit_kind=_exit_kind,
                    closed_at=now,
                )

            # Save changes
            self.conn.commit()
            try:  # B3 all-entries SHADOW: fail-open, never affects the sell
                from observability.b3_ae_capture import capture_exit as _b3_ae_exit
                _b3_ae_exit(market="KR", account_key=account_key,
                            position_ids=[legacy_position_id("KR", i) for i in legacy_holding_ids],
                            exit_price=current_price, reason=sell_reason)
            except Exception as b3_error:  # noqa: BLE001 - SHADOW must never affect the trade
                logger.warning("[B3_AE] capture unavailable: %s", b3_error)
            try:
                self._emit_exit_context_snapshot(
                    ticker=ticker,
                    company_name=company_name,
                    scenario_json=scenario_json,
                    legacy_holding_ids=legacy_holding_ids,
                    trigger_type=trigger_type,
                    trigger_mode=trigger_mode,
                    sell_reason=sell_reason,
                    exit_kind=_exit_kind,
                    buy_price=buy_price,
                    sell_price=current_price,
                    profit_rate=profit_rate,
                    holding_days=holding_days,
                    account_key=account_key,
                )
            except Exception as context_error:
                logger.warning(
                    "[CONTEXT_LEDGER][KR] exit snapshot skipped: %s",
                    context_error,
                )

            # Add sell message
            from prism_core.runner_hold import public_reason, sell_message_line
            from prism_core.sell_message import allocation_after_adds, holding_text, plain_reason, return_line
            message = f"📉 매도: {company_name}({ticker})\n" \
                      f"매수가: {buy_price:,.0f}원\n" \
                      f"매도가: {current_price:,.0f}원\n" \
                      f"{return_line(profit_rate, scenario_json)}\n" \
                      f"보유기간: {holding_text(now_datetime - buy_datetime)}\n" \
                      f"매도이유: {plain_reason(public_reason(sell_reason), sell_price=current_price, market='KR')}"
            _alloc = allocation_after_adds(scenario_json, profit_rate=profit_rate, market="KR")
            if _alloc:
                message += "\n" + _alloc
            _runner_line = sell_message_line(scenario_json, language="ko")
            if _runner_line:
                message += "\n" + _runner_line
            from prism_core.reentry_v3_live import holding_tag
            _reentry_line = holding_tag(scenario_json, "KR")
            if _reentry_line:
                message += "\n" + _reentry_line.rstrip("\n")

            # Add trigger win rate
            trigger_type = stock_data.get('trigger_type', '')
            trigger_win_rate = self._get_trigger_win_rate(trigger_type)
            if trigger_win_rate:
                message += f"\n{trigger_win_rate}"

            # Keep legacy sell_stock dependency-light: concurrency regression
            # tests and downstream consumers execute this method in isolation.
            self._msg_types.append("analysis")
            self.message_queue.append(message)
            logger.info(f"{ticker}({company_name}) sell complete (return: {profit_rate:.2f}%)")

            # Create trading journal entry for retrospective analysis
            async def write_journal():
                try:
                    from prism_core.micro_split_live import journal_stock_data
                    await self._create_journal_entry(
                        # Recorded (cost-weighted) entry and fresh scenario, same as trading_history.
                        stock_data=journal_stock_data(stock_data, buy_price=buy_price, scenario=scenario_json,
                                                      stop_changes=_stop_changes),
                        sell_price=current_price,
                        profit_rate=profit_rate,
                        holding_days=holding_days,
                        sell_reason=sell_reason
                    )
                except Exception as journal_err:
                    # Journal creation failure should not block the sell process
                    logger.warning(f"Journal entry creation failed (non-critical): {journal_err}")

            if deferred_journals is None:
                await write_journal()
            else:
                deferred_journals.append(write_journal)

            return True

        except Exception as e:
            if self.conn.in_transaction:
                self.conn.rollback()
            logger.error(f"Error during sell: {str(e)}")
            logger.error(traceback.format_exc())
            return False

    async def _create_journal_entry(
        self,
        stock_data: Dict[str, Any],
        sell_price: float,
        profit_rate: float,
        holding_days: int,
        sell_reason: str,
        *,
        exit_intent_id: str | None = None,
    ) -> bool:
        """Create trading journal entry (delegates to tracking.journal.JournalManager)"""
        return await self.journal_manager.create_entry(
            stock_data,
            sell_price,
            profit_rate,
            holding_days,
            sell_reason,
            exit_intent_id=exit_intent_id,
        )

    def _extract_principles_from_lessons(
        self, lessons: List[Dict[str, Any]], source_journal_id: int
    ) -> int:
        """Extract principles from lessons (delegates to tracking.journal.JournalManager)"""
        return self.journal_manager.extract_principles(lessons, source_journal_id)

    def _parse_journal_response(self, response: str) -> Dict[str, Any]:
        """Parse journal response (delegates to tracking.journal.JournalManager)"""
        return self.journal_manager._parse_response(response)

    def _get_relevant_journal_context(
        self, ticker: str, sector: str = None, market_condition: str = None,
        trigger_type: str = None
    ) -> str:
        """Get journal context for buy decisions (delegates to tracking.journal.JournalManager)"""
        if getattr(self, "_no_order_effects", None) is not None:
            return effects_for(self, "process_reports").journal(ticker)["context"]
        from observability.recent_exit_context import append_recent_exit_context
        try:
            context = self.journal_manager.get_context_for_ticker(
                ticker, sector, trigger_type, market_regime=market_condition)
        except Exception as error:  # noqa: BLE001 - optional lessons must not hide canonical facts
            logger.warning("[JOURNAL][KR] narrative unavailable: %s", type(error).__name__)
            context = ""
        return append_recent_exit_context(self, ticker, context, market="KR")

    def _get_universal_principles(self, limit: int = 10) -> List[str]:
        """Get universal principles (delegates to tracking.journal.JournalManager)"""
        return self.journal_manager.get_universal_principles(limit)

    def _get_score_adjustment_from_context(
        self, ticker: str, sector: str = None, trigger_type: str = None
    ) -> Tuple[int, List[str]]:
        """Calculate score adjustment (delegates to tracking.journal.JournalManager)"""
        if getattr(self, "_no_order_effects", None) is not None:
            data = effects_for(self, "process_reports").journal(ticker)
            return data["adjustment"], data["reasons"]
        return self.journal_manager.get_score_adjustment(ticker, sector, trigger_type)

    async def compress_old_journal_entries(
        self,
        layer1_age_days: int = 7,
        layer2_age_days: int = 30,
        min_entries_for_compression: int = 3
    ) -> Dict[str, Any]:
        """Compress old journal entries (delegates to tracking.compression.CompressionManager)"""
        return await self.compression_manager.compress_old_entries(
            layer1_age_days, layer2_age_days, min_entries_for_compression
        )

    def get_compression_stats(self) -> Dict[str, Any]:
        """Get compression statistics (delegates to tracking.compression.CompressionManager)"""
        return self.compression_manager.get_stats()

    def cleanup_stale_data(
        self,
        max_principles: int = 50,
        max_intuitions: int = 50,
        min_confidence_threshold: float = 0.3,
        stale_days: int = 90,
        archive_layer3_days: int = 365,
        dry_run: bool = False
    ) -> Dict[str, Any]:
        """Clean up stale data (delegates to tracking.compression.CompressionManager)"""
        return self.compression_manager.cleanup_stale_data(
            max_principles, max_intuitions, min_confidence_threshold,
            stale_days, archive_layer3_days, dry_run
        )

    # === Backward compatibility wrappers for tests ===
    def _save_intuition(self, intuition: Dict[str, Any], source_ids: List[int]) -> bool:
        """Save intuition (delegates to tracking.compression.CompressionManager)"""
        return self.compression_manager._save_intuition(intuition, source_ids)

    def _generate_simple_summary(self, entry: Dict[str, Any]) -> str:
        """Generate simple summary (delegates to tracking.compression.CompressionManager)"""
        return self.compression_manager._generate_simple_summary(entry)

    def _format_entries_for_compression(self, entries: List[Dict[str, Any]]) -> str:
        """Format entries for compression (delegates to tracking.compression.CompressionManager)"""
        return self.compression_manager._format_entries_for_compression(entries)

    def _parse_compression_response(self, response: str) -> Dict[str, Any]:
        """Parse compression response (delegates to tracking.compression.CompressionManager)"""
        return self.compression_manager._parse_response(response)

    def _save_principle(
        self, scope: str, scope_context: Optional[str], condition: str,
        action: str, reason: str, priority: str, source_journal_id: int
    ) -> bool:
        """Save principle (delegates to tracking.journal.JournalManager)"""
        return self.journal_manager._save_principle(
            scope, scope_context, condition, action, reason, priority, source_journal_id
        )

    async def _process_pending_kr_batch_exit(
        self,
        *,
        stock: Dict[str, Any],
        sell_reason: str,
        remaining_rows: int,
        blocked_tickers: set[str],
    ) -> bool:
        """Run the opt-in broker-first KR batch exit for one legacy row."""

        ticker = str(stock.get("ticker") or "")
        company_name = stock.get("company_name")
        if remaining_rows > 1:
            blocked_tickers.add(ticker)
            logger.critical(
                "[POSITION-PENDING][KR] pyramided batch exit blocked "
                "symbol=%s rows=%s action=requires_fill_reconciliation",
                ticker,
                remaining_rows,
            )
            return False
        async with ExecutionService.domestic(
            account_name=stock.get("account_name"),
            db_path=self.db_path,
        ) as trading:
            checked = await asyncio.to_thread(
                trading.get_holding_quantity_checked, ticker
            )
        holding_state, checked_quantity = normalize_checked_holding(checked)

        if holding_state == "UNKNOWN":
            blocked_tickers.add(ticker)
            logger.critical(
                "[POSITION-PENDING][KR] batch holdings UNKNOWN symbol=%s; "
                "no intent/order/effects",
                ticker,
            )
            return False
        if holding_state == "HELD" and (
            not isinstance(checked_quantity, int) or checked_quantity <= 0
        ):
            blocked_tickers.add(ticker)
            logger.critical(
                "[POSITION-PENDING][KR] invalid HELD quantity symbol=%s; "
                "no intent/order/effects",
                ticker,
            )
            return False

        try:
            prepared = self._prepare_pending_kr_exit(
                stock_data=stock,
                sell_reason=sell_reason,
                source="kr_batch",
                quantity=None,
            )
        except Exception as error:
            blocked_tickers.add(ticker)
            logger.critical(
                "[POSITION-PENDING][KR] batch prepare blocked symbol=%s error=%s",
                ticker,
                type(error).__name__,
            )
            return False

        try:
            if holding_state == "FLAT":
                trade_result = await self._execute_pending_kr_local_flat_exit(
                    prepared
                )
            else:
                trade_result = await self._execute_pending_kr_exit(prepared)
        except asyncio.CancelledError:
            try:
                self._quarantine_pending_kr_exit(prepared)
            except Exception as quarantine_error:
                logger.critical(
                    "[POSITION-PENDING][KR] cancelled batch exit remains unresolved "
                    "symbol=%s error=%s",
                    ticker,
                    type(quarantine_error).__name__,
                )
            blocked_tickers.add(ticker)
            raise
        except OrderOutcomeUnknown:
            try:
                self._quarantine_pending_kr_exit(prepared)
            except Exception as quarantine_error:
                logger.critical(
                    "[POSITION-PENDING][KR] unknown batch exit quarantine failed "
                    "symbol=%s error=%s",
                    ticker,
                    type(quarantine_error).__name__,
                )
            blocked_tickers.add(ticker)
            return False
        except Exception as error:
            try:
                self._quarantine_pending_kr_exit(prepared)
            except Exception as quarantine_error:
                logger.critical(
                    "[POSITION-PENDING][KR] batch execution unresolved symbol=%s "
                    "error=%s quarantine_error=%s",
                    ticker,
                    type(error).__name__,
                    type(quarantine_error).__name__,
                )
            blocked_tickers.add(ticker)
            return False

        if not isinstance(trade_result, dict):
            try:
                self._quarantine_pending_kr_exit(prepared)
            except Exception as error:
                logger.critical(
                    "[POSITION-PENDING][KR] opaque batch result quarantine failed "
                    "symbol=%s error=%s",
                    ticker,
                    type(error).__name__,
                )
            blocked_tickers.add(ticker)
            return False
        result_intent_id = str(trade_result.get("intent_id") or "")
        if result_intent_id != prepared.intent.id:
            try:
                self._quarantine_pending_kr_exit(prepared)
            except Exception as error:
                logger.critical(
                    "[POSITION-PENDING][KR] batch intent mismatch quarantine failed "
                    "symbol=%s expected=%s actual=%s error=%s",
                    ticker,
                    prepared.intent.id,
                    result_intent_id or "missing",
                    type(error).__name__,
                )
            blocked_tickers.add(ticker)
            return False
        intent_status = str(trade_result.get("intent_status") or "").upper()
        if intent_status == "SUBMITTED":
            try:
                self._complete_pending_kr_exit(prepared)
            except Exception as error:
                try:
                    self._quarantine_pending_kr_exit(prepared)
                except Exception as quarantine_error:
                    logger.critical(
                        "[POSITION-PENDING][KR] batch finalize unresolved symbol=%s "
                        "error=%s quarantine_error=%s",
                        ticker,
                        type(error).__name__,
                        type(quarantine_error).__name__,
                    )
                blocked_tickers.add(ticker)
                return False
            await self._run_pending_kr_exit_post_commit(prepared)
        elif intent_status == "FAILED":
            try:
                self._fail_pending_kr_exit(prepared)
            except Exception as error:
                logger.critical(
                    "[POSITION-PENDING][KR] batch FAILED finalize unresolved "
                    "symbol=%s error=%s",
                    ticker,
                    type(error).__name__,
                )
            blocked_tickers.add(ticker)
            logger.critical(
                "[POSITION-PENDING][KR] batch exit rejected symbol=%s "
                "intent=%s status=FAILED action=manual_review",
                ticker,
                prepared.intent.id,
            )
            return False
        elif intent_status in {"UNKNOWN", "SUBMITTING"}:
            try:
                self._quarantine_pending_kr_exit(prepared)
            except Exception as error:
                logger.critical(
                    "[POSITION-PENDING][KR] batch quarantine failed symbol=%s "
                    "status=%s error=%s",
                    ticker,
                    intent_status,
                    type(error).__name__,
                )
            blocked_tickers.add(ticker)
            return False
        elif intent_status == "QUEUED":
            blocked_tickers.add(ticker)
            logger.critical(
                "[POSITION-PENDING][KR] queued batch exit remains PENDING_EXIT "
                "symbol=%s",
                ticker,
            )
            return False
        else:
            try:
                self._quarantine_pending_kr_exit(prepared)
            except Exception as error:
                logger.critical(
                    "[POSITION-PENDING][KR] unexpected batch intent status "
                    "symbol=%s status=%s error=%s",
                    ticker,
                    intent_status or "MISSING",
                    type(error).__name__,
                )
            blocked_tickers.add(ticker)
            return False

        logger.info(
            "Actual pending sell successful: %s",
            trade_result.get("message", "submitted"),
        )
        try:
            await self._deliver_pending_kr_exit_publish_effects(
                prepared, trade_result
            )
        except asyncio.CancelledError:
            raise
        except Exception as signal_error:
            logger.warning(
                "Durable sell effects failed after CLOSED (non-critical): %s",
                type(signal_error).__name__,
            )
        return True

    async def update_holdings(self) -> List[Dict[str, Any]]:
        """
        Update holdings information and make sell decisions

        Returns:
            List[Dict]: List of sold stock information
        """
        effects = effects_for(self, "update_holdings")
        if effects is None:
            require_execution_runtime(self)
        journals: list = []
        try:
            logger.info("Starting holdings info update")

            # 매도 판단에 쓸 '현재' 시장 레짐을 사이클당 1회 계산(OpenAI 무관).
            # _analyze_sell_decision 이 self._live_regime_cache 로 참조한다.
            self._live_regime_cache = self._get_live_regime_safe()

            # Query holdings list
            # id included for pyramiding (#288): enables per-row delete and
            # fractional-sell quantity computation for multi-row tickers.
            self.cursor.execute(
                """SELECT id, ticker, company_name, buy_price, buy_date, current_price,
                   scenario, target_price, stop_loss, last_updated,
                   trigger_type, trigger_mode, account_key, account_name, sector
                   FROM stock_holdings
                   WHERE account_key = ?""",
                (self._account_scope()[0],)
            )
            holdings = [dict(row) for row in self.cursor.fetchall()]

            if not holdings or len(holdings) == 0:
                logger.info("No holdings")
                return []

            sold_stocks = []

            # 이벤트 강제청산 자동탐지: 사이클당 1회 KIS 종목상태코드 일괄 prefetch.
            # (관리종목/투자위험/거래정지 자동 포착 → _analyze_sell_decision의 TIER0.)
            # 실패해도 override 경로는 독립 동작하므로 빈 dict로 안전 폴백.
            kis_status_map: Dict[str, str] = {}
            day_high_map: Dict[str, float] = {}  # SELL_PEAK_DAY_HIGH_MARKETS: today's high for the peak ratchet
            try:
                if effects is not None:
                    kis_status_map = {h["ticker"]: effects.corporate_status(h["ticker"]) for h in holdings}
                else:
                    from cores.corporate_status import fetch_status_codes
                    kis_status_map = await fetch_status_codes(
                        [h.get("ticker") for h in holdings],
                        account_name=holdings[0].get("account_name") if holdings else None,
                        day_highs=day_high_map,
                    )
            except EffectsFailure:
                raise
            except Exception as e:
                logger.warning(f"KIS status prefetch skipped: {e}")

            # Pyramiding (#288) FIX 2 — in-pass over-sell guard:
            # When several rows of the SAME ticker sell within one update pass,
            # limit/reserved orders may not have filled yet, so re-reading the
            # broker quantity each iteration would see the full (un-decremented)
            # quantity and over-sell. Instead we snapshot the ticker's total
            # broker quantity ONCE (first sell of that ticker this pass) and
            # distribute from the snapshot using an in-pass accumulator —
            # independent of fill timing.
            pass_total_qty: Dict[str, int] = {}   # ticker -> snapshot total qty
            pass_sold_qty: Dict[str, int] = {}    # ticker -> cumulative ordered qty
            blocked_tickers: set[str] = set()
            pending_kr_enabled = False if effects is not None else self._position_pending_kr_enabled()

            from prism_core import runner_hold_live

            async def _review(stock):
                ticker = stock.get('ticker')
                # Query current stock price
                current_price = effects.quote(ticker) if effects is not None else await self._get_current_stock_price(ticker)

                if current_price <= 0:
                    old_price = stock.get('current_price', 0)
                    logger.warning(f"{ticker} Current price query failed, keeping previous price: {old_price}")
                    current_price = old_price

                # Update stock price information
                stock['current_price'] = current_price

                # 이벤트 자동탐지용 KIS 종목상태코드 주입(TIER0가 _analyze_sell_decision에서 사용)
                stock['_kis_stat_code'] = kis_status_map.get(ticker)
                stock['_day_high'] = day_high_map.get(ticker)

                # Check scenario JSON string
                scenario_str = stock.get('scenario', '{}')
                try:
                    if isinstance(scenario_str, str):
                        scenario_json = json.loads(scenario_str)

                        # Check and update target price/stop-loss
                        if 'target_price' in scenario_json and stock.get('target_price', 0) == 0:
                            stock['target_price'] = scenario_json['target_price']

                        if 'stop_loss' in scenario_json and stock.get('stop_loss', 0) == 0:
                            stock['stop_loss'] = scenario_json['stop_loss']
                except:
                    logger.warning(f"{ticker} Scenario JSON parse failed")

                # Runner hold rule (prism_core/runner_hold.py): detect/persist the runner and its
                # breakeven stop first; a verified runner exit sells deterministically, and any other
                # sell of a protected runner is turned into a hold after the decision.
                runner_exit = None
                if effects is None:
                    runner_exit = await runner_hold_live.review_holding(self, "KR", stock, logger=logger)
                if runner_exit:
                    return runner_exit, True, runner_exit
                # Analyze sell decision
                should_sell, sell_reason = await self._analyze_sell_decision(stock)
                if effects is None:
                    should_sell, sell_reason = runner_hold_live.guard_result(
                        self, "KR", stock, should_sell, sell_reason, logger=logger)
                return runner_exit, should_sell, sell_reason

            # Each review is a slow, independent LLM call, so decide them concurrently (same
            # limit as the buy pre-pass); orders below still run in holding order.
            # Isolated replays (effects) stay sequential to keep their event order.
            from stock_tracking_enhanced_agent import TRADING_ANALYSIS_CONCURRENCY  # lazy: it imports this module
            concurrency = TRADING_ANALYSIS_CONCURRENCY if effects is None else 1
            semaphore = asyncio.Semaphore(concurrency)

            async def _bounded_review(stock):
                async with semaphore:
                    return await _review(stock)

            logger.info("KR sell review: %s holdings, concurrency=%s", len(holdings), concurrency)
            reviews = await asyncio.gather(*(_bounded_review(stock) for stock in holdings))

            for stock, (runner_exit, should_sell, sell_reason) in zip(holdings, reviews):
                ticker = stock.get('ticker')
                company_name = stock.get('company_name')
                if pending_kr_enabled and ticker in blocked_tickers:
                    logger.warning(
                        "[POSITION-PENDING][KR] skipping unresolved batch sibling "
                        "symbol=%s",
                        ticker,
                    )
                    continue

                current_price = stock['current_price']
                # Current time
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if effects is None:  # observation only: every review, hold or sell, in time order
                    try:
                        from observability.holding_decisions import emit_holding_evaluation
                        emit_holding_evaluation("KR", stock, should_sell, sell_reason,
                                                source="runner_exit" if runner_exit else "sell_review")
                    except Exception:  # noqa: BLE001 - observation must never affect a sell decision
                        logger.debug("holding evaluation event skipped")

                if should_sell:
                    if effects is not None:
                        current_price = effects.quote(ticker)
                        applied = effects.record_exit(ticker=ticker, price=current_price, sell_reason=sell_reason)
                        effects.observe("strategy_exit", status="RECORDED" if applied else "REPLAYED", ticker=ticker)
                        if applied:
                            sold_stocks.append({"ticker": ticker, "company_name": company_name,
                                "buy_price": stock["buy_price"], "sell_price": current_price,
                                "profit_rate": (current_price / stock["buy_price"] - 1) * 100,
                                "reason": sell_reason, "account_execution_status": "UNKNOWN"})
                        continue
                    if pending_kr_enabled:
                        remaining_rows = get_existing_position_for_ticker(
                            self.cursor,
                            ticker,
                            account_key=stock.get("account_key"),
                        ).get("row_count", 1)
                        sell_success = await self._process_pending_kr_batch_exit(
                            stock=stock,
                            sell_reason=sell_reason,
                            remaining_rows=remaining_rows,
                            blocked_tickers=blocked_tickers,
                        )
                        if sell_success:
                            account_label = self._safe_account_log_label(
                                {
                                    "name": stock.get("account_name"),
                                    "account_key": stock.get("account_key"),
                                }
                            )
                            sold_stocks.append({
                                "ticker": ticker,
                                "company_name": company_name,
                                "buy_price": stock.get('buy_price', 0),
                                "sell_price": current_price,
                                "profit_rate": ((current_price - stock.get('buy_price', 0)) / stock.get('buy_price', 0) * 100),
                                "reason": sell_reason,
                                "account_name": stock.get("account_name"),
                                "account_label": account_label,
                            })
                        continue
                    # Pyramiding (#288): compute remaining row count N for this
                    # (ticker, account) BEFORE the DB row is deleted by sell_stock.
                    # N>1 => fractional KIS sell (floor(total/N)); N==1 => sell all
                    # (unchanged). Recomputed live each sell so the last row sweeps.
                    remaining_rows = get_existing_position_for_ticker(
                        self.cursor, ticker, account_key=stock.get("account_key")
                    ).get("row_count", 1)

                    # Process sell (deletes only this row when N>1, else the ticker)
                    sell_success = await self.sell_stock(stock, sell_reason, deferred_journals=journals)

                    if sell_success:
                        # Call actual account trading function (async)
                        async with ExecutionService.domestic(
                            account_name=stock.get("account_name"),
                            db_path=self.db_path,
                        ) as trading:
                            # Determine fractional sell quantity for multi-row tickers.
                            # FIX 2: snapshot total qty once per ticker per pass and
                            # distribute from (snapshot - already_ordered), so fills
                            # that haven't settled yet cannot cause an over-sell.
                            sell_quantity = None
                            row_denominator = row_fraction = None
                            # Multi-row tickers sell fractionally. The FINAL row of a
                            # ticker already split THIS pass (remaining_rows==1 but
                            # ticker in pass_total_qty) must also sell from the snapshot
                            # remainder (available), NOT re-query the broker — otherwise,
                            # if the earlier limit orders are still unfilled, get_holding_quantity
                            # returns the full position and the last row over-sells (#288 FIX 2).
                            # Genuinely single-row tickers (never split) keep quantity=None → sell_all.
                            if remaining_rows > 1 or ticker in pass_total_qty:
                                if ticker not in pass_total_qty:
                                    pass_total_qty[ticker] = await asyncio.to_thread(
                                        trading.get_holding_quantity, ticker
                                    )
                                    pass_sold_qty[ticker] = 0
                                available = pass_total_qty[ticker] - pass_sold_qty[ticker]
                                # Equal split for legacy rows; a micro-split pyramid row sells its own
                                # ledger shares, never another row's (prism_core.loop_row_split).
                                from prism_core.loop_row_split import batch_row_sell_quantity
                                sell_quantity, row_reason, row_denominator, row_fraction = batch_row_sell_quantity(
                                    self.cursor, "KR", stock, available, remaining_rows)
                                pass_sold_qty[ticker] += sell_quantity
                                logger.info(
                                    f"{ticker} pyramiding fractional sell: {sell_quantity} shares "
                                    f"(available {available} of snapshot {pass_total_qty[ticker]}, "
                                    f"remaining rows={remaining_rows}, reason={row_reason})"
                                )
                            # Execute async sell with limit price for reserved orders
                            closed_legacy_id = stock.get("id")
                            closed_position_id = legacy_position_id(
                                "KR", closed_legacy_id
                            )
                            order_intent = OrderIntent.create(
                                market="KR",
                                account_id=stock.get("account_key") or stock.get("account_name") or "default",
                                symbol=ticker,
                                side="sell",
                                order_style="smart",
                                source="kr_batch",
                                source_position_id=closed_position_id,
                                quantity=sell_quantity,
                                limit_price=current_price,
                                decision_price=current_price,
                                reason=sell_reason,
                            )
                            try:
                                trade_result = await trading.execute_sell(
                                    stock_code=ticker,
                                    limit_price=current_price,
                                    quantity=sell_quantity,
                                    intent=order_intent,
                                )
                            except OrderOutcomeUnknown as error:
                                self._link_position_exit_intent(
                                    legacy_holding_id=closed_legacy_id,
                                    account_key=stock.get("account_key"),
                                    intent_id=error.intent_id,
                                )
                                raise

                            persisted_intent_id = trade_result.get("intent_id")
                            if persisted_intent_id:
                                self._link_position_exit_intent(
                                    legacy_holding_id=closed_legacy_id,
                                    account_key=stock.get("account_key"),
                                    intent_id=persisted_intent_id,
                                )

                        if trade_result['success']:
                            logger.info(f"Actual sell successful: {trade_result['message']}")
                        else:
                            logger.error(f"Actual sell failed: {trade_result['message']}")

                        # Portion of this position that was actually sold, so
                        # mirroring subscribers replicate a partial (pyramiding)
                        # exit instead of full-liquidating. sell_quantity is only
                        # set for fractional multi-row sells; a genuine full sell
                        # leaves it None → denominator 1 (unchanged behavior).
                        # A micro-split pyramid row sends its own denominator (0 = nothing sold: not published).
                        sell_denominator = ((remaining_rows if row_denominator is None else row_denominator)
                                            if sell_quantity is not None else 1)

                        # [Optional] Publish sell signal via Redis Streams
                        # Auto-skipped if Redis not configured (requires UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN)
                        try:
                            from messaging.redis_signal_publisher import publish_sell_signal
                            await publish_sell_signal(
                                ticker=ticker,
                                company_name=company_name,
                                price=current_price,
                                buy_price=stock.get('buy_price', 0),
                                profit_rate=((current_price - stock.get('buy_price', 0)) / stock.get('buy_price', 0) * 100),
                                sell_reason=sell_reason,
                                trade_result=trade_result,
                                sell_denominator=sell_denominator,
                                sell_fraction=row_fraction,
                            )
                        except Exception as signal_err:
                            logger.warning(f"Sell signal publish failed (non-critical): {signal_err}")

                        # [Optional] Publish sell signal via GCP Pub/Sub
                        # Auto-skipped if GCP not configured (requires GCP_PROJECT_ID, GCP_PUBSUB_TOPIC_ID)
                        try:
                            from messaging.gcp_pubsub_signal_publisher import publish_sell_signal as gcp_publish_sell_signal
                            await gcp_publish_sell_signal(
                                ticker=ticker,
                                company_name=company_name,
                                price=current_price,
                                buy_price=stock.get('buy_price', 0),
                                profit_rate=((current_price - stock.get('buy_price', 0)) / stock.get('buy_price', 0) * 100),
                                sell_reason=sell_reason,
                                trade_result=trade_result,
                                sell_denominator=sell_denominator,
                                sell_fraction=row_fraction,
                            )
                        except Exception as signal_err:
                            logger.warning(f"GCP sell signal publish failed (non-critical): {signal_err}")

                    if sell_success:
                        account_label = self._safe_account_log_label(
                            {
                                "name": stock.get("account_name"),
                                "account_key": stock.get("account_key"),
                            }
                        )
                        sold_stocks.append({
                            "ticker": ticker,
                            "company_name": company_name,
                            "buy_price": stock.get('buy_price', 0),
                            "sell_price": current_price,
                            "profit_rate": ((current_price - stock.get('buy_price', 0)) / stock.get('buy_price', 0) * 100),
                            "reason": sell_reason,
                            "account_name": stock.get("account_name"),
                            "account_label": account_label,
                        })
                else:
                    # Update current price
                    if effects is not None:
                        current_price = effects.quote(ticker)
                        applied = effects.record_mark(ticker=ticker, price=current_price)
                        effects.observe("strategy_mark", status="RECORDED" if applied else "REPLAYED", ticker=ticker)
                        continue
                    self.cursor.execute(
                        """UPDATE stock_holdings
                           SET current_price = ?, last_updated = ?
                           WHERE ticker = ? AND account_key = ?""",
                        (current_price, now, ticker, stock.get("account_key"))
                    )
                    self.conn.commit()
                    logger.info(f"{ticker}({company_name}) current price updated: {current_price:,.0f} KRW ({sell_reason})")

            return sold_stocks

        except EffectsFailure:
            raise
        except Exception as e:
            logger.error(f"Error updating holdings: {str(e)}")
            if effects is not None:
                raise EffectsFailure("Isolated holdings review did not complete") from None
            logger.error(traceback.format_exc())
            return []
        finally:
            # Every sell order of this pass is out; the buy review that follows still sees these journals.
            for write_journal in journals:
                await write_journal()

    async def generate_report_summary(self) -> str:
        """
        Generate holdings and profit statistics summary

        Returns:
            str: Summary message
        """
        try:
            # Query holdings
            self.cursor.execute(
                "SELECT ticker, company_name, buy_price, current_price, buy_date, scenario, target_price, stop_loss FROM stock_holdings WHERE account_key = ?",
                (self._account_scope()[0],)
            )
            holdings = [dict(row) for row in self.cursor.fetchall()]

            # Calculate total profit from trading history
            # Half-slot pilots / partial owned campaigns count by the slot fraction they occupied.
            self.cursor.execute("SELECT profit_rate, scenario FROM trading_history WHERE account_key = ?", (self._account_scope()[0],))
            total_profit = weighted_profit_sum((row[0], row[1]) for row in self.cursor.fetchall())
            from prism_core import season as season3
            s3 = season3.season3_active()
            if s3:
                self.cursor.execute("SELECT profit_rate, buy_date FROM trading_history WHERE account_key = ? AND sell_date >= ?",
                                    (self._account_scope()[0], season3.SEASON3_START))
                s3_stats, s3_carried = season3.season3_trade_stats((row[0], row[1]) for row in self.cursor.fetchall())

            # Number of trades
            self.cursor.execute("SELECT COUNT(*) FROM trading_history WHERE account_key = ?", (self._account_scope()[0],))
            total_trades = self.cursor.fetchone()[0] or 0

            # Number of successful/failed trades
            self.cursor.execute("SELECT COUNT(*) FROM trading_history WHERE account_key = ? AND profit_rate > 0", (self._account_scope()[0],))
            successful_trades = self.cursor.fetchone()[0] or 0

            # Generate message
            message = f"📊 프리즘 시뮬레이터 | 실시간 포트폴리오 ({datetime.now().strftime('%Y-%m-%d %H:%M')})\n\n"
            if s3:
                message += "시즌3 · 가상 운용 기록(실계좌와 다를 수 있음)\n\n"

            # 1. Portfolio summary
            from prism_core.micro_split_live import allocation_line, capacity_message, used_slots
            _used = used_slots([h.get("scenario") for h in holdings or []],
                               self.max_slots if _account_slots_of(self) else None)
            from prism_core.runner_hold import local_today as runner_local_today
            from prism_core.runner_hold import message_line as runner_message_line
            from prism_core.reentry_v3_live import holding_tag as reentry_holding_tag
            runner_today = runner_local_today("KR", datetime.now().astimezone()).isoformat()
            message += capacity_message(len(holdings), _used, self._capacity_now())

            # Best profit/loss stock information (if any)
            if holdings and len(holdings) > 0:
                profit_rates = []
                for h in holdings:
                    buy_price = h.get('buy_price', 0)
                    current_price = h.get('current_price', 0)
                    if buy_price > 0:
                        profit_rate = ((current_price - buy_price) / buy_price) * 100
                        profit_rates.append((h.get('ticker'), h.get('company_name'), profit_rate))

                if profit_rates:
                    best = max(profit_rates, key=lambda x: x[2])
                    worst = min(profit_rates, key=lambda x: x[2])

                    message += f"✅ 최고 수익: {best[1]}({best[0]}) {'+' if best[2] > 0 else ''}{best[2]:.2f}%\n"
                    message += f"⚠️ 최저 수익: {worst[1]}({worst[0]}) {'+' if worst[2] > 0 else ''}{worst[2]:.2f}%\n"

            message += "\n"

            # 2. Sector distribution analysis
            sector_counts = {}

            if holdings and len(holdings) > 0:
                message += "🔸 보유 종목:\n"
                for stock in holdings:
                    ticker = stock.get('ticker', '')
                    company_name = stock.get('company_name', '')
                    buy_price = stock.get('buy_price', 0)
                    current_price = stock.get('current_price', 0)
                    buy_date = stock.get('buy_date', '')
                    scenario_str = stock.get('scenario', '{}')
                    target_price = stock.get('target_price', 0)
                    stop_loss = stock.get('stop_loss', 0)

                    # Extract sector information from scenario
                    sector = "알 수 없음"
                    try:
                        if isinstance(scenario_str, str):
                            scenario_data = json.loads(scenario_str)
                            sector = scenario_data.get('sector', '알 수 없음')
                    except:
                        pass

                    # Update sector count
                    sector_counts[sector] = sector_counts.get(sector, 0) + 1

                    profit_rate = ((current_price - buy_price) / buy_price) * 100 if buy_price else 0
                    arrow = "⬆️" if profit_rate > 0 else "⬇️" if profit_rate < 0 else "➖"

                    buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S") if buy_date else datetime.now()
                    days_passed = (datetime.now() - buy_datetime).days

                    message += f"- {company_name}({ticker}) [{sector}]\n"
                    message += f"  매수가: {buy_price:,.0f}원 / 현재가: {current_price:,.0f}원\n"
                    message += (f"  손절가: {stop_loss:,.0f}원\n" if s3
                                else f"  목표가: {target_price:,.0f}원 / 손절가: {stop_loss:,.0f}원\n")
                    message += f"  수익률: {arrow} {profit_rate:.2f}% / 보유기간: {days_passed}일\n"
                    message += allocation_line(scenario_str, profit_rate=profit_rate, current_price=current_price,
                                               market="KR", indent="  ")
                    message += runner_message_line(scenario_str, today=runner_today, indent="  ")
                    message += reentry_holding_tag(scenario_str, "KR", indent="  ")
                    message += "\n"

                # Add sector distribution
                message += "🔸 섹터 분포:\n"
                for sector, count in sector_counts.items():
                    percentage = (count / len(holdings)) * 100
                    message += f"- {sector}: {count}개 ({percentage:.1f}%)\n"
                message += "\n"
            else:
                message += "현재 보유 종목이 없습니다.\n\n"

            try:  # inverse lane: its own ledger, listed apart with one combined line (display only)
                from prism_inverse.adapters.portfolio_view import portfolio_text
                message += await portfolio_text("KR", self._get_current_stock_price, len(holdings or []),
                                                total_trades, successful_trades)
            except Exception as _inverse_error:
                logger.warning(f"inverse lane portfolio block skipped: {_inverse_error}")

            if s3:
                message += season3.trade_stats_block(s3_stats, s3_carried)
                message += season3.SIMULATOR_DISCLAIMER
            else:
                # 3. Trading history statistics
                message += "🔸 매매 이력 통계\n"
                message += f"- 총 거래: {total_trades}건\n"
                message += f"- 수익 거래: {successful_trades}건\n"
                message += f"- 손실 거래: {total_trades - successful_trades}건\n"

                if total_trades > 0:
                    message += f"- 승률: {(successful_trades / total_trades * 100):.2f}%\n"
                else:
                    message += "- 승률: 0.00%\n"

                message += f"- 누적 수익률: {total_profit:.2f}%\n\n"

                # 4. Enhanced disclaimer
                message += "📝 주의사항:\n"
                message += "- 본 리포트는 AI 기반 시뮬레이션 결과이며 실제 매매와 무관합니다.\n"
                message += "- 본 정보는 참고용이며, 투자 결정과 책임은 전적으로 투자자에게 있습니다.\n"
                message += "- 본 채널은 종목 추천 및 매매 방이 아닙니다."

            return message

        except Exception as e:
            logger.error(f"Error generating report summary: {str(e)}")
            error_msg = f"Error occurred while generating report: {str(e)}"
            return error_msg

    async def process_reports(self, pdf_report_paths: List[str]) -> Tuple[int, int]:
        """
        Process analysis reports and make buy/sell decisions

        Args:
            pdf_report_paths: List of pdf analysis report file paths

        Returns:
            Tuple[int, int]: Buy count, sell count
        """
        effects = effects_for(self, "process_reports")
        if effects is None:
            require_execution_runtime(self)
        try:
            logger.info(f"Starting processing of {len(pdf_report_paths)} reports")

            if not self.account_configs:
                logger.warning("No accounts configured. Skipping buy/sell execution.")
                return 0, 0

            if not self.active_account:
                self._set_active_account(self.account_configs[0])

            buy_count = 0
            sell_count = 0
            signaled_tickers: set[str] = set()
            analysis_states: list[dict[str, Any]] = []

            for pdf_report_path in pdf_report_paths:
                analysis_result = await self._analyze_report_core(pdf_report_path)
                if not analysis_result.get("success", False):
                    if effects is not None:
                        effects.observe("analysis_failure", status="CASE_INCOMPLETE")
                        raise EffectsFailure("Isolated BUY analysis failed")
                    logger.error(f"Report analysis failed: {pdf_report_path} - {analysis_result.get('error', 'Unknown error')}")
                    continue
                analysis_states.append(
                    {
                        "analysis": analysis_result,
                        "report_path": pdf_report_path,
                        "traded": False,
                        "should_save_watchlist": False,
                        "skip_reason": None,
                    }
                )

            for account in self.account_configs:
                self._set_active_account(account)
                label = self._safe_account_log_label(account)
                logger.info(f"Processing KR reports for account {label}")

                # 1. Update existing holdings and make sell decisions
                sold_stocks = await self.update_holdings()
                sell_count += len(sold_stocks)

                if sold_stocks:
                    logger.info(f"{len(sold_stocks)} stocks sold for {label}")
                    for stock in sold_stocks:
                        logger.info(f"Sold: {stock['company_name']}({stock['ticker']}) - Return: {stock['profit_rate']:.2f}% / Reason: {stock['reason']}")
                else:
                    logger.info(f"No stocks sold for {label}")

                for state in analysis_states:
                    analysis_result = state["analysis"]
                    source_decision_id = f"report:{os.path.basename(state['report_path'])}"
                    ticker = analysis_result.get("ticker")
                    company_name = analysis_result.get("company_name")
                    current_price = analysis_result.get("current_price", 0)
                    scenario = dict(analysis_result.get("scenario", {}) or {})
                    scenario.setdefault("_decision_id", source_decision_id)
                    analysis_result["scenario"] = scenario
                    sector = analysis_result.get("sector", "Unknown")
                    rank_change_msg = analysis_result.get("rank_change_msg", "")

                    if await self._is_ticker_in_holdings(ticker):
                        logger.info(f"Skipping stock in holdings: {ticker} - {company_name}")
                        continue

                    current_slots = await self._get_current_slots_count()
                    if self._rows_full(current_slots, scenario):
                        # User-facing reason must NOT include the account label (leaks
                        # masked account number to broadcast channels). Keep detail in logs only.
                        reason = "Max slots reached (portfolio full)"
                        logger.info(f"Purchase deferred: {company_name}({ticker}) - Max slots reached for {label}")
                        state["should_save_watchlist"] = True
                        state["skip_reason"] = state["skip_reason"] or reason
                        continue

                    if not await self._check_sector_diversity(sector):
                        reason = "Preventing sector over-investment"
                        logger.info(f"Purchase deferred: {company_name}({ticker}) - {reason}")
                        state["should_save_watchlist"] = True
                        state["skip_reason"] = state["skip_reason"] or reason
                        continue

                    buy_score = scenario.get("buy_score", 0)
                    min_score = scenario.get("min_score", 0)
                    llm_min_score = min_score
                    # Only runtime eligibility may grant the half-budget exception.
                    scenario.pop("regime_entry_policy", None)
                    entry_cash_amount = None
                    logger.info(f"Buy score check: {company_name}({ticker}) - Score: {buy_score}")

                    # 레짐 적응 하한선 게이트(env-gated REGIME_MIN_SCORE_FLOOR, 기본 on: entry_score_policy).
                    # KR 진입은 LLM decision=="Enter" 로만 결정되고 min_score 는 정보용이었다.
                    # 플래그 ON 시 약세장 하한(strong_bear 9 / bear·sideways 8)을 강제해,
                    # buy_score 가 하한 미만이면 LLM 이 Enter 라 해도 매수를 차단한다(안전 게이트).
                    # 플래그 false = 하한 계산·차단 없음. fail-open: 레짐 조회 실패 시 하한 0.
                    _regime_floor_block = False
                    try:
                        from cores.regime_policy import (
                            configured_entry_amount,
                            effective_min_score,
                            get_market_pulse_state,
                            is_rebound_pilot_entry,
                            regime_min_score_floor_enabled,
                        )
                        if regime_min_score_floor_enabled():
                            _fr = self._buy_floor_regime()
                            _pulse = effects.market_pulse() if effects is not None else get_market_pulse_state("kr")
                            _eff = effective_min_score(min_score, _fr, _pulse)
                            if _eff > min_score:
                                logger.info(
                                    f"[REGIME_MIN_SCORE_FLOOR] {company_name}({ticker}) "
                                    f"min_score {min_score}->{_eff} "
                                    f"(regime={_fr}, pulse={_pulse})"
                                )
                                min_score = _eff
                            _pilot = is_rebound_pilot_entry(
                                buy_score,
                                llm_min_score,
                                _fr,
                                _pulse,
                                analysis_result.get("decision"),
                            )
                            if _pilot:
                                entry_cash_amount = configured_entry_amount(
                                    account, "kr", 0.5
                                )
                                scenario = dict(scenario)
                                scenario["regime_entry_policy"] = {
                                    "mode": "rebound_pilot",
                                    "position_fraction": 0.5,
                                    "cash_budget": entry_cash_amount,
                                    "budget_semantics": "maximum_order_notional",
                                    "regime": _fr,
                                    "market_pulse": _pulse,
                                }
                                analysis_result["scenario"] = scenario
                                logger.warning(
                                    "[REGIME_REBOUND_PILOT] %s(%s) score=%s "
                                    "min=%s position=50%% cash_amount=%s",
                                    company_name,
                                    ticker,
                                    buy_score,
                                    min_score,
                                    entry_cash_amount,
                                )
                            elif buy_score < min_score:
                                _regime_floor_block = True
                    except EffectsFailure:
                        raise
                    except Exception as _fe:
                        logger.warning(f"[REGIME_MIN_SCORE_FLOOR] fail-open, LLM min_score 유지: {_fe}")

                    # Re-entry cooldown gate (SHADOW logs only; LIVE vetoes a churn
                    # re-entry into a name just sold — longer cooldown after a loss).
                    _cd_block = False
                    if analysis_result.get("decision") == "Enter":
                        try:
                            from reentry_cooldown import reentry_block, COOLDOWN_LIVE, COOLDOWN_RISK_EXIT_LIVE
                            _account_key, _ = self._account_scope()
                            _cd = reentry_block(
                                "KR", ticker, account_key=_account_key,
                                db_path=self.db_path, fail_closed=True,
                            )
                        except Exception as _cd_error:
                            logger.error("[REENTRY_COOLDOWN][KR] check failed closed: %s", _cd_error)
                            _cd = {
                                "action": "BLOCK_CHECK_ERROR", "market": "KR", "ticker": ticker,
                                "last_sell": None, "last_ret": 0.0, "gap_hours": 0.0,
                                "window_hours": 24.0, "after_loss": False, "risk_exit": True,
                                "check_error": type(_cd_error).__name__,
                            }
                            COOLDOWN_LIVE, COOLDOWN_RISK_EXIT_LIVE = True, True
                        if _cd:
                            # A stop/trend-exit block that is NOT also a loss is the new
                            # exit-kind branch -> SHADOW unless COOLDOWN_RISK_EXIT_LIVE.
                            _risk_only = bool(_cd.get("risk_exit")) and not _cd.get("after_loss")
                            _enforce = bool(_cd.get("check_error")) or (
                                COOLDOWN_LIVE and (COOLDOWN_RISK_EXIT_LIVE or not _risk_only)
                            )
                            logger.warning(
                                "[REENTRY_COOLDOWN][%s] %s ticker=%s last_sell=%s ret=%.1f%% gap=%.1fh<%sh after_loss=%s exit_kind=%s risk_only=%s",
                                "LIVE" if _enforce else "SHADOW", _cd["action"], ticker,
                                _cd["last_sell"], _cd["last_ret"], _cd["gap_hours"],
                                _cd["window_hours"], _cd["after_loss"], _cd.get("exit_kind"), _risk_only)
                            _cd_block = _enforce

                    _buy_gate = {"allowed": False, "reason": "not an entry candidate"}
                    if analysis_result.get("decision") == "Enter":
                        _buy_gate = self._evaluate_production_buy_gate(
                            scenario, current_price, score_override=buy_score
                        )
                        if not _buy_gate.get("allowed"):
                            logger.warning(
                                "[BUY_GATE][KR] %s(%s) blocked: %s",
                                company_name, ticker, _buy_gate.get("reason", "unknown"),
                            )

                    scenario = dict(scenario)
                    scenario["_journal_influence_context"] = attach_deterministic_score_effect(
                        scenario.get("_journal_influence_context"),
                        score_before=buy_score,
                        score_after=buy_score,
                        min_score=min_score,
                        applied_adjustment=0,
                        adjustment_reasons=(),
                        application_mode="PROMPT_ONLY",
                    )
                    scenario["_decision_context"] = {
                        "decision": analysis_result.get("decision"),
                        "buy_score": buy_score,
                        "min_score": min_score,
                        "gate_allowed": bool(_buy_gate.get("allowed")),
                        "gate_reason": _buy_gate.get("reason"),
                        "gate_findings": _buy_gate.get("findings") or [],
                        "sideways_from_bull": _buy_gate.get("sideways_from_bull"),
                        "narrow_bull": _buy_gate.get("narrow_bull"),
                        "market_breadth": _buy_gate.get("market_breadth"),
                        "cooldown_blocked": bool(_cd_block),
                        "regime_floor_blocked": bool(_regime_floor_block),
                        "slots_used": current_slots,
                        "slots_max": self.max_slots,
                    }
                    analysis_result["scenario"] = scenario

                    entry_eligible = (
                        analysis_result.get("decision") == "Enter"
                        and not _cd_block
                        and not _regime_floor_block
                        and _buy_gate.get("allowed", False)
                    )
                    if entry_eligible:
                        observe_or_emit(self, emit_trading_context,
                            "candidate.evaluated",
                            market="KR",
                            ticker=ticker,
                            company_name=company_name,
                            decision_id=source_decision_id,
                            trigger_type=(getattr(self, "trigger_info_map", {}).get(ticker, {}) or {}).get("trigger_type"),
                            trigger_mode=(getattr(self, "trigger_info_map", {}).get(ticker, {}) or {}).get("trigger_mode"),
                            scenario=scenario,
                            decision_context={
                                **scenario["_decision_context"],
                                "selected_for_entry": True,
                                "price": current_price,
                            },
                            portfolio_context={
                                "slots_used": current_slots,
                                "slots_max": self.max_slots,
                            },
                            entry_quality_context=_capture_entry_quality_context(
                                cursor=getattr(self, "cursor", None), scenario=scenario,
                                current_price=current_price,
                                trigger_type=(getattr(self, "trigger_info_map", {}).get(ticker, {}) or {}).get("trigger_type"),
                            ),
                            source="kr_batch_decision",
                            research_context=getattr(self, "_trend_research_snapshots", {}).get(ticker),
                        )
                        from observability.decision_inputs import emit_decision_inputs
                        emit_decision_inputs(self, market="KR", ticker=ticker, decision_id=source_decision_id,
                                             scenario=scenario, current_price=current_price, decision="Enter",
                                             source="kr_batch_decision")

                    if entry_eligible:
                        try:
                            current_price = await self._refresh_buy_boundary(
                                ticker, scenario, analysis_result, buy_score=buy_score
                            )
                        except EffectsFailure:
                            raise
                        except Exception as quote_error:
                            logger.warning("[BUY_QUOTE][KR] %s entry blocked: %s", ticker, quote_error)
                            scenario["_decision_context"].update(
                                gate_allowed=False,
                                gate_reason="fresh_quote_revalidation_failed",
                            )
                            state["should_save_watchlist"] = True
                            state["skip_reason"] = "Fresh quote unavailable or scenario invalid at refreshed price"
                            continue
                        observe_or_emit(self, emit_micro_split_shadow,
                            market="KR", ticker=ticker,
                            decision_id=source_decision_id,
                            account_id=str(account.get("account_key") or "default"),
                            unit_amount=account.get("buy_amount_krw"),
                            current_price=current_price,
                            baseline_position_fraction=(scenario.get("regime_entry_policy") or {}).get("position_fraction"),
                            regime=(
                                _buy_gate.get("effective_regime")
                                or scenario.get("_deterministic_market_regime")
                                or scenario.get("market_condition")
                                or "unknown"
                            ),
                        )
                        if effects is not None:
                            if await self._is_ticker_in_holdings(ticker):
                                raise EffectsFailure("Unexpected existing strategy slot at entry boundary")
                            if await self._get_current_slots_count() >= _row_limit(self):
                                raise EffectsFailure("Strategy slot capacity changed at entry boundary")
                            applied = effects.record_entry(ticker=ticker, company_name=company_name,
                                price=current_price, scenario=scenario, is_add=False)
                            effects.observe("strategy_entry", status="RECORDED" if applied else "REPLAYED", ticker=ticker)
                            state["traded"] = bool(applied)
                            buy_count += int(applied)
                            continue
                        if self._position_pending_kr_enabled():
                            prepared = None
                            try:
                                prepared = self._prepare_pending_kr_entry(
                                    ticker=ticker,
                                    company_name=company_name,
                                    current_price=current_price,
                                    scenario=scenario,
                                    rank_change_msg=rank_change_msg,
                                    source_decision_id=source_decision_id,
                                    source="kr_batch",
                                    cash_amount=entry_cash_amount,
                                )
                                trade_result = await self._execute_pending_kr_entry(
                                    prepared, current_price=current_price
                                )
                                intent_status = str(
                                    trade_result.get("intent_status", "UNKNOWN")
                                ).upper()
                                if intent_status != "SUBMITTED":
                                    if intent_status == "FAILED":
                                        self._fail_pending_kr_entry(prepared)
                                    logger.critical(
                                        "[POSITION-PENDING][KR] entry unresolved "
                                        "account=%s symbol=%s intent=%s status=%s "
                                        "action=manual_review",
                                        label,
                                        ticker,
                                        prepared.intent.id,
                                        intent_status,
                                    )
                                    state["should_save_watchlist"] = True
                                    state["skip_reason"] = (
                                        state["skip_reason"] or "Purchase failed"
                                    )
                                    continue
                                self._complete_pending_kr_entry(prepared)
                                self._record_broker_entry_observation(ticker, source_decision_id, getattr(prepared.intent, "source_position_id", None), prepared.intent.id, trade_result)
                            except asyncio.CancelledError:
                                logger.critical(
                                    "[POSITION-PENDING][KR] entry cancelled "
                                    "account=%s symbol=%s intent=%s "
                                    "status=UNKNOWN action=manual_review",
                                    label,
                                    ticker,
                                    prepared.intent.id if prepared else "unreserved",
                                )
                                raise
                            except Exception as error:
                                logger.critical(
                                    "[POSITION-PENDING][KR] entry unresolved "
                                    "account=%s symbol=%s intent=%s status=%s "
                                    "action=manual_review error=%s",
                                    label,
                                    ticker,
                                    prepared.intent.id if prepared else "unreserved",
                                    "UNKNOWN" if prepared else "PREPARE_FAILED",
                                    type(error).__name__,
                                )
                                state["should_save_watchlist"] = True
                                state["skip_reason"] = (
                                    state["skip_reason"] or "Purchase failed"
                                )
                                continue

                            if trade_result["success"]:
                                logger.info(
                                    "Actual purchase successful: "
                                    f"{trade_result['message']}"
                                )
                            else:
                                logger.error(
                                    f"Actual purchase failed: {trade_result['message']}"
                                )
                                from prism_core.ops_alert import alert_buy_rejected
                                await alert_buy_rejected("KR", ticker, trade_result, "KR 매매 로그(Actual purchase failed)")

                            if trade_result.get("partial_success"):
                                successful = trade_result.get(
                                    "successful_accounts", []
                                )
                                failed = trade_result.get("failed_accounts", [])
                                logger.warning(
                                    f"{ticker} partial success: {len(successful)}/"
                                    f"{len(successful) + len(failed)} accounts"
                                )

                            if ticker not in signaled_tickers:
                                try:
                                    from messaging.redis_signal_publisher import publish_buy_signal

                                    await publish_buy_signal(
                                        ticker=ticker,
                                        company_name=company_name,
                                        price=current_price,
                                        scenario=scenario,
                                        source="AI Analysis",
                                        trade_result=trade_result,
                                    )
                                except Exception as signal_err:
                                    logger.warning(
                                        "Buy signal publish failed (non-critical): "
                                        f"{signal_err}"
                                    )

                                try:
                                    from messaging.gcp_pubsub_signal_publisher import publish_buy_signal as gcp_publish_buy_signal

                                    await gcp_publish_buy_signal(
                                        ticker=ticker,
                                        company_name=company_name,
                                        price=current_price,
                                        scenario=scenario,
                                        source="AI Analysis",
                                        trade_result=trade_result,
                                    )
                                except Exception as signal_err:
                                    logger.warning(
                                        "GCP buy signal publish failed (non-critical): "
                                        f"{signal_err}"
                                    )

                                signaled_tickers.add(ticker)

                            buy_count += 1
                            state["traded"] = True
                            logger.info(
                                f"Strategy entry recorded: {company_name}({ticker}) @ "
                                f"{current_price:,.0f} KRW"
                            )
                            continue

                        buy_result = await self._buy_stock_with_position(
                            ticker,
                            company_name,
                            current_price,
                            scenario,
                            rank_change_msg,
                        )
                        buy_success = buy_result.success

                        if buy_success:
                            account_key, _ = self._account_scope()
                            opened_position_id = legacy_position_id(
                                "KR", buy_result.legacy_holding_id
                            )
                            order_intent = OrderIntent.create(
                                market="KR",
                                account_id=account_key,
                                symbol=ticker,
                                side="buy",
                                order_style="smart",
                                source="kr_batch",
                                source_decision_id=source_decision_id,
                                source_position_id=opened_position_id,
                                cash_amount=entry_cash_amount,
                                limit_price=current_price,
                                reason="AI analysis entry",
                            )
                            try:
                                trade_result = self._pilot_broker_budget_block(scenario, entry_cash_amount, current_price)
                                if trade_result is None:
                                    async with ExecutionService.domestic(
                                        account_name=account["name"],
                                        db_path=self.db_path,
                                    ) as trading:
                                        trade_result = await trading.execute_buy(
                                            stock_code=ticker,
                                            buy_amount=entry_cash_amount,
                                            limit_price=current_price,
                                            intent=order_intent,
                                            quote_validator=self._buy_quote_validator(scenario, ticker=ticker, account_key=order_intent.account_id),
                                            **({"strict_budget": True} if (scenario.get("regime_entry_policy") or {}).get("mode") == "rebound_pilot" else {}),
                                        )
                            except OrderOutcomeUnknown as error:
                                self._link_position_entry_intent(
                                    legacy_holding_id=buy_result.legacy_holding_id,
                                    account_key=account_key,
                                    intent_id=error.intent_id,
                                )
                                raise

                            persisted_intent_id = trade_result.get("intent_id")
                            self._record_broker_entry_observation(ticker, source_decision_id, opened_position_id, persisted_intent_id or order_intent.id, trade_result)
                            if persisted_intent_id:
                                self._link_position_entry_intent(
                                    legacy_holding_id=buy_result.legacy_holding_id,
                                    account_key=account_key,
                                    intent_id=persisted_intent_id,
                                )

                            if trade_result['success']:
                                logger.info(f"Actual purchase successful: {trade_result['message']}")
                            else:
                                logger.error(f"Actual purchase failed: {trade_result['message']}")
                                from prism_core.ops_alert import alert_buy_rejected
                                await alert_buy_rejected("KR", ticker, trade_result, "KR 매매 로그(Actual purchase failed)")

                            if trade_result.get("partial_success"):
                                successful = trade_result.get("successful_accounts", [])
                                failed = trade_result.get("failed_accounts", [])
                                logger.warning(
                                    f"{ticker} partial success: {len(successful)}/{len(successful) + len(failed)} accounts"
                                )

                            if ticker not in signaled_tickers:
                                try:
                                    from messaging.redis_signal_publisher import publish_buy_signal

                                    await publish_buy_signal(
                                        ticker=ticker,
                                        company_name=company_name,
                                        price=current_price,
                                        scenario=scenario,
                                        source="AI Analysis",
                                        trade_result=trade_result
                                    )
                                except Exception as signal_err:
                                    logger.warning(f"Buy signal publish failed (non-critical): {signal_err}")

                                try:
                                    from messaging.gcp_pubsub_signal_publisher import publish_buy_signal as gcp_publish_buy_signal

                                    await gcp_publish_buy_signal(
                                        ticker=ticker,
                                        company_name=company_name,
                                        price=current_price,
                                        scenario=scenario,
                                        source="AI Analysis",
                                        trade_result=trade_result
                                    )
                                except Exception as signal_err:
                                    logger.warning(f"GCP buy signal publish failed (non-critical): {signal_err}")

                                signaled_tickers.add(ticker)

                        if buy_success:
                            buy_count += 1
                            state["traded"] = True
                            logger.info(f"Strategy entry recorded: {company_name}({ticker}) @ {current_price:,.0f} KRW")
                        else:
                            state["should_save_watchlist"] = True
                            state["skip_reason"] = state["skip_reason"] or "Purchase failed"
                            logger.warning(f"Purchase failed: {company_name}({ticker})")
                        continue

                    reason_parts = []
                    if buy_score < min_score:
                        reason_parts.append(f"Buy score insufficient ({buy_score} < {min_score})")
                    if analysis_result.get("decision") != "Enter":
                        reason_parts.append(
                            f"Not an entry decision (Decision: {analysis_result.get('decision')})"
                        )
                    if analysis_result.get("decision") == "Enter" and not _buy_gate.get("allowed", False):
                        reason_parts.append(
                            f"Deterministic gate: {_buy_gate.get('reason', 'blocked')}"
                        )
                    if _cd_block:
                        reason_parts.append("Recent risk-exit re-entry cooldown")
                    if _regime_floor_block:
                        reason_parts.append("Market regime score floor")
                    reason = " / ".join(reason_parts) or "Deterministic gate blocked entry"
                    from prism_core.skip_reasons import decision_fields as _skip_fields
                    state.setdefault("skip_detail", _skip_fields(
                        ai_entry=analysis_result.get("decision") == "Enter", score_below_min=buy_score < min_score,
                        gate=_buy_gate, cooldown=bool(_cd_block), regime_floor=bool(_regime_floor_block)))

                    logger.info(f"Purchase deferred: {company_name}({ticker}) - {reason}")
                    state["should_save_watchlist"] = True
                    state["skip_reason"] = state["skip_reason"] or reason

            for state in analysis_states:
                if state["traded"] or not state["should_save_watchlist"]:
                    continue

                analysis_result = state["analysis"]
                scenario = analysis_result.get("scenario", {})
                decision = self._normalize_decision(analysis_result.get("decision", "Skip"))
                if decision == "Enter":
                    decision = "Watch"

                await self._save_watchlist_item(
                    ticker=analysis_result.get("ticker"),
                    company_name=analysis_result.get("company_name"),
                    current_price=analysis_result.get("current_price", 0),
                    buy_score=scenario.get("buy_score", 0),
                    min_score=scenario.get("min_score", 0),
                    decision=decision,
                    skip_reason=state["skip_reason"] or "Trade not executed",
                    scenario=scenario,
                    sector=analysis_result.get("sector", "Unknown"),
                    was_traded=False,
                    skip_detail=state.get("skip_detail"),
                )

            logger.info(f"Report processing complete - Strategy entries: {buy_count} stocks, Sold: {sell_count} stocks")
            return buy_count, sell_count

        except EffectsFailure:
            raise
        except Exception as e:
            logger.error(f"Error processing reports: {str(e)}")
            if effects is not None:
                raise EffectsFailure("Isolated report processing did not complete") from None
            logger.error(traceback.format_exc())
            return 0, 0

    async def _notify_firebase(self, message: str, chat_id: str, message_id: int = None, msg_type=None):
        """Send Firebase Bridge notification for Prism Mobile push (never affects Telegram delivery)."""
        try:
            from firebase_bridge import notify
            await notify(
                message=message,
                market="kr",
                telegram_message_id=message_id,
                channel_id=chat_id,
                msg_type=msg_type,
            )
        except Exception as e:
            logger.debug(f"Firebase bridge: {e}")

    def _schedule_firebase(self, message: str, chat_id: str, message_id: int = None, msg_type=None):
        """Schedule Firebase notification as non-blocking task. Returns the task."""
        return asyncio.create_task(self._notify_firebase(message, chat_id, message_id, msg_type=msg_type))

    async def _send_with_retry(self, chat_id: str, text: str, max_retries: int = 3, broadcast: bool = False):
        """Retry explicit rate rejection only; ambiguous delivery requires review (broadcast: resend once)."""
        from messaging.telegram_delivery import send_message_once_or_rate_retry

        return await send_message_once_or_rate_retry(
            self.telegram_bot, chat_id=chat_id, text=text, attempts=max_retries + 1,
            resend_unknown_once=broadcast,
        )

    async def send_telegram_message(self, chat_id: str, language: str = "ko",
                                    portfolio_force: bool = False,
                                    await_broadcast: bool = False) -> bool:
        """
        Send message via Telegram

        Args:
            chat_id: Telegram channel ID (no sending if None)
            language: Message language ("ko" or "en")

        Returns:
            bool: Send success status
        """
        require_execution_runtime(self)
        try:
            # Build the post-batch portfolio before checking the Telegram
            # transport. Kakao's automatic story must still be available when
            # Telegram delivery is disabled or temporarily unavailable.
            try:
                from portfolio_broadcast import should_send_portfolio
                _emit_portfolio = should_send_portfolio("KR", force=portfolio_force)
            except Exception:
                _emit_portfolio = True  # fail-open
            if _emit_portfolio:
                summary = await self.generate_report_summary()
                self._queue_message(summary, "portfolio")
            else:
                logger.info("[portfolio-dedup] KR portfolio summary skipped (sent within debounce window)")

            from messaging.korean_trading_message import render_korean_trading_message
            from prism_core.data_vendor_redaction import redact_data_vendor_names
            self.message_queue = [redact_data_vendor_names(message, language) for message in self.message_queue]
            if language == "ko":
                self.message_queue = [render_korean_trading_message(message) for message in self.message_queue]
            self.last_batch_messages = [
                (
                    self._msg_types[index]
                    if index < len(self._msg_types)
                    else None,
                    message,
                )
                for index, message in enumerate(self.message_queue)
            ]

            # Skip Telegram sending if chat_id is None
            if not chat_id:
                logger.info("No Telegram channel ID. Skipping message send")

                # Log message output
                for message in self.message_queue:
                    logger.info(f"[Message (not sent)] {message[:100]}...")

                # Initialize message queue
                self._clear_message_queue()
                return True  # Consider intentional skip as success

            # If Telegram bot not initialized, only output logs
            if not self.telegram_bot:
                logger.warning("Telegram bot not initialized. Please check token")

                # Only output messages without actual sending
                for message in self.message_queue:
                    logger.info(f"[Telegram message (bot not initialized)] {message[:100]}...")

                # Initialize message queue
                self._clear_message_queue()
                return False

            # Translate messages if English is requested
            if language == "en":
                logger.info(f"Translating {len(self.message_queue)} messages to English")
                try:
                    from cores.agents.telegram_translator_agent import translate_telegram_message
                    translated_queue = []
                    for idx, message in enumerate(self.message_queue, 1):
                        logger.info(f"Translating message {idx}/{len(self.message_queue)}")
                        translated = await translate_telegram_message(message, model="gpt-6-luna")
                        translated_queue.append(translated)
                    self.message_queue = translated_queue
                    logger.info("All messages translated successfully")
                except Exception as e:
                    logger.error(f"Translation failed: {str(e)}. Using original Korean messages.")

            # Send each message (Firebase notifications are non-blocking)
            success = True
            firebase_tasks = []
            for idx, message in enumerate(self.message_queue):
                msg_type = self._msg_types[idx] if idx < len(self._msg_types) else None
                effect_id = self._message_effect_id(idx)
                logger.info(f"Sending Telegram message: {chat_id}")
                sent_message_id = None

                async def send_primary_message(payload=None):
                    nonlocal sent_message_id
                    # Telegram message length limit (4096 characters)
                    MAX_MESSAGE_LENGTH = 4096
                    outbound_message = message
                    event_id = str((payload or {}).get("event_id") or "").strip()
                    if event_id:
                        outbound_message = (
                            f"{message}\n\n[exit-event: {event_id}]"
                        )

                    if len(outbound_message) <= MAX_MESSAGE_LENGTH:
                        # Send in one message if short
                        result = await self._send_with_retry(
                            chat_id=chat_id, text=outbound_message
                        )
                        firebase_tasks.append(self._schedule_firebase(message, chat_id, result.message_id, msg_type=msg_type))
                        first_msg_id = result.message_id
                    else:
                        # Split and send if long
                        parts = []
                        current_part = ""

                        for line in outbound_message.split('\n'):
                            if len(current_part) + len(line) + 1 <= MAX_MESSAGE_LENGTH:
                                current_part += line + '\n'
                            else:
                                if current_part:
                                    parts.append(current_part.rstrip())
                                current_part = line + '\n'

                        if current_part:
                            parts.append(current_part.rstrip())

                        # Send split messages
                        first_msg_id = None
                        for i, part in enumerate(parts, 1):
                            try:
                                result = await self._send_with_retry(chat_id=chat_id, text=f"[{i}/{len(parts)}]\n{part}")
                            except Exception:
                                if first_msg_id is not None:
                                    from messaging.telegram_delivery import TelegramDeliveryUnknown
                                    # Even an explicit rejection of a later part
                                    # cannot authorize replay of accepted parts.
                                    raise TelegramDeliveryUnknown() from None
                                raise
                            if i == 1:
                                first_msg_id = result.message_id
                            await asyncio.sleep(0.5)  # Short delay between split messages

                        # Notify with full original message, link to first part
                        firebase_tasks.append(self._schedule_firebase(message, chat_id, first_msg_id, msg_type=msg_type))

                    sent_message_id = str(first_msg_id)
                    return sent_message_id

                try:
                    if effect_id:
                        outcome = await deliver_exit_effect_once(
                            self.db_path,
                            effect_id=effect_id,
                            effect_type="TELEGRAM",
                            handler=send_primary_message,
                            owner=(
                                f"stock-agent:{os.getpid()}:telegram:"
                                f"{effect_id[:12]}"
                            ),
                        )
                        if outcome.status not in {
                            "delivered",
                            "already_delivered",
                        }:
                            logger.warning(
                                "Telegram effect remains unresolved: effect=%s "
                                "status=%s",
                                effect_id,
                                outcome.status,
                            )
                            success = False
                    else:
                        await send_primary_message()
                    if not effect_id or outcome.status in {
                        "delivered",
                        "already_delivered",
                    }:
                        logger.info(
                            "Telegram message sent: %s type=%s message_id=%s",
                            chat_id,
                            msg_type or "unknown",
                            sent_message_id or "already-delivered",
                        )
                except TelegramError as e:
                    logger.error(f"Telegram message send failed: {e}")
                    success = False
                except Exception as e:
                    logger.error(
                        "Telegram effect handling failed: %s", type(e).__name__
                    )
                    success = False

                # Delay to prevent API rate limiting
                await asyncio.sleep(1)

            # Gather Firebase notifications (non-blocking for Telegram delivery)
            if firebase_tasks:
                await asyncio.gather(*firebase_tasks, return_exceptions=True)

            # Send to broadcast channels if configured (awaited in run() finally block,
            # or inline here when await_broadcast=True — intraday loops don't call run()
            # so the task would be cancelled on process exit unless awaited now).
            if hasattr(self, 'telegram_config') and self.telegram_config and self.telegram_config.broadcast_languages:
                self._broadcast_task = asyncio.create_task(self._send_to_translation_channels(self.message_queue.copy(), self._msg_types.copy()))
                logger.info("Broadcast channel translation dispatched")
                if await_broadcast:
                    try:
                        await self._broadcast_task
                    except Exception as e:
                        logger.warning(f"Broadcast translation await failed (non-critical): {e}")
                    finally:
                        self._broadcast_task = None

            # Clear message queue
            self._clear_message_queue()

            return success

        except Exception as e:
            logger.error(f"Error sending Telegram message: {str(e)}")
            logger.error(traceback.format_exc())
            return False

    async def _send_to_translation_channels(self, messages: List[str], msg_types: Optional[list] = None):
        """
        Send messages to translation channels

        Args:
            messages: List of original Korean messages
            msg_types: msg_type for each message in the list
        """
        try:
            from cores.agents.telegram_translator_agent import translate_telegram_message

            for lang in self.telegram_config.broadcast_languages:
                try:
                    # Get channel ID for this language
                    channel_id = self.telegram_config.get_broadcast_channel_id(lang)
                    if not channel_id:
                        logger.warning(f"No channel ID configured for language: {lang}")
                        continue

                    logger.info(f"Sending tracking messages to {lang} channel")

                    # Translate and send each message (Firebase non-blocking)
                    firebase_tasks = []
                    for msg_idx, message in enumerate(messages):
                        msg_type = msg_types[msg_idx] if msg_types and msg_idx < len(msg_types) else None
                        try:
                            # Translate message
                            logger.info(f"Translating tracking message to {lang}")
                            translated_message = await translate_telegram_message(
                                message,
                                model="gpt-6-luna",
                                from_lang="ko",
                                to_lang=lang
                            )

                            # Send translated message
                            MAX_MESSAGE_LENGTH = 4096

                            if len(translated_message) <= MAX_MESSAGE_LENGTH:
                                result = await self._send_with_retry(chat_id=channel_id, text=translated_message, broadcast=True)
                                firebase_tasks.append(self._schedule_firebase(translated_message, channel_id, result.message_id, msg_type=msg_type))
                            else:
                                # Split long messages
                                parts = []
                                current_part = ""

                                for line in translated_message.split('\n'):
                                    if len(current_part) + len(line) + 1 <= MAX_MESSAGE_LENGTH:
                                        current_part += line + '\n'
                                    else:
                                        if current_part:
                                            parts.append(current_part.rstrip())
                                        current_part = line + '\n'

                                if current_part:
                                    parts.append(current_part.rstrip())

                                # Send split messages
                                first_msg_id = None
                                for i, part in enumerate(parts, 1):
                                    result = await self._send_with_retry(chat_id=channel_id, text=f"[{i}/{len(parts)}]\n{part}", broadcast=True)
                                    if i == 1:
                                        first_msg_id = result.message_id
                                    await asyncio.sleep(0.5)

                                firebase_tasks.append(self._schedule_firebase(translated_message, channel_id, first_msg_id, msg_type=msg_type))

                            logger.info(f"Tracking message sent successfully to {lang} channel")
                            await asyncio.sleep(1)

                        except Exception as e:
                            logger.error(f"Error sending tracking message to {lang}: {str(e)}")
                            from telegram_config import is_openai_quota_error, send_openai_quota_alert
                            if is_openai_quota_error(e):
                                await send_openai_quota_alert(self.telegram_config, market="KR")
                                return

                    # Gather Firebase notifications for this language
                    if firebase_tasks:
                        await asyncio.gather(*firebase_tasks, return_exceptions=True)

                except Exception as e:
                    logger.error(f"Error processing language {lang}: {str(e)}")

        except Exception as e:
            logger.error(f"Error in _send_to_translation_channels: {str(e)}")

    async def run(self, pdf_report_paths: List[str], chat_id: str = None, language: str = "ko", telegram_config=None, trigger_results_file: str = None, sector_names: list = None, market_regime: str = None, market_context: dict | None = None, report_meta: dict | None = None) -> bool | None:
        """
        Main execution function for stock tracking system

        Args:
            pdf_report_paths: List of analysis report file paths
            chat_id: Telegram channel ID (no messages sent if None)
            language: Message language ("ko" or "en")
            telegram_config: TelegramConfig object for multi-language support
            trigger_results_file: Path to trigger results JSON file for tracking trigger types
            report_meta: {ticker: {'sector_profile': ...}} from report generation (optional)

        Returns:
            bool: Execution success status
        """
        try:
            logger.info("Starting tracking system batch execution")

            # Store telegram_config for use in send_telegram_message
            self.telegram_config = telegram_config
            self._pipeline_market_regime = market_regime
            self._pipeline_market_context = market_context
            self._report_meta = report_meta if isinstance(report_meta, dict) else {}

            # Load trigger type mapping from trigger_results file
            self.trigger_info_map = {}
            if trigger_results_file:
                try:
                    import os
                    if os.path.exists(trigger_results_file):
                        with open(trigger_results_file, 'r', encoding='utf-8') as f:
                            trigger_data = json.load(f)
                        # Build ticker -> trigger info mapping
                        for trigger_type, stocks in trigger_data.items():
                            if trigger_type == 'metadata':
                                self.trigger_mode = trigger_data.get('metadata', {}).get('trigger_mode', '')
                                continue
                            if isinstance(stocks, list):
                                for stock in stocks:
                                    ticker = stock.get('code', '')
                                    if ticker:
                                        self.trigger_info_map[ticker] = {
                                            'trigger_type': trigger_type,
                                            'trigger_mode': trigger_data.get('metadata', {}).get('trigger_mode', ''),
                                            'risk_reward_ratio': stock.get('risk_reward_ratio', 0)
                                        }
                        logger.info(f"Loaded trigger info for {len(self.trigger_info_map)} stocks")
                except Exception as e:
                    logger.warning(f"Failed to load trigger results file: {e}")

            # Initialize with language parameter and sector names
            await self.initialize(language, sector_names=sector_names)

            try:
                # Process reports
                buy_count, sell_count = await self.process_reports(pdf_report_paths)

                # Send Telegram message (only if chat_id is provided)
                if chat_id:
                    message_sent = await self.send_telegram_message(chat_id, language, portfolio_force=True)
                    if message_sent:
                        logger.info("Telegram message sent successfully")
                    else:
                        logger.warning("Telegram message send failed")
                else:
                    logger.info("Telegram channel ID not provided, skipping message send")
                    # Call even if chat_id is None to clean up message queue
                    await self.send_telegram_message(None, language, portfolio_force=True)

                logger.info("Tracking system batch execution complete")
                return True
            finally:
                # Let capped buy-model SHADOW runs finish (no-op when disabled).
                await drain_buy_model_shadows()
                # Wait for broadcast translation task before cleanup
                if self._broadcast_task:
                    try:
                        logger.info("Waiting for tracking broadcast translation to complete...")
                        await self._broadcast_task
                        logger.info("Tracking broadcast translation completed")
                    except Exception as e:
                        logger.error(f"Tracking broadcast translation failed: {e}")
                    self._broadcast_task = None

                # Ensure connection is always closed
                if self.conn:
                    self.conn.close()
                    logger.info("Database connection closed")

        except Exception as e:
            logger.error(f"Error during tracking system execution: {str(e)}")
            logger.error(traceback.format_exc())

            # Check and close database connection
            if hasattr(self, 'conn') and self.conn:
                try:
                    self.conn.close()
                    logger.info("Database connection closed after error")
                except:
                    pass

            return False

async def main():
    """Main function"""
    import argparse
    import logging

    # Get logger
    local_logger = logging.getLogger(__name__)

    parser = argparse.ArgumentParser(description="Stock tracking and trading agent")
    parser.add_argument("--reports", nargs="+", help="List of analysis report file paths")
    parser.add_argument("--chat-id", help="Telegram channel ID")
    parser.add_argument("--telegram-token", help="Telegram bot token")

    args = parser.parse_args()

    if not args.reports:
        local_logger.error("Report path not specified")
        return False

    from contextlib import nullcontext

    tracking_context = (
        nullcontext() if _kr_codex_runtime_enabled() else app.run()
    )
    async with tracking_context:
        agent = StockTrackingAgent(telegram_token=args.telegram_token)
        success = await agent.run(args.reports, args.chat_id)

        return success

if __name__ == "__main__":
    try:
        # Execute asyncio
        asyncio.run(main())
    except Exception as e:
        logger.error(f"Error during program execution: {str(e)}")
        logger.error(traceback.format_exc())
        sys.exit(1)
