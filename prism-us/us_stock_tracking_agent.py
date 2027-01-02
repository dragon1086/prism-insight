#!/usr/bin/env python3
"""
US Stock Tracking and Trading Agent

This module performs buy/sell decisions using AI-based US stock analysis reports
and manages trading records.

Main Features:
1. Generate trading scenarios based on analysis reports
2. Manage stock purchases/sales (maximum 10 slots)
3. Track trading history and returns
4. Share results through Telegram channel

Key Differences from Korean Version:
- Uses ticker symbols (AAPL, MSFT) instead of 6-digit codes
- Uses yfinance for price data
- Uses USD currency
- US market hours (09:30-16:00 EST)
- Uses us_* database tables
"""
from dotenv import load_dotenv
load_dotenv()

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
import threading
import traceback
import importlib.util as _ilu
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Tuple, Optional

# Add parent directory to path for imports
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from prism_core.execution_service import (  # noqa: E402
    ExecutionService,
    OrderOutcomeUnknown,
)
from prism_core.order_intents import OrderIntent  # noqa: E402
from prism_core.slot_weight import weighted_profit_sum  # noqa: E402
from prism_core.positions import (  # noqa: E402
    LegacyPositionWriteResult,
    PositionStore,
    bounded_link_write_fail_open,
    legacy_position_id,
    mirror_write_fail_open,
)
from observability.entry_quality import (  # noqa: E402
    build_entry_quality_context,
    build_fill_provenance,
    capture_enabled as entry_quality_capture_enabled,
    emit_fill_reconciliation,
)
from observability.journal_influence import (  # noqa: E402
    attach_deterministic_score_effect,
    build_journal_influence_context,
)
from observability.micro_split import emit_initial_shadow as emit_micro_split_shadow  # noqa: E402
from observability.scenario_shadow import emit_initial_capture as emit_scenario_shadow_capture  # noqa: E402
from observability.oneil_capture import capture_exit as capture_oneil_exit, capture_holding as capture_oneil_holding, holding_observation as oneil_holding_observation  # noqa: E402
from observability.oneil_capture import defer_exit_capture  # noqa: E402
from observability.fallbacks import note_sell_fallback  # noqa: E402
from observability.trading_context import (  # noqa: E402
    emit_trading_context,
    execution_profile_ref,
    latest_regime_snapshot,
)

_openai_debug_spec = _ilu.spec_from_file_location("cores.openai_debug", PROJECT_ROOT / "cores" / "openai_debug.py")
if _openai_debug_spec and _openai_debug_spec.loader:
    _openai_debug_mod = _ilu.module_from_spec(_openai_debug_spec)
    _openai_debug_spec.loader.exec_module(_openai_debug_mod)

_error_spec = _ilu.spec_from_file_location("prism_root_openai_error_logging", PROJECT_ROOT / "cores" / "openai_error_logging.py")
if _error_spec and _error_spec.loader:
    _error_mod = _ilu.module_from_spec(_error_spec)
    _error_spec.loader.exec_module(_error_mod)
    log_openai_error = _error_mod.log_openai_error

from telegram import Bot
from telegram.error import TelegramError

# O'Neil 룰베이스 매도 fallback (2026-06-04 quota 사고 대응).
# prism-us/cores 가 sys.path 우선이라 prism-us/cores/oneil_fallback 로 해석됨.
# 방어적 import: 실패 시 _ONEIL_FALLBACK_AVAILABLE=False 로 기존 레거시 룰 유지.
try:
    from cores.oneil_fallback import (
        evaluate_oneil_sell as _oneil_eval,
        from_stock_data as _oneil_from,
        entry_regime_of as _oneil_entry_regime,
    )
    _ONEIL_FALLBACK_AVAILABLE = True
except Exception:  # pragma: no cover - defensive
    _ONEIL_FALLBACK_AVAILABLE = False

# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(f"us_stock_tracking_{datetime.now().strftime('%Y%m%d')}.log")
    ]
)
logger = logging.getLogger(__name__)

# MCP related imports
from mcp_agent.app import MCPApp
from mcp_agent.workflows.llm.augmented_llm import RequestParams
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location(
    "openai_responses_llm",
    Path(__file__).resolve().parent.parent / "cores" / "llm" / "openai_responses_llm.py",
)
assert _spec is not None and _spec.loader is not None
_mod = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_mod)  # type: ignore[union-attr]
OpenAIAugmentedLLM = _mod.OpenAIResponsesLLM
_codex_spec = _ilu.spec_from_file_location(
    "codex_oauth_fast_backend",
    Path(__file__).resolve().parent.parent / "cores" / "llm" / "codex_oauth_fast_backend.py",
)
assert _codex_spec is not None and _codex_spec.loader is not None
_codex_mod = _ilu.module_from_spec(_codex_spec)
sys.modules[_codex_spec.name] = _codex_mod
_codex_spec.loader.exec_module(_codex_mod)  # type: ignore[union-attr]
generate_codex_fast = _codex_mod.generate_codex_fast
generate_codex_fast_async = _codex_mod.generate_codex_fast_async
codex_service_tier = _codex_mod.codex_service_tier
del _ilu, _spec, _mod, _codex_spec, _codex_mod

# Import US-specific modules
# Use explicit path to avoid conflicts with main project
_prism_us_dir = Path(__file__).parent
sys.path.insert(0, str(_prism_us_dir))


# =============================================================================
# Helper function to import modules from main project cores/ (avoid namespace collision)
# =============================================================================
def _import_from_main_cores(module_name: str, relative_path: str):
    """
    Import module directly from main project cores/ directory.

    This function avoids namespace collision where prism-us/cores/ shadows
    the main project's cores/ directory in sys.path.

    Args:
        module_name: Module name for sys.modules registration
        relative_path: Path relative to PROJECT_ROOT (e.g., "cores/agents/telegram_translator_agent.py")

    Returns:
        Loaded module object
    """
    import importlib.util
    file_path = PROJECT_ROOT / relative_path
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    module = importlib.util.module_from_spec(spec)
    # py3.14: @dataclass(frozen=True) resolves sys.modules[cls.__module__].__dict__ during
    # exec, so the module MUST be registered before exec_module (else NoneType.__dict__
    # AttributeError → fail-open None). Affects cores/regime_policy.py (frozen dataclass).
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


from prism_core.buy_model_shadow import drain_buy_model_shadows, schedule_buy_model_shadow
from prism_core.codex_config import resolve_buy_codex_settings, resolve_sell_codex_settings
from prism_core.isolated_agent_runtime import (
    prepare_isolated_runtime, configured_mcp_app, attach_isolated_llm,
    virtual_account_label, require_execution_runtime,
)
from prism_core.trading_scenario_contract import apply_buy_scenario_contract
from prism_core.isolated_strategy_effects import effects_for, EffectsFailure, observe_or_emit  # noqa: E402 - existing agent path bootstrap
from prism_core.log_redaction import install as _install_log_redaction  # noqa: E402
_install_log_redaction()

# Pre-load telegram_translator_agent from main project (used in multiple methods)
_translator_module = _import_from_main_cores(
    "telegram_translator_agent",
    "cores/agents/telegram_translator_agent.py"
)
translate_telegram_message = _translator_module.translate_telegram_message

# Load parse_llm_json from main project cores/utils.py
# (avoids prism-us/cores/ namespace collision)
_utils_module = _import_from_main_cores("cores_utils", "cores/utils.py")
parse_llm_json = _utils_module.parse_llm_json

_feedback_module = _import_from_main_cores(
    "prism_root_performance_feedback_agent",
    "tracking/performance_feedback.py",
)
format_trigger_feedback = _feedback_module.format_trigger_feedback
get_trigger_feedback = _feedback_module.get_trigger_feedback

try:
    # First try direct import from prism-us directory
    from cores.agents.trading_agents import create_us_trading_scenario_agent, create_us_sell_decision_agent
    from tracking.db_schema import (
        create_us_tables,
        create_us_indexes,
        add_sector_column_if_missing,
        add_market_column_to_shared_tables,
        migrate_us_performance_tracker_columns,
        migrate_us_watchlist_history_columns,
        is_us_ticker_in_holdings,
        get_us_holdings_count,
        get_us_existing_position_for_ticker,
        evaluate_us_pyramid_add_gate,
        compute_us_fractional_sell_quantity,
        decide_us_sell_plan,
    )
    from tracking.journal import USJournalManager
    from tracking.compression import USCompressionManager
except ImportError as e:
    logger.warning(f"Direct import failed: {e}, trying fallback...")
    # Fallback: try adding parent directory
    _prism_us_fallback = Path(__file__).parent
    if str(_prism_us_fallback) not in sys.path:
        sys.path.insert(0, str(_prism_us_fallback))
    from cores.agents.trading_agents import create_us_trading_scenario_agent, create_us_sell_decision_agent
    from tracking.db_schema import (
        create_us_tables,
        create_us_indexes,
        add_sector_column_if_missing,
        add_market_column_to_shared_tables,
        migrate_us_performance_tracker_columns,
        migrate_us_watchlist_history_columns,
        is_us_ticker_in_holdings,
        get_us_holdings_count,
        get_us_existing_position_for_ticker,
        evaluate_us_pyramid_add_gate,
        compute_us_fractional_sell_quantity,
        decide_us_sell_plan,
    )
    from tracking.journal import USJournalManager
    from tracking.compression import USCompressionManager
# Keep the explicit main-project path, but read broker configuration only when
# an account operation needs it. Isolated agent import must need no credentials.
import importlib.util as _importlib_util
ka = None
_kis_auth_lock = threading.Lock()


def _get_kis_auth():
    global ka
    if ka is None:
        with _kis_auth_lock:
            if ka is None:
                spec = _importlib_util.spec_from_file_location("kis_auth", PROJECT_ROOT / "trading/kis_auth.py")
                if spec is None or spec.loader is None:
                    raise ImportError("Main-project KIS auth loader unavailable")
                module = _importlib_util.module_from_spec(spec)
                spec.loader.exec_module(module)
                ka = module
    return ka

# Create MCPApp instance
# Korean label for the AI target/stop adjustment direction in the channel message.
_DIRECTION_KO = {"upward": "상향", "downward": "하향", "maintained": "유지"}

class _LazyMCPApp:
    """Construct mcp-agent only when legacy mode or fallback actually needs it."""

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


app = _LazyMCPApp(name="us_stock_tracking")


def _env_flag_enabled(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _us_codex_runtime_enabled() -> bool:
    """Whether Codex MCP must run without an outer mcp-agent host."""
    return _env_flag_enabled("PRISM_US_CODEX_FAST_TRADING") or _env_flag_enabled(
        "PRISM_US_CODEX_FAST_SELL"
    )


def _resolve_us_trading_analysis_concurrency(environ=None) -> int:
    """Bound concurrent US buy-scenario analyses without overloading the batch host."""
    environ = os.environ if environ is None else environ
    raw = environ.get(
        "US_TRADING_ANALYSIS_CONCURRENCY",
        environ.get("TRADING_ANALYSIS_CONCURRENCY", "2"),
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 2
    return min(value, 4) if value > 0 else 2


US_TRADING_ANALYSIS_CONCURRENCY = _resolve_us_trading_analysis_concurrency()


# =============================================================================
# US-Specific Helper Functions
# =============================================================================

def extract_ticker_info(report_path: str) -> Tuple[str, str]:
    """
    Extract ticker and company name from report file path.

    Args:
        report_path: Report file path (e.g., "AAPL_Apple Inc_20260118.pdf")

    Returns:
        Tuple[str, str]: Ticker, company name
    """
    try:
        file_name = Path(report_path).stem
        # Pattern: TICKER_CompanyName_date
        pattern = r'^([A-Z]+)_([^_]+)'
        match = re.match(pattern, file_name)

        if match:
            ticker = match.group(1)
            company_name = match.group(2)
            return ticker, company_name
        else:
            # Fallback
            parts = file_name.split('_')
            if len(parts) >= 2:
                return parts[0], parts[1]

        logger.error(f"Cannot extract ticker info from filename: {file_name}")
        return "", ""
    except Exception as e:
        logger.error(f"Error extracting ticker info: {str(e)}")
        return "", ""


async def get_current_stock_price(cursor, ticker: str, account_key: str | None = None) -> float:
    """
    Get current US stock price from KIS (last trade, else previous close).

    Args:
        cursor: SQLite cursor
        ticker: Stock ticker symbol (e.g., "AAPL")

    Returns:
        float: Current stock price in USD
    """
    import asyncio
    from prism_core.us_market_data import current_quote

    # The quote can intermittently fail/throttle. Retry a few times before falling
    # back, so a momentary blip does not silently drop a fresh buy candidate whose
    # price is not yet in the DB (last-price fallback returns 0 → report skipped).
    # Mirrors the KR tracking/helpers.py retry logic.
    MAX_RETRIES = 3
    for attempt in range(MAX_RETRIES):
        try:
            current_price = await asyncio.to_thread(current_quote, ticker, allow_previous_close=True) or 0

            if current_price > 0:
                logger.info(f"{ticker} current price: ${current_price:.2f}")
                return float(current_price)
            # KIS reports transient backend errors (e.g. OPSQ0008) as an empty quote, not an
            # exception: retry those too (2026-11-19, PANW/SLS buy reviews skipped on one blip).
            logger.warning(f"Cannot get price for {ticker} (attempt {attempt + 1}/{MAX_RETRIES})")
        except Exception as e:
            logger.error(f"Error querying current price for {ticker} "
                         f"(attempt {attempt + 1}/{MAX_RETRIES}): {str(e)}")
        if attempt < MAX_RETRIES - 1:
            wait = 2 * (attempt + 1)  # 2s, 4s
            logger.warning(f"{ticker} price query retry in {wait}s")
            await asyncio.sleep(wait)
    return _get_last_price_from_db(cursor, ticker, account_key=account_key)


def _get_last_price_from_db(cursor, ticker: str, account_key: str | None = None) -> float:
    """Get last saved price from DB as fallback."""
    try:
        if account_key:
            cursor.execute(
                "SELECT current_price FROM us_stock_holdings WHERE ticker = ? AND account_key = ?",
                (ticker, account_key)
            )
        else:
            cursor.execute(
                "SELECT current_price FROM us_stock_holdings WHERE ticker = ?",
                (ticker,)
            )
        row = cursor.fetchone()
        if row and row[0]:
            last_price = float(row[0])
            logger.warning(f"{ticker} price query failed, using last price: ${last_price:.2f}")
            return last_price
    except Exception:
        pass
    return 0.0


async def get_trading_value_rank_change(ticker: str) -> Tuple[float, str]:
    """
    Calculate trading value ranking change for a US stock.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Tuple[float, str]: Ranking change percentage, analysis result message
    """
    try:
        import yfinance as yf

        stock = yf.Ticker(ticker)
        hist = stock.history(period="5d")

        if hist.empty or len(hist) < 2:
            return 0, "Insufficient historical data"

        # Get recent 2 days
        recent_volume = hist['Volume'].iloc[-1]
        previous_volume = hist['Volume'].iloc[-2]
        recent_price = hist['Close'].iloc[-1]
        previous_price = hist['Close'].iloc[-2]

        # Calculate trading value
        recent_value = recent_volume * recent_price
        previous_value = previous_volume * previous_price

        if previous_value > 0:
            value_change_percentage = ((recent_value - previous_value) / previous_value) * 100
        else:
            value_change_percentage = 0

        # Get average volume for context
        avg_volume = hist['Volume'].mean()
        volume_ratio = recent_volume / avg_volume if avg_volume > 0 else 1

        result_msg = (
            f"Trading value: ${recent_value/1e6:.1f}M "
            f"(prev: ${previous_value/1e6:.1f}M, "
            f"change: {'▲' if value_change_percentage > 0 else '▼' if value_change_percentage < 0 else '='}"
            f"{abs(value_change_percentage):.1f}%), "
            f"Volume ratio: {volume_ratio:.2f}x"
        )

        logger.info(f"{ticker} {result_msg}")
        return value_change_percentage, result_msg

    except Exception as e:
        logger.error(f"Error analyzing trading value for {ticker}: {str(e)}")
        return 0, "Trading value analysis failed"


# Apply ratio guard only when portfolio is large enough that the ratio is meaningful.
# With <4 holdings, a single same-sector position naturally produces 25-100% — blocking
# every additional buy in that sector even though absolute count is well under the cap.
MIN_HOLDINGS_FOR_RATIO_CHECK = 4


def _safe_number(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _scenario_slot_limit(scenario: Dict[str, Any], *, hard_max: int) -> int:
    """Resolve the report's portfolio cap without allowing it to exceed hard max."""
    hard_limit = max(1, int(hard_max))
    raw = (scenario or {}).get("max_portfolio_size")
    try:
        requested = int(float(raw))
    except (TypeError, ValueError):
        return hard_limit
    if requested <= 0:
        return hard_limit
    return min(requested, hard_limit)


def _effective_buy_score(
    scenario: Dict[str, Any], *, journal_adjustment: float = 0.0
) -> Dict[str, float]:
    """Recompute the score contract used by both the prompt and final gate.

    effective_score = buy_score + macro_adjustment, as the BUY instruction defines it and as KR
    computes it (stock_tracking_enhanced_agent._kr_effective_score). The journal adjustment is
    reference-only: returned for observability, never added.
    """
    buy_score = _safe_number((scenario or {}).get("buy_score"))
    macro_adjustment = _safe_number((scenario or {}).get("macro_adjustment"))
    journal_value = _safe_number(journal_adjustment)
    return {
        "buy_score": buy_score,
        "macro_adjustment": macro_adjustment,
        "journal_adjustment": journal_value,
        "effective_score": buy_score + macro_adjustment,
    }


def _pyramid_rows_enabled():
    """PYRAMID_ROWS_MICRO_SPLIT_ENABLED (prism_core.micro_split_live); off when unreadable."""
    try:
        from prism_core.micro_split_live import pyramid_rows_enabled
        return pyramid_rows_enabled()
    except Exception:  # noqa: BLE001 - fail closed: micro-split rows stay out of #288
        return False


def check_sector_diversity(cursor, sector: str, max_same_sector: int, concentration_ratio: float, account_key: str | None = None) -> bool:
    """
    Check for over-concentration in same sector.

    The absolute cap (`max_same_sector`) is always enforced. The ratio cap
    (`concentration_ratio`) is only applied once the portfolio holds at least
    `MIN_HOLDINGS_FOR_RATIO_CHECK` positions, so that small portfolios are not
    blocked by trivially high ratios (e.g. 1/2 = 50%).

    Args:
        cursor: SQLite cursor
        sector: GICS sector name
        max_same_sector: Maximum holdings in same sector
        concentration_ratio: Sector concentration limit ratio

    Returns:
        bool: True if can add more, False if over-concentrated
    """
    try:
        if not sector or sector.lower() == "unknown":
            return True

        # Pyramid rows on: a ticker counts once (its extra rows are not extra names).
        names = _pyramid_rows_enabled()
        if account_key:
            cursor.execute(("SELECT ticker, scenario FROM us_stock_holdings WHERE account_key = ?" if names
                            else "SELECT scenario FROM us_stock_holdings WHERE account_key = ?"), (account_key,))
        else:
            cursor.execute("SELECT ticker, scenario FROM us_stock_holdings" if names else "SELECT scenario FROM us_stock_holdings")
        holdings_scenarios = cursor.fetchall()

        sectors = []
        seen = set()
        for row in holdings_scenarios:
            if names:
                if row[0] in seen:
                    continue
                seen.add(row[0])
            if row[-1]:
                try:
                    scenario_data = json.loads(row[-1])
                    if 'sector' in scenario_data:
                        sectors.append(scenario_data['sector'])
                except Exception:
                    pass

        same_sector_count = sum(1 for s in sectors if s and s.lower() == sector.lower())

        if same_sector_count >= max_same_sector:
            logger.warning(
                f"Sector '{sector}' absolute cap reached: "
                f"holding {same_sector_count} stocks (max {max_same_sector})"
            )
            return False

        if len(sectors) >= MIN_HOLDINGS_FOR_RATIO_CHECK and \
           same_sector_count / len(sectors) >= concentration_ratio:
            logger.warning(
                f"Sector '{sector}' ratio cap reached: "
                f"{same_sector_count}/{len(sectors)} = "
                f"{same_sector_count/len(sectors)*100:.0f}% "
                f"(limit {concentration_ratio*100:.0f}%)"
            )
            return False

        return True

    except Exception as e:
        logger.error(f"Error checking sector diversity: {str(e)}")
        return True


def parse_price_value(value: Any) -> float:
    """Parse price value and convert to number."""
    try:
        if isinstance(value, (int, float)):
            return float(value)

        if isinstance(value, str):
            value = value.replace(',', '').replace('$', '')

            range_patterns = [
                r'(\d+(?:\.\d+)?)\s*[-~]\s*(\d+(?:\.\d+)?)',
            ]

            for pattern in range_patterns:
                match = re.search(pattern, value)
                if match:
                    low = float(match.group(1))
                    high = float(match.group(2))
                    return (low + high) / 2

            number_match = re.search(r'(\d+(?:\.\d+)?)', value)
            if number_match:
                return float(number_match.group(1))

        return 0
    except Exception as e:
        logger.warning(f"Failed to parse price value: {value} - {str(e)}")
        return 0


def default_scenario() -> Dict[str, Any]:
    """Return default trading scenario for US stocks.

    NOTE: This is a *failure* sentinel, not a real trading decision. The
    `analysis_failed` flag lets downstream code distinguish a genuine
    "no_entry" judgment from an analysis/LLM failure, so we never broadcast a
    misleading "매수 보류" message for a stock we couldn't actually analyze.
    """
    return {
        "portfolio_analysis": "Analysis failed",
        "buy_score": 0,
        "decision": "no_entry",
        "target_price": 0,
        "stop_loss": 0,
        "investment_period": "short",
        "rationale": "Analysis failed",
        "sector": "Unknown",
        "considerations": "Analysis failed",
        "analysis_failed": True
    }


def _capture_entry_quality_context(
    *,
    cursor: Any,
    scenario: Dict[str, Any],
    current_price: float,
    trigger_type: str,
) -> Dict[str, Any] | None:
    """Build additive US capture context without touching the decision path."""
    if not entry_quality_capture_enabled():
        return None
    try:
        return build_entry_quality_context(
            scenario=scenario,
            current_price=current_price,
            cursor=cursor,
            trigger_type=trigger_type,
        )
    except Exception as error:  # noqa: BLE001 - capture must remain fail-open
        logger.warning(
            "[ENTRY_QUALITY_CAPTURE][US] context skipped: %s",
            type(error).__name__,
        )
        return None


# =============================================================================
# US Stock Tracking Agent
# =============================================================================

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


class USStockTrackingAgent:
    """US Stock Tracking and Trading Agent"""

    # Constants
    MAX_SLOTS = 10  # Maximum number of stocks to hold
    MAX_SAME_SECTOR = 3  # Maximum holdings in same sector
    SECTOR_CONCENTRATION_RATIO = 0.3  # Sector concentration limit ratio

    # Investment period constants
    PERIOD_SHORT = "short"  # Within 1 month
    PERIOD_MEDIUM = "medium"  # 1-3 months
    PERIOD_LONG = "long"  # 3+ months

    # Buy score thresholds
    SCORE_STRONG_BUY = 8  # Strong buy
    SCORE_CONSIDER = 7  # Consider buying
    SCORE_UNSUITABLE = 6  # Unsuitable for buying

    def __init__(
        self,
        db_path: str = "stock_tracking_db.sqlite",
        telegram_token: str = None,
        enable_journal: bool = None,
        *, virtual_accounts=None, isolated_db_root=None, mcp_settings_factory=None,
    ):
        """
        Initialize US Stock Tracking Agent.

        Args:
            db_path: SQLite database file path
            telegram_token: Telegram bot token
            enable_journal: Enable trading journal feature.
                Priority: parameter > ENABLE_TRADING_JOURNAL env > default(False).
                (KR 에이전트와 동일 토글 — 기존엔 US가 env 무시하고 False 하드코딩이라 일지 미동작)
            virtual_accounts: Explicit SHADOW identities; requires a private marked DB root.
            isolated_db_root: Opt-in private root, never an existing unmarked DB.
            mcp_settings_factory: Lazy explicit openai+mcp mapping; profile capabilities require separate audit.
        """
        self._isolated_runtime = prepare_isolated_runtime(
            db_path, virtual_accounts, isolated_db_root, mcp_settings_factory, "US",
        )
        if self._isolated_runtime is not None and telegram_token is not None:
            raise ValueError("Virtual runtime forbids direct Telegram credentials")
        self._instance_mcp_app = (
            _LazyMCPApp("us_stock_tracking_isolated", mcp_settings_factory)
            if mcp_settings_factory is not None else None
        )
        self.max_slots = self.MAX_SLOTS
        self.message_queue = []
        self._msg_types = []  # msg_type for each message in queue
        self.last_batch_messages: list[tuple[str | None, str]] = []
        self._broadcast_task = None  # Track broadcast translation task
        self.trading_agent = None
        self.sell_decision_agent = None
        self.db_path = self._isolated_runtime.db_path if self._isolated_runtime is not None else db_path
        self.conn = None
        self.cursor = None
        self.language = "en"  # Default to English for US
        # Trading journal feature flag — Priority: parameter > env > default(False).
        # KR 에이전트와 동일하게 ENABLE_TRADING_JOURNAL env 를 존중한다.
        if enable_journal is not None:
            self.enable_journal = enable_journal
        else:
            env_value = os.environ.get("ENABLE_TRADING_JOURNAL", "false").lower()
            self.enable_journal = env_value in ("true", "1", "yes")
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

        # Journal and compression managers (initialized in initialize())
        self.journal_manager = None
        self.compression_manager = None

        # Set Telegram bot token
        self.telegram_token = None if self._isolated_runtime is not None else (telegram_token or os.environ.get("TELEGRAM_BOT_TOKEN"))
        self.telegram_bot = None
        if self.telegram_token:
            self.telegram_bot = Bot(token=self.telegram_token)

    async def initialize(self, language: str = "ko", sector_names: list = None,
                         skip_llm_agent: bool = False):
        """
        Create necessary tables and initialize.

        Args:
            language: Language code for agents (default: "ko")
            sector_names: List of valid sector names for trading agent (optional)
            skip_llm_agent: When True, skip creating the LLM trading-scenario agent.
                The sell path (sell_stock / send_telegram_message) does NOT use
                self.trading_agent, so the LLM-free Hardstop (구 Loop A) hard-stop loop can reuse
                the sell/journal/telegram plumbing without the heavy LLM agent.
                Default False keeps batch behaviour byte-for-byte unchanged.
        """
        logger.info("Starting US tracking agent initialization")

        self.language = language

        # Initialize SQLite connection
        isolated = getattr(self, "_isolated_runtime", None)
        self.conn = isolated.connect() if isolated is not None else sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.cursor = self.conn.cursor()

        # Initialize trading scenario agent for US (skipped for lightweight consumers).
        self.trading_agent = None if skip_llm_agent else \
            create_us_trading_scenario_agent(language=language, sector_names=sector_names)

        # Initialize sell decision agent for US
        self.sell_decision_agent = create_us_sell_decision_agent(language=language)

        # Create US database tables
        await self._create_tables()
        self._initialize_position_ledger()

        # Initialize journal manager
        self.journal_manager = USJournalManager(
            cursor=self.cursor,
            conn=self.conn,
            language=language,
            enable_journal=self.enable_journal
        )

        # Initialize compression manager
        self.compression_manager = USCompressionManager(
            cursor=self.cursor,
            conn=self.conn
        )
        self.account_configs = self._get_trading_accounts()
        if self.account_configs:
            self._set_active_account(self.account_configs[0])
        else:
            logger.warning("No trading accounts configured - skipping trade execution")

        logger.info(f"US tracking agent initialization complete (journal: {self.enable_journal})")
        return True

    async def _create_tables(self):
        """Create necessary US database tables."""
        create_us_tables(self.cursor, self.conn)
        create_us_indexes(self.cursor, self.conn)
        add_sector_column_if_missing(self.cursor, self.conn)
        # Add market column to shared tables for KR/US distinction
        add_market_column_to_shared_tables(self.cursor, self.conn)
        # Migrate performance tracker columns (tracking_status, was_traded, etc.)
        migrate_us_performance_tracker_columns(self.cursor, self.conn)
        # Migrate watchlist history columns for 7/14/30-day performance tracking
        migrate_us_watchlist_history_columns(self.cursor, self.conn)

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
        """Create/backfill the additive US shadow ledger without blocking startup."""
        if not self._position_ledger_enabled():
            logger.warning("[POSITION-SHADOW][US] disabled by kill switch")
            return

        self.conn.commit()
        store = PositionStore(self.cursor)
        try:
            store.ensure_schema()
            self.conn.commit()
        except Exception as error:
            self.conn.rollback()
            logger.critical(
                "[POSITION-SHADOW][US] schema initialization failed (%s)",
                type(error).__name__,
            )
            return

        self.conn.execute("BEGIN")
        self.conn.execute("SAVEPOINT position_shadow_init")
        try:
            result = store.backfill_legacy_positions("US")
        except Exception as error:
            self.conn.execute("ROLLBACK TO position_shadow_init")
            self.conn.execute("RELEASE position_shadow_init")
            logger.critical(
                "[POSITION-SHADOW][US] initialization failed (%s)",
                type(error).__name__,
            )
            try:
                store.record_mirror_error(
                    market="US",
                    legacy_holding_id=None,
                    account_id=None,
                    operation="initialize",
                    error=error,
                )
            except Exception as audit_error:
                logger.critical(
                    "[POSITION-SHADOW][US] initialization audit failed (%s)",
                    type(audit_error).__name__,
                )
            self.conn.commit()
            return
        self.conn.execute("RELEASE position_shadow_init")
        self.conn.commit()
        logger.info(
            "[POSITION-SHADOW][US] initialized inserted=%s existing=%s skipped=%s",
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
            market="US",
            legacy_holding_id=legacy_holding_id,
            account_id=account_key,
            operation="open",
            write=lambda store: store.open_legacy_position(
                market="US",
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
            market="US",
            legacy_holding_id=legacy_holding_id,
            account_id=account_key,
            operation="close",
            write=lambda store: store.close_legacy_position(
                market="US",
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
                market="US",
                legacy_holding_id=legacy_holding_id,
                account_id=account_key,
                operation="link_entry_intent",
                write=lambda store: store.link_entry_intent(
                    market="US",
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
                "[POSITION-LINK][US] entry linkage failed for legacy_id=%s (%s)",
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
                market="US",
                legacy_holding_id=legacy_holding_id,
                account_id=account_key,
                operation="link_exit_intent",
                write=lambda store: store.link_exit_intent(
                    market="US",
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
                "[POSITION-LINK][US] exit linkage failed for legacy_id=%s (%s)",
                legacy_holding_id,
                type(error).__name__,
            )
            return False

    def _get_trading_accounts(self) -> List[Dict[str, Any]]:
        isolated = getattr(self, "_isolated_runtime", None)
        if isolated is not None:
            return isolated.accounts()
        ka = _get_kis_auth()

        default_mode = str(ka.getEnv().get("default_mode", "demo")).strip().lower()
        svr = "vps" if default_mode == "demo" else "prod"
        return ka.get_configured_accounts(svr=svr, market="us")

    def _set_active_account(self, account: Dict[str, Any]) -> None:
        self.active_account = account

    def _require_active_account(self) -> Dict[str, Any]:
        if not self.active_account:
            raise RuntimeError("No active US trading account is set")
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

        ka = _get_kis_auth()

        parts = account_key.split(":")
        if len(parts) == 3:
            scope, account_number, product = parts
            return f"{account_name} ({scope}:{ka.mask_account_number(account_number)}:{product})"

        return f"{account_name} ({ka.mask_account_number(account_key)})"

    def _normalize_decision(self, decision: str) -> str:
        """Normalize decision string for comparison.

        Delegates to prism_core.parsing.normalize_decision_us (issue #412 Phase 1).
        Lazy import keeps module load independent of sys.path setup order.
        Behavior unchanged: maps variants to {'entry', 'no_entry'}.
        """
        from prism_core.parsing import normalize_decision_us
        return normalize_decision_us(decision)

    async def _extract_ticker_info(self, report_path: str) -> Tuple[str, str]:
        """Extract ticker and company name from report path."""
        return extract_ticker_info(report_path)

    async def _get_current_stock_price(self, ticker: str) -> float:
        """Get current stock price."""
        account_key, _ = self._account_scope()
        return await get_current_stock_price(self.cursor, ticker, account_key=account_key)

    async def _get_trading_value_rank_change(self, ticker: str) -> Tuple[float, str]:
        """Calculate trading value ranking change."""
        return await get_trading_value_rank_change(ticker)

    async def _is_ticker_in_holdings(self, ticker: str) -> bool:
        """Check if stock is already in holdings."""
        account_key, _ = self._account_scope()
        return is_us_ticker_in_holdings(self.cursor, ticker, account_key=account_key)

    async def _get_current_slots_count(self) -> int:
        """Get current number of holdings."""
        account_key, _ = self._account_scope()
        return get_us_holdings_count(self.cursor, account_key=account_key)

    def _holding_scenarios(self) -> list:
        """Stored scenarios of the current account's holdings (for slot-weighted usage)."""
        self.cursor.execute("SELECT scenario FROM us_stock_holdings WHERE account_key = ?",
                            (self._account_scope()[0],))
        return [row[0] for row in self.cursor.fetchall()]

    def _rows_full(self, current_slots: int, scenario) -> bool:
        """Hard new-entry cap: MAX_SLOTS rows, or in a bull regime with BULL_MONEY_SLOT_MARKETS on,
        invested weight + one slot <= MAX_SLOTS under 16 rows (prism_core.micro_split_live.rows_full)."""
        from prism_core.micro_split_live import rows_full
        return rows_full(current_slots, self.max_slots, market="US",
                         regime=(scenario or {}).get("_deterministic_market_regime"),
                         scenarios=self._holding_scenarios)

    def _row_cap_now(self) -> int:
        """Row limit to show in the BUY prompt and portfolio message (16 in money mode, else MAX_SLOTS)."""
        from prism_core.micro_split_live import row_cap
        try:
            regime = self._stamp_scenario_market_regime({}).get("_deterministic_market_regime")
        except Exception:  # noqa: BLE001 - display only
            regime = None
        return row_cap("US", regime, self.max_slots)

    def _capacity_now(self) -> Dict[str, Any]:
        """Money slots and holding-count limits for the portfolio message (display only, same regime source
        as _row_cap_now)."""
        from prism_core.micro_split_live import capacity
        try:
            regime = self._stamp_scenario_market_regime({}).get("_deterministic_market_regime")
        except Exception:  # noqa: BLE001 - display only
            regime = None
        return capacity("US", regime, self.max_slots)

    def _weighted_slots_if_capped(self, current_slots: int, slot_limit: int) -> float:
        """Slot-weighted usage, read only when the row count already reaches the AI cap.

        Each row weighs at most 1 slot (prism_core.slot_weight), so weighted usage never exceeds the
        row count and a count below the cap needs no read. A failed read keeps the row count (the
        previous, stricter comparison)."""
        if current_slots < slot_limit:
            return float(current_slots)
        try:
            from prism_core.micro_split_live import used_slots
            return float(used_slots(self._holding_scenarios()))
        except Exception as error:  # noqa: BLE001 - fall back to the row count
            logger.warning("[PORTFOLIO_CAP] weighted usage read failed (%s); using row count",
                           type(error).__name__)
            return float(current_slots)

    def _get_db_lock(self) -> asyncio.Lock:
        """Serialize the shared sqlite cursor around bounded parallel pre-pass reads."""
        lock = getattr(self, "_db_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._db_lock = lock
        return lock

    def _get_legacy_fallback_lock(self) -> asyncio.Lock:
        """Never start multiple legacy MCPApp fallbacks in the same process."""
        lock = getattr(self, "_legacy_fallback_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._legacy_fallback_lock = lock
        return lock

    async def _buy_risk_facts_block(self, ticker: str, sector, trend_facts: str, holdings: list) -> str:
        """BUY risk facts (prism_core.buy_risk_facts): the prompt block while PRISM_BUY_RISK_FACTS is on,
        the decision-ledger copy while decision-input capture is on, '' otherwise. Fail-open, read-only."""
        from observability.decision_inputs import enabled as decision_inputs_enabled
        from prism_core import buy_risk_facts
        if not (buy_risk_facts.enabled() or decision_inputs_enabled()):
            return ""
        try:
            # The regime the final gate reads: the scenario stamp (trigger-batch regime, then the live one).
            regime = self._stamp_scenario_market_regime({}).get("_deterministic_market_regime")
            allowed = await self._check_sector_diversity(sector) if sector else None
            return buy_risk_facts.collect(
                self, ticker, market="US", language=getattr(self, "language", "ko"), regime=regime,
                trend_facts=trend_facts, sector=sector, holding_scenarios=[h.get("scenario") for h in holdings],
                sector_allowed=allowed, same_sector=lambda held, new: held.lower() == new.lower(),
                ratio_min_holdings=MIN_HOLDINGS_FOR_RATIO_CHECK)
        except Exception as error:  # noqa: BLE001 - optional input must never fail a BUY decision
            logger.warning("[BUY_RISK_FACTS][US] %s unavailable: %s", ticker, type(error).__name__)
            return ""

    async def _check_sector_diversity(self, sector: str, is_pyramiding_add: bool = False) -> bool:
        """Check for over-concentration in same sector.

        Pyramiding adds (#288) target a ticker already held, so the name is
        already counted toward the sector. Adding to it does not introduce a
        new name into the sector, so the count-based concentration limit should
        not block it — only brand-new positions are subject to the limit.
        """
        if is_pyramiding_add:
            return True
        account_key, _ = self._account_scope()
        return check_sector_diversity(
            self.cursor, sector,
            self.MAX_SAME_SECTOR, self.SECTOR_CONCENTRATION_RATIO, account_key=account_key
        )

    def _get_trend_facts(self, ticker: str) -> str:
        """Compute deterministic individual-stock trend facts for the buy prompt's trend gate.

        Fail-open: on ANY error returns "" and logs a warning; never raises into the buy path.
        Reuses the US yfinance data client (cores.us_data_client). RS proxy uses S&P 500 (^GSPC),
        the module's benchmark index.
        """
        try:
            from cores.us_data_client import get_us_data_client

            client = get_us_data_client()

            # 2 years of daily bars. It was 6mo (~124 sessions), which cannot
            # produce a 200-day average at all — so the facts block had no MA200
            # line and the agent filled the silence itself. On 2026-08-04 a PLTR
            # skip cited "200일선 저항" while the close sat 6.6% *above* its
            # 200-day. O'Neil's own criterion is price above the 200-day, so this
            # was not a minor detail. (fail-open if short.)
            df = client.get_ohlcv(ticker, period="2y")
            if df is None or len(df) < 25 or 'close' not in df.columns:
                logger.warning(f"[TrendFacts] {ticker} insufficient OHLCV rows; skipping")
                return ""

            close_s = df['close'].astype(float)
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
            ma_mid_label = "MA50" if ma50 is not None else "MA60"

            def _pct(a, b):
                if a is None or b is None or b == 0:
                    return None
                return (a - b) / b * 100.0

            # RS proxy: 60거래일 종목 수익률 - S&P 500(^GSPC) 60거래일 수익률
            rs = None
            stock_ret = None
            idx_ret = None
            n = min(60, len(close_s) - 1)
            if n > 0:
                base = float(close_s.iloc[-1 - n])
                if base:
                    stock_ret = (close / base - 1.0) * 100.0
                try:
                    idf = client.get_index_data("^GSPC", period="6mo")
                    if idf is not None and 'close' in idf.columns and len(idf) > 1:
                        iclose = idf['close'].astype(float)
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
            cache_snapshot(self, ticker, df, locals().get("idf"), market="US", source="existing_adjusted_us_trend_frames")
            from observability.decision_inputs import capture_frame
            capture_frame(self, ticker, df, market="US", index_frame=locals().get("idf"))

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
                high_col = next((c for c in ("high", "High") if c in df.columns), None)
                low_col = next((c for c in ("low", "Low") if c in df.columns), None)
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
                "unmentioned" rather than "unknown". Recent IPOs will always land
                here, so the absence has to say so out loud.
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
                f"- 현재가(판단 시점 · 장중이면 오늘 미완성 봉): {close:,.2f}",
                f"- vs MA20: {_above(close, ma20)} ({_fmt(_pct(close, ma20), '%')}), MA20 기울기: {_dir(ma20_up)}",
                f"- vs MA50: {_above(close, ma50)} ({_fmt(_pct(close, ma50), '%')}), MA50 기울기: {_dir(ma50_up)}",
                f"- vs MA60: {_above(close, ma60)} ({_fmt(_pct(close, ma60), '%')}), MA60 기울기: {_dir(ma60_up)}",
                _ma200_line(),
                f"- RS(60일, 종목-S&P500): {_fmt(rs, '%p')} (종목 {_fmt(stock_ret, '%')} / 지수 {_fmt(idx_ret, '%')})",
                f"- Volatility: ATR20={_fmt(atr20_pct, '%')} / ADR20={_fmt(adr20_pct, '%')} (stop-width shadow check)",
                f"- T1_hit(현재가<{ma_mid_label}, 오닐 10주선 이탈): {t1_hit} / "
                f"T2_hit(MA20 하락 and 현재가 MA20 대비 -5%↓): {t2_hit}",
            ]
            # Momentum signal 1 volume facts. Today's bar is always open during
            # US batches; a partial bar that already reaches 200% proves it.
            try:
                import pandas as pd
                from datetime import time as dt_time
                from zoneinfo import ZoneInfo
                from prism_core.volume_surge_facts import (
                    compute_volume_surge_facts, render_prev_day_volume_fact, render_volume_surge_facts,
                )
                _ny = "America/New_York"
                _dates = [
                    (pd.Timestamp(ts).tz_convert(_ny) if pd.Timestamp(ts).tzinfo else pd.Timestamp(ts)).date()
                    for ts in df.index
                ]
                _vf = compute_volume_surge_facts(
                    _dates, list(df['volume']),
                    now_local=datetime.now(ZoneInfo(_ny)).replace(tzinfo=None),
                    session_close=dt_time(16, 0),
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
                import pandas as pd
                from datetime import time as dt_time
                from zoneinfo import ZoneInfo
                from prism_core.breakout_facts import compute_high52_facts, render_high52_facts
                _ny = "America/New_York"
                _hf = compute_high52_facts(
                    [(pd.Timestamp(ts).tz_convert(_ny) if pd.Timestamp(ts).tzinfo else pd.Timestamp(ts)).date()
                     for ts in df.index],
                    list(df['high']), price=close,
                    now_local=datetime.now(ZoneInfo(_ny)).replace(tzinfo=None),
                    session_close=dt_time(16, 0),
                )
                lines.append(render_high52_facts(_hf, decimals=2))
            except Exception as _hfe:
                logger.warning(f"[BreakoutFacts] {ticker} failed, fail-open: {_hfe}")
                lines.append("- 52주 확정 최고가: 계산 불가 → 2a (a)·(c) 미확정")
            # The BUY risk facts repeat these verdicts instead of recomputing them (never raises).
            from prism_core.buy_risk_facts import remember_trend_inputs
            remember_trend_inputs(self, ticker, price=close, volume=locals().get("_vf"),
                                  high52=locals().get("_hf"), dates=df.index)
            # Market Pulse (O'Neil M) 상태 + 분산일 카운트를 프롬프트 정보로 주입.
            # prism-us/cores 섀도잉을 피해 root cores/ 파일경로로 로드; 프로세스당 1회 캐시; fail-open.
            try:
                _rp = _import_from_main_cores(
                    "prism_root_regime_policy", "cores/regime_policy.py"
                )
                _mp_detail = _rp.get_market_pulse_detail("us")
                if _mp_detail:
                    _dd = _mp_detail.distribution_days
                    lines.append(
                        f"- Market Pulse: {_mp_detail.state} "
                        f"| 분산일(distribution days, 최근 {_mp_detail.window}세션): {_dd} "
                        "(오닐 M 상태; CORRECTION=신중, 반등대박도 이 구간에서 나옴)"
                    )
            except Exception as _mpe:
                logger.warning(f"[TrendFacts] market pulse inject failed, fail-open: {_mpe}")
            # Context only: reuse the already-fetched stock bars, never add a
            # holder/price fetch or alter T1/T2, score, stops or orders.
            try:
                from prism_core.flow_evidence import compute_us_flow_evidence, render_flow_evidence
                import pandas as pd
                lines.append(render_flow_evidence(compute_us_flow_evidence(
                    df, asof_utc=pd.Timestamp.now(tz="UTC"))))
            except Exception as flow_error:
                logger.warning(f"[TrendFacts] flow context unavailable: {flow_error}")
                lines.append("Flow evidence: MISSING (unknown; not institutional buying/selling)")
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
    ) -> Dict[str, Any]:
        """
        Extract trading scenario from report.

        Args:
            report_content: Analysis report content
            rank_change_msg: Trading value ranking change info
            ticker: Stock ticker symbol
            sector: Stock sector
            trigger_type: Trigger type
            trigger_mode: Trigger mode

        Returns:
            Dict: Trading scenario information
        """
        if db_lock is None:
            db_lock = self._get_db_lock()
        _lock_held = False
        try:
            await db_lock.acquire()
            _lock_held = True

            # Get current holdings info
            current_slots = await self._get_current_slots_count()

            # Collect current portfolio information
            self.cursor.execute("""
                SELECT ticker, company_name, buy_price, current_price, scenario
                FROM us_stock_holdings
                WHERE account_key = ?
            """, (self._account_scope()[0],))
            holdings = [dict(row) for row in self.cursor.fetchall()]

            # Analyze sector distribution
            sector_distribution = {}
            investment_periods = {"short": 0, "medium": 0, "long": 0}

            for holding in holdings:
                scenario_str = holding.get('scenario', '{}')
                try:
                    if isinstance(scenario_str, str):
                        scenario_data = json.loads(scenario_str)
                        sector_name = scenario_data.get('sector', 'Unknown')
                        sector_distribution[sector_name] = sector_distribution.get(sector_name, 0) + 1
                        period = scenario_data.get('investment_period', 'medium')
                        investment_periods[period] = investment_periods.get(period, 0) + 1
                except Exception:
                    pass

            # Portfolio info string (2026-10-19: slot-weighted usage is what max_portfolio_size is compared with)
            from prism_core.micro_split_live import usage_line
            _usage = usage_line(current_slots, [h.get("scenario") for h in holdings], self.max_slots,
                                getattr(self, "language", "ko"))
            portfolio_info = f"""
            Current holdings: {current_slots}/{self._row_cap_now()}
            {_usage}
            Sector distribution: {json.dumps(sector_distribution, ensure_ascii=False)}
            Investment period distribution: {json.dumps(investment_periods, ensure_ascii=False)}
            """

            # Get trading journal context for informed decisions
            journal_context = ""
            score_adjustment_info = ""
            adjustment, reasons = 0, []
            if ticker:
                journal_context = self.get_journal_context(
                    ticker=ticker,
                    sector=sector,
                    trigger_type=trigger_type,
                    market_regime=self._journal_regime(),
                )
                if journal_context:
                    logger.info(f"[Journal] US injected context for {ticker} ({len(journal_context)} chars)")
                    logger.debug(f"[Journal] US context preview: {journal_context[:500]}")
                elif self.enable_journal:
                    logger.warning(f"[Journal] US empty context for {ticker} despite journal being enabled")
                else:
                    logger.debug(f"[Journal] US journal disabled, no context for {ticker}")
                # Get score adjustment suggestion
                adjustment, reasons = self.get_score_adjustment(ticker, sector, trigger_type)
                if adjustment != 0 or reasons:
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

            # Individual-stock trend facts for the mandatory Step 1.5 trend gate (fail-open).
            # Never raises into the buy path; returns "" on any error.
            trend_facts = ""
            decision_facts = ""
            risk_facts = ""
            if ticker:
                trend_facts = self._get_trend_facts(ticker)
                if trend_facts:
                    logger.debug(f"[TrendFacts] US injected for {ticker} ({len(trend_facts)} chars)")
                from observability.decision_inputs import prompt_facts
                decision_facts = prompt_facts(self, ticker, market="US", language=getattr(self, "language", "ko"))
                risk_facts = await self._buy_risk_facts_block(ticker, sector, trend_facts, holdings)

            # The prompt now contains an immutable snapshot. Release the shared
            # sqlite cursor before Codex/mcp-agent so independent candidates overlap.
            db_lock.release()
            _lock_held = False

            # F2 for negative-equity issuers ('' for everyone else -> byte-identical prompts).
            from prism_core.negative_equity_f2 import block_for as _neg_equity_f2_block
            neg_equity_block = ""
            if ticker:
                try:
                    neg_equity_block = await asyncio.wait_for(asyncio.to_thread(
                        _neg_equity_f2_block, ticker, getattr(self, "language", "ko")), timeout=30)
                except asyncio.TimeoutError:
                    logger.warning(f"[NEG_EQUITY_F2] {ticker} facts timed out; shared F2 rule applies")
            # F1/F2 for financials without an operating income line (None for everyone else -> byte-identical prompts).
            from prism_core import us_financial_f_gate as _fin_gate
            financial_facts = None
            if ticker:
                try:
                    import yfinance as _yf  # this file is on the direct-import allowlist; the gate module is not
                    financial_facts = await asyncio.wait_for(
                        asyncio.to_thread(_fin_gate.facts_for, ticker, _yf), timeout=30)
                except asyncio.TimeoutError:
                    logger.warning(f"[FINANCIAL_F_GATE] {ticker} facts timed out; shared F1/F2 rules apply")

            # Build trigger info section
            trigger_info_section = ""
            if trigger_type:
                trigger_info_section = f"""
                ### Trigger Info (Apply Trigger-Based Entry Criteria)
                - **Triggered By**: {trigger_type}
                - **Trigger Mode**: {trigger_mode or 'unknown'}
                """

            prompt_message = f"""
            This is an AI analysis report for a US stock. Please generate a trading scenario based on this report.

            ### Current Portfolio Status:
            {portfolio_info}
            {trigger_info_section}
            ### Trading Value Analysis:
            {rank_change_msg}
            {score_adjustment_info}
            {trend_facts}
            {decision_facts}{risk_facts}
            {journal_context}

            ### Report Content:
            {report_content}
            """

            ticker_tag = ticker or "?"
            from prism_core.report_research_context import market_context_for_buy
            prompt_message += market_context_for_buy(getattr(self, "_pipeline_market_context", None))
            # Micro-split LIVE: entry threshold 5 in every regime ('' when off -> byte-identical).
            from prism_core.micro_split_live import buy_prompt_block as _micro_split_buy_block
            prompt_message += _micro_split_buy_block("US", getattr(self, "language", "ko"))
            # Micro-split add scenarios (add_plan); '' unless micro-split LIVE is on for US.
            from prism_core.micro_split_live import add_plan_buy_block
            # 2026-10-19: appendices follow the agent language like KR (stock_tracking_agent.py), not a fixed "en".
            prompt_message += add_plan_buy_block(self, market="US", ticker=ticker,
                                                 language=getattr(self, "language", "ko"))
            prompt_message += neg_equity_block
            prompt_message += _fin_gate.prompt_block(financial_facts, getattr(self, "language", "ko"))
            # Official SEC filings: do not enter a stock under a control tender offer or delisting.
            from prism_core.corporate_filings import official_event_block_async
            prompt_message += await official_event_block_async(
                "US", ticker, language=getattr(self, "language", "ko"), purpose="buy")
            from prism_core.buy_report_depth_evidence import report_depth_evidence_active
            depth_on = report_depth_evidence_active(getattr(self.trading_agent, "instruction", ""))
            logger.info(f"[BUY_REPORT_DEPTH] enabled={str(depth_on).lower()} ticker={ticker_tag}")
            scenario_json = None
            codex_enabled = os.environ.get(
                "PRISM_US_CODEX_FAST_TRADING", "0"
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
                        mcp_profile="us_trading",
                        require_mcp_calls=True,
                    )
                    from prism_core.tool_evidence_log import record as record_tool_evidence
                    record_tool_evidence(market="US", ticker=ticker, decision="buy",
                                         result=codex_result, model=settings.model)
                    scenario_json = parse_llm_json(
                        codex_result.text,
                        context="US Codex Fast trading scenario",
                    )
                    logger.info(
                        "[CODEX_FAST] US scenario ticker=%s latency_s=%.2f "
                        "parse_ok=%s mcp_calls=%s requested_model=%s "
                        "requested_effort=%s fast=true timeout_s=%s",
                        ticker_tag,
                        codex_result.latency_s,
                        scenario_json is not None,
                        len(codex_result.mcp_calls),
                        settings.model,
                        settings.reasoning_effort or "model_default",
                        settings.timeout,
                    )
                    if scenario_json is None:
                        logger.warning(
                            "[%s] Codex Fast parse failed; falling back to mcp-agent",
                            ticker_tag,
                        )
                        from observability.fallbacks import note_codex_fallback
                        await note_codex_fallback("US", "buy", ticker, "parse_failed",
                                                  timeout_s=settings.timeout)
                    if scenario_json is not None:
                        schedule_buy_model_shadow(
                            market="US", ticker=ticker or "?",
                            system_prompt=instruction, user_prompt=prompt_message,
                            mcp_profile="us_trading", live_model=settings.model,
                            live_effort=settings.reasoning_effort,
                            live_result=codex_result, live_scenario=scenario_json,
                            generate=generate_codex_fast_async,
                            parse=lambda text: parse_llm_json(
                                text, context="US buy model shadow"),
                            service_tier=codex_service_tier,
                        )
                except Exception as codex_err:  # noqa: BLE001 — mandatory fallback
                    logger.warning(
                        "[%s] Codex Fast unavailable (%s); falling back to mcp-agent",
                        ticker_tag,
                        type(codex_err).__name__,
                    )
                    from observability.fallbacks import note_codex_fallback
                    await note_codex_fallback("US", "buy", ticker, codex_err,
                                              timeout_s=settings.timeout if settings else None)
                    scenario_json = None

            # LLM scenario generation with retry+backoff. Transient API/parse
            # failures (rate limits, truncated responses) were silently turning
            # into default_scenario() — i.e. a misleading "Analysis failed" skip.
            # Retry a couple of times before giving up.
            if scenario_json is None:
                async def _legacy_scenario():
                    isolated_app = getattr(self, "_instance_mcp_app", None)
                    if isolated_app is not None:
                        llm = await attach_isolated_llm(self.trading_agent, OpenAIAugmentedLLM, isolated_app.context)
                    else:
                        llm = await self.trading_agent.attach_llm(OpenAIAugmentedLLM)
                    max_attempts = 3
                    legacy_scenario = None
                    for attempt in range(1, max_attempts + 1):
                        try:
                            response = await llm.generate_str(
                                message=prompt_message,
                                request_params=RequestParams(
                                    model="gpt-6.1-sol",
                                    reasoning_effort="high",
                                    maxTokens=30000
                                )
                            )
                            legacy_scenario = parse_llm_json(
                                response, context='US trading scenario'
                            )
                            if legacy_scenario is not None:
                                break
                            logger.warning(
                                f"[{ticker_tag}] US trading scenario parse returned None "
                                f"(attempt {attempt}/{max_attempts})"
                            )
                        except Exception as call_err:
                            log_openai_error(
                                logger, call_err,
                                f"US trading scenario LLM call [{ticker_tag}]",
                            )
                            logger.warning(
                                f"[{ticker_tag}] US trading scenario LLM call failed "
                                f"(attempt {attempt}/{max_attempts}): {call_err}"
                            )
                        if attempt < max_attempts:
                            await asyncio.sleep(2 * attempt)
                    return legacy_scenario

                legacy_app = getattr(self, "_instance_mcp_app", None) or app
                if _us_codex_runtime_enabled() or getattr(self, "_instance_mcp_app", None) is not None:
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
                if financial_facts:
                    scenario_json["_sector_profile"] = _fin_gate.stamp(financial_facts)
                # Persist the experience-based score adjustment alongside the scenario.
                # It rides inside the scenario JSON, stored in us_stock_holdings.scenario and
                # copied to us_trading_history.scenario on sell — giving the weekly influence
                # report a journal-impact signal for free (#280).
                if adjustment != 0 or reasons:
                    scenario_json["score_adjustment"] = {"value": adjustment, "reasons": reasons}
                scenario_json["_journal_influence_context"] = journal_influence_context
                logger.info(f"Scenario parsed: {json.dumps(scenario_json, ensure_ascii=False)[:200]}")
                return scenario_json

            logger.error(
                f"[ANALYSIS_FAILED][{ticker_tag}] US trading scenario unavailable "
                "after Codex primary and legacy fallback attempts"
            )
            return default_scenario()

        except Exception as e:
            log_openai_error(logger, e, "US trading scenario extraction")
            logger.error(f"Error extracting trading scenario: {str(e)}")
            logger.error(traceback.format_exc())
            return default_scenario()
        finally:
            if _lock_held:
                db_lock.release()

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
            context_started_at = time.monotonic()

            ticker, company_name = await self._extract_ticker_info(pdf_report_path)
            if not ticker or not company_name:
                logger.error(f"Failed to extract ticker info: {pdf_report_path}")
                return {"success": False, "error": "Failed to extract ticker info"}
            from prism_core.safe_sleeve import PRODUCTS as SLEEVE_PRODUCTS
            if ticker.upper() in SLEEVE_PRODUCTS["US"]:
                return {"success": False, "error": "Safe-asset sleeve fund, not a stock candidate"}

            db_lock = self._get_db_lock()
            async with db_lock:
                current_price = await self._get_current_stock_price(ticker)
            analysis_quote_at = time.monotonic()
            if current_price <= 0:
                logger.error(f"{ticker} current price query failed")
                return {"success": False, "error": "Current price query failed"}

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
            )

            # Analysis/LLM failure sentinel: do NOT emit a misleading "매수 보류"
            # message or watchlist entry. Log clearly and skip the ticker via the
            # same path as a hard failure (success=False), unifying both failure modes.
            if scenario.get("analysis_failed"):
                logger.error(
                    f"[ANALYSIS_FAILED][{ticker}] {company_name}: trading scenario unavailable "
                    f"after retries — skipping (no trade, no skip message, no watchlist)"
                )
                return {"success": False, "error": "analysis_failed",
                        "ticker": ticker, "company_name": company_name}

            from cores.us_data_client import get_us_data_client
            from prism_core.sector_names import fill_missing_sector
            scenario = await fill_missing_sector(
                scenario, lambda: get_us_data_client().get_company_info(ticker).get("sector"))

            scenario = apply_buy_scenario_contract(
                scenario, market="US", entry_price=current_price
            )
            raw_decision = scenario.get("decision", "no_entry")
            sector = scenario.get("sector", "Unknown")

            return {
                "success": True,
                "ticker": ticker,
                "company_name": company_name,
                "current_price": current_price,
                "context_started_at": context_started_at,
                "analysis_quote_at": analysis_quote_at,
                "scenario": scenario,
                "decision": self._normalize_decision(raw_decision),
                "raw_decision": raw_decision,
                "sector": sector,
                "rank_change_percentage": rank_change_percentage,
                "rank_change_msg": rank_change_msg
            }

        except Exception as e:
            logger.error(f"[ANALYSIS_FAILED] Error analyzing report ({pdf_report_path}): {str(e)}")
            logger.error(traceback.format_exc())
            return {"success": False, "error": str(e)}

    async def _refresh_buy_quote(self, ticker: str) -> float:
        """Fetch independent market data, never a saved/previous-close fallback."""
        def fetch() -> float:
            from prism_core.us_market_data import current_quote
            return self._validated_buy_quote(current_quote(ticker))

        return await asyncio.to_thread(fetch)

    @staticmethod
    def _validated_buy_quote(value: Any) -> float:
        if isinstance(value, bool):
            raise ValueError("Invalid fresh BUY quote")
        try:
            price = float(value)
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid fresh BUY quote") from error
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Invalid fresh BUY quote")
        return price

    async def analyze_report(self, pdf_report_path: str) -> Dict[str, Any]:
        """
        Analyze US stock analysis report and make trading decision.

        Args:
            pdf_report_path: PDF analysis report file path

        Returns:
            Dict: Trading decision result
        """
        analysis_result = await self._analyze_report_core(pdf_report_path)
        if not analysis_result.get("success", False):
            return analysis_result

        ticker = analysis_result.get("ticker")
        company_name = analysis_result.get("company_name")
        if await self._is_ticker_in_holdings(ticker):
            # Post-FTD 파일럿 윈도우: 중복매수(피라미딩) 동결. 매수 전 결정 경로에서 차단해
            # sim/real 이 동일하게 스킵된다. fail-open: 판정 예외 시 기존 로직 유지.
            try:
                _rp_pilot = self._regime_policy_mod()
                _pilot_freeze = _rp_pilot is not None and _rp_pilot.pilot_reexposure_active("us")
            except Exception:
                _pilot_freeze = False
            if _pilot_freeze:
                logger.info(f"[PULSE_PILOT] 중복매수 동결: {ticker} ({company_name}) already in holdings")
                return {
                    "success": True,
                    "decision": "holding",
                    "ticker": ticker,
                    "company_name": company_name,
                    "current_price": analysis_result.get("current_price", 0),
                }
            # Pyramiding (#288): allow an additional independent entry only when the
            # strong-bull add-gate passes. Otherwise keep the legacy hard block.
            scenario = analysis_result.get("scenario", {}) or {}
            current_price = analysis_result.get("current_price", 0)
            account_key = self._account_scope()[0]
            existing = get_us_existing_position_for_ticker(self.cursor, ticker, account_key=account_key)
            allowed, reason = evaluate_us_pyramid_add_gate(
                market_condition=scenario.get("market_condition", ""),
                existing_avg_buy_price=existing.get("avg_buy_price", 0.0),
                current_price=current_price,
                existing_row_count=existing.get("row_count", 0),
                ownership=existing.get("pyramid_ownership"),
            )
            if not allowed:
                logger.info(f"{ticker} ({company_name}) already in holdings — add gate blocked: {reason}")
                return {
                    "success": True,
                    "decision": "holding",
                    "ticker": ticker,
                    "company_name": company_name,
                    "current_price": current_price
                }
            logger.info(f"{ticker} ({company_name}) pyramiding add gate passed: {reason}")
            analysis_result["is_add"] = True
            analysis_result["existing_avg_buy_price"] = existing.get("avg_buy_price", 0.0)
            analysis_result["existing_row_count"] = existing.get("row_count", 0)

        analysis_result["sector_diverse"] = await self._check_sector_diversity(
            analysis_result.get("sector", "Unknown")
        )
        return analysis_result

    async def buy_stock(self, ticker: str, company_name: str, current_price: float,
                        scenario: Dict[str, Any], rank_change_msg: str = "", is_add: bool = False) -> bool:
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

    async def _buy_stock_with_position(self, ticker: str, company_name: str, current_price: float,
                        scenario: Dict[str, Any], rank_change_msg: str = "", is_add: bool = False) -> LegacyPositionWriteResult:
        """
        Process stock purchase.

        Args:
            ticker: Stock ticker symbol
            company_name: Company name
            current_price: Current stock price in USD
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
                logger.warning(f"{ticker} ({company_name}) already in holdings")
                return LegacyPositionWriteResult(False, None)

            # Check available slots
            current_slots = await self._get_current_slots_count()
            if self._rows_full(current_slots, scenario):
                logger.warning(f"Holdings already at maximum ({self.max_slots})")
                return LegacyPositionWriteResult(False, None)
            # 2026-10-19: the AI cap is compared with slot-weighted usage (legacy rows = 1), not row count.
            slot_limit = _scenario_slot_limit(scenario, hard_max=self.max_slots)
            if self._weighted_slots_if_capped(current_slots, slot_limit) >= slot_limit:
                logger.warning(f"Holdings already at scenario maximum ({slot_limit}, slot-weighted)")
                return LegacyPositionWriteResult(False, None)

            # Current time
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            account_key, account_name = self._account_scope()

            # Get trigger info
            trigger_info = getattr(self, 'trigger_info_map', {}).get(ticker, {})
            trigger_type = trigger_info.get('trigger_type', 'AI_Analysis')
            trigger_mode = trigger_info.get('trigger_mode', getattr(self, 'trigger_mode', 'unknown'))

            async with self._get_db_lock():
                self._assert_legacy_pyramid_allowed(ticker, is_add=is_add, account_key=account_key)
                # Add to holdings table
                self.cursor.execute(
                    """
                    INSERT INTO us_stock_holdings
                    (account_key, account_name, ticker, company_name, buy_price, buy_date, current_price, last_updated,
                     scenario, target_price, stop_loss, trigger_type, trigger_mode, sector)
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
                        scenario.get('sector', 'Unknown')
                    )
                )
                legacy_holding_id = self.cursor.lastrowid
                position_id = legacy_position_id("US", legacy_holding_id)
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
            entry_execution_context = {
                "simulator_recorded": True,
                "execution_profile_ref": execution_profile_ref(account_key),
                "entry_price": current_price,
                "legacy_holding_id": legacy_holding_id,
            }
            if entry_quality_capture_enabled():
                entry_execution_context["fill_provenance"] = build_fill_provenance()
            observe_or_emit(self, emit_trading_context,
                "entry.executed",
                market="US",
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
                    "slots_max": slot_limit,
                },
                execution_context=entry_execution_context,
                source="us_batch_entry",
            )

            # Shared KR/US buy message; pyramiding adds (#288) carry the entry number and new average.
            from prism_core.buy_message import render_buy_message
            add_entry = None
            if is_add:
                agg = get_us_existing_position_for_ticker(self.cursor, ticker, account_key=account_key)
                add_entry = (agg.get("row_count", 1), agg.get("avg_buy_price", current_price))
            message = render_buy_message(
                market="US", company_name=company_name, ticker=ticker, current_price=current_price,
                scenario=scenario, rank_change_msg=rank_change_msg,
                trigger_win_rate=self._get_trigger_win_rate(trigger_type),
                parse_price=parse_price_value, add_entry=add_entry)

            self._msg_types.append("analysis")
            self.message_queue.append(message)
            logger.info(f"{ticker} ({company_name}) purchase complete")

            return LegacyPositionWriteResult(True, int(legacy_holding_id))

        except Exception as e:
            logger.error(f"{ticker} Error during purchase: {str(e)}")
            logger.error(traceback.format_exc())
            return LegacyPositionWriteResult(False, None)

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
        """
        Save stocks not purchased to us_watchlist_history table and us_analysis_performance_tracker.

        This enables 7/14/30-day performance tracking for analyzed but not entered stocks.

        Args:
            ticker: Stock ticker symbol (e.g., "AAPL")
            company_name: Company name
            current_price: Current price in USD
            buy_score: Buy score from agent
            min_score: Minimum required score
            decision: Decision (entry/no_entry)
            skip_reason: Reason for not entering
            scenario: Complete scenario information
            sector: GICS sector
            was_traded: Whether the stock was actually traded

        Returns:
            bool: Save success status
        """
        try:
            # Current time
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            # Extract necessary information from scenario
            target_price = scenario.get('target_price', 0)
            stop_loss = scenario.get('stop_loss', 0)
            investment_period = scenario.get('investment_period', 'short')
            portfolio_analysis = scenario.get('portfolio_analysis', '')
            valuation_analysis = scenario.get('valuation_analysis', '')
            sector_outlook = scenario.get('sector_outlook', '')
            market_condition = scenario.get('market_condition', '')
            rationale = scenario.get('rationale', '')

            # Get trigger info from parent's trigger_info_map
            trigger_info = getattr(self, 'trigger_info_map', {}).get(ticker, {})
            trigger_type = trigger_info.get('trigger_type', '')
            trigger_mode = trigger_info.get('trigger_mode', '')
            # This row stores scenario target/stop, never the screening proxy.
            risk_reward_ratio = scenario.get('risk_reward_ratio')

            # Save to us_watchlist_history with trigger info
            self.cursor.execute(
                """
                INSERT INTO us_watchlist_history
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
                    1 if was_traded else 0
                )
            )
            watchlist_id = int(self.cursor.lastrowid)
            decision_id = scenario.get("_decision_id") or f"watchlist:US:{watchlist_id}"

            # Also save to us_analysis_performance_tracker for 7/14/30-day tracking
            # Note: US version doesn't use watchlist_id FK (independent design)
            self.cursor.execute(
                """
                INSERT INTO us_analysis_performance_tracker
                (decision_id, ticker, company_name, analysis_date, analysis_price,
                 predicted_direction, target_price, stop_loss, buy_score,
                 decision, skip_reason, risk_reward_ratio,
                 trigger_type, trigger_mode, sector,
                 tracking_status, was_traded, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    decision_id,
                    ticker,
                    company_name,
                    now,
                    current_price,
                    'UP' if target_price is not None and target_price > current_price else 'DOWN' if target_price is not None and target_price < current_price else 'NEUTRAL',
                    target_price,
                    stop_loss,
                    buy_score,
                    decision,
                    skip_reason,
                    risk_reward_ratio,
                    trigger_type,
                    trigger_mode,
                    sector,
                    1 if was_traded else 0,
                    now
                )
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
                quality = getattr(self, '_screening_quality_contexts', {}).get(ticker)
                if quality is not None:
                    decision_context['screening_quality_context'] = quality
                observe_or_emit(self, emit_trading_context,
                    "candidate.evaluated",
                    market="US",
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
                        cursor=self.cursor,
                        scenario=scenario,
                        current_price=current_price,
                        trigger_type=trigger_type,
                    ),
                    source="us_batch_watchlist",
                    research_context=getattr(self, "_trend_research_snapshots", {}).get(ticker),
                )
                from observability.decision_inputs import emit_decision_inputs
                emit_decision_inputs(self, market="US", ticker=ticker, decision_id=decision_id, scenario=scenario,
                                     current_price=current_price, decision=decision, source="us_batch_watchlist")
            except EffectsFailure:
                raise
            except Exception as context_error:
                logger.warning("[CONTEXT_LEDGER][US] candidate snapshot skipped: %s", context_error)

            # Translate market regime labels to Korean for display
            _regime_labels_ko = {
                "parabolic": "폭주 강세장",
                "strong_bull": "강한 강세장", "moderate_bull": "보통 강세장",
                "sideways": "횡보장", "moderate_bear": "보통 약세장", "strong_bear": "강한 약세장"
            }
            market_condition_display = market_condition
            for eng, ko in _regime_labels_ko.items():
                if market_condition_display.startswith(eng):
                    market_condition_display = market_condition_display.replace(eng, ko, 1)
                    break

            # Generate no-entry message (same format as Korean enhanced version)
            from messaging.korean_trading_message import hold_reason_display
            from prism_core.sector_cap import deferred_decision_line
            # The AI may have chosen entry while a rule (sector cap, gate) deferred it.
            decision_display = deferred_decision_line(str(decision).strip().lower() in ("entry", "enter"), "Skip")
            skip_message = f"⚠️ 매수 보류: {company_name}({ticker})\n" \
                           f"현재가: ${current_price:,.2f}\n" \
                           f"매수 Score: {buy_score}/10\n" \
                           f"결정: {decision_display}\n" \
                           f"시장 상황: {market_condition_display}\n" \
                           f"산업군: {sector}\n" \
                           f"보류 사유: {hold_reason_display(skip_reason, scenario, currency='달러')}\n" \
                           f"분석 의견: {rationale if rationale else '정보 없음'}"

            # Add trigger win rate
            trigger_win_rate = self._get_trigger_win_rate(trigger_type)
            if trigger_win_rate:
                skip_message += f"\n{trigger_win_rate}"

            # Surface journal-grounded reasoning so the feedback loop is transparent (#280).
            # All fields optional — defends against scenarios without journal_reflection.
            _jr = scenario.get('journal_reflection') or {}
            if isinstance(_jr, dict):
                if _jr.get('recent_exit_caution'):
                    skip_message += f"\n⚠️ 최근 매도 주의: {_jr.get('recent_exit_caution')}"
                if _jr.get('applied_lessons'):
                    skip_message += f"\n📒 매매일지 반영: {_jr.get('applied_lessons')}"
            _sadj = scenario.get('score_adjustment') or {}
            if isinstance(_sadj, dict) and _sadj.get('value'):
                _rsn = ', '.join(_sadj.get('reasons', []) or [])
                skip_message += f"\n📊 경험 기반 점수조정: {_sadj.get('value'):+d}점 ({_rsn})"

            self._msg_types.append("analysis")
            self.message_queue.append(skip_message)

            logger.info(
                f"{ticker}({company_name}) Watchlist save complete - "
                f"Score: {buy_score}/{min_score}, Reason: {skip_reason}, Trigger: {trigger_type}"
            )
            return True

        except Exception as e:
            logger.error(f"{ticker} Error saving watchlist: {str(e)}")
            if getattr(self, "_no_order_effects", None) is not None:
                raise EffectsFailure("Isolated watchlist write failed") from None
            logger.error(traceback.format_exc())
            return False

    async def _analyze_sell_decision(self, stock_data: Dict[str, Any]) -> Tuple[bool, str]:
        """AI agent-based sell decision analysis.

        Calls sell_decision_agent (LLM) to comprehensively analyze technical trend,
        market conditions, and portfolio balance. Falls back to rule-based logic on error.

        Args:
            stock_data: Stock information

        Returns:
            Tuple[bool, str]: Whether to sell, sell reason
        """
        ticker = stock_data.get('ticker', '')
        company_name = stock_data.get('company_name', '')
        buy_price = stock_data.get('buy_price', 0)
        buy_date = stock_data.get('buy_date', '')
        current_price = stock_data.get('current_price', 0)
        target_price = stock_data.get('target_price', 0)
        stop_loss = stock_data.get('stop_loss', 0)

        try:
            profit_rate = ((current_price - buy_price) / buy_price) * 100 if buy_price > 0 else 0
            buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S")
            days_passed = (datetime.now() - buy_datetime).days

            scenario_str = stock_data.get('scenario', '{}')
            period = "medium"
            sector = "Unknown"
            trading_scenarios = {}
            highest_price = max(buy_price, current_price)  # Default to max of buy/current
            highest_price_initialized = False
            initial_stop_loss = stop_loss
            initial_target_price = target_price
            try:
                if isinstance(scenario_str, str):
                    scenario_data = json.loads(scenario_str)
                    period = scenario_data.get('investment_period', 'medium')
                    sector = scenario_data.get('sector', 'Unknown')
                    trading_scenarios = scenario_data.get('trading_scenarios', {})
                    initial_stop_loss = scenario_data.get('stop_loss', stop_loss)
                    initial_target_price = scenario_data.get('target_price', target_price)

                    from prism_core.position_peak import ratchet_highest_price
                    highest_price_initialized = 'highest_price' not in scenario_data
                    highest_price, persist_peak = ratchet_highest_price(scenario_data, buy_price, current_price)
                    if highest_price_initialized:
                        logger.info(f"{ticker} highest_price not in scenario, initialized to ${highest_price:,.2f}")

                    # Persist a raised OR newly initialised peak (initialised peaks were never saved before).
                    if persist_peak:
                        # Pyramiding (#288): scope by row id so only THIS row's
                        # scenario is updated. Fall back to ticker when id missing.
                        row_id = stock_data.get('id')
                        from prism_core.micro_split_live import keep_fresh_record
                        keep_fresh_record(self.cursor, "US", row_id, scenario_data)  # keep a worker add
                        updated_scenario_str = json.dumps(scenario_data, ensure_ascii=False)
                        if row_id is not None:
                            self.cursor.execute(
                                "UPDATE us_stock_holdings SET scenario = ? WHERE id = ?",
                                (updated_scenario_str, row_id)
                            )
                        else:
                            self.cursor.execute(
                                "UPDATE us_stock_holdings SET scenario = ? WHERE ticker = ? AND account_key = ?",
                                (updated_scenario_str, ticker, self._account_scope()[0])
                            )
                        self.conn.commit()
                        logger.info(f"{ticker} highest_price updated in scenario: ${highest_price:,.2f}")
            except Exception:
                pass

            # Hard mechanical stop BEFORE AI — the intraday hard stop's own rule (stop x 0.995 or -7%),
            # so a touch inside the 0.5% wick buffer goes to the AI as the prompt says.
            from cores.oneil_fallback import SellInputs, evaluate_tier1_hardstop, intraday_stop
            # Same stop as the intraday loop: a raised stop waits for the close window (SELL_RAISED_STOP_CLOSE_MARKETS).
            hard_stop = intraday_stop(stop_loss, stock_data.get("scenario"), "US")
            if evaluate_tier1_hardstop(SellInputs(buy_price=float(buy_price or 0), current_price=float(current_price or 0),
                                                  stop_loss=hard_stop))[0]:
                logger.info(f"{ticker} Mechanical stop-loss triggered (stop-loss: ${hard_stop:,.2f}) — skipping AI")
                return True, f"Stop-loss condition reached (stop-loss: ${hard_stop:,.2f}, 0.5% wick buffer, or -7% absolute)"

            # Collect current portfolio info from us_stock_holdings
            self.cursor.execute("""
                SELECT ticker, company_name, buy_price, current_price, scenario
                FROM us_stock_holdings
                WHERE account_key = ?
            """, (self._account_scope()[0],))
            holdings = [dict(row) for row in self.cursor.fetchall()]

            sector_distribution = {}
            investment_periods = {"short": 0, "medium": 0, "long": 0}
            for h in holdings:
                try:
                    h_scenario = json.loads(h.get('scenario', '{}')) if isinstance(h.get('scenario'), str) else {}
                    h_sector = h_scenario.get('sector', 'Other')
                    sector_distribution[h_sector] = sector_distribution.get(h_sector, 0) + 1
                    h_period = h_scenario.get('investment_period', 'medium')
                    investment_periods[h_period] = investment_periods.get(h_period, 0) + 1
                except Exception:
                    sector_distribution['Other'] = sector_distribution.get('Other', 0) + 1

            portfolio_info = (
                f"Current Holdings: {len(holdings)}/{self._row_cap_now()}\n"
                f"Sector Distribution: {json.dumps(sector_distribution)}\n"
                f"Investment Period Distribution: {json.dumps(investment_periods)}"
            )

            logger.info(f"[_analyze_sell_decision] {ticker}({company_name}) portfolio_info:")
            logger.info(f"  - Holdings: {len(holdings)}/{self.max_slots}, Sectors: {json.dumps(sector_distribution)}")

            # Fetch portfolio adjustment history for this ticker
            adjustment_history_section = ""
            try:
                self.cursor.execute("""
                    SELECT adjusted_at, old_target_price, new_target_price,
                           old_stop_loss, new_stop_loss, adjustment_reason, urgency
                    FROM us_portfolio_adjustment_log
                    WHERE ticker = ? AND account_key = ?
                    ORDER BY adjusted_at DESC LIMIT 10
                """, (ticker, self._account_scope()[0]))
                adj_rows = self.cursor.fetchall()
                if adj_rows:
                    lines = ["### Portfolio Adjustment History:"]
                    for r in adj_rows:
                        ot = r[1] or 0
                        nt = r[2] or 0
                        os_ = r[3] or 0
                        ns = r[4] or 0
                        reason = r[5] or "N/A"
                        urg = r[6] or "N/A"
                        lines.append(
                            f"- [{r[0][:16]}] Target: ${ot:,.2f}→${nt:,.2f} / "
                            f"Stop: ${os_:,.2f}→${ns:,.2f} ({urg}) — {reason}"
                        )
                    adjustment_history_section = "\n".join(lines)
                    logger.info(f"[_analyze_sell_decision] {ticker} adjustment history: {len(adj_rows)} records injected")
            except Exception:
                pass  # Table may not exist yet on first run

            # Dynamic trailing stop threshold: min 1.5%, max 5%, scales with price appreciation
            trailing_stop_threshold_pct = max(1.5, min(5.0, (highest_price - buy_price) / buy_price * 100 * 0.3)) if buy_price > 0 else 3.0

            # 시스템이 사이클당 1회 계산한 LIVE 시장 레짐(S&P500/VIX 기반, OpenAI 무관).
            # 매수시점 동결값(scenario.market_condition)이 아닌 '현재' 레짐을 권위값으로 주입.
            live_regime_summary = getattr(self, "_live_regime_summary", None)
            live_regime_block = (
                live_regime_summary
                if live_regime_summary
                else "unavailable (the system could not compute it this cycle)"
            )
            # Same trailing band as the automatic exit, which trails on _live_regime_cache
            # (KR carries it in kr_live_regime_block).
            from prism_core.sell_regime_context import trailing_band_line
            live_regime_block += "\n" + trailing_band_line(
                getattr(self, "_live_regime_cache", None), "en", _oneil_entry_regime(stock_data.get("scenario"), "US"), "US").rstrip()

            prompt_message = f"""
Please make a sell/hold decision for the following US stock holding.

### Current Market Regime (LIVE, system-computed — authoritative):
{live_regime_block}

### Stock Information:
- Stock: {company_name} ({ticker})
- Buy Price: ${buy_price:,.2f}
- Current Price: ${current_price:,.2f}
- Target Price: ${target_price:,.2f} (initial scenario: ${initial_target_price:,.2f})
- Stop Loss: ${stop_loss:,.2f} (initial scenario: ${initial_stop_loss:,.2f})
- Highest Price Since Entry: ${highest_price:,.2f}{' (First tracking: this is the system-stored peak. Leave out the entry-day high, which may predate the buy; do not re-check the peak with tools, use this value as is)' if highest_price_initialized else ''}
- Trailing Stop Adjustment Threshold: {trailing_stop_threshold_pct:.1f}% (only adjust stop-loss if new value is at least this much higher)
- Return: {profit_rate:.2f}%
- Holding Period: {days_passed} days
- Investment Period: {period}
- Sector: {sector}

### Current Portfolio Status:
{portfolio_info}

### Trading Scenario:
{json.dumps(trading_scenarios, ensure_ascii=False) if trading_scenarios else "No scenario information"}

{adjustment_history_section}

### Task:
Use yahoo_finance and sqlite tools to check latest data, then decide whether to sell or continue holding.
**Market regime**: Treat the "Current Market Regime (LIVE)" above as the authoritative market environment (bull → A mode, otherwise B mode). It is system-computed from S&P500/VIX this cycle; prefer it over the stored buy-time scenario. If it shows "unavailable", do not judge the regime yourself: the automatic exit trails at peak × 0.90 and you must not raise the stop to a trailing level today.
**Important**: If stop loss/target price adjustment is needed, return it via portfolio_adjustment JSON only. Do NOT directly UPDATE the DB.
"""
            # System-computed facts (trailing line, stop-raise eligibility, tier-3 conditions, sessions held,
            # micro-split average) from completed bars; skipped in the isolated runtime (no live fetch).
            if getattr(self, "_no_order_effects", None) is None:
                from prism_core.sell_facts import prompt_block_safe as sell_facts_block
                prompt_message += await asyncio.to_thread(
                    sell_facts_block, market="US", language=getattr(self, "language", "en"),
                    stock_data={**stock_data, "current_price": current_price, "stop_loss": stop_loss},
                    highest_price=highest_price, threshold_pct=trailing_stop_threshold_pct,
                    regime=getattr(self, "_live_regime_cache", None), logger=logger)
            # Official SEC filings are the primary Core-0 evidence, read every check.
            from prism_core.corporate_filings import official_event_block_async
            prompt_message += await official_event_block_async(
                "US", ticker, buy_date=buy_date, language=getattr(self, "language", "en"), purpose="sell")
            # Micro-split holdings: next-session add plan request; '' unless micro-split LIVE is on.
            from prism_core.micro_split_live import review_prompt_block
            prompt_message += review_prompt_block(scenario_str, market="US", language=getattr(self, "language", "en"),
                                                  stop_loss=stop_loss)
            # Protected runner: per-holding hold-rule appendix (after the micro-split block it
            # supersedes); '' for every other holding, so their prompts stay byte-identical.
            from prism_core.runner_hold_live import prompt_block as runner_prompt_block
            prompt_message += runner_prompt_block(stock_data, market="US", language=getattr(self, "language", "en"))

            response = None
            codex_sell_enabled = os.environ.get(
                "PRISM_US_CODEX_FAST_SELL",
                os.environ.get("PRISM_US_CODEX_FAST_TRADING", "0"),
            ).strip().lower() in {"1", "true", "yes", "on"}
            if codex_sell_enabled:
                try:
                    instruction = str(
                        getattr(self.sell_decision_agent, "instruction", "") or ""
                    )
                    if not instruction:
                        raise RuntimeError("sell agent instruction unavailable")
                    settings = resolve_sell_codex_settings()
                    logger.info(
                        "[CODEX_FAST] US sell requested_model=%s requested_effort=%s "
                        "requested_tier=%s timeout_s=%s ticker=%s",
                        settings.model, settings.reasoning_effort, codex_service_tier(),
                        settings.timeout, ticker or "?",
                    )
                    codex_result = await generate_codex_fast_async(
                        system_prompt=instruction,
                        user_prompt=prompt_message,
                        model=settings.model,
                        reasoning_effort=settings.reasoning_effort,
                        timeout=settings.timeout,
                        mcp_profile="us_trading",
                        require_mcp_calls=True,
                    )
                    from prism_core.tool_evidence_log import record as record_tool_evidence
                    record_tool_evidence(market="US", ticker=ticker, decision="sell",
                                         result=codex_result, model=settings.model)
                    if parse_llm_json(
                        codex_result.text,
                        context=f"{ticker} US Codex Fast sell decision",
                    ) is not None:
                        response = codex_result.text
                        logger.info(
                            "[CODEX_FAST] US sell ticker=%s latency_s=%.2f "
                            "mcp_calls=%s",
                            ticker or "?",
                            codex_result.latency_s,
                            len(codex_result.mcp_calls),
                        )
                    else:
                        logger.warning(
                            "[%s] Codex Fast sell parse failed; falling back to mcp-agent",
                            ticker or "?",
                        )
                except Exception as codex_err:  # noqa: BLE001 — mandatory fallback
                    logger.warning(
                        "[%s] Codex Fast sell unavailable (%s); "
                        "falling back to mcp-agent",
                        ticker or "?",
                        type(codex_err).__name__,
                    )

            if response is None:
                async def _legacy_sell_response():
                    isolated_app = getattr(self, "_instance_mcp_app", None)
                    if isolated_app is not None:
                        llm = await attach_isolated_llm(self.sell_decision_agent, OpenAIAugmentedLLM, isolated_app.context)
                    else:
                        llm = await self.sell_decision_agent.attach_llm(OpenAIAugmentedLLM)
                    return await llm.generate_str(
                        message=prompt_message,
                        request_params=RequestParams(
                            model="gpt-6.1-sol",
                            reasoning_effort="high",
                            maxTokens=30000,
                        ),
                    )

                legacy_app = getattr(self, "_instance_mcp_app", None) or app
                if _us_codex_runtime_enabled() or getattr(self, "_instance_mcp_app", None) is not None:
                    async with legacy_app.run():
                        response = await _legacy_sell_response()
                else:
                    response = await _legacy_sell_response()

            if not response or not response.strip():
                logger.warning(f"{ticker} Empty LLM response, falling back to rule-based decision")
                return note_sell_fallback("US", stock_data, "empty_response",
                                          await self._fallback_sell_decision(stock_data))

            # Parse JSON from response
            json_str = None
            markdown_match = re.search(r'```(?:json)?\s*({[\s\S]*?})\s*```', response, re.DOTALL)
            if markdown_match:
                json_str = markdown_match.group(1)
            if not json_str and '{' in response:
                # Any nesting depth (next_session_add_plan nests four levels; the regex balances three).
                try:
                    start = response.index('{')
                    value, end = json.JSONDecoder().raw_decode(response, start)
                    json_str = response[start:end] if isinstance(value, dict) else None
                except ValueError:
                    json_str = None
            if not json_str:
                json_match = re.search(r'(\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\})', response, re.DOTALL)
                if json_match:
                    json_str = json_match.group(1)
            if not json_str:
                clean = response.strip()
                if clean.startswith('{') and clean.endswith('}'):
                    json_str = clean

            if not json_str:
                logger.warning(f"{ticker} No JSON found in LLM response, falling back to rule-based decision")
                return note_sell_fallback("US", stock_data, "parse_failed",
                                          await self._fallback_sell_decision(stock_data))

            json_str = re.sub(r',(\s*[}\]])', r'\1', json_str)
            try:
                decision_json = json.loads(json_str)
            except json.JSONDecodeError:
                json_str_clean = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', json_str)
                decision_json = json.loads(json_str_clean)

            # Runner hold guard before any side effect: a blocked sell takes the hold branch
            # (add plan kept, portfolio adjustment) and a trailing new_stop_loss is dropped.
            from prism_core.runner_hold_live import guard_decision
            decision_json = guard_decision(self, "US", stock_data, decision_json, logger=logger)
            should_sell = decision_json.get("should_sell", False)
            sell_reason = decision_json.get("sell_reason", "AI analysis result")
            confidence = decision_json.get("confidence", 5)
            analysis_summary = decision_json.get("analysis_summary", {})
            portfolio_adjustment = decision_json.get("portfolio_adjustment", {})
            logger.info(f"{ticker}({company_name}) AI sell decision: {'Sell' if should_sell else 'Hold'} (confidence: {confidence}/10)")
            logger.info(f"Sell reason: {sell_reason}")
            try:  # micro-split add plan for the next session (LIVE only; never affects the sell decision)
                from prism_core.micro_split_live import apply_review
                apply_review(self, market="US", row_id=stock_data.get('id'), ticker=ticker,
                             decision=decision_json, logger=logger)
            except Exception as plan_err:  # noqa: BLE001
                logger.warning(f"{ticker} micro-split add plan not stored: {plan_err}")

            # Process portfolio_adjustment when holding (not selling)
            if not should_sell and portfolio_adjustment.get("needed", False):
                await self._process_portfolio_adjustment(
                    ticker, company_name, portfolio_adjustment, analysis_summary, current_price,
                    row_id=stock_data.get('id'), applied=stock_data.setdefault("_review_applied", {})
                )

            return should_sell, sell_reason

        except EffectsFailure:
            raise
        except Exception as e:
            logger.error(f"{ticker} AI sell analysis error: {e}, falling back to rule-based decision")
            return note_sell_fallback("US", stock_data, "analysis_error",
                                      await self._fallback_sell_decision(stock_data))

    def _get_live_regime_safe(self) -> Optional[str]:
        """매도 사이클의 '현재' 시장 레짐을 yfinance(S&P500/VIX) 기반으로 1회 계산.
        OpenAI 와 무관하므로 quota 사고 중에도 동작. 실패 시 None → stale 폴백.

        부수효과: self._live_regime_summary 에 AI 매도 프롬프트 주입용 사람-읽기 요약을
        저장한다(S&P500 vs 20MA, 4주 변동, VIX). 실패 시 None.
        """
        if getattr(self, "_no_order_effects", None) is not None:
            return effects_for(self, "update_holdings").market_regime()
        self._live_regime_summary = None
        self._live_market_context = None
        try:
            from cores.data_prefetch import prefetch_us_macro_intelligence_data
            data = prefetch_us_macro_intelligence_data() or {}
            cr = data.get("computed_regime") or {}
            self._live_market_context = cr
            regime = cr.get("market_regime")
            if regime:
                logger.info(f"[sell] live US market regime: {regime}")
                s = cr.get("index_summary") or {}
                conf = cr.get("regime_confidence")
                parts = [regime]
                if s.get("sp500_current") is not None and s.get("sp500_20d_ma") is not None:
                    parts.append(
                        f"S&P500 {s['sp500_current']} vs 20MA {s['sp500_20d_ma']} "
                        f"({s.get('sp500_vs_20d_ma','?')})"
                    )
                if s.get("sp500_4w_change_pct") is not None:
                    parts.append(f"4w {s['sp500_4w_change_pct']}%")
                if s.get("vix_current") is not None:
                    parts.append(f"VIX {s['vix_current']} ({s.get('vix_level','?')})")
                if conf is not None:
                    parts.append(f"confidence {conf}")
                self._live_regime_summary = " | ".join(str(p) for p in parts)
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

    def _regime_policy_mod(self):
        """root cores/regime_policy.py 를 파일경로로 1회 로드해 캐시(prism-us/cores 섀도잉 회피).
        실패 시 None → 호출부 fail-open."""
        _m = getattr(self, "_regime_policy_mod_cache", "__UNSET__")
        if _m == "__UNSET__":
            try:
                _m = _import_from_main_cores(
                    "prism_root_regime_policy_floor", "cores/regime_policy.py"
                )
            except Exception as e:
                logger.warning(f"[REGIME_MIN_SCORE_FLOOR] regime_policy 로드 실패, fail-open: {e}")
                _m = None
            self._regime_policy_mod_cache = _m
        return _m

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
            existing = get_us_existing_position_for_ticker(cursor, ticker, account_key=account_key)
        finally:
            cursor.close()
        ownership = existing.get("pyramid_ownership", "UNKNOWN")
        if ownership == "SPLIT_PILOT":
            raise ValueError("LEGACY_PYRAMID_BLOCKED_SPLIT_PILOT")
        if ownership == "UNKNOWN":
            raise ValueError("LEGACY_PYRAMID_OWNERSHIP_UNKNOWN")

    def _buy_quote_validator(self, scenario, *, score_override=None, is_add=False, ticker=None, account_key=None):
        """Apply the same entry policy to the broker's final sizing price."""
        # Callers bind the immutable prepared/intent account before broker awaits.
        pyramid_account_key = account_key
        def validate(price):
            self._assert_legacy_pyramid_allowed(ticker, is_add=is_add, account_key=pyramid_account_key)
            normalized = apply_buy_scenario_contract(scenario, market="US", entry_price=price)
            gate = self._evaluate_production_buy_gate(
                normalized, price, score_override=score_override, is_add=is_add,
            )
            if not gate.get("allowed"):
                raise ValueError(f"broker quote gate: {gate.get('reason', 'blocked')}")
        return validate

    def _regime_labels_before(self):
        """US regime labels of the completed sessions, fetched once per process for the first-buy gates."""
        labels = getattr(self, "_regime_labels_cache", None)
        if labels is None:
            from cores.data_prefetch import us_regime_labels_before
            labels = self._regime_labels_cache = us_regime_labels_before()
        return labels

    def _extended_bull_state(self, gate_module) -> Dict[str, Any]:
        """Previous US session a bull label with the S&P 500 already far up (buy gate), once per process; None = unknown."""
        if getattr(self, "_no_order_effects", None) is not None:
            return {}   # the isolated runtime registers no label history
        cached = getattr(self, "_extended_bull_cache", None)
        if cached is not None:
            return cached
        state = {"extended_bull": None, "index_return_120d": None, "index_vs_ma200": None}
        try:
            if "US" in gate_module.extended_bull_markets():
                from prism_core import deceptive_bull as _db
                labels = self._regime_labels_before()
                closes, last = getattr(labels, "index_closes", None), labels[-1] if labels else None
                flag = (_db.extended_bull_ma200(last, closes, _db.extended_bull_min_ma200_gap())
                        if _db.extended_bull_measure() == "ma200" else
                        _db.extended_bull(last, closes, _db.EXTENDED_BULL_SESSIONS, _db.extended_bull_min_return()))
                state = {"extended_bull": flag, "index_return_120d": _db.index_return(closes),
                         "index_vs_ma200": _db.index_ma200_gap(closes)}
        except Exception as exc:  # noqa: BLE001 - unknown stays unknown and does not block
            logger.warning("[BUY_GATE][US] extended-bull inputs unavailable: %s", type(exc).__name__)
        logger.info("[BUY_GATE][US] extended_bull=%s index_return_120d=%s index_vs_ma200=%s",
                    state["extended_bull"], state["index_return_120d"], state["index_vs_ma200"])
        self._extended_bull_cache = state
        return state

    def _bear_rally_state(self, gate_module) -> Dict[str, Any]:
        """Previous US session a bull label while the S&P 500 200-session average is falling (buy gate), once per
        process from the same label fetch; None = unknown."""
        if getattr(self, "_no_order_effects", None) is not None:
            return {}   # the isolated runtime registers no label history
        cached = getattr(self, "_bear_rally_cache", None)
        if cached is not None:
            return cached
        state = {"bear_rally": None, "index_ma200_change_20": None}
        try:
            if "US" in gate_module.bear_rally_markets():
                from prism_core.deceptive_bull import bear_rally, long_bear_measures
                labels = self._regime_labels_before()
                closes = getattr(labels, "index_closes", None)
                state = {"bear_rally": bear_rally(labels[-1] if labels else None, closes),
                         "index_ma200_change_20": long_bear_measures(closes)[1]}
            if "US" in gate_module.sustained_bear_markets():   # its own switch, same index closes
                from prism_core.deceptive_bull import sustained_bear
                state["sustained_bear"] = sustained_bear(
                    getattr(self._regime_labels_before(), "index_closes", None))
        except Exception as exc:  # noqa: BLE001 - unknown stays unknown and does not block
            logger.warning("[BUY_GATE][US] bear-rally inputs unavailable: %s", type(exc).__name__)
        logger.info("[BUY_GATE][US] bear_rally=%s index_ma200_change_20=%s sustained_bear=%s",
                    state["bear_rally"], state["index_ma200_change_20"], state.get("sustained_bear"))
        self._bear_rally_cache = state
        return state

    def _long_bear_first_buy_input(self) -> Optional[Dict[str, Any]]:
        """Index reading for prism_core.micro_split_live.long_bear_first_size, once per process: the S&P 500 of the
        previous US session below its falling 200-session average. None when the switch or micro-split LIVE is off
        for US; unknown inputs stay None inside the reading, so the buy keeps its usual size."""
        from prism_core import deceptive_bull, micro_split_live
        if "US" not in deceptive_bull.long_bear_markets() or not micro_split_live.live_enabled("US"):
            return None
        cached = getattr(self, "_long_bear_cache", None)
        if cached is not None:
            return cached
        state = {"long_bear": None, "index_vs_ma200": None, "ma200_change_20": None}
        try:
            closes = getattr(self._regime_labels_before(), "index_closes", None)
            gap, slope = deceptive_bull.long_bear_measures(closes)
            state = {"long_bear": deceptive_bull.long_bear(closes), "index_vs_ma200": gap, "ma200_change_20": slope}
        except Exception as exc:  # noqa: BLE001 - unknown stays unknown and never resizes the buy
            logger.warning("[LONG_BEAR_FIRST_BUY][US] index closes unavailable: %s", type(exc).__name__)
        logger.info("[LONG_BEAR_FIRST_BUY][US] long_bear=%s index_vs_ma200=%s ma200_change_20=%s",
                    state["long_bear"], state["index_vs_ma200"], state["ma200_change_20"])
        self._long_bear_cache = state
        return state

    def _sideways_from_bull_flag(self, gate_module) -> Optional[bool]:
        """Previous US session sideways right after a bull run (buy gate), once per process; None = unknown."""
        if getattr(self, "_no_order_effects", None) is not None:
            return None   # the isolated runtime registers no label history
        cached = getattr(self, "_sideways_from_bull_cache", "__UNSET__")
        if cached != "__UNSET__":
            return cached
        flag, labels = None, []
        try:
            if "US" in gate_module.sideways_from_bull_markets():
                from prism_core.sideways_from_bull import sideways_from_bull
                labels = self._regime_labels_before()
                flag = sideways_from_bull(labels)
        except Exception as exc:  # noqa: BLE001 - unknown stays unknown and does not block
            logger.warning("[BUY_GATE][US] sideways-from-bull labels unavailable: %s", type(exc).__name__)
        logger.info("[BUY_GATE][US] sideways_from_bull=%s labels=%s", flag, labels[-6:])
        self._sideways_from_bull_cache = flag
        return flag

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
        """Run the deterministic final US new-entry underwriting gate."""
        try:
            _gate = _import_from_main_cores(
                "prism_root_buy_gate", "cores/buy_gate.py"
            )
            computed_regime = scenario.get("_deterministic_market_regime") or self._buy_floor_regime()
            effects = effects_for(self, "process_reports") if getattr(self, "_no_order_effects", None) is not None else None
            if effects is not None:
                computed_regime = effects.market_regime()
            regime_policy = self._regime_policy_mod()
            pulse = (
                (effects.market_pulse() if effects is not None else regime_policy.get_market_pulse_state("us"))
                if regime_policy is not None and _gate.normalize_regime(computed_regime) == "sideways" else None
            )
            policy = scenario.get("regime_entry_policy") or {}
            # Historical gate argument names strategy half-slot permission;
            # account cash is checked only at the broker boundary below.
            pilot_budget_available = (
                isinstance(policy, dict)
                and policy.get("mode") == "rebound_pilot"
                and policy.get("position_fraction") == 0.5
            )
            result = _gate.evaluate_production_buy_gate(
                {**scenario, "decision": self._normalize_decision(scenario.get("decision", "no_entry"))},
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
                market="US",
                sideways_from_bull=self._sideways_from_bull_flag(_gate),
                **self._extended_bull_state(_gate),
                **self._bear_rally_state(_gate),
            )
            if result.get("score_policy"):
                logger.info("[ENTRY_SCORE_POLICY][US] regime=%s pulse=%s policy=%s", computed_regime, pulse, result["score_policy"])
            if result.get("shadow_findings"):
                logger.info(
                    "[BUY_GATE][US][SHADOW] %s",
                    "; ".join(item["message"] for item in result["shadow_findings"]),
                )
            return result
        except EffectsFailure:
            raise
        except Exception as exc:  # noqa: BLE001 - new buys fail closed on gate errors
            logger.error("[BUY_GATE][US] deterministic gate failed closed: %s", exc)
            finding = {
                "code": "buy_gate_error",
                "message": f"deterministic buy gate unavailable: {type(exc).__name__}",
                "hard": True,
            }
            return {
                "allowed": False,
                "would_block": True,
                "effective_regime": None,
                "findings": [finding],
                "hard_findings": [finding],
                "reason": finding["message"],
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
            _rp = self._regime_policy_mod()
            context = getattr(self, "_pipeline_market_context", None)
            regime = context or getattr(self, "_pipeline_market_regime", None) or self._buy_floor_regime()
            if _rp is not None:
                return _rp.stamp_scenario_market_regime(scenario, regime)
        except Exception as exc:  # noqa: BLE001 - visible unknown + gate fail-closed
            logger.error("[REGIME_SNAPSHOT][US] scenario stamp failed: %s", exc)
        merged = dict(scenario or {})
        merged.update({
            "market_condition": "unknown",
            "market_regime": None,
            "_deterministic_market_regime": None,
            "market_regime_source": "unavailable",
        })
        return merged

    async def _fallback_sell_decision(self, stock_data: Dict[str, Any]) -> Tuple[bool, str]:
        """Rule-based sell decision (fallback when AI unavailable).

        1차: O'Neil 추세추종 룰(cores.oneil_fallback) — 승자 보유/손실 차단.
        2차(안전망): 모듈 import 실패 등 예외 시에만 기존 레거시 룰.

        Args:
            stock_data: Stock information

        Returns:
            Tuple[bool, str]: Whether to sell, sell reason
        """
        # ── O'Neil 룰베이스 (live regime 주입) ───────────────────
        if _ONEIL_FALLBACK_AVAILABLE:
            try:
                live_regime = getattr(self, "_live_regime_cache", None)
                inp = _oneil_from(stock_data, live_regime=live_regime, market="US")
                should_sell, reason = _oneil_eval(inp)
                logger.info(
                    f"{stock_data.get('ticker','')} O'Neil rule-based sell: "
                    f"{'Sell' if should_sell else 'Hold'} | {reason}"
                )
                return should_sell, reason
            except Exception as e:
                logger.error(f"O'Neil fallback error, using legacy rules: {e}")

        # ── 레거시 안전망 (O'Neil 모듈 불가/예외 시에만) ─────────
        try:
            ticker = stock_data.get('ticker', '')
            buy_price = stock_data.get('buy_price', 0)
            buy_date = stock_data.get('buy_date', '')
            current_price = stock_data.get('current_price', 0)
            target_price = stock_data.get('target_price', 0)
            stop_loss = stock_data.get('stop_loss', 0)

            # Calculate profit rate
            profit_rate = ((current_price - buy_price) / buy_price) * 100 if buy_price > 0 else 0

            # Days elapsed from buy date
            buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S")
            days_passed = (datetime.now() - buy_datetime).days

            # Extract scenario information
            scenario_str = stock_data.get('scenario', '{}')
            investment_period = "medium"

            try:
                if isinstance(scenario_str, str):
                    scenario_data = json.loads(scenario_str)
                    investment_period = scenario_data.get('investment_period', 'medium')
            except Exception:
                pass

            # Check stop-loss condition (same format as KR template)
            if stop_loss > 0 and current_price <= stop_loss:
                return True, f"Stop-loss condition reached (stop-loss: ${stop_loss:,.2f})"

            # Check target price reached
            if target_price > 0 and current_price >= target_price:
                return True, f"Target price achieved (target: ${target_price:,.2f})"

            # Sell conditions by investment period
            if investment_period == "short":
                # Short-term investment: quicker sell (15+ days holding + 5%+ profit)
                if days_passed >= 15 and profit_rate >= 5:
                    return True, f"Short-term investment goal achieved (holding: {days_passed} days, return: {profit_rate:.2f}%)"
                # Short-term investment loss protection (10+ days + 3%+ loss)
                if days_passed >= 10 and profit_rate <= -3:
                    return True, f"Short-term investment loss protection (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            # General sell conditions
            # Sell if profit >= 10%
            if profit_rate >= 10:
                return True, f"Return exceeds 10% (current return: {profit_rate:.2f}%)"

            # Sell if loss >= 5%
            if profit_rate <= -5:
                return True, f"Loss exceeds -5% (current return: {profit_rate:.2f}%)"

            # Sell if holding 30+ days with loss
            if days_passed >= 30 and profit_rate < 0:
                return True, f"Held 30+ days with loss (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            # Sell if holding 60+ days with 3%+ profit
            if days_passed >= 60 and profit_rate >= 3:
                return True, f"Held 60+ days with 3%+ profit (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            # Long-term investment case (90+ days holding + loss)
            if investment_period == "long" and days_passed >= 90 and profit_rate < 0:
                return True, f"Long-term investment loss cleanup (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            # Continue holding by default
            return False, "Continue holding"

        except Exception as e:
            logger.error(f"Error analyzing sell decision: {str(e)}")
            return False, "Analysis error"

    async def _process_portfolio_adjustment(
        self,
        ticker: str,
        company_name: str,
        portfolio_adjustment: Dict[str, Any],
        analysis_summary: Dict[str, Any],
        current_price: float = 0,
        row_id: int = None,
        applied: Optional[Dict[str, float]] = None,
    ):
        """Process DB updates and Telegram notifications based on portfolio_adjustment

        row_id: pyramiding (#288) — when provided, all UPDATEs/SELECT target only
                this specific holding row (multi-row correctness). Falls back to
                ticker-scoped queries when None.
        """
        try:
            if not portfolio_adjustment.get("needed", False):
                return

            urgency = portfolio_adjustment.get("urgency", "low").lower()
            if urgency == "low":
                logger.info(f"{ticker} Portfolio adjustment suggestion (urgency=low): {portfolio_adjustment.get('reason', '')}")
                return

            # Verify holding exists in DB
            if row_id is not None:
                self.cursor.execute(
                    "SELECT target_price, stop_loss FROM us_stock_holdings WHERE id = ?",
                    (row_id,)
                )
            else:
                self.cursor.execute(
                    "SELECT target_price, stop_loss FROM us_stock_holdings WHERE ticker = ? AND account_key = ?",
                    (ticker, self._account_scope()[0])
                )
            row = self.cursor.fetchone()
            if row is None:
                logger.warning(f"{ticker} us_stock_holdings SELECT returned None - skipping adjustment")
                return
            old_target_price = row[0] or 0
            old_stop_loss = row[1] or 0

            db_updated = False
            update_message = ""
            adjustment_reason = portfolio_adjustment.get("reason", "AI analysis result")

            # Adjust target price
            new_target_price = portfolio_adjustment.get("new_target_price")
            if new_target_price is not None:
                try:
                    target_price_num = float(str(new_target_price).replace(',', '').replace('$', ''))
                except (ValueError, TypeError):
                    target_price_num = 0
                if target_price_num > 0:
                    if row_id is not None:
                        self.cursor.execute(
                            "UPDATE us_stock_holdings SET target_price = ? WHERE id = ?",
                            (target_price_num, row_id)
                        )
                    else:
                        self.cursor.execute(
                            "UPDATE us_stock_holdings SET target_price = ? WHERE ticker = ? AND account_key = ?",
                            (target_price_num, ticker, self._account_scope()[0])
                        )
                    self.conn.commit()
                    db_updated = True
                    if applied is not None:
                        applied["target_price"] = target_price_num
                    if target_price_num > old_target_price:
                        direction = "upward"
                    elif target_price_num < old_target_price:
                        direction = "downward"
                    else:
                        direction = "maintained"
                    from prism_core.season import season3_active
                    if not season3_active():  # Season 3 public messages show no target price
                        update_message += f"목표가: ${target_price_num:,.2f}로 {_DIRECTION_KO[direction]}조정\n"
                    logger.info(f"{ticker} Target price AI {direction} adjustment: ${target_price_num:,.2f} (prev: ${old_target_price:,.2f})")

            # Adjust stop-loss
            final_new_sl = old_stop_loss  # a rejected proposal is not a stop change
            new_stop_loss = portfolio_adjustment.get("new_stop_loss")
            if new_stop_loss is not None:
                try:
                    stop_loss_num = float(str(new_stop_loss).replace(',', '').replace('$', ''))
                except (ValueError, TypeError):
                    stop_loss_num = 0
                if stop_loss_num > 0:
                    # Validation: reject stop_loss above current price
                    if current_price > 0 and stop_loss_num > current_price:
                        logger.warning(
                            f"{ticker} Portfolio adjustment REJECTED: new stop_loss ${stop_loss_num:,.2f} > "
                            f"current_price ${current_price:,.2f}. "
                            f"This indicates trailing stop breach — should trigger sell, not adjustment."
                        )
                    # Ratchet: reject stop_loss below current stop_loss (one-way ratchet)
                    elif old_stop_loss > 0 and stop_loss_num < old_stop_loss:
                        logger.warning(
                            f"{ticker} Ratchet rule violated REJECTED: AI attempted to lower stop_loss "
                            f"${stop_loss_num:,.2f} < ${old_stop_loss:,.2f} — ignoring."
                        )
                    else:
                        if row_id is not None:
                            self.cursor.execute(
                                "UPDATE us_stock_holdings SET stop_loss = ? WHERE id = ?",
                                (stop_loss_num, row_id)
                            )
                        else:
                            self.cursor.execute(
                                "UPDATE us_stock_holdings SET stop_loss = ? WHERE ticker = ? AND account_key = ?",
                                (stop_loss_num, ticker, self._account_scope()[0])
                            )
                        self.conn.commit()
                        db_updated = True
                        final_new_sl = stop_loss_num
                        if applied is not None:
                            applied["stop_loss"] = stop_loss_num
                        if stop_loss_num > old_stop_loss:
                            direction = "upward"
                        elif stop_loss_num < old_stop_loss:
                            direction = "downward"
                        else:
                            direction = "maintained"
                        update_message += f"손절가: ${stop_loss_num:,.2f}로 {_DIRECTION_KO[direction]}조정\n"
                        logger.info(f"{ticker} Stop-loss AI {direction} adjustment: ${stop_loss_num:,.2f} (prev: ${old_stop_loss:,.2f})")

            if db_updated:
                # Log adjustment history (single record for both target + stop_loss changes)
                try:
                    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    acct_key = self._account_scope()[0]
                    # Determine final new values
                    final_new_target = old_target_price
                    try:
                        t = float(str(portfolio_adjustment.get("new_target_price", 0)).replace(',', '').replace('$', ''))
                        if t > 0:
                            final_new_target = t
                    except (ValueError, TypeError):
                        pass
                    self.cursor.execute("""
                        INSERT INTO us_portfolio_adjustment_log
                        (account_key, ticker, adjusted_at, old_target_price, new_target_price,
                         old_stop_loss, new_stop_loss, adjustment_reason, urgency)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (acct_key, ticker, now,
                          old_target_price, final_new_target,
                          old_stop_loss, final_new_sl,
                          adjustment_reason, urgency))
                    self.conn.commit()
                except Exception as log_err:
                    logger.warning(f"{ticker} Failed to log US portfolio adjustment (non-critical): {log_err}")

                urgency_emoji = {"high": "🚨", "medium": "⚠️", "low": "💡"}.get(urgency, "🔄")
                message = f"{urgency_emoji} 포트폴리오 조정: {company_name}({ticker})\n"
                message += update_message
                message += f"AI 제안 근거: {adjustment_reason}\n"
                message += f"긴급도: {urgency.upper()}\n"
                if analysis_summary:
                    message += f"기술적 추세: {analysis_summary.get('technical_trend', 'N/A')}\n"
                    message += f"시장 환경 영향: {analysis_summary.get('market_condition_impact', 'N/A')}"
                self._msg_types.append("portfolio")
                self.message_queue.append(message)
                logger.info(f"{ticker} AI-based portfolio adjustment complete: {update_message.strip()}")
            else:
                logger.warning(f"{ticker} Portfolio adjustment requested but no specific values: {portfolio_adjustment}")

        except Exception as e:
            logger.error(f"{ticker} Error processing portfolio adjustment: {str(e)}")
            if getattr(self, "_no_order_effects", None) is not None:
                raise EffectsFailure("Isolated portfolio adjustment failed") from None
            import traceback
            logger.error(traceback.format_exc())

    async def _save_holding_decision(
        self,
        ticker: str,
        current_price: float,
        should_sell: bool,
        sell_reason: str,
        stock_data: Dict[str, Any]
    ) -> bool:
        """
        Save AI sell decision results for held stocks to us_holding_decisions table.
        Main flow continues even if this fails.

        Args:
            ticker: Stock ticker
            current_price: Current price
            should_sell: Whether to sell
            sell_reason: Reason for decision
            stock_data: Full stock data for context

        Returns:
            bool: Save success status
        """
        try:
            now = datetime.now()
            decision_date = now.strftime("%Y-%m-%d")
            decision_time = now.strftime("%H:%M:%S")
            account_key = stock_data.get("account_key") or self._account_scope()[0]
            account_name = stock_data.get("account_name") or self._account_scope()[1]

            # Build decision JSON for storage
            buy_price = stock_data.get('buy_price', 0)
            profit_rate = ((current_price - buy_price) / buy_price * 100) if buy_price > 0 else 0

            decision_json = {
                "should_sell": should_sell,
                "sell_reason": sell_reason,
                "confidence": 7 if should_sell else 5,  # Rule-based confidence
                "analysis_summary": {
                    "technical_trend": "Rule-based analysis",
                    "volume_analysis": "",
                    "market_condition_impact": "",
                    "time_factor": f"Holding days: {stock_data.get('holding_days', 0)}"
                },
                "portfolio_adjustment": {
                    "needed": False,
                    "reason": "",
                    "new_target_price": stock_data.get('target_price'),
                    "new_stop_loss": stock_data.get('stop_loss'),
                    "urgency": "low"
                },
                "current_price": current_price,
                "buy_price": buy_price,
                "profit_rate": profit_rate
            }

            full_json_data = json.dumps(decision_json, ensure_ascii=False)

            # Delete existing data then insert new (keep only latest decision for same ticker)
            self.cursor.execute("DELETE FROM us_holding_decisions WHERE ticker = ? AND account_key = ?", (ticker, account_key))

            # Insert new decision
            self.cursor.execute("""
                INSERT INTO us_holding_decisions (
                    account_key, account_name, ticker, decision_date, decision_time, current_price, should_sell,
                    sell_reason, confidence, technical_trend, volume_analysis,
                    market_condition_impact, time_factor, portfolio_adjustment_needed,
                    adjustment_reason, new_target_price, new_stop_loss, adjustment_urgency,
                    full_json_data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                account_key, account_name, ticker, decision_date, decision_time, current_price, should_sell,
                sell_reason, decision_json.get("confidence", 5),
                decision_json["analysis_summary"]["technical_trend"],
                decision_json["analysis_summary"]["volume_analysis"],
                decision_json["analysis_summary"]["market_condition_impact"],
                decision_json["analysis_summary"]["time_factor"],
                decision_json["portfolio_adjustment"]["needed"],
                decision_json["portfolio_adjustment"]["reason"],
                decision_json["portfolio_adjustment"]["new_target_price"],
                decision_json["portfolio_adjustment"]["new_stop_loss"],
                decision_json["portfolio_adjustment"]["urgency"],
                full_json_data
            ))

            self.conn.commit()
            logger.info(f"{ticker} US holding decision saved - should_sell: {should_sell}")
            return True

        except Exception as e:
            logger.error(f"{ticker} US holding decision save failed (main flow continues): {str(e)}")
            if getattr(self, "_no_order_effects", None) is not None:
                raise EffectsFailure("Isolated holding decision write failed") from None
            return False

    async def _delete_holding_decision(self, ticker: str) -> bool:
        """
        Delete decision data for sold stocks from us_holding_decisions table.
        Main flow continues even if this fails.

        Args:
            ticker: Stock ticker

        Returns:
            bool: Delete success status
        """
        try:
            self.cursor.execute("DELETE FROM us_holding_decisions WHERE ticker = ? AND account_key = ?", (ticker, self._account_scope()[0]))
            self.conn.commit()
            logger.info(f"{ticker} US holding decision deleted")
            return True
        except Exception as e:
            logger.error(f"{ticker} US holding decision delete failed: {str(e)}")
            return False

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
        source: str = "us_exit",
    ) -> None:
        """Record a committed US exit without allowing telemetry to escape."""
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
                    "SELECT COUNT(*) FROM us_stock_holdings WHERE account_key=?",
                    (account_key,),
                ).fetchone()[0]
            )
        except Exception:
            slots_after = None
        for legacy_holding_id in legacy_holding_ids:
            observe_or_emit(self, capture_oneil_exit,
                position_id=f"legacy:US:{legacy_holding_id}", price=sell_price,
                source="us_strategy_exit",
            )
            observe_or_emit(self, emit_trading_context,
                "exit.executed",
                market="US",
                ticker=ticker,
                company_name=company_name,
                decision_id=entry_scenario.get("_decision_id") or decision_id,
                position_id=f"legacy:US:{legacy_holding_id}",
                trigger_type=trigger_type,
                trigger_mode=trigger_mode,
                scenario=entry_scenario,
                market_context=getattr(self, "_live_market_context", None)
                or latest_regime_snapshot("US"),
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
        Process stock sale.

        Args:
            stock_data: Stock information to sell
            sell_reason: Sell reason
            exit_kind: Optional explicit exit classification (stop | trend_exit |
                target | ai). Loops pass it deterministically (hardstop→'stop',
                trend_exit→'trend_exit' (구 loop_a/loop_b)); when None it is inferred from sell_reason. Stored
                in us_trading_history so the re-entry cooldown treats a stop-out at a
                marginal profit as churn-risk.
            deferred_journals: When given, the (slow, LLM-written) journal is appended here as
                an async callable instead of awaited, so the caller can send the order first.

        Returns:
            bool: Sell success status
        """
        require_execution_runtime(self)
        try:
            from prism_core.oneil_routing import route_exit
            route_exit(self, stock_data, sell_reason)
            ticker = stock_data.get('ticker', '')
            company_name = stock_data.get('company_name', '')
            buy_price = stock_data.get('buy_price', 0)
            buy_date = stock_data.get('buy_date', '')
            current_price = stock_data.get('current_price', 0)
            scenario_json = stock_data.get('scenario', '{}')
            trigger_type = stock_data.get('trigger_type', 'AI_Analysis')
            trigger_mode = stock_data.get('trigger_mode', 'unknown')
            sector = stock_data.get('sector', 'Unknown')
            account_key = stock_data.get("account_key") or self._account_scope()[0]
            account_name = stock_data.get("account_name") or self._account_scope()[1]
            if stock_data.get("_oneil_owned_exit"):
                # The owned row keeps the initial price; record the campaign's
                # allocation-weighted entry and slot allocation instead.
                try:
                    from prism_core.oneil_routing import owned_strategy_entry
                    owned_entry = owned_strategy_entry(scenario_json)
                    if owned_entry is not None:
                        entry_price, allocation = owned_entry
                        saved = json.loads(scenario_json) if isinstance(scenario_json, str) else dict(scenario_json)
                        saved["_oneil_execution"] = dict(saved["_oneil_execution"],
                            strategy_entry_price=str(entry_price), strategy_allocation=str(allocation))
                        buy_price = float(entry_price)
                        scenario_json = json.dumps(saved, ensure_ascii=False)
                except Exception as entry_error:  # never block a protective exit
                    logger.warning("[ONEIL] strategy entry unavailable; recording initial row price: %s", entry_error)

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
            # paths in both markets. (update_holdings also has an earlier Layer 2
            # short-circuit; this is the authoritative gate that also covers loops.)
            self.conn.commit()
            # Acquire the SQLite writer lock BEFORE the authoritative guard read.
            # This makes the guard + history INSERT + holding DELETE one atomic
            # claim across batch and loop processes. A competing seller waits,
            # then observes the committed deletion and aborts without publishing.
            self.conn.execute("BEGIN IMMEDIATE")
            row_id = stock_data.get('id')
            if row_id is not None:
                self.cursor.execute(
                    "SELECT id FROM us_stock_holdings "
                    "WHERE id = ? AND ticker = ? AND account_key = ? LIMIT 1",
                    (row_id, ticker, account_key),
                )
                matched = self.cursor.fetchone()
                legacy_holding_ids = [matched[0]] if matched is not None else []
            else:
                self.cursor.execute(
                    "SELECT id FROM us_stock_holdings "
                    "WHERE ticker = ? AND account_key = ? ORDER BY id",
                    (ticker, account_key),
                )
                legacy_holding_ids = [row[0] for row in self.cursor.fetchall()]
            position_exists = bool(legacy_holding_ids)
            if not position_exists:
                logger.warning(
                    f"[SELL-GUARD][US] {ticker} ({company_name}) already closed by "
                    f"another cycle — sell_stock aborting (no duplicate record/signal)"
                )
                self.conn.rollback()
                return False
            # ─────────────────────────────────────────────────────────────────

            try:
                from prism_core.micro_split_live import exit_basis
                _micro = exit_basis(self.cursor, "US", legacy_holding_ids, scenario_json)
                if _micro is not None:
                    # Micro-split row keeps the initial price; record the cost-weighted entry.
                    buy_price, scenario_json = _micro
            except Exception as micro_error:  # noqa: BLE001 - never block a protective exit
                logger.warning("[MICRO_SPLIT][US] exit basis unavailable; recording row price: %s", micro_error)
            from prism_core.journal_facts import stop_changes
            _stop_changes = stop_changes(  # read before the holding row and its log are deleted below
                self.cursor, market="US", holding_ids=legacy_holding_ids, scenario=scenario_json,
                account_key=account_key, ticker=ticker, buy_date=buy_date)

            # Calculate profit rate
            profit_rate = ((current_price - buy_price) / buy_price) * 100 if buy_price > 0 else 0
            # a row that sold parts earlier closes as one position (prism_core.micro_split_live)
            from prism_core.micro_split_live import position_profit_rate
            profit_rate = position_profit_rate(profit_rate, scenario_json)

            # Calculate holding period
            buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S")
            holding_period = datetime.now() - buy_datetime
            holding_days = holding_period.days
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            # Classify the exit (stop/trend_exit/target/ai) for the churn guard.
            try:
                from prism_core import core_hold_live
                from reentry_cooldown import classify_exit_kind
                # a LIVE core holding's sale is a core exit, not a stop-out (re-entry watch)
                exit_kind = core_hold_live.exit_kind(stock_data, "US") or exit_kind
                _exit_kind = classify_exit_kind(sell_reason, exit_kind)
            except Exception:
                _exit_kind = exit_kind  # fail-open: store caller hint or None

            # Add to trading history
            self.cursor.execute(
                """
                INSERT INTO us_trading_history
                (account_key, account_name, ticker, company_name, buy_price, buy_date, sell_price, sell_date,
                 profit_rate, holding_days, scenario, trigger_type, trigger_mode, sector, exit_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_key, account_name, ticker, company_name, buy_price, buy_date,
                    current_price, now, profit_rate, holding_days,
                    scenario_json, trigger_type, trigger_mode, sector, _exit_kind
                )
            )

            # Remove from holdings.
            # Pyramiding (#288): when the row carries an id AND the ticker has more
            # than one row for this account, delete ONLY that row (preserving the
            # remaining independent entries). Single-row tickers keep the legacy
            # ticker-scoped delete + adjustment-log cleanup (zero behavior change).
            existing = get_us_existing_position_for_ticker(self.cursor, ticker, account_key=account_key)
            is_partial = row_id is not None and existing.get("row_count", 0) > 1
            if is_partial:
                self.cursor.execute(
                    "DELETE FROM us_stock_holdings WHERE id = ?",
                    (row_id,)
                )
            else:
                self.cursor.execute(
                    "DELETE FROM us_stock_holdings WHERE ticker = ? AND account_key = ?",
                    (ticker, account_key)
                )
                # Cleanup portfolio adjustment history only when the ticker is fully
                # exited (no remaining rows).
                try:
                    self.cursor.execute(
                        "DELETE FROM us_portfolio_adjustment_log WHERE ticker = ? AND account_key = ?",
                        (ticker, account_key)
                    )
                except Exception as e:
                    logger.debug(f"{ticker} Cleanup adjustment log skipped: {e}")

            for legacy_holding_id in legacy_holding_ids:
                self._mirror_position_closed(
                    legacy_holding_id=legacy_holding_id,
                    account_key=account_key,
                    exit_price=current_price,
                    realized_pnl_pct=profit_rate,
                    exit_kind=_exit_kind,
                    closed_at=now,
                )
            self.conn.commit()
            try:  # B3 all-entries SHADOW: fail-open, never affects the sell
                from observability.b3_ae_capture import capture_exit as _b3_ae_exit
                _b3_ae_exit(market="US", account_key=account_key,
                            position_ids=[legacy_position_id("US", i) for i in legacy_holding_ids],
                            exit_price=current_price, reason=sell_reason)
            except Exception as b3_error:  # noqa: BLE001 - SHADOW must never affect the trade
                logger.warning("[B3_AE] capture unavailable: %s", b3_error)
            try:
                if stock_data.get("_oneil_owned_exit"):
                    from prism_core.oneil_routing import mark_owned_strategy_exit
                    mark_owned_strategy_exit(stock_data)
            except Exception:
                logger.warning("[ONEIL] strategy exit committed; execution marker retry required")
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
                    "[CONTEXT_LEDGER][US] exit snapshot skipped: %s",
                    context_error,
                )

            # Keep stored whole days unchanged; show sub-day elapsed time in notices.
            # This simulator record does not confirm broker fills or realized P&L.
            from prism_core.runner_hold import public_reason, sell_message_line
            from prism_core.sell_message import allocation_after_adds, holding_text, plain_reason, return_line
            message = f"📉 매도: {company_name}({ticker})\n" \
                      f"매수가: ${buy_price:,.2f}\n" \
                      f"매도가: ${current_price:,.2f}\n" \
                      f"{return_line(profit_rate, scenario_json, label='수익률(전략 기준)')}\n" \
                      "시뮬레이터 가격 기준이며 증권사 확정 실현손익이 아닙니다\n" \
                      f"보유기간: {holding_text(holding_period)}\n" \
                      f"매도이유: {plain_reason(public_reason(sell_reason), sell_price=current_price, market='US')}"
            _alloc = allocation_after_adds(scenario_json, profit_rate=profit_rate, market="US")
            if _alloc:
                message += "\n" + _alloc
            _runner_line = sell_message_line(scenario_json, language="ko")
            if _runner_line:
                message += "\n" + _runner_line
            from prism_core.reentry_v3_live import holding_tag
            _reentry_line = holding_tag(scenario_json, "US", language="ko")
            if _reentry_line:
                message += "\n" + _reentry_line.rstrip("\n")

            # Add trigger win rate
            trigger_type = stock_data.get('trigger_type', '')
            trigger_win_rate = self._get_trigger_win_rate(trigger_type)
            if trigger_win_rate:
                message += f"\n{trigger_win_rate}"

            self._msg_types.append("analysis")
            self.message_queue.append(message)
            logger.info(f"{ticker} ({company_name}) sell complete (return: {profit_rate:.2f}%)")

            # Create trading journal entry (if enabled)
            async def write_journal():
                if self.enable_journal and self.journal_manager:
                    try:
                        from prism_core.micro_split_live import journal_stock_data
                        await self.journal_manager.create_entry(
                            # Recorded (cost-weighted) entry and fresh scenario, same as us_trading_history.
                            stock_data=journal_stock_data(stock_data, buy_price=buy_price, scenario=scenario_json,
                                                          stop_changes=_stop_changes),
                            sell_price=current_price,
                            profit_rate=profit_rate,
                            holding_days=holding_days,
                            sell_reason=sell_reason
                        )
                        logger.info(f"US Journal entry created for {ticker}")
                    except Exception as journal_err:
                        logger.warning(f"Failed to create US journal entry: {journal_err}")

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

    @defer_exit_capture
    async def update_holdings(self, *, raise_on_error: bool = False) -> List[Dict[str, Any]]:
        """
        Update holdings information and make sell decisions.

        Args:
            raise_on_error: Propagate incomplete reviews to batch BUY admission.

        Returns:
            List[Dict]: List of sold stock information
        """
        effects = effects_for(self, "update_holdings")
        if effects is None:
            require_execution_runtime(self)
        journals: list = []
        try:
            logger.info("Starting US holdings update")

            # 매도 판단에 쓸 '현재' 시장 레짐을 사이클당 1회 계산(OpenAI 무관).
            # _fallback_sell_decision 이 self._live_regime_cache 로 참조한다.
            self._live_regime_cache = self._get_live_regime_safe()

            # Query holdings list
            # id included for pyramiding (#288): enables per-row delete and
            # fractional-sell quantity computation for multi-row tickers.
            self.cursor.execute(
                """SELECT id, ticker, company_name, buy_price, buy_date, current_price,
                   scenario, target_price, stop_loss, last_updated,
                   trigger_type, trigger_mode, sector, account_key, account_name
                   FROM us_stock_holdings
                   WHERE account_key = ?""",
                (self._account_scope()[0],)
            )
            holdings = [dict(row) for row in self.cursor.fetchall()]

            if not holdings:
                logger.info("No US holdings")
                return []

            sold_stocks = []

            # Pyramiding (#288) FIX 2 — in-pass over-sell guard (mirror of KR):
            # snapshot the ticker's total broker qty ONCE per pass and distribute
            # from (snapshot - already_ordered), so unfilled limit/reserved orders
            # cannot cause an over-sell on later iterations of the same ticker.
            pass_total_qty: Dict[str, int] = {}   # ticker -> snapshot total qty
            pass_sold_qty: Dict[str, int] = {}    # ticker -> cumulative ordered qty
            # FIX 1 — tickers already FULL-exited this pass (all rows sold at once
            # because the order had to be queued). Their remaining DB rows were
            # already removed, so skip them when the loop reaches them.
            fully_exited_tickers: set = set()

            from prism_core import runner_hold_live

            async def _review(stock):
                ticker = stock.get('ticker')
                # Query current stock price
                current_price = effects.quote(ticker) if effects is not None else await self._get_current_stock_price(ticker)

                if current_price <= 0:
                    old_price = stock.get('current_price', 0)
                    logger.warning(f"{ticker} current price query failed, using last: ${old_price:.2f}")
                    current_price = old_price

                stock['current_price'] = current_price

                # Runner hold rule (prism_core/runner_hold.py): detect/persist the runner and its
                # breakeven stop first; a verified runner exit sells deterministically, and any other
                # sell of a protected runner is turned into a hold after the decision.
                runner_exit = None
                if effects is None:
                    runner_exit = await runner_hold_live.review_holding(self, "US", stock, logger=logger)
                if runner_exit:
                    return runner_exit, True, runner_exit
                # Analyze sell decision
                should_sell, sell_reason = await self._analyze_sell_decision(stock)
                if effects is None:
                    should_sell, sell_reason = runner_hold_live.guard_result(
                        self, "US", stock, should_sell, sell_reason, logger=logger)
                return runner_exit, should_sell, sell_reason

            # Each review is a slow, independent LLM call (2026-10-14: 6 holdings took 21 min
            # one by one), so decide them concurrently; orders below still run in holding order.
            # Isolated replays (effects) stay sequential to keep their event order.
            semaphore = asyncio.Semaphore(US_TRADING_ANALYSIS_CONCURRENCY if effects is None else 1)

            async def _bounded_review(stock):
                async with semaphore:
                    return await _review(stock)

            logger.info("US sell review: %s holdings, concurrency=%s",
                        len(holdings), US_TRADING_ANALYSIS_CONCURRENCY if effects is None else 1)
            reviews = await asyncio.gather(*(_bounded_review(stock) for stock in holdings))

            oneil_observations = []
            for stock, (runner_exit, should_sell, sell_reason) in zip(holdings, reviews):
                ticker = stock.get('ticker')
                company_name = stock.get('company_name')

                # FIX 1: skip rows whose ticker was already fully exited this pass.
                if ticker in fully_exited_tickers:
                    logger.info(f"{ticker} already fully exited this pass — skipping remaining row")
                    continue

                current_price = stock['current_price']
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if effects is None:  # observation only: every review, hold or sell, in time order
                    try:
                        from observability.holding_decisions import emit_holding_evaluation
                        emit_holding_evaluation("US", stock, should_sell, sell_reason,
                                                source="runner_exit" if runner_exit else "sell_review")
                    except Exception:  # noqa: BLE001 - observation must never affect a sell decision
                        logger.debug("holding evaluation event skipped")

                if should_sell:
                    acct_key = stock.get("account_key")

                    # ── Layer 2: fresh holding re-check (cross-cycle stale-snapshot guard) ──
                    # update_holdings iterates a holdings snapshot taken at pipeline
                    # start (~40 min earlier). A concurrent intraday loop
                    # (hardstop_seller / trend_exit_seller — 구 loop_a_hardstop/loop_b_trend_exit — both */10 on cron) may have
                    # already closed this position minutes ago. Re-read the live DB row
                    # right before acting; if it is gone, abort THIS ticker entirely —
                    # no real order, NO signal publish, no journal — so subscribers never
                    # receive a duplicate/ghost SELL.
                    # Incident 2026-07-01: hardstop (구 loop_a) stop-sold MU 23:50 (+published SELL),
                    # then the batch re-hit the same stop off its stale snapshot 23:54,
                    # its real sell no-op'd ("not found in portfolio") yet it still
                    # published a 2nd SELL 23:55. This guard closes that gap at the source.
                    self.conn.commit()  # end any read snapshot so other-process commits are visible (WAL)
                    if get_us_existing_position_for_ticker(
                        self.cursor, ticker, account_key=acct_key
                    ).get("row_count", 0) == 0:
                        logger.warning(
                            f"[LAYER2][US] {ticker} already closed by another cycle "
                            f"(stale snapshot) — skipping sell + signal publish"
                        )
                        continue
                    # ── end Layer 2 guard ──

                    if effects is not None:
                        effects.observe("broker_window", status="NOT_APPLICABLE_NO_ORDER", ticker=ticker)
                        current_price = effects.quote(ticker)
                        applied = effects.record_exit(ticker=ticker, price=current_price, sell_reason=sell_reason)
                        effects.observe("strategy_exit", status="RECORDED" if applied else "REPLAYED", ticker=ticker)
                        if applied:
                            sold_stocks.append({"ticker": ticker, "company_name": company_name,
                                "buy_price": stock["buy_price"], "sell_price": current_price,
                                "profit_rate": (current_price / stock["buy_price"] - 1) * 100,
                                "reason": sell_reason, "account_execution_status": "UNKNOWN"})
                        continue

                    # Pyramiding (#288): compute remaining row count N for this
                    # (ticker, account) BEFORE any DB row is deleted by sell_stock.
                    remaining_rows = get_us_existing_position_for_ticker(
                        self.cursor, ticker, account_key=acct_key
                    ).get("row_count", 1)

                    # FIX 1: decide the execution plan. A fractional (N>1) order
                    # that would be QUEUED for the pending-order batch must NOT be
                    # sent as a partial (the queue drops the quantity and later
                    # full-liquidates the broker position). In that case do a FULL
                    # position exit instead: sell the whole holding once and delete
                    # ALL rows for the ticker so DB and broker stay consistent.
                    will_queue = False
                    if remaining_rows > 1 and current_price > 0:
                        try:
                            async with ExecutionService.us(account_name=stock.get("account_name")) as _probe:
                                # Order gets queued when market is closed AND the
                                # reserved-order window is unavailable (pre-10:00 KST).
                                will_queue = (not _probe.is_market_open()) and (not _probe.is_reserved_order_available())
                        except Exception as probe_err:
                            logger.warning(f"{ticker} could not probe order window ({probe_err}); assuming will_queue=True (safe full-exit)")
                            will_queue = True

                    plan = decide_us_sell_plan(remaining_rows, will_queue)
                    logger.info(f"{ticker} sell plan: {plan} (remaining_rows={remaining_rows}, will_queue={will_queue})")

                    # Portion of this position that this sell represents, so
                    # mirroring subscribers replicate a partial (pyramiding) exit
                    # instead of full-liquidating. Only a "fractional" plan sells
                    # part of the position; full_exit / single_full sell the whole
                    # (remaining) position → denominator 1 (unchanged behavior).
                    # Computed from plan/remaining_rows (always in scope here);
                    # sell_quantity is not defined on the current_price<=0 path.
                    sell_denominator = remaining_rows if plan == "fractional" else 1
                    row_fraction = None  # micro-split pyramid row: exact share of the position sold

                    # Delete from holding_decisions when selling
                    await self._delete_holding_decision(ticker)

                    if plan == "full_exit":
                        # Record P&L for EVERY remaining row at current price and
                        # delete them all (sell_stock deletes one row per call;
                        # the final call deletes the last row by ticker scope).
                        self.cursor.execute(
                            """SELECT id, ticker, company_name, buy_price, buy_date, current_price,
                               scenario, target_price, stop_loss, last_updated,
                               trigger_type, trigger_mode, sector, account_key, account_name
                               FROM us_stock_holdings
                               WHERE ticker = ? AND account_key = ?""",
                            (ticker, acct_key),
                        )
                        sibling_rows = [dict(r) for r in self.cursor.fetchall()]
                        sell_success = True
                        for sib in sibling_rows:
                            sib['current_price'] = current_price
                            ok = await self.sell_stock(sib, sell_reason, deferred_journals=journals)
                            sell_success = sell_success and ok
                        # Mark immediately (independent of KIS result) so the
                        # already-deleted sibling rows still in the in-memory
                        # `holdings` snapshot are skipped later this pass.
                        fully_exited_tickers.add(ticker)
                        logger.info(
                            f"{ticker} FULL-EXIT: closed {len(sibling_rows)} pyramid rows "
                            f"(queued order cannot carry a partial quantity)"
                        )
                    else:
                        sell_success = await self.sell_stock(stock, sell_reason, deferred_journals=journals)

                    if sell_success:
                        # Execute actual trading
                        trade_result = {'success': False, 'message': 'Trading not executed'}

                        # Only execute trading if we have a valid price
                        owned_exit = stock.get("_oneil_owned_exit") or (
                            plan == "full_exit" and any(row.get("_oneil_owned_exit") for row in sibling_rows))
                        if current_price > 0 and not owned_exit:
                            closed_rows = (
                                sibling_rows if plan == "full_exit" else [stock]
                            )
                            closed_legacy_ids = [row["id"] for row in closed_rows]
                            expected_position_ids = sorted(
                                legacy_position_id("US", row_id)
                                for row_id in closed_legacy_ids
                            )
                            try:
                                async with ExecutionService.us(
                                    account_name=stock.get("account_name"),
                                    db_path=self.db_path,
                                ) as trading:
                                    # Determine sell quantity.
                                    # FIX 1: full_exit -> quantity=None (sell whole position).
                                    # FIX 2: fractional -> distribute from a per-pass snapshot
                                    # (snapshot - already_ordered) so unfilled orders cannot over-sell.
                                    sell_quantity = None
                                    # The FINAL row of a ticker already split THIS pass
                                    # (plan flips to "single_full" at remaining_rows==1) must also
                                    # sell from the snapshot remainder, NOT re-query the broker —
                                    # otherwise unfilled earlier limit orders make get_holding_quantity
                                    # return the full position and the last row over-sells (#288 FIX 2).
                                    if plan == "fractional" or (ticker in pass_total_qty and plan == "single_full"):
                                        if ticker not in pass_total_qty:
                                            pass_total_qty[ticker] = await asyncio.to_thread(
                                                trading.get_holding_quantity, ticker
                                            )
                                            pass_sold_qty[ticker] = 0
                                        available = pass_total_qty[ticker] - pass_sold_qty[ticker]
                                        # Equal split for legacy rows; a micro-split pyramid row sells its own
                                        # ledger shares, never another row's (prism_core.loop_row_split).
                                        from prism_core.loop_row_split import batch_row_sell_quantity
                                        sell_quantity, row_reason, row_denominator, row_fraction = (
                                            batch_row_sell_quantity(self.cursor, "US", stock, available, remaining_rows))
                                        pass_sold_qty[ticker] += sell_quantity
                                        if plan == "fractional":
                                            sell_denominator = row_denominator
                                        logger.info(
                                            f"{ticker} pyramiding fractional sell: {sell_quantity} shares "
                                            f"(available {available} of snapshot {pass_total_qty[ticker]}, "
                                            f"remaining rows={remaining_rows}, reason={row_reason})"
                                        )
                                    # plan == "full_exit" -> sell_quantity stays None (full position);
                                    # the ticker was already added to fully_exited_tickers above.
                                    # Pass limit_price for reserved orders (required for US market)
                                    # If limit_price is 0, trading module will use MOO (Market On Open)
                                    source_position_id = ",".join(
                                        expected_position_ids
                                    )
                                    order_intent = OrderIntent.create(
                                        market="US",
                                        account_id=stock.get("account_key") or stock.get("account_name") or "default",
                                        symbol=ticker,
                                        side="sell",
                                        order_style="smart",
                                        source="us_batch",
                                        source_position_id=source_position_id,
                                        quantity=sell_quantity,
                                        limit_price=current_price,
                                        decision_price=current_price,
                                        reason=sell_reason,
                                    )
                                    trade_result = await trading.execute_sell(
                                        ticker=ticker,
                                        limit_price=current_price,
                                        quantity=sell_quantity,
                                        intent=order_intent,
                                    )

                                persisted_intent_id = trade_result.get("intent_id")
                                if persisted_intent_id:
                                    self._link_position_exit_intent(
                                        legacy_holding_id=closed_legacy_ids[0],
                                        account_key=stock.get("account_key"),
                                        intent_id=persisted_intent_id,
                                        expected_position_ids=expected_position_ids,
                                    )

                                if trade_result['success']:
                                    logger.info(f"Actual sell successful: {trade_result['message']}")
                                else:
                                    logger.error(f"Actual sell failed: {trade_result['message']}")
                            except OrderOutcomeUnknown as trade_err:
                                self._link_position_exit_intent(
                                    legacy_holding_id=closed_legacy_ids[0],
                                    account_key=stock.get("account_key"),
                                    intent_id=trade_err.intent_id,
                                    expected_position_ids=expected_position_ids,
                                )
                                logger.warning(
                                    f"Trading outcome unknown: {trade_err}"
                                )
                            except Exception as trade_err:
                                logger.warning(f"Trading execution skipped: {trade_err}")
                        else:
                            logger.warning(f"Skipping actual sell for {ticker}: invalid current_price ({current_price})")

                        # [Optional] Publish sell signal via Redis Streams
                        # Auto-skipped if Redis not configured (requires UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN)
                        try:
                            from messaging.redis_signal_publisher import publish_sell_signal
                            profit_rate = ((current_price - stock.get('buy_price', 0)) / stock.get('buy_price', 0) * 100) if stock.get('buy_price', 0) > 0 else 0
                            await publish_sell_signal(
                                ticker=ticker,
                                company_name=company_name,
                                price=current_price,
                                buy_price=stock.get('buy_price', 0),
                                profit_rate=profit_rate,
                                sell_reason=sell_reason,
                                trade_result=trade_result,
                                market="US",
                                sell_denominator=sell_denominator,
                                sell_fraction=row_fraction,
                            )
                        except Exception as signal_err:
                            logger.warning(f"Sell signal publish failed (non-critical): {signal_err}")

                        # [Optional] Publish sell signal via GCP Pub/Sub
                        # Auto-skipped if GCP not configured (requires GCP_PROJECT_ID, GCP_PUBSUB_TOPIC_ID)
                        try:
                            from messaging.gcp_pubsub_signal_publisher import publish_sell_signal as gcp_publish_sell_signal
                            profit_rate = ((current_price - stock.get('buy_price', 0)) / stock.get('buy_price', 0) * 100) if stock.get('buy_price', 0) > 0 else 0
                            await gcp_publish_sell_signal(
                                ticker=ticker,
                                company_name=company_name,
                                price=current_price,
                                buy_price=stock.get('buy_price', 0),
                                profit_rate=profit_rate,
                                sell_reason=sell_reason,
                                trade_result=trade_result,
                                market="US",
                                sell_denominator=sell_denominator,
                                sell_fraction=row_fraction,
                            )
                        except Exception as signal_err:
                            logger.warning(f"GCP sell signal publish failed (non-critical): {signal_err}")

                        # Report sold rows. For a full_exit, every closed pyramid
                        # row is reported (so the sell count matches reality);
                        # otherwise just the single row that triggered the sell.
                        _exited_rows = sibling_rows if plan == "full_exit" else [stock]
                        for _row in _exited_rows:
                            _bp = _row.get('buy_price', 0)
                            sold_stocks.append({
                                "ticker": ticker,
                                "company_name": _row.get('company_name', company_name),
                                "buy_price": _bp,
                                "sell_price": current_price,
                                "profit_rate": ((current_price - _bp) / _bp * 100) if _bp > 0 else 0,
                                "reason": sell_reason,
                                "account_name": _row.get("account_name"),
                                "account_label": self._safe_account_log_label(
                                    {
                                        "name": _row.get("account_name"),
                                        "account_key": _row.get("account_key"),
                                    }
                                ),
                            })
                else:
                    # Save holding decision when not selling
                    await self._save_holding_decision(ticker, current_price, should_sell, sell_reason, stock)

                    # Update current price
                    if effects is not None:
                        current_price = effects.quote(ticker)
                        applied = effects.record_mark(ticker=ticker, price=current_price)
                        effects.observe("strategy_mark", status="RECORDED" if applied else "REPLAYED", ticker=ticker)
                        continue
                    self.cursor.execute(
                        """UPDATE us_stock_holdings
                           SET current_price = ?, last_updated = ?
                           WHERE ticker = ? AND account_key = ?""",
                        (current_price, now, ticker, stock.get("account_key"))
                    )
                    self.conn.commit()
                    oneil_observations.append(oneil_holding_observation(
                        position_id=f"legacy:US:{stock['id']}", price=current_price,
                        scenario=stock.get("scenario"), source="us_regular_holdings",
                    ))
                    logger.info(f"{ticker} ({company_name}) price updated: ${current_price:.2f} ({sell_reason})")

            # Finish all sell/protection decisions before optional tape I/O.
            for observation in oneil_observations:
                if observation is not None:
                    await asyncio.to_thread(capture_oneil_holding, observation)
            return sold_stocks

        except EffectsFailure:
            raise
        except Exception as e:
            logger.error(f"Error updating holdings: {str(e)}")
            if effects is not None:
                raise EffectsFailure("Isolated holdings review did not complete") from None
            logger.error(traceback.format_exc())
            if raise_on_error:
                raise
            return []
        finally:
            # Every sell order of this pass is out; the buy review that follows still sees these journals.
            for write_journal in journals:
                await write_journal()

    async def generate_report_summary(self) -> str:
        """
        Generate holdings and profit statistics summary.

        Returns:
            str: Summary message
        """
        try:
            # Query holdings
            self.cursor.execute(
                """SELECT ticker, company_name, buy_price, current_price, buy_date,
                   scenario, target_price, stop_loss, sector
                   FROM us_stock_holdings
                   WHERE account_key = ?""",
                (self._account_scope()[0],)
            )
            holdings = [dict(row) for row in self.cursor.fetchall()]

            # Calculate total profit from trading history
            # Half-slot pilots / partial owned campaigns count by the slot fraction they occupied.
            self.cursor.execute("SELECT profit_rate, scenario FROM us_trading_history WHERE account_key = ?", (self._account_scope()[0],))
            total_profit = weighted_profit_sum((row[0], row[1]) for row in self.cursor.fetchall())
            from prism_core import season as season3
            s3 = season3.season3_active()
            if s3:
                self.cursor.execute("SELECT profit_rate, buy_date FROM us_trading_history WHERE account_key = ? AND sell_date >= ?",
                                    (self._account_scope()[0], season3.SEASON3_START))
                s3_stats, s3_carried = season3.season3_trade_stats((row[0], row[1]) for row in self.cursor.fetchall())

            # Number of trades
            self.cursor.execute("SELECT COUNT(*) FROM us_trading_history WHERE account_key = ?", (self._account_scope()[0],))
            total_trades = self.cursor.fetchone()[0] or 0

            # Number of successful trades
            self.cursor.execute("SELECT COUNT(*) FROM us_trading_history WHERE account_key = ? AND profit_rate > 0", (self._account_scope()[0],))
            successful_trades = self.cursor.fetchone()[0] or 0

            # Generate message (Korean as default - same as Korean stock version)
            message = f"📊 프리즘 US 시뮬레이터 | 실시간 포트폴리오 ({datetime.now().strftime('%Y-%m-%d %H:%M')})\n\n"
            if s3:
                message += "시즌3 · 가상 운용 기록(실계좌와 다를 수 있음)\n\n"

            # 1. Portfolio summary
            from prism_core.micro_split_live import allocation_line, capacity_message, used_slots
            _used = used_slots([h.get("scenario") for h in holdings or []])
            from prism_core.runner_hold import local_today as runner_local_today
            from prism_core.runner_hold import message_line as runner_message_line
            from prism_core.reentry_v3_live import holding_tag as reentry_holding_tag
            runner_today = runner_local_today("US", datetime.now().astimezone()).isoformat()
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
                    target_price = stock.get('target_price', 0)
                    stop_loss = stock.get('stop_loss', 0)
                    scenario_str = stock.get('scenario', '{}')

                    # Extract sector information from scenario
                    sector = "알 수 없음"
                    try:
                        if isinstance(scenario_str, str):
                            scenario_data = json.loads(scenario_str)
                            sector = scenario_data.get('sector', '알 수 없음')
                    except Exception:
                        sector = stock.get('sector', '알 수 없음')

                    # Update sector count
                    sector_counts[sector] = sector_counts.get(sector, 0) + 1

                    profit_rate = ((current_price - buy_price) / buy_price) * 100 if buy_price > 0 else 0
                    arrow = "⬆️" if profit_rate > 0 else "⬇️" if profit_rate < 0 else "➖"

                    buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S") if buy_date else datetime.now()
                    days_passed = (datetime.now() - buy_datetime).days

                    message += f"- {company_name}({ticker}) [{sector}]\n"
                    message += f"  매수가: ${buy_price:,.2f} / 현재가: ${current_price:,.2f}\n"
                    message += (f"  손절가: ${stop_loss:,.2f}\n" if s3
                                else f"  목표가: ${target_price:,.2f} / 손절가: ${stop_loss:,.2f}\n")
                    message += f"  수익률: {arrow} {profit_rate:.2f}% / 보유기간: {days_passed}일\n"
                    message += allocation_line(scenario_str, profit_rate=profit_rate, current_price=current_price,
                                               market="US", language="ko", indent="  ")
                    message += runner_message_line(scenario_str, today=runner_today, indent="  ")
                    message += reentry_holding_tag(scenario_str, "US", indent="  ", language="ko")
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
                message += await portfolio_text("US", self._get_current_stock_price, len(holdings or []),
                                                total_trades, successful_trades)
            except Exception as _inverse_error:
                logger.warning(f"inverse lane portfolio block skipped: {_inverse_error}")

            if s3:
                message += season3.trade_stats_block(s3_stats, s3_carried)
                message += season3.SIMULATOR_DISCLAIMER
            else:
                # 3. Trading history statistics
                message += "🔸 매매 이력 통계\n"
                message += f"- 총 거래 건수: {total_trades}건\n"
                message += f"- 수익 거래: {successful_trades}건\n"
                message += f"- 손실 거래: {total_trades - successful_trades}건\n"

                if total_trades > 0:
                    message += f"- 승률: {(successful_trades / total_trades * 100):.2f}%\n"
                else:
                    message += "- 승률: 0.00%\n"

                message += f"- 누적 수익률: {total_profit:.2f}%\n\n"

                # 4. Enhanced Disclaimer
                message += "📝 주의사항:\n"
                message += "- 본 리포트는 AI 기반 시뮬레이션 결과이며 실제 매매와 무관합니다.\n"
                message += "- 본 정보는 참고용이며, 투자 결정과 책임은 전적으로 투자자에게 있습니다.\n"
                message += "- 본 채널은 종목 추천 및 매매 방이 아닙니다."

            return message

        except Exception as e:
            logger.error(f"Error generating report summary: {str(e)}")
            return f"Error generating report: {str(e)}"

    def _queue_existing_holding_decision(
        self, analysis_result: Dict[str, Any], reason: str
    ) -> None:
        """Surface a candidate decision even when an existing holding blocks entry."""
        ticker = analysis_result.get("ticker", "")
        company_name = analysis_result.get("company_name", ticker)
        current_price = analysis_result.get("current_price", 0)
        scenario = analysis_result.get("scenario", {}) or {}
        rationale = scenario.get("rationale") or "기존 보유분을 유지하며 추가 진입하지 않습니다."
        message = (
            f"ℹ️ 추가매수 보류: {company_name}({ticker})\n"
            f"현재가: ${current_price:,.2f}\n"
            "결정: 기존 보유 유지 (추가매수 없음)\n"
            f"보류 사유: {reason}\n"
            f"분석 의견: {rationale}"
        )
        self._msg_types.append("analysis")
        self.message_queue.append(message)

    async def process_reports(self, pdf_report_paths: List[str]) -> Tuple[int, int]:
        """
        Process analysis reports and make buy/sell decisions.

        Args:
            pdf_report_paths: List of PDF analysis report file paths

        Returns:
            Tuple[int, int]: Buy count, sell count
        """
        effects = effects_for(self, "process_reports")
        if effects is None:
            require_execution_runtime(self)
        try:
            logger.info(f"Processing {len(pdf_report_paths)} US reports")

            if not self.account_configs:
                logger.warning("No accounts configured. Skipping buy/sell execution.")
                return 0, 0

            if not self.active_account:
                self._set_active_account(self.account_configs[0])

            buy_count = 0
            sell_count = 0
            signaled_tickers: set[str] = set()
            analysis_states: list[dict[str, Any]] = []
            reviewed_accounts = []

            # Complete every account's risk exits before starting costly BUY LLMs.
            for account in self.account_configs:
                self._set_active_account(account)
                try:
                    sold_stocks = await self.update_holdings(raise_on_error=True)
                except EffectsFailure:
                    raise
                except Exception:
                    logger.exception("US sell review failed account=%s; skipping its buys",
                                     self._safe_account_log_label(account))
                    continue
                reviewed_accounts.append(account)
                sell_count += len(sold_stocks)
                logger.info("US sell review complete account=%s sold=%s",
                            self._safe_account_log_label(account), len(sold_stocks))
            # Shared BUY context always belongs to the primary account.
            self._set_active_account(self.account_configs[0])

            concurrency = max(
                1,
                min(US_TRADING_ANALYSIS_CONCURRENCY, len(pdf_report_paths) or 1),
            )
            semaphore = asyncio.Semaphore(concurrency)

            async def _run_core(path: str) -> tuple[str, Dict[str, Any]]:
                async with semaphore:
                    try:
                        return path, await self._analyze_report_core(path)
                    except Exception as error:  # noqa: BLE001 — isolate one candidate
                        logger.error(
                            "Parallel US core analysis failed: %s (%s)",
                            path,
                            type(error).__name__,
                        )
                        return path, {"success": False, "error": str(error)}

            logger.info(
                "Parallel US buy-analysis pre-pass: %s reports, concurrency=%s",
                len(pdf_report_paths),
                concurrency,
            )
            core_pairs = await asyncio.gather(
                *(_run_core(path) for path in pdf_report_paths)
            )
            core_results = dict(core_pairs)

            for pdf_report_path in pdf_report_paths:
                analysis_result = core_results[pdf_report_path]
                if not analysis_result.get("success", False):
                    if effects is not None:
                        effects.observe("analysis_failure", status="CASE_INCOMPLETE")
                        raise EffectsFailure("Isolated BUY analysis failed")
                    logger.error(
                        f"[ANALYSIS_FAILED] Report analysis skipped "
                        f"({analysis_result.get('ticker', '?')}/{analysis_result.get('company_name', '?')}): "
                        f"{analysis_result.get('error')} — {pdf_report_path}"
                    )
                    continue
                analysis_states.append(
                    {
                        "analysis": analysis_result,
                        "report_path": pdf_report_path,
                        "traded": False,
                        "should_save_watchlist": False,
                        "skip_reason": None,
                        "held_skip_reason": None,
                    }
                )

            for account in reviewed_accounts:
                self._set_active_account(account)
                label = self._safe_account_log_label(account)
                logger.info(f"Processing US reports for account {label}")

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

                    if analysis_result.get("decision") == "entry":
                        # Independent of KIS; never use saved analysis prices for
                        # account-specific gates or the simulator entry ledger.
                        try:
                            current_price = effects.quote(ticker) if effects is not None else await self._refresh_buy_quote(ticker)
                            scenario = apply_buy_scenario_contract(
                                scenario, market="US", entry_price=current_price
                            )
                            now = time.monotonic()
                            logger.info(
                                "[BUY_QUOTE][US] ticker=%s context_age_s=%s "
                                "analysis_quote_retrieval_age_s=%s fresh_price=%s "
                                "exchange_quote_age=unknown",
                                ticker,
                                now - analysis_result["context_started_at"] if "context_started_at" in analysis_result else None,
                                now - analysis_result["analysis_quote_at"] if "analysis_quote_at" in analysis_result else None,
                                current_price,
                            )
                        except EffectsFailure:
                            raise
                        except Exception as quote_error:
                            logger.warning("[BUY_QUOTE][US] skipping %s: %s", ticker, quote_error)
                            continue

                    # Pyramiding (#288): allow an additional independent entry for a
                    # held ticker only when the strong-bull add-gate passes. Otherwise
                    # keep the legacy skip. Computed per active account.
                    is_add = False
                    if effects is None:
                        from prism_core.oneil_routing import route_owned_entry
                        if await route_owned_entry(self, account, ticker):
                            state["held_skip_reason"] = "Adaptive owned campaign is managed by its execution worker"
                            continue
                    if await self._is_ticker_in_holdings(ticker):
                        # Post-FTD 파일럿 윈도우: 중복매수(피라미딩) 동결. sim/real 공통 매수 전에
                        # 차단해 시뮬레이터/실주문이 동일하게 스킵된다. fail-open: 예외 시 기존 로직.
                        _pilot_freeze = False
                        try:
                            _rp_pilot = self._regime_policy_mod()
                            if _rp_pilot is not None:
                                _pilot_freeze = _rp_pilot.pilot_reexposure_active("us")
                        except Exception:
                            _pilot_freeze = False
                        if _pilot_freeze:
                            logger.info(f"[PULSE_PILOT] 중복매수 동결: {ticker} ({company_name}) already in holdings")
                            from prism_core import pyramid_ledger
                            pyramid_ledger.emit_gate(self, market="US", ticker=ticker, stage="gate", allowed=False,
                                                     reason="PILOT_FREEZE", current_price=current_price,
                                                     decision_id=source_decision_id)
                            state["held_skip_reason"] = state["held_skip_reason"] or (
                                "기존 보유 종목이며 파일럿 정책에 따라 추가매수를 동결했습니다."
                            )
                            continue
                        acct_key = self._account_scope()[0]
                        existing = get_us_existing_position_for_ticker(self.cursor, ticker, account_key=acct_key)
                        allowed, gate_reason = evaluate_us_pyramid_add_gate(
                            market_condition=scenario.get("market_condition", ""),
                            existing_avg_buy_price=existing.get("avg_buy_price", 0.0),
                            current_price=current_price,
                            existing_row_count=existing.get("row_count", 0),
                            ownership=existing.get("pyramid_ownership"),
                        )
                        from prism_core import pyramid_ledger
                        pyramid_ledger.emit_gate(self, market="US", ticker=ticker, stage="gate", allowed=allowed,
                                                 reason=gate_reason, existing=existing, current_price=current_price,
                                                 regime=scenario.get("_deterministic_market_regime"),
                                                 decision_id=source_decision_id)
                        if not allowed:
                            logger.info(f"Skipping stock in holdings: {ticker} — add gate blocked: {gate_reason}")
                            state["held_skip_reason"] = state["held_skip_reason"] or (
                                f"기존 보유 종목이며 추가매수 조건을 충족하지 못했습니다 ({gate_reason})."
                            )
                            continue
                        logger.info(f"{ticker} pyramiding add gate passed: {gate_reason}")
                        is_add = True

                    current_slots = await self._get_current_slots_count()
                    scenario_slot_limit = _scenario_slot_limit(
                        scenario, hard_max=self.max_slots
                    )
                    # 2026-10-19: hard row cap unchanged; the AI cap is compared with slot-weighted usage.
                    weighted_slots = self._weighted_slots_if_capped(current_slots, scenario_slot_limit)
                    rows_full = self._rows_full(current_slots, scenario)
                    if rows_full or weighted_slots >= scenario_slot_limit:
                        # User-facing reason must NOT include the account label (leaks
                        # masked account number to broadcast channels). Keep detail in logs only.
                        reason = (
                            "Scenario max portfolio size reached "
                            f"({current_slots} holdings, {weighted_slots:.1f}/{scenario_slot_limit} slots)"
                        )
                        logger.info(
                            f"Purchase deferred: {company_name} ({ticker}) - "
                            f"scenario slots {current_slots} rows / {weighted_slots:.2f} weighted"
                            f"/{scenario_slot_limit} for {label}"
                        )
                        state["should_save_watchlist"] = True
                        state["skip_reason"] = state["skip_reason"] or reason
                        if not is_add:  # a new name crowded out: codes + row counts on candidate.evaluated
                            from prism_core import pyramid_ledger
                            state.setdefault("skip_detail", {
                                "skip_reason_codes": ["SLOT_FULL"], "slot_limit": (
                                    "MAX_SLOTS" if rows_full else "AI_CAP"),
                                **pyramid_ledger.slot_context(pyramid_ledger._account_rows(self, "US"), self.max_slots)})
                        continue

                    # Evaluate sector / score / decision independently so the displayed
                    # rejection reason matches the rationale in the same message,
                    # rather than short-circuiting on whichever cause the code checked first.
                    sector_diverse = await self._check_sector_diversity(sector, is_pyramiding_add=is_add)

                    buy_score = scenario.get("buy_score", 0)
                    min_score = _safe_number(scenario.get("min_score", 0))
                    llm_min_score = min_score
                    scenario.pop("regime_entry_policy", None)
                    floor_regime = None
                    pulse_state = None
                    rebound_pilot = False
                    entry_cash_amount = None
                    _rp = None

                    # 레짐 적응 하한선(env-gated REGIME_MIN_SCORE_FLOOR, 기본 on: entry_score_policy). 플래그 ON 시
                    # 약세장 하한(strong_bear 9 / bear·sideways 8)을 강제해 min_score 를 끌어올린다.
                    # 진입 게이트(아래 adjusted_score >= min_score)가 그대로 차단을 수행한다.
                    # 플래그 false = LLM min_score 그대로. fail-open: 레짐/모듈 로드 실패 시 LLM min_score 유지.
                    # prism-us/cores 섀도잉 회피: root cores/regime_policy.py 를 파일경로로 로드.
                    try:
                        _rp = self._regime_policy_mod()
                        if _rp is not None and _rp.regime_min_score_floor_enabled():
                            floor_regime = self._buy_floor_regime()
                            pulse_state = effects.market_pulse() if effects is not None else _rp.get_market_pulse_state("us")
                            _eff = _rp.effective_min_score(
                                min_score, floor_regime, pulse_state
                            )
                            if _eff > min_score:
                                logger.info(
                                    f"[REGIME_MIN_SCORE_FLOOR] {company_name}({ticker}) "
                                    f"min_score {min_score}->{_eff} "
                                    f"(regime={floor_regime}, pulse={pulse_state})"
                                )
                                min_score = _eff
                    except EffectsFailure:
                        raise
                    except Exception as _fe:
                        logger.warning(f"[REGIME_MIN_SCORE_FLOOR] fail-open, LLM min_score 유지: {_fe}")

                    score_adjustment = 0
                    adjustment_reasons = []
                    trigger_info = getattr(self, 'trigger_info_map', {}).get(ticker, {})
                    trigger_type = trigger_info.get('trigger_type', '')
                    if self.enable_journal and ticker:
                        score_adjustment, adjustment_reasons = self.get_score_adjustment(ticker, sector, trigger_type=trigger_type)
                        if score_adjustment != 0:
                            logger.info(
                                f"Journal score adjustment for {ticker}: {score_adjustment:+d} "
                                f"(reasons: {', '.join(adjustment_reasons)})"
                            )

                    score_parts = _effective_buy_score(
                        scenario, journal_adjustment=score_adjustment
                    )
                    macro_adjustment = score_parts["macro_adjustment"]
                    score_before_journal = (
                        score_parts["buy_score"] + macro_adjustment
                    )
                    adjusted_score = score_parts["effective_score"]
                    logger.info(
                        f"Buy score: {company_name} ({ticker}) - Original: {buy_score}, "
                        f"Macro: {macro_adjustment:+g}, Journal (reference only): {score_adjustment:+d}, "
                        f"Effective: {adjusted_score:g}, Min: {min_score:g}"
                    )

                    raw_decision = analysis_result.get("raw_decision", "")
                    normalized_decision = analysis_result.get("decision", "no_entry")
                    if raw_decision and raw_decision.lower() != normalized_decision:
                        logger.debug(f"Decision normalized: '{raw_decision}' -> '{normalized_decision}'")

                    if _rp is not None and floor_regime is not None:
                        rebound_pilot = _rp.is_rebound_pilot_entry(
                            adjusted_score,
                            llm_min_score,
                            floor_regime,
                            pulse_state,
                            normalized_decision,
                        )
                        if rebound_pilot:
                            entry_cash_amount = _rp.configured_entry_amount(
                                account, "us", 0.5
                            )
                            scenario = dict(scenario)
                            scenario["regime_entry_policy"] = {
                                "mode": "rebound_pilot",
                                "position_fraction": 0.5,
                                "cash_budget": entry_cash_amount,
                                "budget_semantics": "maximum_order_notional",
                                "regime": floor_regime,
                                "market_pulse": pulse_state,
                            }
                            analysis_result["scenario"] = scenario
                            logger.warning(
                                "[REGIME_REBOUND_PILOT] %s(%s) score=%s "
                                "min=%s position=50%% cash_amount=%s",
                                company_name,
                                ticker,
                                adjusted_score,
                                min_score,
                                entry_cash_amount,
                            )

                    # Micro-split entries (30-80% of a slot) need only score >= 5 in every regime
                    # (2026-10-02, same as KR); only when the fractional plan can really be built.
                    if getattr(self, "_no_order_effects", None) is None:
                        from prism_core import micro_split_live
                        min_score, scenario = micro_split_live.relaxed_min_score(
                            self, market="US", ticker=ticker, current_price=current_price, scenario=scenario,
                            min_score=min_score, is_add=is_add, rebound_pilot=rebound_pilot, logger=logger)
                        analysis_result["scenario"] = scenario

                    rationale = scenario.get("rationale", "") or ""
                    logger.info(
                        f"Scenario decision: {company_name} ({ticker}) - "
                        f"decision={normalized_decision!r}, sector_diverse={sector_diverse}, sector={sector!r}"
                    )
                    if rationale:
                        logger.info(f"Scenario rationale ({company_name}/{ticker}): {rationale[:300]}")

                    _buy_gate = {"allowed": False, "reason": "not an entry candidate"}
                    if normalized_decision == "entry":
                        _buy_gate = self._evaluate_production_buy_gate(
                            scenario,
                            current_price,
                            score_override=adjusted_score,
                            is_add=is_add,
                        )
                        if not _buy_gate.get("allowed"):
                            logger.warning(
                                "[BUY_GATE][US] %s(%s) blocked: %s",
                                company_name, ticker, _buy_gate.get("reason", "unknown"),
                            )

                    # Re-entry cooldown gate (SHADOW logs only; LIVE vetoes a churn
                    # re-entry — longer cooldown after a loss). Fresh entries only;
                    # pyramiding adds (is_add) are exempt.
                    _cd_block = False
                    if normalized_decision == "entry" and not is_add:
                        try:
                            from reentry_cooldown import reentry_block, COOLDOWN_LIVE, COOLDOWN_RISK_EXIT_LIVE
                            _account_key, _ = self._account_scope()
                            _cd = reentry_block(
                                "US", ticker, account_key=_account_key,
                                db_path=self.db_path, fail_closed=True,
                            )
                        except Exception as _cd_error:
                            logger.error("[REENTRY_COOLDOWN][US] check failed closed: %s", _cd_error)
                            _cd = {
                                "action": "BLOCK_CHECK_ERROR", "market": "US", "ticker": ticker,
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

                    scenario = dict(scenario)
                    scenario["_journal_influence_context"] = attach_deterministic_score_effect(
                        scenario.get("_journal_influence_context"),
                        score_before=score_before_journal,
                        score_after=adjusted_score,
                        min_score=min_score,
                        applied_adjustment=0,
                        adjustment_reasons=adjustment_reasons,
                        application_mode="PROMPT_ONLY",
                    )
                    scenario["_decision_context"] = {
                        "decision": normalized_decision,
                        "raw_decision": raw_decision,
                        "buy_score": buy_score,
                        "macro_adjustment": macro_adjustment,
                        "journal_adjustment": score_adjustment,
                        "adjusted_score": adjusted_score,
                        "min_score": min_score,
                        "gate_allowed": bool(_buy_gate.get("allowed")),
                        "gate_reason": _buy_gate.get("reason"),
                        "gate_findings": _buy_gate.get("findings") or [],
                        "sideways_from_bull": _buy_gate.get("sideways_from_bull"),
                        "extended_bull": _buy_gate.get("extended_bull"),
                        "index_return_120d": _buy_gate.get("index_return_120d"),
                        "index_vs_ma200": _buy_gate.get("index_vs_ma200"),
                        "bear_rally": _buy_gate.get("bear_rally"),
                        "index_ma200_change_20": _buy_gate.get("index_ma200_change_20"),
                        "sustained_bear": _buy_gate.get("sustained_bear"),
                        "cooldown_blocked": bool(_cd_block),
                        "sector_diverse": bool(sector_diverse),
                        "rebound_pilot": bool(rebound_pilot),
                        "slots_used": current_slots,
                        "slots_max": scenario_slot_limit,
                        "is_add": bool(is_add),
                    }
                    analysis_result["scenario"] = scenario

                    entry_eligible = (
                        normalized_decision == "entry"
                        and (adjusted_score >= min_score or rebound_pilot)
                        and sector_diverse
                        and not _cd_block
                        and _buy_gate.get("allowed", False)
                    )
                    if entry_eligible and not is_add:
                        observe_or_emit(self, emit_micro_split_shadow,
                            market="US",
                            ticker=ticker,
                            decision_id=source_decision_id,
                            account_id=str(account.get("account_key") or "default"),
                            unit_amount=account.get("buy_amount_usd"),
                            current_price=current_price,
                            regime=(
                                _buy_gate.get("effective_regime")
                                or floor_regime
                                or scenario.get("_deterministic_market_regime")
                                or scenario.get("market_condition")
                                or "unknown"
                            ),
                        )
                    if entry_eligible:
                        observe_or_emit(self, emit_trading_context,
                            "candidate.evaluated",
                            market="US",
                            ticker=ticker,
                            company_name=company_name,
                            decision_id=source_decision_id,
                            trigger_type=trigger_type,
                            trigger_mode=trigger_info.get("trigger_mode"),
                            scenario=scenario,
                            decision_context={
                                **scenario["_decision_context"],
                                "selected_for_entry": True,
                                "price": current_price,
                                **({'screening_quality_context': self._screening_quality_contexts[ticker]}
                                   if ticker in getattr(self, '_screening_quality_contexts', {}) else {}),
                            },
                            portfolio_context={
                                "slots_used": current_slots,
                                "slots_max": scenario_slot_limit,
                            },
                            entry_quality_context=_capture_entry_quality_context(
                                cursor=self.cursor,
                                scenario=scenario,
                                current_price=current_price,
                                trigger_type=trigger_type,
                            ),
                            source="us_batch_decision",
                            research_context=getattr(self, "_trend_research_snapshots", {}).get(ticker),
                        )
                        from observability.decision_inputs import emit_decision_inputs
                        emit_decision_inputs(self, market="US", ticker=ticker, decision_id=source_decision_id,
                                             scenario=scenario, current_price=current_price, decision="Enter",
                                             source="us_batch_decision")

                    if entry_eligible:
                        buy_count += await self._enter_eligible_candidate(
                            account=account, state=state, ticker=ticker, company_name=company_name,
                            current_price=current_price, scenario=scenario, analysis_result=analysis_result,
                            is_add=is_add, rebound_pilot=rebound_pilot, entry_cash_amount=entry_cash_amount,
                            rank_change_msg=rank_change_msg, source_decision_id=source_decision_id,
                            adjusted_score=adjusted_score, trigger_type=trigger_type, trigger_info=trigger_info,
                            scenario_slot_limit=scenario_slot_limit, signaled_tickers=signaled_tickers,
                            effects=effects,
                        )
                    else:
                        # Build a single reason string that lists ALL applicable causes,
                        # so the displayed reason matches the AI rationale shown in the
                        # same message (instead of short-circuiting on sector check first).
                        reason_parts = []
                        if normalized_decision != "entry":
                            reason_parts.append(f"AI judgment: {normalized_decision}")
                        if adjusted_score < min_score and not rebound_pilot:
                            reason_parts.append(
                                f"Insufficient score ({adjusted_score:g}/{min_score:g})"
                            )
                        if not sector_diverse:
                            from prism_core.sector_cap import sector_cap_note
                            cap_note = sector_cap_note(self, "us_stock_holdings", sector)
                            reason_parts.append(f"Sector concentration ({cap_note or sector})")
                        if normalized_decision == "entry" and not _buy_gate.get("allowed", False):
                            reason_parts.append(
                                f"Deterministic gate: {_buy_gate.get('reason', 'blocked')}"
                            )
                        if _cd_block:
                            reason_parts.append("Recent risk-exit re-entry cooldown")
                        reason = " / ".join(reason_parts) if reason_parts else "Other"
                        from prism_core.skip_reasons import decision_fields as _skip_fields
                        state.setdefault("skip_detail", _skip_fields(
                            ai_entry=normalized_decision == "entry",
                            score_below_min=adjusted_score < min_score and not rebound_pilot,
                            sector_blocked=not sector_diverse, gate=_buy_gate, cooldown=bool(_cd_block)))
                        logger.info(f"Purchase deferred: {company_name} ({ticker}) - {reason}")
                        state["should_save_watchlist"] = True
                        state["skip_reason"] = state["skip_reason"] or reason

            for state in analysis_states:
                if state["traded"]:
                    continue

                if state["held_skip_reason"] and not state["should_save_watchlist"]:
                    self._queue_existing_holding_decision(
                        state["analysis"], state["held_skip_reason"]
                    )
                    continue

                if not state["should_save_watchlist"]:
                    continue

                analysis_result = state["analysis"]
                scenario = analysis_result.get("scenario", {})
                decision = analysis_result.get("decision", "no_entry")
                from messaging.korean_trading_message import stored_skip_reason
                await self._save_watchlist_item(
                    ticker=analysis_result.get("ticker"),
                    company_name=analysis_result.get("company_name"),
                    current_price=analysis_result.get("current_price", 0),
                    buy_score=scenario.get("buy_score", 0),
                    min_score=scenario.get("min_score", 0),
                    decision=decision if decision != "entry" else "Skip",
                    skip_reason=stored_skip_reason(state["skip_reason"] or "Trade not executed", scenario),
                    scenario=scenario,
                    sector=analysis_result.get("sector", "Unknown"),
                    was_traded=False,
                    skip_detail=state.get("skip_detail"),
                )

            logger.info(f"Report processing complete - Bought: {buy_count}, Sold: {sell_count}")
            return buy_count, sell_count

        except EffectsFailure:
            raise
        except Exception as e:
            logger.error(f"Error processing reports: {str(e)}")
            if effects is not None:
                raise EffectsFailure("Isolated report processing did not complete") from None
            logger.error(traceback.format_exc())
            return 0, 0

    async def _enter_eligible_candidate(self, *, account, state, ticker, company_name, current_price, scenario,
                                        analysis_result, is_add, rebound_pilot, entry_cash_amount, rank_change_msg,
                                        source_decision_id, adjusted_score, trigger_type, trigger_info,
                                        scenario_slot_limit, signaled_tickers, effects, source="us_batch",
                                        lock_held=False, require_micro_plan=False):
        """Entry steps for a candidate that passed every decision gate (adaptive routing, micro-split
        sizing, strategy row, broker order with the fresh broker quote and gate, signal publish).
        Returns 1 when a strategy entry was recorded, else 0; ``state`` carries the batch's
        traded/skip bookkeeping.

        Factored out of process_reports without behaviour change so the re-entry v3 LIVE path
        (enter_reentry_candidate) reuses the exact batch entry pipeline. Runs under the market entry
        lock shared with re-entry v3 (prism_core/entry_lock.py; the batch waits up to 120s, then goes on
        as before). Virtual-account runs (effects is not None) never touch the real lock.
        require_micro_plan (re-entry only) never falls back to a full slot.
        """
        if not lock_held and effects is None:
            from prism_core.entry_lock import entry_lock
            async with entry_lock("US", timeout=120):
                return await self._enter_eligible_candidate(
                    account=account, state=state, ticker=ticker, company_name=company_name,
                    current_price=current_price, scenario=scenario, analysis_result=analysis_result, is_add=is_add,
                    rebound_pilot=rebound_pilot, entry_cash_amount=entry_cash_amount,
                    rank_change_msg=rank_change_msg, source_decision_id=source_decision_id,
                    adjusted_score=adjusted_score, trigger_type=trigger_type, trigger_info=trigger_info,
                    scenario_slot_limit=scenario_slot_limit, signaled_tickers=signaled_tickers, effects=effects,
                    source=source, lock_held=True, require_micro_plan=require_micro_plan)
        # is_add => pyramiding additional independent row (#288)
        if effects is not None:
            if is_add or await self._is_ticker_in_holdings(ticker):
                raise EffectsFailure("Existing strategy campaign requires explicit lifecycle transition")
            if await self._get_current_slots_count() >= scenario_slot_limit:
                raise EffectsFailure("Strategy slot capacity changed at entry boundary")
            # The same existing scenario and independent gates
            # above have run using the registered refreshed quote.
            applied = effects.record_entry(ticker=ticker, company_name=company_name,
                price=current_price, scenario=scenario, is_add=False)
            effects.observe("strategy_entry", status="RECORDED" if applied else "REPLAYED", ticker=ticker)
            state["traded"] = bool(applied)
            return int(applied)
        from prism_core.oneil_routing import route_initial
        owned_initial = await route_initial(self, account=account, ticker=ticker,
            company_name=company_name, scenario=scenario, current_price=current_price,
            report_path=state["report_path"], rank_change_msg=rank_change_msg)
        if owned_initial["handled"]:
            state["traded"] = owned_initial["strategy_recorded"]
            state["skip_reason"] = owned_initial["reason"]
            return int(owned_initial["strategy_recorded"])
        micro_plan = None
        from prism_core import micro_split_live, pyramid_ledger
        pyramid_row = bool(is_add) and micro_split_live.pyramid_rows_enabled()
        if (not is_add or pyramid_row) and not rebound_pilot:
            # Micro-split LIVE: B3 first allocation sizes the real order (legacy full slot if OFF/unavailable).
            # A pyramid row (flag on) is its own micro-split position, sized like a first entry without tilt.
            # Conviction tilt only for regular batch entries; re-entry v3 (require_micro_plan) passes none.
            if pyramid_row:
                def _pyramid_gate(ok, reason, allocation=None):
                    pyramid_ledger.emit_gate(
                        self, market="US", ticker=ticker, stage="sizing", allowed=ok, reason=reason,
                        existing=get_us_existing_position_for_ticker(self.cursor, ticker,
                                                                     account_key=self._account_scope()[0]),
                        current_price=current_price, regime=scenario.get("_deterministic_market_regime"),
                        planned_allocation=allocation, decision_id=source_decision_id)
                # Free-row reserve before sizing, so a blocked row never records an add plan.
                _row_ok, _row_reason = micro_split_live.pyramid_slot_check(
                    self, market="US", ticker=ticker, logger=logger,
                    regime=scenario.get("_deterministic_market_regime"))
                if not _row_ok:
                    _pyramid_gate(False, _row_reason)
                    state["skip_reason"] = state["skip_reason"] or "pyramid_row_blocked"
                    return 0
            micro_plan, micro_cash, scenario = micro_split_live.prepare_entry(
                self, market="US", ticker=ticker, current_price=current_price, scenario=scenario,
                decision_ref=scenario.get("_decision_id") or source_decision_id,
                account=account, logger=logger,
                trigger_type=None if (require_micro_plan or pyramid_row) else trigger_type,
                pyramid_row=pyramid_ledger.lineage(self, "US", ticker) if pyramid_row else None,
                # Regular first buys only, like the conviction tilt (a first index fetch runs off the event loop).
                long_bear=None if (require_micro_plan or pyramid_row) else await asyncio.to_thread(
                    self._long_bear_first_buy_input))
            if pyramid_row:
                if micro_plan is None:  # never a full-slot pyramid row
                    _pyramid_gate(False, "PYRAMID_ROW_NO_MICRO_PLAN")
                    state["skip_reason"] = state["skip_reason"] or "pyramid_row_blocked"
                    return 0
                _pyramid_gate(True, _row_reason, micro_split_live.allocation(scenario))
            if micro_plan is not None:
                entry_cash_amount = micro_cash
            elif micro_split_live.gate_score_override(scenario) is not None:
                # Admitted only by the micro-split score floor: never buy a full slot.
                logger.warning("[MICRO_SPLIT_SCORE][US] %s plan unavailable at order time; "
                               "relaxed-score entry skipped", ticker)
                state["skip_reason"] = state["skip_reason"] or "micro_split_plan_unavailable"
                return 0
        if require_micro_plan and micro_plan is None:
            logger.warning("[REENTRY_V3][US] %s micro-split plan unavailable; no full-slot re-entry", ticker)
            state["skip_reason"] = "no_micro_plan"
            return 0
        buy_result = await self._buy_stock_with_position(
            ticker,
            company_name,
            current_price,
            scenario,
            rank_change_msg,
            is_add=is_add,
        )
        buy_success = buy_result.success

        if buy_success:
            # Freeze only after the strategy position exists, before
            # broker funding/quantity can influence capture. The
            # observer is opt-in and never changes the BUY scenario.
            try:
                adaptive_review = None
                from observability.scenario_shadow import capture_enabled
                from prism_core.oneil_batch_setup import enabled as setup_capture_enabled
                if capture_enabled() and setup_capture_enabled():
                    from prism_core.oneil_batch_setup import load_review_sidecar
                    try:
                        adaptive_review = await asyncio.to_thread(
                            load_review_sidecar, state["report_path"],
                            symbol=ticker, decision_ref=source_decision_id,
                            as_of=datetime.now(timezone.utc).isoformat(),
                        )
                    except Exception:  # sidecar failure must not suppress original capture
                        adaptive_review = {
                            "contract_version": "oneil-batch-linked-review-v1",
                            "market": "US", "symbol": ticker,
                            "decision_ref": source_decision_id, "status": "MISSING",
                        }
                observe_or_emit(self, emit_scenario_shadow_capture,
                    market="US", ticker=ticker,
                    account_id=account.get("account_key"),
                    decision_id=scenario.get("_decision_id"),
                    position_id=legacy_position_id("US", buy_result.legacy_holding_id),
                    scenario=scenario, current_price=current_price,
                    entry_eligible=True, is_add=is_add,
                    trigger_type=trigger_type,
                    trigger_mode=trigger_info.get("trigger_mode"),
                    adaptive_review=adaptive_review,
                )
            except Exception:  # noqa: BLE001 - optional capture cannot fail trading
                logger.warning("[SCENARIO_SHADOW] initial capture unavailable")
            if is_add:
                pyramid_ledger.emit_row_opened(self, market="US", ticker=ticker, scenario=scenario,
                                               position_id=legacy_position_id("US", buy_result.legacy_holding_id))
            if (not is_add or micro_plan is not None) and not rebound_pilot:
                # B3 all-entries SHADOW: fail-open, before the broker order.
                try:  # fail-open: never affects the entry
                    from observability.b3_ae_capture import capture_entry as _b3_ae_entry
                    _b3_ae_entry(
                        self, market="US", ticker=ticker, account_key=self._account_scope()[0],
                        position_id=legacy_position_id("US", buy_result.legacy_holding_id),
                        entry_price=current_price, stop_loss=scenario.get("stop_loss"),
                        decision_ref=scenario.get("_decision_id") or source_decision_id,
                        plan=micro_plan, mode="LIVE" if micro_plan is not None else "SHADOW",
                    )
                except Exception as b3_error:  # noqa: BLE001 - SHADOW must never affect the trade
                    logger.warning("[B3_AE] capture unavailable: %s", b3_error)
            trade_result = {'success': False, 'message': 'Trading not executed'}

            if current_price > 0:
                try:
                    account_key, _ = self._account_scope()
                    opened_position_id = legacy_position_id(
                        "US", buy_result.legacy_holding_id
                    )
                    blocked = self._pilot_broker_budget_block(scenario, entry_cash_amount, current_price)
                    if blocked is not None:
                        order_intent = OrderIntent.create(
                            market="US", account_id=account_key, symbol=ticker,
                            side="buy", order_style="smart", source=source,
                            source_decision_id=source_decision_id,
                            source_position_id=opened_position_id,
                            cash_amount=entry_cash_amount, limit_price=current_price,
                            reason="AI analysis entry",
                        )
                        trade_result = blocked
                    else:
                        async with ExecutionService.us(
                            account_name=account["name"],
                            db_path=self.db_path,
                        ) as trading:
                            quote = await asyncio.to_thread(trading.get_current_price, ticker, strict=True)
                            broker_price = self._validated_buy_quote(
                                quote.get("current_price") if isinstance(quote, dict) else None
                            )
                            apply_buy_scenario_contract(
                                scenario, market="US", entry_price=broker_price
                            )
                            broker_gate = self._evaluate_production_buy_gate(
                                scenario,
                                broker_price,
                                score_override=adjusted_score,
                                is_add=is_add,
                            )
                            if not broker_gate.get("allowed", False):
                                raise ValueError(
                                    "Fresh broker BUY gate rejected: "
                                    + str(broker_gate.get("reason", "blocked"))
                                )
                            logger.info("[BUY_QUOTE][US] broker ticker=%s price=%s exchange_quote_age=unknown", ticker, broker_price)
                            order_intent = OrderIntent.create(
                                market="US",
                                account_id=account_key,
                                symbol=ticker,
                                side="buy",
                                order_style="smart",
                                source=source,
                                source_decision_id=source_decision_id,
                                source_position_id=opened_position_id,
                                cash_amount=entry_cash_amount,
                                limit_price=broker_price,
                                reason="AI analysis entry",
                            )
                            trade_result = await trading.execute_buy(
                                ticker=ticker,
                                buy_amount=entry_cash_amount,
                                limit_price=broker_price,
                                intent=order_intent,
                                quote_validator=self._buy_quote_validator(scenario, score_override=adjusted_score, is_add=is_add, ticker=ticker, account_key=order_intent.account_id),
                                **({"strict_budget": True} if ((scenario.get("regime_entry_policy") or {}).get("mode") == "rebound_pilot" or scenario.get("micro_split")) else {}),
                            )
                            if scenario.get("micro_split"):  # the broker re-quote sized this order
                                micro_split_live.record_order_price(self, market="US", row_id=buy_result.legacy_holding_id,
                                                                    price=broker_price, logger=logger)

                    persisted_intent_id = trade_result.get("intent_id")
                    if persisted_intent_id:
                        self._link_position_entry_intent(
                            legacy_holding_id=buy_result.legacy_holding_id,
                            account_key=account_key,
                            intent_id=persisted_intent_id,
                        )
                    emit_fill_reconciliation(
                        market="US",
                        execution_profile_ref=execution_profile_ref(account_key),
                        ticker=ticker,
                        decision_id=source_decision_id,
                        position_id=opened_position_id,
                        intent_id=persisted_intent_id or order_intent.id,
                        result=trade_result,
                    )

                    if trade_result['success']:
                        logger.info(f"Actual purchase successful: {trade_result['message']}")
                    else:
                        logger.error(f"Actual purchase failed: {trade_result['message']}")
                        from prism_core.ops_alert import alert_buy_rejected
                        await alert_buy_rejected("US", ticker, trade_result, "US 매매 로그(Actual purchase failed)")
                except OrderOutcomeUnknown as trade_err:
                    self._link_position_entry_intent(
                        legacy_holding_id=buy_result.legacy_holding_id,
                        account_key=account_key,
                        intent_id=trade_err.intent_id,
                    )
                    emit_fill_reconciliation(
                        market="US",
                        execution_profile_ref=execution_profile_ref(account_key),
                        ticker=ticker,
                        decision_id=source_decision_id,
                        position_id=opened_position_id,
                        intent_id=trade_err.intent_id,
                        result=(
                            trade_err.broker_result
                            if isinstance(trade_err.broker_result, dict)
                            else None
                        ),
                        outcome_unknown=True,
                    )
                    logger.warning(
                        f"Trading outcome unknown: {trade_err}"
                    )
                except Exception as trade_err:
                    logger.warning(f"Trading execution skipped: {trade_err}")
            else:
                logger.warning(f"Skipping actual purchase for {ticker}: invalid current_price ({current_price})")

            # Simulator DB record (inserted by buy_stock) is independent of KIS result.
            # KIS failure only affects real-money execution — the simulator holding stays.
            trade_actually_succeeded = trade_result.get('success') or trade_result.get('partial_success')

            # Simulator state: always update when buy_stock() succeeded,
            # regardless of KIS result (simulator and real trading are independent).
            state["traded"] = True

            if not trade_actually_succeeded:
                logger.warning(
                    f"[{ticker}] KIS order failed: {trade_result.get('message', 'Unknown')} "
                    f"— simulator holding preserved, no skip notification"
                )
                logger.info(f"Simulator purchase recorded: {company_name} ({ticker}) @ ${current_price:.2f} (KIS order failed)")
            elif trade_result.get("partial_success"):
                successful = trade_result.get("successful_accounts", [])
                failed = trade_result.get("failed_accounts", [])
                logger.warning(
                    f"{ticker} partial success: {len(successful)}/{len(successful) + len(failed)} accounts"
                )

            # Subscribers mirror the simulator like KR, ADD and SELL; trade_result says what our own order did.
            if current_price > 0 and ticker not in signaled_tickers:
                try:
                    from messaging.redis_signal_publisher import publish_buy_signal
                    await publish_buy_signal(
                        ticker=ticker,
                        company_name=company_name,
                        price=current_price,
                        scenario=scenario,
                        source="AI분석",
                        trade_result=trade_result,
                        market="US"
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
                        source="AI분석",
                        trade_result=trade_result,
                        market="US"
                    )
                except Exception as signal_err:
                    logger.warning(f"GCP buy signal publish failed (non-critical): {signal_err}")

                signaled_tickers.add(ticker)

            if trade_actually_succeeded:
                logger.info(f"Purchase complete: {company_name} ({ticker}) @ ${current_price:.2f}")
        else:
            state["should_save_watchlist"] = True
            state["skip_reason"] = state["skip_reason"] or "Purchase failed"
            logger.warning(f"Purchase failed: {company_name} ({ticker})")
        return 1 if buy_success else 0

    async def enter_reentry_candidate(self, *, account, ticker, company_name, current_price, scenario, sector,
                                      source_decision_id, report_path=None, rank_change_msg=""):
        """Re-entry v3 LIVE (prism_core/reentry_v3_live.py) for one account: the batch's deterministic
        entry checks for an approved re-entry recheck, then the batch entry pipeline
        (_enter_eligible_candidate).

        Runs under the US entry lock shared with the batch (fail closed when busy). Checks, in order:
        fresh quote and the signal price band, regime/trend stamp, the stop cap of the tracker regime and
        the scenario contract, adaptive-owned routing, already held and slots (strict reads: a DB error
        skips the buy; no pyramiding for re-entries), sector limit, regime score floor (env-gated),
        journal and macro score adjustment, micro-split score floor, effective score >= min score, final
        buy gate, re-entry cooldown, no official event in progress (prism_core.corporate_filings), an available micro-split plan (never a full slot). Emits the batch's
        micro-split shadow / candidate.evaluated / decision-input events. Returns {"bought", "reason",
        "holding_ids", "entry_price", "account_refs"}; no watchlist row or skip message for a refusal.
        """
        from prism_core import micro_split_live
        from prism_core import reentry_v3_live as live
        from prism_core.entry_lock import entry_lock
        effects = effects_for(self, "process_reports")
        if effects is None:
            require_execution_runtime(self)
        self._set_active_account(account)
        scenario = dict(scenario)
        scenario.setdefault("_decision_id", source_decision_id)
        meta = scenario.get("reentry") or {}
        if str(scenario.get("decision", "")).strip().lower() not in live.APPROVE:
            return {"bought": False, "reason": "not_an_entry"}
        async with entry_lock("US", timeout=30) as locked:
            if not locked:
                return {"bought": False, "reason": "entry_lock_busy"}
            try:
                current_price = float(effects.quote(ticker) if effects is not None
                                      else await self._refresh_buy_quote(ticker))
            except Exception as error:  # noqa: BLE001 - no fresh quote, no order
                logger.warning("[REENTRY_V3][US] %s fresh quote unavailable: %s", ticker, type(error).__name__)
                return {"bought": False, "reason": "quote_unavailable"}
            if not live.price_in_band(meta.get("signal"), meta.get("band_level"), current_price):
                return {"bought": False, "reason": f"outside_band({current_price:g})"}
            # Same as-of snapshot the batch stamps on a fresh BUY scenario (regime, trend facts) so the
            # final gate validates the same deterministic inputs; the stop is capped with that regime too.
            scenario = self._stamp_scenario_market_regime(scenario)
            try:
                trend_facts = self._get_trend_facts(ticker)
            except Exception:  # noqa: BLE001 - missing facts keep the gate's existing behaviour
                trend_facts = ""
            if trend_facts:
                scenario["_deterministic_trend_facts"] = trend_facts
            scenario = live.apply_stop_cap(scenario, current_price, scenario.get("_deterministic_market_regime"))
            scenario = apply_buy_scenario_contract(scenario, market="US", entry_price=current_price)
            if effects is None:
                from prism_core.oneil_routing import route_owned_entry
                if await route_owned_entry(self, account, ticker):
                    return {"bought": False, "reason": "adaptive_owned"}
            account_key = self._account_scope()[0]
            try:
                held, current_slots = live.strict_position_counts(self.cursor, "us_stock_holdings", ticker,
                                                                  account_key)
            except Exception as error:  # noqa: BLE001 - fail closed on the re-entry path
                logger.error("[REENTRY_V3][US] holdings check failed closed: %s", type(error).__name__)
                return {"bought": False, "reason": "holdings_check_error"}
            if held:
                return {"bought": False, "reason": "already_held"}
            scenario_slot_limit = _scenario_slot_limit(scenario, hard_max=self.max_slots)
            # Same as the BUY path (2026-10-19): hard row cap unchanged, the AI cap is compared with
            # slot-weighted usage, so partial micro-split rows do not block a re-entry early.
            if (self._rows_full(current_slots, scenario)
                    or self._weighted_slots_if_capped(current_slots, scenario_slot_limit) >= scenario_slot_limit):
                return {"bought": False, "reason": "max_slots"}
            if not await self._check_sector_diversity(sector, is_pyramiding_add=False):
                return {"bought": False, "reason": "sector_limit"}
            min_score = _safe_number(scenario.get("min_score", 0))
            # A rule-approved re-entry has no AI score: the score floors do not apply, every other check does.
            rule_approved = live.deterministic_approval(scenario)
            try:
                _rp = self._regime_policy_mod()
                if not rule_approved and _rp is not None and _rp.regime_min_score_floor_enabled():
                    pulse = effects.market_pulse() if effects is not None else _rp.get_market_pulse_state("us")
                    min_score = max(min_score, _rp.effective_min_score(min_score, self._buy_floor_regime(), pulse))
            except EffectsFailure:
                raise
            except Exception as floor_error:  # same fail-open as the batch
                logger.warning(f"[REGIME_MIN_SCORE_FLOOR] fail-open, LLM min_score 유지: {floor_error}")
            trigger_info = getattr(self, "trigger_info_map", {}).get(ticker, {})
            trigger_type = trigger_info.get("trigger_type", "")
            score_adjustment = 0
            if self.enable_journal and ticker:
                score_adjustment, _ = self.get_score_adjustment(ticker, sector, trigger_type=trigger_type)
            adjusted_score = _effective_buy_score(scenario, journal_adjustment=score_adjustment)["effective_score"]
            if getattr(self, "_no_order_effects", None) is None and not rule_approved:
                min_score, scenario = micro_split_live.relaxed_min_score(
                    self, market="US", ticker=ticker, current_price=current_price, scenario=scenario,
                    min_score=min_score, is_add=False, rebound_pilot=False, logger=logger)
            if not rule_approved and adjusted_score < min_score:
                return {"bought": False, "reason": f"score_below_min({adjusted_score:g}<{min_score:g})"}
            buy_gate = self._evaluate_production_buy_gate(scenario, current_price, score_override=adjusted_score,
                                                          is_add=False)
            if not buy_gate.get("allowed"):
                return {"bought": False, "reason": f"buy_gate:{buy_gate.get('reason', 'blocked')}"}
            try:
                from reentry_cooldown import COOLDOWN_LIVE, COOLDOWN_RISK_EXIT_LIVE, reentry_block
                cooldown = reentry_block("US", ticker, account_key=account_key, db_path=self.db_path,
                                         fail_closed=True)
                enforce = bool(cooldown) and (bool(cooldown.get("check_error")) or (COOLDOWN_LIVE and (
                    COOLDOWN_RISK_EXIT_LIVE or not (cooldown.get("risk_exit") and not cooldown.get("after_loss")))))
            except Exception as cooldown_error:  # fail closed like the batch
                logger.error("[REENTRY_COOLDOWN][US][reentry_v3] check failed closed: %s", cooldown_error)
                enforce = True
            if enforce:
                return {"bought": False, "reason": "reentry_cooldown"}
            # The batch BUY reads the official filing block (no entry while a control tender offer, a
            # delisting or a trading halt is in progress); a rule-approved re-entry has no AI to read it.
            from prism_core.corporate_filings import reentry_blocking_events_async
            filings = await reentry_blocking_events_async("US", ticker)
            if filings["blocking"]:
                logger.warning("[REENTRY_V3][US] %s official event in progress: %s", ticker,
                               "; ".join(filings["blocking"]))
                return {"bought": False, "reason": "corp_event_in_progress"}
            if not micro_split_live.live_enabled("US") or not micro_split_live.plan_available(
                    self, market="US", ticker=ticker, current_price=current_price,
                    stop_loss=scenario.get("stop_loss")):
                return {"bought": False, "reason": "no_micro_plan"}
            # A rule-approved re-entry has no AI score: record unknown, not 0 (MISSING stays MISSING).
            scenario["_decision_context"] = {"decision": "entry", "adjusted_score": None if rule_approved else adjusted_score,
                                             "min_score": None if rule_approved else min_score, "gate_allowed": True,
                                             "gate_reason": buy_gate.get("reason"),
                                             "gate_findings": buy_gate.get("findings") or [], "sector_diverse": True,
                                             "rebound_pilot": False, "slots_used": current_slots,
                                             "slots_max": scenario_slot_limit, "is_add": False, "source": "reentry_v3",
                                             "official_filings": filings["status"]}
            observe_or_emit(self, emit_micro_split_shadow, market="US", ticker=ticker, decision_id=source_decision_id,
                            account_id=str(account.get("account_key") or "default"),
                            unit_amount=account.get("buy_amount_usd"), current_price=current_price,
                            regime=(buy_gate.get("effective_regime") or scenario.get("_deterministic_market_regime")
                                    or scenario.get("market_condition") or "unknown"))
            observe_or_emit(self, emit_trading_context, "candidate.evaluated", market="US", ticker=ticker,
                            company_name=company_name, decision_id=source_decision_id, trigger_type=trigger_type,
                            trigger_mode=trigger_info.get("trigger_mode"), scenario=scenario,
                            decision_context={**scenario["_decision_context"], "selected_for_entry": True,
                                              "price": current_price},
                            portfolio_context={"slots_used": current_slots, "slots_max": scenario_slot_limit},
                            entry_quality_context=_capture_entry_quality_context(
                                cursor=self.cursor, scenario=scenario, current_price=current_price,
                                trigger_type=trigger_type),
                            source="us_reentry_v3_decision",
                            research_context=getattr(self, "_trend_research_snapshots", {}).get(ticker))
            from observability.decision_inputs import emit_decision_inputs
            emit_decision_inputs(self, market="US", ticker=ticker, decision_id=source_decision_id, scenario=scenario,
                                 current_price=current_price, decision="Enter", source="us_reentry_v3_decision")
            state = {"report_path": report_path, "traded": False, "should_save_watchlist": False, "skip_reason": None}
            analysis_result = {"ticker": ticker, "company_name": company_name, "current_price": current_price,
                               "decision": "entry", "scenario": scenario, "sector": sector}
            bought = await self._enter_eligible_candidate(
                account=account, state=state, ticker=ticker, company_name=company_name,
                current_price=current_price, scenario=scenario, analysis_result=analysis_result, is_add=False,
                rebound_pilot=False, entry_cash_amount=None, rank_change_msg=rank_change_msg,
                source_decision_id=source_decision_id, adjusted_score=adjusted_score, trigger_type=trigger_type,
                trigger_info=trigger_info, scenario_slot_limit=scenario_slot_limit,
                # Shared across the account fan-out of one re-entry run: one BUY signal per ticker, like the batch.
                signaled_tickers=self.__dict__.setdefault("_reentry_signaled_tickers", set()),
                effects=effects, source="us_reentry_v3", lock_held=True, require_micro_plan=True)
            if not bought:
                return {"bought": False, "reason": state.get("skip_reason") or "entry_not_completed"}
            holding_ids, entry_price = [], None
            try:
                row = self.cursor.execute("SELECT id, buy_price FROM us_stock_holdings WHERE ticker = ? AND "
                                          "account_key = ? ORDER BY id DESC LIMIT 1", (ticker, account_key)).fetchone()
                if row:
                    holding_ids, entry_price = [int(row[0])], row[1]
            except Exception as link_error:  # noqa: BLE001 - the link is bookkeeping only (reconciled later)
                logger.warning("[REENTRY_V3][US] %s holding link lookup failed (%s); ledger reconciles later",
                               ticker, type(link_error).__name__)
            return {"bought": True, "reason": "bought", "holding_ids": holding_ids, "entry_price": entry_price,
                    "account_refs": [live.account_ref(account_key)]}

    async def _notify_firebase(self, message: str, chat_id: str, message_id: int = None, msg_type=None):
        """Send Firebase Bridge notification for Prism Mobile push (never affects Telegram delivery)."""
        try:
            from firebase_bridge import notify
            await notify(
                message=message,
                market="us",
                telegram_message_id=message_id,
                channel_id=chat_id,
                msg_type=msg_type,
            )
        except Exception as e:
            logger.debug(f"Firebase bridge: {e}")

    def _schedule_firebase(self, message: str, chat_id: str, message_id: int = None, msg_type=None):
        """Schedule Firebase notification as non-blocking task. Returns the task."""
        return asyncio.create_task(self._notify_firebase(message, chat_id, message_id, msg_type=msg_type))

    async def _send_with_retry(self, chat_id: str, text: str, max_attempts: int = 3, broadcast: bool = False):
        """Retry explicit rate rejection only; ambiguous delivery requires review (broadcast: resend once)."""
        from messaging.telegram_delivery import send_message_once_or_rate_retry

        return await send_message_once_or_rate_retry(
            self.telegram_bot, chat_id=chat_id, text=text, attempts=max_attempts,
            resend_unknown_once=broadcast,
        )

    async def send_telegram_message(self, chat_id: str, language: str = "ko",
                                    portfolio_force: bool = False,
                                    await_broadcast: bool = False) -> bool:
        """
        Send message via Telegram.

        Args:
            chat_id: Telegram channel ID (no sending if None)
            language: Message language ("ko" or "en")
            portfolio_force: Bypass portfolio-summary debounce (batch run-end sends
                the complete final summary; mirrors KR).
            await_broadcast: Await the broadcast-translation task inline before
                returning. Intraday loops (trend_exit/hardstop) don't call run(),
                so without this the translation task is cancelled on process exit
                and non-KR channels miss the sell notice. (Signature parity with KR —
                the missing params raised TypeError, dropping ALL US loop-sell
                Telegram notices, e.g. AVGO/NVDA 2026-07-14.)

        Returns:
            bool: Send success status
        """
        require_execution_runtime(self)
        try:
            try:
                from portfolio_broadcast import should_send_portfolio
                _emit_portfolio = should_send_portfolio("US", force=portfolio_force)
            except Exception:
                _emit_portfolio = True  # fail-open
            if _emit_portfolio:
                summary = await self.generate_report_summary()
                self._msg_types.append("portfolio")
                self.message_queue.append(summary)
            else:
                logger.info("[portfolio-dedup] US portfolio summary skipped (sent within debounce window)")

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
                self.message_queue = []
                self._msg_types = []
                return True  # Consider intentional skip as success

            # If Telegram bot not initialized, only output logs
            if not self.telegram_bot:
                logger.warning("Telegram bot not initialized. Please check token")

                # Only output messages without actual sending
                for message in self.message_queue:
                    logger.info(f"[Telegram message (bot not initialized)] {message[:100]}...")

                # Initialize message queue
                self.message_queue = []
                self._msg_types = []
                return False

            # Translate messages if English is requested
            if language == "en":
                logger.info(f"Translating {len(self.message_queue)} US messages to English")
                try:
                    # Note: translate_telegram_message is pre-loaded at module level
                    # from main project's cores/agents/telegram_translator_agent.py
                    translated_queue = []
                    for idx, message in enumerate(self.message_queue, 1):
                        logger.info(f"Translating US message {idx}/{len(self.message_queue)}")
                        translated = await translate_telegram_message(message, model="gpt-6-luna")
                        translated_queue.append(translated)
                    self.message_queue = translated_queue
                    logger.info("All US messages translated successfully")
                except Exception as e:
                    logger.error(f"Translation failed: {str(e)}. Using original Korean messages.")

            # Send each message (Firebase notifications are non-blocking)
            success = True
            firebase_tasks = []
            for idx, message in enumerate(self.message_queue):
                msg_type = self._msg_types[idx] if idx < len(self._msg_types) else None
                logger.info(f"Sending US Telegram message: {chat_id}")
                try:
                    # Telegram message length limit (4096 characters)
                    MAX_MESSAGE_LENGTH = 4096

                    if len(message) <= MAX_MESSAGE_LENGTH:
                        # Send short message at once (transient-error retry inside)
                        result = await self._send_with_retry(chat_id, message)
                        firebase_tasks.append(self._schedule_firebase(message, chat_id, result.message_id, msg_type=msg_type))
                    else:
                        # Split long message
                        parts = []
                        current_part = ""

                        for line in message.split('\n'):
                            if len(current_part) + len(line) + 1 <= MAX_MESSAGE_LENGTH:
                                current_part += line + '\n'
                            else:
                                if current_part:
                                    parts.append(current_part.rstrip())
                                current_part = line + '\n'

                        if current_part:
                            parts.append(current_part.rstrip())

                        # Send split messages (transient-error retry inside)
                        first_msg_id = None
                        for i, part in enumerate(parts, 1):
                            try:
                                result = await self._send_with_retry(
                                    chat_id, f"[{i}/{len(parts)}]\n{part}"
                                )
                            except Exception:
                                if first_msg_id is not None:
                                    from messaging.telegram_delivery import TelegramDeliveryUnknown
                                    raise TelegramDeliveryUnknown() from None
                                raise
                            if i == 1:
                                first_msg_id = result.message_id
                            await asyncio.sleep(0.5)  # Short delay between split messages

                        # Notify with full original message, link to first part
                        firebase_tasks.append(self._schedule_firebase(message, chat_id, first_msg_id, msg_type=msg_type))

                    logger.info(f"US Telegram message sent: {chat_id}")
                except TelegramError as e:
                    logger.error(f"US Telegram message send failed: {e}")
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
                logger.info("US broadcast channel translation dispatched")
                if await_broadcast:
                    try:
                        await self._broadcast_task
                    except Exception as e:
                        logger.warning(f"US broadcast translation await failed (non-critical): {e}")
                    finally:
                        self._broadcast_task = None

            # Clear message queue
            self.message_queue = []
            self._msg_types = []

            return success

        except Exception as e:
            logger.error(f"Error sending US Telegram message: {str(e)}")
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
            # Note: translate_telegram_message is pre-loaded at module level
            # from main project's cores/agents/telegram_translator_agent.py

            for lang in self.telegram_config.broadcast_languages:
                try:
                    # Get channel ID for this language
                    channel_id = self.telegram_config.get_broadcast_channel_id(lang)
                    if not channel_id:
                        logger.warning(f"No channel ID configured for language: {lang}")
                        continue

                    logger.info(f"Sending US tracking messages to {lang} channel")

                    # Translate and send each message (Firebase non-blocking)
                    firebase_tasks = []
                    for msg_idx, message in enumerate(messages):
                        msg_type = msg_types[msg_idx] if msg_types and msg_idx < len(msg_types) else None
                        try:
                            # Translate message
                            logger.info(f"Translating US tracking message to {lang}")
                            translated_message = await translate_telegram_message(
                                message,
                                model="gpt-6-luna",
                                from_lang="ko",
                                to_lang=lang
                            )

                            # Send translated message
                            MAX_MESSAGE_LENGTH = 4096

                            if len(translated_message) <= MAX_MESSAGE_LENGTH:
                                result = await self._send_with_retry(channel_id, translated_message, broadcast=True)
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

                                first_msg_id = None
                                for i, part in enumerate(parts, 1):
                                    result = await self._send_with_retry(
                                        channel_id, f"[{i}/{len(parts)}]\n{part}", broadcast=True
                                    )
                                    if i == 1:
                                        first_msg_id = result.message_id
                                    await asyncio.sleep(0.5)

                                firebase_tasks.append(self._schedule_firebase(translated_message, channel_id, first_msg_id, msg_type=msg_type))

                            logger.info(f"US tracking message sent successfully to {lang} channel")

                            await asyncio.sleep(1)

                        except Exception as e:
                            logger.error(f"Error translating/sending US message to {lang}: {str(e)}")
                            from telegram_config import is_openai_quota_error, send_openai_quota_alert
                            if is_openai_quota_error(e):
                                await send_openai_quota_alert(self.telegram_config, market="US")
                                return

                    # Gather Firebase notifications for this language
                    if firebase_tasks:
                        await asyncio.gather(*firebase_tasks, return_exceptions=True)

                except Exception as e:
                    logger.error(f"Error processing language {lang}: {str(e)}")

        except Exception as e:
            logger.error(f"Error in _send_to_translation_channels: {str(e)}")

    def get_compression_stats(self) -> Dict[str, Any]:
        """
        Get current compression statistics for US market.

        Returns:
            Dict with compression layer counts and stats
        """
        if self.compression_manager:
            return self.compression_manager.get_compression_stats()
        return {"error": "Compression manager not initialized"}

    async def compress_old_journal_entries(
        self,
        layer1_age_days: int = 7,
        layer2_age_days: int = 30,
        min_entries_for_compression: int = 3
    ) -> Dict[str, Any]:
        """
        Compress old journal entries for US market.

        Args:
            layer1_age_days: Days before Layer 1 entries are compressed
            layer2_age_days: Days before Layer 2 entries are compressed
            min_entries_for_compression: Minimum entries to trigger compression

        Returns:
            Dict with compression results
        """
        if self.compression_manager:
            return await self.compression_manager.compress_old_journal_entries(
                layer1_age_days=layer1_age_days,
                layer2_age_days=layer2_age_days,
                min_entries_for_compression=min_entries_for_compression
            )
        return {"error": "Compression manager not initialized"}

    def cleanup_stale_data(
        self,
        max_principles: int = 50,
        max_intuitions: int = 50,
        stale_days: int = 90,
        archive_layer3_days: int = 365,
        dry_run: bool = False
    ) -> Dict[str, Any]:
        """
        Clean up stale data for US market.

        Args:
            max_principles: Maximum active principles to keep
            max_intuitions: Maximum active intuitions to keep
            stale_days: Days without validation before deactivation
            archive_layer3_days: Days after which to archive Layer 3 entries
            dry_run: If True, only count what would be cleaned

        Returns:
            Dict with cleanup results
        """
        if self.compression_manager:
            return self.compression_manager.cleanup_stale_data(
                max_principles=max_principles,
                max_intuitions=max_intuitions,
                stale_days=stale_days,
                archive_layer3_days=archive_layer3_days,
                dry_run=dry_run
            )
        return {"error": "Compression manager not initialized"}

    def get_journal_context(self, ticker: str, sector: str = None, trigger_type: str = None,
                            market_regime: str = None) -> str:
        """
        Get trading journal context for buy decisions.

        Args:
            ticker: Stock ticker symbol
            sector: Stock sector (optional)
            trigger_type: Trigger type for performance tracker lookup (optional)

        Returns:
            str: Context string with past trading experiences
        """
        if getattr(self, "_no_order_effects", None) is not None:
            return effects_for(self, "process_reports").journal(ticker)["context"]
        if self.enable_journal:
            from observability.recent_exit_context import append_recent_exit_context
            try:
                context = self.journal_manager.get_context_for_ticker(
                    ticker, sector, trigger_type=trigger_type, market_regime=market_regime)
            except Exception as error:  # noqa: BLE001 - optional lessons must not hide canonical facts
                logger.warning("[JOURNAL][US] narrative unavailable: %s", type(error).__name__)
                context = ""
            return append_recent_exit_context(self, ticker, context, market="US")
        return ""

    def get_score_adjustment(self, ticker: str, sector: str = None, trigger_type: str = None) -> Tuple[int, List[str]]:
        """
        Calculate score adjustment based on past experiences and performance tracker data.

        Args:
            ticker: Stock ticker symbol
            sector: Stock sector (optional)
            trigger_type: Trigger type for performance tracker lookup (optional)

        Returns:
            Tuple[int, List[str]]: Adjustment value (-3 to +3) and reasons
        """
        if getattr(self, "_no_order_effects", None) is not None:
            data = effects_for(self, "process_reports").journal(ticker)
            return data["adjustment"], data["reasons"]
        if self.journal_manager and self.enable_journal:
            return self.journal_manager.get_score_adjustment(ticker, sector, trigger_type=trigger_type)
        return 0, []

    def _get_trigger_win_rate(self, trigger_type: str) -> str:
        """Return clearly separated actual-trade and Candidate trigger stats."""
        if not trigger_type or not self.conn:
            return ""
        try:
            feedback = get_trigger_feedback(self.conn.cursor(), "US", trigger_type)
            lines = format_trigger_feedback(feedback, language="ko")
            return f"📡 {' / '.join(lines)}" if lines else ""
        except Exception:
            return ""

    async def run(self, pdf_report_paths: List[str], chat_id: str = None,
                  language: str = "ko", telegram_config=None, trigger_results_file: str = None,
                  sector_names: list = None, market_regime: str = None,
                  market_context: dict | None = None, report_meta: dict | None = None) -> bool:
        """
        Main execution function for US stock tracking system.

        Args:
            pdf_report_paths: List of analysis report file paths
            chat_id: Telegram channel ID (optional)
            language: Message language (default: "ko")
            telegram_config: TelegramConfig object for multi-language support
            trigger_results_file: Path to trigger results JSON file
            report_meta: {ticker: {'quarterly_eps': ...}} ledger-only facts from report generation (optional)

        Returns:
            bool: Execution success status
        """
        try:
            logger.info("Starting US tracking system batch execution")
            # Ledger-only (decision_inputs); never a BUY prompt input or gate.
            self._report_meta = report_meta if isinstance(report_meta, dict) else {}

            # Store telegram_config for use in send_telegram_message
            self.telegram_config = telegram_config
            self._pipeline_market_regime = market_regime
            self._pipeline_market_context = market_context

            # Load trigger type mapping
            self.trigger_info_map = {}
            self._screening_quality_contexts = {}
            if trigger_results_file:
                try:
                    if os.path.exists(trigger_results_file):
                        with open(trigger_results_file, 'r', encoding='utf-8') as f:
                            trigger_data = json.load(f)
                        if os.getenv('US_SCREENING_QUALITY_CAPTURE_ENABLED', '').lower() == 'true':
                            try:
                                from prism_core.screening_quality import load_quality_candidates
                                self._screening_quality_contexts = load_quality_candidates(trigger_data.get('metadata'))
                            except Exception:
                                logger.warning('Optional screening quality observations unavailable')
                        for trigger_type, stocks in trigger_data.items():
                            if trigger_type == 'metadata':
                                self.trigger_mode = trigger_data.get('metadata', {}).get('trigger_mode', '')
                                continue
                            if isinstance(stocks, list):
                                for stock in stocks:
                                    ticker = stock.get('ticker', stock.get('code', ''))
                                    if ticker:
                                        self.trigger_info_map[ticker] = {
                                            'trigger_type': trigger_type,
                                            'trigger_mode': trigger_data.get('metadata', {}).get('trigger_mode', ''),
                                            'risk_reward_ratio': stock.get('risk_reward_ratio', 0)
                                        }
                        logger.info(f"Loaded trigger info for {len(self.trigger_info_map)} stocks")
                except Exception as e:
                    logger.warning(f"Failed to load trigger results file: {e}")

            # Initialize
            await self.initialize(language, sector_names=sector_names)

            try:
                # Process reports
                buy_count, sell_count = await self.process_reports(pdf_report_paths)

                # Send Telegram message
                if chat_id:
                    message_sent = await self.send_telegram_message(
                        chat_id, language, portfolio_force=True
                    )
                    if message_sent:
                        logger.info("US Telegram message sent successfully")
                    else:
                        logger.warning("US Telegram message send failed")
                else:
                    logger.info("Telegram channel ID not provided, skipping message send")
                    await self.send_telegram_message(
                        None, language, portfolio_force=True
                    )

                logger.info("US tracking system batch execution complete")
                return True
            finally:
                # Let capped buy-model SHADOW runs finish (no-op when disabled).
                await drain_buy_model_shadows()
                # Wait for broadcast translation task before cleanup
                if self._broadcast_task:
                    try:
                        logger.info("Waiting for US tracking broadcast translation to complete...")
                        await self._broadcast_task
                        logger.info("US tracking broadcast translation completed")
                    except Exception as e:
                        logger.error(f"US tracking broadcast translation failed: {e}")
                    self._broadcast_task = None

                # Ensure connection is always closed
                if self.conn:
                    self.conn.close()
                    logger.info("Database connection closed")

        except Exception as e:
            logger.error(f"Error during US tracking system execution: {str(e)}")
            logger.error(traceback.format_exc())

            if hasattr(self, 'conn') and self.conn:
                try:
                    self.conn.close()
                except Exception:
                    pass

            return False


async def main():
    """Main function"""
    import argparse

    parser = argparse.ArgumentParser(description="US Stock tracking and trading agent")
    parser.add_argument("--reports", nargs="+", help="List of analysis report file paths")
    parser.add_argument("--chat-id", help="Telegram channel ID")
    parser.add_argument("--telegram-token", help="Telegram bot token")
    parser.add_argument("--language", default="ko", help="Language (default: ko)")
    parser.add_argument(
        "--enable-journal",
        action="store_true",
        help="Enable trading journal for retrospective analysis"
    )

    args = parser.parse_args()

    if not args.reports:
        logger.error("Report path not specified")
        return False

    from contextlib import nullcontext

    tracking_context = (
        nullcontext() if _us_codex_runtime_enabled() else app.run()
    )
    async with tracking_context:
        agent = USStockTrackingAgent(
            telegram_token=args.telegram_token,
            enable_journal=args.enable_journal
        )
        success = await agent.run(args.reports, args.chat_id, args.language)
        return success


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        logger.error(f"Error during program execution: {str(e)}")
        logger.error(traceback.format_exc())
        sys.exit(1)
