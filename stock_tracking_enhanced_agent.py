from dotenv import load_dotenv
load_dotenv()  # Load environment variables from .env file

import numpy as np
from scipy import stats
from typing import List, Tuple, Dict, Any, Optional
from datetime import datetime, timedelta
from stock_tracking_agent import (
    StockTrackingAgent,
    _kr_codex_runtime_enabled,
    app,
)
from prism_core.isolated_agent_runtime import (
    attach_isolated_llm, require_execution_runtime,
)
from prism_core.positions import LegacyPositionWriteResult, legacy_position_id
from prism_core.isolated_strategy_effects import effects_for, EffectsFailure, observe_or_emit  # noqa: E402 - existing agent path bootstrap
import asyncio
import logging
import json
import re
import os
import traceback

from mcp_agent.workflows.llm.augmented_llm import RequestParams
from cores.llm.codex_oauth_fast_backend import codex_service_tier, generate_codex_fast_async
from prism_core.codex_config import resolve_sell_codex_settings
from cores.llm.openai_responses_llm import OpenAIResponsesLLM as OpenAIAugmentedLLM

# Import core agents
from cores.agents.trading_agents import create_sell_decision_agent
from cores.utils import parse_llm_json
from cores.oneil_fallback import entry_regime_of
from regime_display import regime_label
from prism_core.sell_regime_context import kr_live_regime_block
from prism_core.execution_service import ExecutionService, OrderOutcomeUnknown
from prism_core.order_intents import OrderIntent
from observability.trading_context import emit_trading_context
from observability.fallbacks import note_sell_fallback
from observability.micro_split import emit_initial_shadow as emit_micro_split_shadow

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(f"enhanced_stock_tracking_{datetime.now().strftime('%Y%m%d')}.log")
    ]
)
logger = logging.getLogger(__name__)


def _kr_effective_score(scenario):
    """effective_score = buy_score + macro_adjustment: the score the BUY instruction compares with min_score."""
    def number(value):
        try:
            result = float(value)
        except (TypeError, ValueError):
            return 0.0
        return result if result == result and abs(result) != float("inf") else 0.0
    data = scenario if isinstance(scenario, dict) else {}
    total = number(data.get("buy_score")) + number(data.get("macro_adjustment"))
    return int(total) if total.is_integer() else total


def _resolve_trading_analysis_concurrency() -> int:
    """Max concurrent buy-scenario analyses in the parallel pre-pass.

    Override via env TRADING_ANALYSIS_CONCURRENCY (default 4). Invalid/<=0
    values fall back to the default. This caps concurrent LLM scenario calls so
    the batch fans out without overwhelming the OpenAI API or the event loop.
    """
    default = 4
    try:
        val = int(os.getenv("TRADING_ANALYSIS_CONCURRENCY", str(default)))
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


TRADING_ANALYSIS_CONCURRENCY = _resolve_trading_analysis_concurrency()



_GATE_PREFIX = "fresh BUY quote gate:"
_HIGH52_MSG = re.compile(r"price is ([\d.]+)% of the 52-week high \(< (\d+)%\) in (\w+)")


def fresh_quote_block_reason_ko(error: Exception) -> str:
    """Korean reason for a pre-order block: a gate hit on a good quote reads differently from a failed lookup."""
    text = str(error)
    if not text.startswith(_GATE_PREFIX):
        return "분석 후 최신 가격을 다시 조회하는 과정에서 가격을 받지 못했거나 값이 올바르지 않았습니다."
    reasons = []
    for part in text[len(_GATE_PREFIX):].split(";"):
        part = part.strip()
        m = _HIGH52_MSG.fullmatch(part)
        if m:
            part = (f"현재가가 52주 최고가의 {m.group(1)}%로, {regime_label(m.group(3), code=False)}에서는 "
                    f"{m.group(2)}% 이상이어야 새로 삽니다")
        if part:
            reasons.append(part)
    return ("최신 가격은 정상으로 받았지만 그 가격으로 다시 확인한 매수 관문에 걸렸습니다: "
            + ("; ".join(reasons) or "사유 미기록") + ".")

class EnhancedStockTrackingAgent(StockTrackingAgent):
    """Enhanced stock tracking and trading agent"""

    def __init__(self, db_path: str = "stock_tracking_db.sqlite", telegram_token: str = None,
                 *, enable_journal: bool = None, virtual_accounts=None, isolated_db_root=None, mcp_settings_factory=None):
        """Initialize agent"""
        super().__init__(
            db_path, telegram_token, enable_journal=enable_journal,
            virtual_accounts=virtual_accounts, isolated_db_root=isolated_db_root,
            mcp_settings_factory=mcp_settings_factory,
        )
        # Market condition storage variable (1: bull market, 0: neutral, -1: bear market)
        self.simple_market_condition = None if self._isolated_runtime is not None else 0
        # Volatility table (store volatility per stock)
        self.volatility_table = {}

    async def initialize(self, language: str = "ko", sector_names: list = None):
        """
        Create necessary tables and initialize

        Args:
            language: Language code for agents (default: "ko")
            sector_names: List of valid sector names for trading agent (optional)
        """
        await super().initialize(language, sector_names=sector_names)

        # Initialize sell decision agent with language
        self.sell_decision_agent = create_sell_decision_agent(language=language)

        # Create market condition analysis table
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS market_condition (
                date TEXT PRIMARY KEY,
                kospi_index REAL,
                kosdaq_index REAL,
                condition INTEGER,  -- 1: bull market, 0: neutral, -1: bear market
                volatility REAL
            )
        """)

        # TODO: Modify to keep only 1 month of data and delete the rest
        # Create watchlist (hold/watch) tracking table
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS watchlist_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                company_name TEXT NOT NULL,
                current_price REAL NOT NULL,
                analyzed_date TEXT NOT NULL,
                buy_score INTEGER NOT NULL,
                min_score INTEGER NOT NULL,
                decision TEXT NOT NULL,
                skip_reason TEXT NOT NULL,
                target_price REAL,
                stop_loss REAL,
                investment_period TEXT,
                sector TEXT,
                scenario TEXT,
                portfolio_analysis TEXT,
                valuation_analysis TEXT,
                sector_outlook TEXT,
                market_condition TEXT,
                rationale TEXT,
                trigger_type TEXT,
                trigger_mode TEXT,
                risk_reward_ratio REAL,
                was_traded INTEGER DEFAULT 0
            )
        """)

        # Auto-migrate: Add missing columns to existing watchlist_history table
        await self._migrate_watchlist_history_columns()

        # Create holding decision table (store AI holding/selling decisions)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS holding_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                decision_date TEXT NOT NULL,
                decision_time TEXT NOT NULL,

                current_price REAL NOT NULL,
                should_sell BOOLEAN NOT NULL,
                sell_reason TEXT,
                confidence INTEGER,

                technical_trend TEXT,
                volume_analysis TEXT,
                market_condition_impact TEXT,
                time_factor TEXT,

                portfolio_adjustment_needed BOOLEAN,
                adjustment_reason TEXT,
                new_target_price REAL,
                new_stop_loss REAL,
                adjustment_urgency TEXT,

                full_json_data TEXT NOT NULL,

                created_at TEXT DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (ticker) REFERENCES stock_holdings(ticker)
            )
        """)

        self.conn.commit()

        # Run market condition analysis
        if getattr(self, "_isolated_runtime", None) is not None:
            self.initialization_deviations = ["ISOLATED_INDEX_PREFETCH_UNAVAILABLE"]
        else:
            await self._analyze_simple_market_condition()

        # Buy-decision records are kept (no 30-day cleanup), like the US table: the AI's skip
        # reasons are the only record of why a later runner was passed over (2026-10-08).

        return True

    async def _analyze_simple_market_condition(self):
        """Analyze market condition (bull/bear market)"""
        try:
            from cores.market_data import get_index_ohlcv_by_date
            import datetime as dt

            # Today's date
            today = dt.datetime.now().strftime("%Y%m%d")

            # One month ago
            one_month_ago = (dt.datetime.now() - dt.timedelta(days=30)).strftime("%Y%m%d")

            # Get KOSPI and KOSDAQ index data
            kospi_df = get_index_ohlcv_by_date(one_month_ago, today, "1001")
            kosdaq_df = get_index_ohlcv_by_date(one_month_ago, today, "2001")

            # Analyze index trends
            kospi_trend = self._calculate_trend(kospi_df['Close'])
            kosdaq_trend = self._calculate_trend(kosdaq_df['Close'])

            # Determine overall market condition
            # Bull market (1) if both trending up, bear market (-1) if both down, neutral (0) otherwise
            if kospi_trend > 0 and kosdaq_trend > 0:
                market_condition = 1  # Bull market
            elif kospi_trend < 0 and kosdaq_trend < 0:
                market_condition = -1  # Bear market
            else:
                market_condition = 0  # Neutral

            # Calculate market volatility (average of KOSPI and KOSDAQ volatility)
            kospi_volatility = self._calculate_volatility(kospi_df['Close'])
            kosdaq_volatility = self._calculate_volatility(kosdaq_df['Close'])
            avg_volatility = (kospi_volatility + kosdaq_volatility) / 2

            # Store market condition
            self.simple_market_condition = market_condition

            # Save to DB
            current_date = dt.datetime.now().strftime("%Y-%m-%d")
            self.cursor.execute(
                """
                INSERT OR REPLACE INTO market_condition
                (date, kospi_index, kosdaq_index, condition, volatility)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    current_date,
                    kospi_df['Close'].iloc[-1],
                    kosdaq_df['Close'].iloc[-1],
                    market_condition,
                    avg_volatility
                )
            )
            self.conn.commit()

            logger.info(f"Market condition analysis complete: {'Bull' if market_condition == 1 else 'Bear' if market_condition == -1 else 'Neutral'}, Volatility: {avg_volatility:.2f}%")

            return market_condition, avg_volatility

        except Exception as e:
            logger.error(f"Error analyzing market condition: {str(e)}")
            return 0, 0  # Assume neutral on error

    async def _migrate_watchlist_history_columns(self):
        """Auto-migrate: Add missing columns to existing watchlist_history table"""
        try:
            # Get existing columns
            self.cursor.execute("PRAGMA table_info(watchlist_history)")
            existing_columns = {row[1] for row in self.cursor.fetchall()}

            # Define columns to add if missing (column_name, column_definition)
            columns_to_add = [
                ("trigger_type", "TEXT"),
                ("trigger_mode", "TEXT"),
                ("risk_reward_ratio", "REAL"),
                ("was_traded", "INTEGER DEFAULT 0"),
            ]

            for column_name, column_def in columns_to_add:
                if column_name not in existing_columns:
                    self.cursor.execute(
                        f"ALTER TABLE watchlist_history ADD COLUMN {column_name} {column_def}"
                    )
                    logger.info(f"Added column '{column_name}' to watchlist_history table")

            self.conn.commit()

        except Exception as e:
            logger.error(f"Error migrating watchlist_history columns: {str(e)}")

    def _calculate_trend(self, price_series):
        """Analyze price series trend (positive: uptrend, negative: downtrend)"""
        # Calculate trend using simple linear regression
        x = np.arange(len(price_series))
        slope, _, _, _, _ = stats.linregress(x, price_series)
        return slope

    def _calculate_volatility(self, price_series):
        """Calculate price series volatility (daily return std dev, annualized)"""
        daily_returns = price_series.pct_change().dropna()
        daily_volatility = daily_returns.std()
        return daily_volatility * 100  # Convert to percentage

    async def _get_stock_volatility(self, ticker):
        """Calculate individual stock volatility"""
        try:
            # Use cached volatility if available
            if ticker in self.volatility_table:
                return self.volatility_table[ticker]

            # Fetch 60 days of price data
            today = datetime.now()
            start_date = (today - timedelta(days=60)).strftime("%Y%m%d")
            end_date = today.strftime("%Y%m%d")

            # Fetch stock price data using KIS market data
            from cores.market_data import get_market_ohlcv_by_date
            df = get_market_ohlcv_by_date(start_date, end_date, ticker)

            if df.empty:
                logger.warning(f"{ticker} Cannot fetch price data - using default volatility")
                return 15.0  # Default volatility (15%)

            # Calculate standard deviation of daily returns
            daily_returns = df['Close'].pct_change().dropna()
            volatility = daily_returns.std() * 100  # Convert to percentage

            # Store in volatility table
            self.volatility_table[ticker] = volatility

            return volatility

        except Exception as e:
            logger.error(f"{ticker} Error calculating volatility: {str(e)}")
            return 15.0  # Return default volatility on error

    async def _dynamic_stop_loss(self, ticker, buy_price):
        """Calculate dynamic stop-loss price based on individual stock volatility"""
        try:
            # Get stock volatility
            volatility = await self._get_stock_volatility(ticker)

            # Calculate stop-loss width based on volatility (wider for higher volatility)
            # Apply volatility adjustment to base 5% stop-loss
            base_stop_loss_pct = 5.0

            # Relative volatility ratio vs market average (15% assumed)
            relative_volatility = volatility / 15.0

            # Calculate adjusted stop-loss (min 3%, max 15%)
            adjusted_stop_loss_pct = min(max(base_stop_loss_pct * relative_volatility, 3.0), 15.0)

            # Additional adjustment based on market condition
            if self.simple_market_condition == -1:  # Bear market
                adjusted_stop_loss_pct = adjusted_stop_loss_pct * 0.8  # Tighter
            elif self.simple_market_condition == 1:  # Bull market
                adjusted_stop_loss_pct = adjusted_stop_loss_pct * 1.2  # Wider

            # Calculate stop-loss price
            stop_loss = buy_price * (1 - adjusted_stop_loss_pct/100)

            logger.info(f"{ticker} Dynamic stop-loss calculated: {stop_loss:,.0f} KRW (volatility: {volatility:.2f}%, stop-loss range: {adjusted_stop_loss_pct:.2f}%)")

            return stop_loss

        except Exception as e:
            logger.error(f"{ticker} Error calculating dynamic stop-loss: {str(e)}")
            return buy_price * 0.95  # Apply default 5% stop-loss on error

    async def _dynamic_target_price(self, ticker, buy_price):
        """Calculate dynamic target price based on individual stock volatility"""
        try:
            # Get stock volatility
            volatility = await self._get_stock_volatility(ticker)

            # Calculate target price based on volatility (higher volatility → higher target)
            # Apply volatility adjustment to base 10% target return
            base_target_pct = 10.0

            # Relative volatility ratio vs market average (15% assumed)
            relative_volatility = volatility / 15.0

            # Calculate adjusted target return (min 5%, max 30%)
            adjusted_target_pct = min(max(base_target_pct * relative_volatility, 5.0), 30.0)

            # Additional adjustment based on market condition
            if self.simple_market_condition == 1:  # Bull market
                adjusted_target_pct = adjusted_target_pct * 1.3  # Higher
            elif self.simple_market_condition == -1:  # Bear market
                adjusted_target_pct = adjusted_target_pct * 0.7  # Lower

            # Calculate target price
            target_price = buy_price * (1 + adjusted_target_pct/100)

            logger.info(f"{ticker} Dynamic target price calculated: {target_price:,.0f} KRW (volatility: {volatility:.2f}%, target return: {adjusted_target_pct:.2f}%)")

            return target_price

        except Exception as e:
            logger.error(f"{ticker} Error calculating dynamic target: {str(e)}")
            return buy_price * 1.1  # Apply default 10% target return on error

    async def process_reports(self, pdf_report_paths: List[str]) -> Tuple[int, int]:
        """
        Process analysis reports and make buy/sell decisions

        Args:
            pdf_report_paths: List of pdf analysis report file paths

        Returns:
            Tuple[int, int]: Buy count, Sell count
        """
        effects = effects_for(self, "process_reports")
        if effects is None:
            require_execution_runtime(self)
        try:
            logger.info(f"Starting processing of {len(pdf_report_paths)} reports")

            # Buy/Sell counters
            buy_count = 0
            sell_count = 0

            # 1. Update existing holdings and make sell decisions
            sold_stocks = await self.update_holdings()
            sell_count = len(sold_stocks)

            if sold_stocks:
                logger.info(f"{len(sold_stocks)} stocks sold")
                for stock in sold_stocks:
                    logger.info(f"Sold: {stock['company_name']}({stock['ticker']}) - Return: {stock['profit_rate']:.2f}% / Reason: {stock['reason']}")
            else:
                logger.info("No stocks sold")

            # 2. Analyze new reports and make buy decisions
            #
            # Parallel pre-pass: the expensive, holdings-order-INDEPENDENT scenario
            # analysis (`_analyze_report_core` → buy-scenario LLM, ~2-7.5 min each)
            # is computed for all reports concurrently, capped by a Semaphore. The
            # heavy LLM call dominates, so total latency drops from ~sum to ~max.
            # DB access inside each task is serialized by the agent's asyncio.Lock
            # (see StockTrackingAgent._get_db_lock), released around the LLM call.
            #
            # The holdings-dependent, ORDER-SENSITIVE gates (pyramid/holding checks,
            # pilot freeze, sector diversity, buy/order/commit) remain in the
            # sequential loop below and are UNCHANGED — they read DB state that
            # mutates as buys happen, so they must stay sequential. A per-path core
            # failure surfaces as {"success": False, ...} and is handled by the loop.
            semaphore = asyncio.Semaphore(TRADING_ANALYSIS_CONCURRENCY)

            async def _run_core(path: str) -> Tuple[str, Dict[str, Any]]:
                async with semaphore:
                    try:
                        return path, await self._analyze_report_core(path)
                    except Exception as e:
                        logger.error(f"Parallel core analysis failed: {path} - {e}")
                        logger.error(traceback.format_exc())
                        return path, {"success": False, "error": str(e)}

            logger.info(
                f"Parallel buy-analysis pre-pass: {len(pdf_report_paths)} reports, "
                f"concurrency={TRADING_ANALYSIS_CONCURRENCY}"
            )
            core_pairs = await asyncio.gather(
                *(_run_core(p) for p in pdf_report_paths)
            )
            core_results: Dict[str, Dict[str, Any]] = dict(core_pairs)

            analysis_failures = []
            # Preserve original report ordering for deterministic, order-sensitive gates.
            for pdf_report_path in pdf_report_paths:
                # Analyze report (reuse precomputed core from the parallel pre-pass;
                # falls back to computing it if missing).
                analysis_result = await self.analyze_report(
                    pdf_report_path,
                    precomputed_core=core_results.get(pdf_report_path),
                )

                if not analysis_result.get("success", False):
                    logger.error(f"Report analysis failed: {pdf_report_path} - {analysis_result.get('error', 'Unknown error')}")
                    analysis_failures.append(
                        f"{os.path.basename(pdf_report_path)}: {analysis_result.get('error', 'Unknown error')}"
                    )
                    continue

                # Skip if already holding this stock (no telegram message for already held stocks)
                if analysis_result.get("decision") == "Currently Held":
                    logger.info(f"Skipping stock already in holdings: {analysis_result.get('ticker')} - {analysis_result.get('company_name')}")
                    continue

                # Stock information and scenario
                ticker = analysis_result.get("ticker")
                company_name = analysis_result.get("company_name")
                current_price = analysis_result.get("current_price", 0)
                source_decision_id = f"report:{os.path.basename(pdf_report_path)}"
                scenario = dict(analysis_result.get("scenario", {}) or {})
                scenario.setdefault("_decision_id", source_decision_id)
                analysis_result["scenario"] = scenario
                if scenario.get("analysis_status") == "failed":
                    failure = scenario.get("analysis_error", "trading_scenario_unavailable")
                    logger.error(
                        "Trading scenario unavailable; suppressing misleading buy message: "
                        "%s(%s) error=%s",
                        company_name,
                        ticker,
                        failure,
                    )
                    analysis_failures.append(
                        f"{os.path.basename(pdf_report_path)}: {failure}"
                    )
                    continue
                sector = analysis_result.get("sector", "Unknown")
                sector_diverse = analysis_result.get("sector_diverse", True)
                rank_change_percentage = analysis_result.get("rank_change_percentage", 0)
                rank_change_msg = analysis_result.get("rank_change_msg", "")
                is_add = analysis_result.get("is_add", False)  # pyramiding (#288)

                # Check entry decision
                buy_score = scenario.get("buy_score", 0)
                # The BUY instruction compares effective_score = buy_score + macro_adjustment with min_score
                # (same contract as US _effective_buy_score); buy_score stays the AI's raw score for records.
                effective_score = _kr_effective_score(scenario)
                min_score = scenario.get("min_score", 0)
                llm_min_score = min_score
                scenario.pop("regime_entry_policy", None)
                decision = analysis_result.get("decision")
                entry_cash_amount = None
                rebound_pilot = False

                # Resolve the legacy dynamic-risk fallback before the final
                # deterministic gate so missing prices are validated rather
                # than silently filled only after the buy decision.
                if decision == "Enter" and (scenario.get("target_price") or 0) <= 0:
                    scenario["target_price"] = await self._dynamic_target_price(
                        ticker, current_price
                    )
                if decision == "Enter" and (scenario.get("stop_loss") or 0) <= 0:
                    scenario["stop_loss"] = await self._dynamic_stop_loss(
                        ticker, current_price
                    )

                # 레짐 적응 하한선(env-gated REGIME_MIN_SCORE_FLOOR, 기본 on: entry_score_policy). 플래그 ON 시
                # 약세장 하한(strong_bear 9 / bear·sideways 8)을 강제해 min_score 를 끌어올린다.
                # 아래 진입 게이트(effective_score < min_score → Skip)가 그대로 차단을 수행한다.
                # 레짐은 레거시 경로와 동일한 결정론적 현재 시장 레짐을 사용한다.
                # 종목별 LLM market_condition은 설명용이며 안전 게이트 입력으로 쓰지 않는다.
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
                        rebound_pilot = is_rebound_pilot_entry(
                            effective_score, llm_min_score, _fr, _pulse, decision
                        )
                        if rebound_pilot:
                            entry_cash_amount = configured_entry_amount(
                                getattr(self, "active_account", None), "kr", 0.5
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
                except EffectsFailure:
                    raise
                except Exception as _fe:
                    logger.warning(f"[REGIME_MIN_SCORE_FLOOR] fail-open, LLM min_score 유지: {_fe}")

                # Micro-split entries (30-80% of a slot) need only score >= 5 in every regime
                # (2026-10-02); only when the fractional plan can really be built.
                if effects is None:
                    from prism_core import micro_split_live
                    min_score, scenario = micro_split_live.relaxed_min_score(
                        self, market="KR", ticker=ticker, current_price=current_price, scenario=scenario,
                        min_score=min_score, is_add=is_add, rebound_pilot=rebound_pilot, logger=logger)
                    analysis_result["scenario"] = scenario

                rationale = scenario.get("rationale", "") or ""
                logger.info(f"Buy score check: {company_name}({ticker}) - Score: {buy_score} (effective {effective_score}), Min required score: {min_score}")
                logger.info(
                    f"Scenario decision: {company_name}({ticker}) - "
                    f"decision={decision!r}, sector_diverse={sector_diverse}, sector={sector!r}"
                )
                if rationale:
                    logger.info(f"Scenario rationale ({company_name}/{ticker}): {rationale[:300]}")

                _buy_gate = {"allowed": False, "reason": "not an entry candidate"}
                if decision == "Enter":
                    _buy_gate = self._evaluate_production_buy_gate(
                        scenario, current_price, score_override=effective_score, is_add=is_add
                    )
                    if not _buy_gate.get("allowed"):
                        logger.warning(
                            "[BUY_GATE][KR][enhanced] %s(%s) blocked: %s",
                            company_name, ticker, _buy_gate.get("reason", "unknown"),
                        )

                try:
                    slots_used = await self._get_current_slots_count()
                except Exception:
                    slots_used = None
                scenario = dict(scenario)
                scenario["_decision_context"] = {
                    "decision": decision,
                    "buy_score": buy_score, "effective_score": effective_score,
                    "min_score": min_score,
                    "gate_allowed": bool(_buy_gate.get("allowed")),
                    "gate_reason": _buy_gate.get("reason"),
                    "gate_findings": _buy_gate.get("findings") or [],
                    "sideways_from_bull": _buy_gate.get("sideways_from_bull"),
                    "narrow_bull": _buy_gate.get("narrow_bull"),
                    "market_breadth": _buy_gate.get("market_breadth"),
                    "sector_diverse": bool(sector_diverse),
                    "is_add": bool(is_add),
                    "rebound_pilot": bool(rebound_pilot),
                    "slots_used": slots_used,
                    "slots_max": getattr(self, "max_slots", 10),
                }
                analysis_result["scenario"] = scenario

                # Respect AI agent's decision (consistent with US logic)
                # AI considers qualitative factors (RSI, support structure, volume, sector outlook, etc.)
                # beyond just the score, so do not override its decision
                if buy_score > 0 and effective_score >= min_score and sector_diverse and decision != "Enter":
                    logger.info(
                        f"AI decision respected: {company_name}({ticker}) - "
                        f"Score {effective_score} >= {min_score} but decision='{decision}', keeping Skip"
                    )

                # Generate message if not buying (watch/insufficient score/sector constraints)
                if (
                    decision != "Enter"
                    or (effective_score < min_score and not rebound_pilot)
                    or not sector_diverse
                    or (decision == "Enter" and not _buy_gate.get("allowed", False))
                ):
                    # Build a single reason string that lists ALL applicable causes,
                    # ordered by who actually blocked the entry. AI judgment is shown
                    # first when the AI itself rejected — so the displayed reason
                    # matches the rationale in the same message.
                    reason_parts = []
                    _ai_entered = decision == "Enter"     # before a low score flips it to Skip

                    if decision != "Enter":
                        reason_parts.append(f"AI 판단: {decision}")
                    elif effective_score < min_score and not rebound_pilot:
                        # AI said Enter but score is below threshold — flip to Skip
                        decision = "Skip"
                        logger.info(
                            f"Decision changed due to insufficient buy score: "
                            f"{company_name}({ticker}) - Enter → Skip "
                            f"(Score: {effective_score} < {min_score})"
                        )

                    if effective_score < min_score and not rebound_pilot:
                        reason_parts.append(f"점수 부족 ({effective_score}/{min_score})")
                    if not sector_diverse:
                        from prism_core.sector_cap import sector_cap_note
                        from prism_core.sector_names import sectors_overlap
                        cap_note = sector_cap_note(self, "stock_holdings", sector, same_sector=sectors_overlap)
                        reason_parts.append(f"섹터 집중 ({cap_note or sector})")
                    if decision == "Enter" and not _buy_gate.get("allowed", False):
                        reason_parts.append(
                            f"결정론적 게이트: {_buy_gate.get('reason', '차단')}"
                        )

                    reason = " / ".join(reason_parts) if reason_parts else "기타"
                    from prism_core.skip_reasons import decision_fields as _skip_fields
                    _skip_detail = _skip_fields(
                        ai_entry=_ai_entered,
                        score_below_min=effective_score < min_score and not rebound_pilot,
                        sector_blocked=not sector_diverse, gate=_buy_gate)
                    from messaging.korean_trading_message import hold_reason_display, stored_skip_reason
                    display_reason = hold_reason_display(reason, scenario)

                    # Market condition info — translate regime label to Korean for display
                    market_condition_text = scenario.get("market_condition") or ""
                    _regime_labels_ko = {
                        "parabolic": "폭주 강세장",
                        "strong_bull": "강한 강세장", "moderate_bull": "보통 강세장",
                        "sideways": "횡보장", "moderate_bear": "보통 약세장", "strong_bear": "강한 약세장"
                    }
                    for eng, ko in _regime_labels_ko.items():
                        if market_condition_text.startswith(eng):
                            market_condition_text = market_condition_text.replace(eng, ko, 1)
                            break

                    # When the AI decided "Enter" but a rule still deferred the trade
                    # (e.g., sector concentration cap), say so on the decision line; the
                    # "보류 사유" line below names the rule and its counts.
                    from prism_core.sector_cap import deferred_decision_line
                    decision_display = deferred_decision_line(decision == "Enter", decision)

                    # Generate skip message
                    skip_message = f"⚠️ 매수 보류: {company_name}({ticker})\n" \
                                   f"현재가: {current_price:,.0f}원\n" \
                                   f"매수 Score: {buy_score}/10\n" \
                                   f"결정: {decision_display}\n" \
                                   f"시장 상황: {market_condition_text}\n" \
                                   f"산업군: {scenario.get('sector', '알 수 없음')}\n" \
                                   f"보류 사유: {display_reason}\n" \
                                   f"분석 의견: {scenario.get('rationale', '정보 없음')}"

                    # Add trigger win rate
                    trigger_info = getattr(self, 'trigger_info_map', {}).get(ticker, {})
                    trigger_type_for_rate = trigger_info.get('trigger_type', '')
                    trigger_win_rate = self._get_trigger_win_rate(trigger_type_for_rate)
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
                    logger.info(f"Purchase deferred: {company_name}({ticker}) - {reason}")

                    # Save watch list stocks to watchlist_history table
                    await self._save_watchlist_item(
                        ticker=ticker,
                        company_name=company_name,
                        current_price=current_price,
                        buy_score=buy_score,
                        min_score=min_score,
                        decision=decision,
                        skip_reason=stored_skip_reason(reason, scenario),
                        scenario=scenario,
                        sector=sector,
                        skip_detail=_skip_detail,
                    )

                    continue

                # Re-entry cooldown gate. base StockTrackingAgent가 적용하는 쿨다운을
                # enhanced 매수 루프가 그동안 우회하고 있었다(=삼성전기 익일 재매수 미차단 버그).
                # 손실/리스크 청산 후 window(기본 loss 24h) 내 재매수를 veto. is_add(피라미딩)는 제외.
                _cd_block = False
                if decision == "Enter" and not is_add:
                    try:
                        from reentry_cooldown import reentry_block, COOLDOWN_LIVE, COOLDOWN_RISK_EXIT_LIVE
                        _account_key, _ = self._account_scope()
                        _cd = reentry_block(
                            "KR", ticker, account_key=_account_key,
                            db_path=self.db_path, fail_closed=True,
                        )
                    except Exception as _cd_error:
                        logger.error("[REENTRY_COOLDOWN][KR][enhanced] check failed closed: %s", _cd_error)
                        _cd = {
                            "action": "BLOCK_CHECK_ERROR", "market": "KR", "ticker": ticker,
                            "last_sell": None, "last_ret": 0.0, "gap_hours": 0.0,
                            "window_hours": 24.0, "after_loss": False, "risk_exit": True,
                            "check_error": type(_cd_error).__name__,
                        }
                        COOLDOWN_LIVE, COOLDOWN_RISK_EXIT_LIVE = True, True
                    if _cd:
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

                scenario["_decision_context"]["cooldown_blocked"] = bool(_cd_block)
                entry_eligible = (
                    decision == "Enter"
                    and (effective_score >= min_score or rebound_pilot)
                    and sector_diverse
                    and not _cd_block
                    and _buy_gate.get("allowed", False)
                )
                if entry_eligible:
                    trigger_info = getattr(self, "trigger_info_map", {}).get(ticker, {}) or {}
                    observe_or_emit(self, emit_trading_context,
                        "candidate.evaluated",
                        market="KR",
                        ticker=ticker,
                        company_name=company_name,
                        decision_id=source_decision_id,
                        trigger_type=trigger_info.get("trigger_type"),
                        trigger_mode=trigger_info.get("trigger_mode"),
                        scenario=scenario,
                        decision_context={
                            **scenario["_decision_context"],
                            "selected_for_entry": True,
                            "price": current_price,
                        },
                        portfolio_context={
                            "slots_used": slots_used,
                            "slots_max": getattr(self, "max_slots", 10),
                        },
                        source="kr_enhanced_decision",
                        research_context=getattr(self, "_trend_research_snapshots", {}).get(ticker),
                    )
                    from observability.decision_inputs import emit_decision_inputs
                    emit_decision_inputs(self, market="KR", ticker=ticker, decision_id=source_decision_id,
                                         scenario=scenario, current_price=current_price, decision="Enter",
                                         source="kr_enhanced_decision")

                # Process buy if entry decision
                if entry_eligible:
                    buy_count += await self._enter_eligible_candidate(
                        ticker=ticker, company_name=company_name, current_price=current_price,
                        scenario=scenario, analysis_result=analysis_result, buy_score=effective_score,
                        min_score=min_score, is_add=is_add, rebound_pilot=rebound_pilot,
                        entry_cash_amount=entry_cash_amount, rank_change_msg=rank_change_msg,
                        source_decision_id=source_decision_id, sector=sector, buy_gate=_buy_gate,
                        effects=effects,
                    )

            # A silently skipped candidate is a buy decision that never ran —
            # surface it to the channel (2026-07-13: KRX outage skipped all 3
            # candidates and nobody was notified).
            if analysis_failures:
                if effects is not None:
                    effects.observe("analysis_failure", status="CASE_INCOMPLETE")
                    raise EffectsFailure("One or more isolated BUY analyses failed")
                try:
                    if getattr(self, "telegram_config", None):
                        from telegram_config import send_buy_analysis_failure_alert
                        await send_buy_analysis_failure_alert(
                            self.telegram_config, len(analysis_failures), len(pdf_report_paths),
                            market="KR", detail="; ".join(analysis_failures[:3])
                        )
                except Exception as alert_err:
                    logger.error(f"Buy-analysis failure alert send failed: {alert_err}")

            logger.info(f"Report processing complete - Strategy entries: {buy_count} items, Sold: {sell_count} items")
            return buy_count, sell_count

        except EffectsFailure:
            raise
        except Exception as e:
            logger.error(f"Error processing reports: {str(e)}")
            if effects is not None:
                raise EffectsFailure("Isolated enhanced report processing did not complete") from None
            logger.error(traceback.format_exc())
            return 0, 0

    async def _enter_eligible_candidate(self, *, ticker, company_name, current_price, scenario, analysis_result,
                                        buy_score, min_score, is_add, rebound_pilot, entry_cash_amount,
                                        rank_change_msg, source_decision_id, sector, buy_gate, effects,
                                        source="kr_enhanced_batch", lock_held=False, require_micro_plan=False):
        """Entry steps for a candidate that passed every decision gate (fresh quote, micro-split sizing,
        pending/legacy order path, B3 capture, signal publish). Returns 1 when a strategy entry was
        recorded, else 0.

        Factored out of process_reports without behaviour change so the re-entry v3 LIVE path
        (enter_reentry_candidate) reuses the exact batch entry pipeline. Runs under the market entry
        lock shared with re-entry v3 (prism_core/entry_lock.py; the batch waits up to 120s, then goes on
        as before). Virtual-account runs (effects is not None) never touch the real lock.
        require_micro_plan (re-entry only) never falls back to a full slot.
        """
        if not lock_held and effects is None:
            from prism_core.entry_lock import entry_lock
            async with entry_lock("KR", timeout=120):
                return await self._enter_eligible_candidate(
                    ticker=ticker, company_name=company_name, current_price=current_price, scenario=scenario,
                    analysis_result=analysis_result, buy_score=buy_score, min_score=min_score, is_add=is_add,
                    rebound_pilot=rebound_pilot, entry_cash_amount=entry_cash_amount,
                    rank_change_msg=rank_change_msg, source_decision_id=source_decision_id, sector=sector,
                    buy_gate=buy_gate, effects=effects, source=source, lock_held=True,
                    require_micro_plan=require_micro_plan)
        try:
            current_price = await self._refresh_buy_boundary(
                ticker, scenario, analysis_result,
                buy_score=buy_score, is_add=is_add,
            )
        except EffectsFailure:
            raise
        except Exception as quote_error:
            logger.warning("[BUY_QUOTE][KR][enhanced] %s entry blocked: %s", ticker, quote_error)
            scenario["_decision_context"].update(
                gate_allowed=False,
                gate_reason="fresh_quote_revalidation_failed",
            )
            # A completed analysis is still reportable when the final
            # safety gate blocks entry. Never classify this as a buy.
            skip_message = (
                f"⚠️ 매수 보류: {company_name}({ticker})\n\n"
                f"매수 Score: {buy_score}점 (최소 기준: {min_score}점)\n"
                "최종 결과: 매수 보류 — 주문하지 않았습니다.\n\n"
                f"{fresh_quote_block_reason_ko(quote_error)} "
                "분석 의견과 별개로 안전 검증에 따라 진입을 차단했습니다."
            )
            self._msg_types.append("analysis")
            self.message_queue.append(skip_message)
            await self._save_watchlist_item(
                ticker=ticker, company_name=company_name,
                current_price=current_price, buy_score=buy_score,
                min_score=min_score, decision="Watch",
                skip_reason="Fresh quote unavailable or scenario invalid at refreshed price",
                scenario=scenario, sector=sector, was_traded=False,
            )
            return 0
        if not is_add:
            account = getattr(self, "active_account", None) or {}
            observe_or_emit(self, emit_micro_split_shadow,
                market="KR", ticker=ticker,
                decision_id=source_decision_id,
                account_id=str(account.get("account_key") or "default"),
                unit_amount=account.get("buy_amount_krw"),
                current_price=current_price,
                baseline_position_fraction=(scenario.get("regime_entry_policy") or {}).get("position_fraction"),
                regime=(
                    buy_gate.get("effective_regime")
                    or scenario.get("_deterministic_market_regime")
                    or scenario.get("market_condition")
                    or "unknown"
                ),
            )
        micro_plan = None
        from prism_core import micro_split_live, pyramid_ledger
        pyramid_row = bool(is_add) and micro_split_live.pyramid_rows_enabled()
        if effects is None and (not is_add or pyramid_row) and not rebound_pilot:
            # Micro-split LIVE: B3 first allocation sizes the real order (legacy full slot if OFF/unavailable).
            # A pyramid row (flag on) is its own micro-split position, sized like a first entry without tilt.
            # Conviction tilt only for regular batch entries; re-entry v3 (require_micro_plan) passes none.
            if pyramid_row:
                def _pyramid_gate(ok, reason, allocation=None):
                    pyramid_ledger.emit_gate(
                        self, market="KR", ticker=ticker, stage="sizing", allowed=ok, reason=reason,
                        existing={"avg_buy_price": analysis_result.get("existing_avg_buy_price"),
                                  "row_count": analysis_result.get("existing_row_count")},
                        current_price=current_price, regime=scenario.get("_deterministic_market_regime"),
                        planned_allocation=allocation, decision_id=source_decision_id)
                # Free-row reserve before sizing, so a blocked row never records an add plan.
                _row_ok, _row_reason = micro_split_live.pyramid_slot_check(
                    self, market="KR", ticker=ticker, logger=logger,
                    regime=scenario.get("_deterministic_market_regime"))
                if not _row_ok:
                    _pyramid_gate(False, _row_reason)
                    return 0
            micro_plan, micro_cash, scenario = micro_split_live.prepare_entry(
                self, market="KR", ticker=ticker, current_price=current_price, scenario=scenario,
                decision_ref=scenario.get("_decision_id") or source_decision_id,
                account=getattr(self, "active_account", None), logger=logger,
                trigger_type=None if (require_micro_plan or pyramid_row) else (
                    (getattr(self, "trigger_info_map", None) or {}).get(ticker) or {}).get("trigger_type"),
                pyramid_row=pyramid_ledger.lineage(self, "KR", ticker) if pyramid_row else None,
                # Regular first buys only, like the conviction tilt (the master download runs off the event loop).
                leader=None if (require_micro_plan or pyramid_row) else await asyncio.to_thread(
                    self._leader_first_buy_input, ticker))
            if pyramid_row:
                if micro_plan is None:  # never a full-slot pyramid row
                    _pyramid_gate(False, "PYRAMID_ROW_NO_MICRO_PLAN")
                    return 0
                _pyramid_gate(True, _row_reason, micro_split_live.allocation(scenario))
            if micro_plan is not None:
                entry_cash_amount = micro_cash
                analysis_result["scenario"] = scenario
            elif micro_split_live.gate_score_override(scenario) is not None:
                # Admitted only by the micro-split score floor: never buy a full slot.
                logger.warning("[MICRO_SPLIT_SCORE][KR] %s(%s) plan unavailable at order time; "
                               "relaxed-score entry skipped", company_name, ticker)
                return 0
        if require_micro_plan and micro_plan is None:
            logger.warning("[REENTRY_V3][KR] %s(%s) micro-split plan unavailable; no full-slot re-entry",
                           company_name, ticker)
            return 0
        if effects is not None:
            if is_add or await self._is_ticker_in_holdings(ticker):
                raise EffectsFailure("Existing strategy campaign requires explicit lifecycle transition")
            from stock_tracking_agent import _row_limit
            if await self._get_current_slots_count() >= _row_limit(self):
                raise EffectsFailure("Strategy slot capacity changed at entry boundary")
            applied = effects.record_entry(ticker=ticker, company_name=company_name,
                price=current_price, scenario=scenario, is_add=False)
            effects.observe("strategy_entry", status="RECORDED" if applied else "REPLAYED", ticker=ticker)
            return int(applied)
        if self._position_pending_kr_enabled():
            prepared = None
            active_account = getattr(self, "active_account", None)
            account_label = (
                self._safe_account_log_label(active_account)
                if active_account
                else "unavailable"
            )
            try:
                if scenario.get("target_price", 0) <= 0:
                    scenario["target_price"] = (
                        await self._dynamic_target_price(
                            ticker, current_price
                        )
                    )
                if scenario.get("stop_loss", 0) <= 0:
                    scenario["stop_loss"] = await self._dynamic_stop_loss(
                        ticker, current_price
                    )
                prepared = self._prepare_pending_kr_entry(
                    ticker=ticker,
                    company_name=company_name,
                    current_price=current_price,
                    scenario=scenario,
                    rank_change_msg=rank_change_msg,
                    source_decision_id=source_decision_id,
                    source=source,
                    is_add=bool(is_add),
                    expected_open_count=(
                        analysis_result.get("existing_row_count")
                        if is_add
                        else None
                    ),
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
                        "[POSITION-PENDING][KR] enhanced entry unresolved "
                        "account=%s symbol=%s intent=%s status=%s "
                        "action=manual_review",
                        account_label,
                        ticker,
                        prepared.intent.id,
                        intent_status,
                    )
                    return 0
                self._complete_pending_kr_entry(prepared)
                self._record_broker_entry_observation(ticker, source_decision_id, getattr(prepared.intent, "source_position_id", None), prepared.intent.id, trade_result)
                if is_add:
                    pyramid_ledger.emit_row_opened(self, market="KR", ticker=ticker, scenario=scenario,
                                                   position_id=getattr(prepared.intent, "source_position_id", None))
                if (not is_add or micro_plan is not None) and not rebound_pilot:
                    try:  # fail-open: never affects the entry
                        from observability.b3_ae_capture import capture_entry as _b3_ae_entry
                        _b3_ae_entry(
                            self, market="KR", ticker=ticker,
                            account_key=self._account_scope()[0],
                            position_id=getattr(prepared.intent, "source_position_id", None),
                            entry_price=current_price, stop_loss=scenario.get("stop_loss"),
                            decision_ref=scenario.get("_decision_id") or source_decision_id,
                            plan=micro_plan, mode="LIVE" if micro_plan is not None else "SHADOW",
                        )
                    except Exception as b3_error:  # noqa: BLE001 - SHADOW must never affect the trade
                        logger.warning("[B3_AE] capture unavailable: %s", b3_error)
            except asyncio.CancelledError:
                logger.critical(
                    "[POSITION-PENDING][KR] enhanced entry cancelled "
                    "account=%s symbol=%s intent=%s status=UNKNOWN "
                    "action=manual_review",
                    account_label,
                    ticker,
                    prepared.intent.id if prepared else "unreserved",
                )
                raise
            except Exception as error:
                logger.critical(
                    "[POSITION-PENDING][KR] enhanced entry unresolved "
                    "account=%s symbol=%s intent=%s status=%s "
                    "action=manual_review error=%s",
                    account_label,
                    ticker,
                    prepared.intent.id if prepared else "unreserved",
                    "UNKNOWN" if prepared else "PREPARE_FAILED",
                    type(error).__name__,
                )
                return 0

            if trade_result["success"]:
                logger.info(
                    f"Actual purchase successful: {trade_result['message']}"
                )
            else:
                logger.error(
                    f"Actual purchase failed: {trade_result['message']}"
                )
                from prism_core.ops_alert import alert_buy_rejected
                await alert_buy_rejected("KR", ticker, trade_result, "KR 매매 로그(Actual purchase failed)")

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
                    f"Buy signal publish failed (non-critical): {signal_err}"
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
                    f"GCP buy signal publish failed (non-critical): {signal_err}"
                )

            logger.info(
                f"Strategy entry recorded: {company_name}({ticker}) @ "
                f"{current_price:,.0f} KRW"
            )
            return 1

        # Process buy (is_add => pyramiding additional independent row, #288)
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
            account_key, account_name = self._account_scope()
            opened_position_id = legacy_position_id(
                "KR", buy_result.legacy_holding_id
            )
            if is_add:
                pyramid_ledger.emit_row_opened(self, market="KR", ticker=ticker, scenario=scenario,
                                               position_id=opened_position_id)
            if (not is_add or micro_plan is not None) and not rebound_pilot:
                # B3 all-entries SHADOW: fail-open, before the broker order.
                try:  # fail-open: never affects the entry
                    from observability.b3_ae_capture import capture_entry as _b3_ae_entry
                    _b3_ae_entry(
                        self, market="KR", ticker=ticker, account_key=account_key,
                        position_id=opened_position_id, entry_price=current_price,
                        stop_loss=scenario.get("stop_loss"),
                        decision_ref=scenario.get("_decision_id") or source_decision_id,
                        plan=micro_plan, mode="LIVE" if micro_plan is not None else "SHADOW",
                    )
                except Exception as b3_error:  # noqa: BLE001 - SHADOW must never affect the trade
                    logger.warning("[B3_AE] capture unavailable: %s", b3_error)
            order_intent = OrderIntent.create(
                market="KR",
                account_id=account_key,
                symbol=ticker,
                side="buy",
                order_style="smart",
                source=source,
                source_decision_id=source_decision_id,
                source_position_id=opened_position_id,
                cash_amount=entry_cash_amount,
                limit_price=current_price,
                reason="AI analysis entry",
            )
            # Call actual account trading function (async)
            try:
                trade_result = self._pilot_broker_budget_block(scenario, entry_cash_amount, current_price)
                if trade_result is None:
                    async with ExecutionService.domestic(
                        account_name=account_name,
                        db_path=self.db_path,
                    ) as trading:
                        # Execute async buy with limit price for reserved orders
                        trade_result = await trading.execute_buy(
                            stock_code=ticker,
                            buy_amount=entry_cash_amount,
                            limit_price=current_price,
                            intent=order_intent,
                            quote_validator=self._buy_quote_validator(scenario, is_add=is_add, ticker=ticker, account_key=order_intent.account_id),
                            **({"strict_budget": True} if ((scenario.get("regime_entry_policy") or {}).get("mode") == "rebound_pilot" or scenario.get("micro_split")) else {}),
                        )
                        if scenario.get("micro_split"):  # strict budget sizes at int(limit_price)
                            micro_split_live.record_order_price(self, market="KR", row_id=buy_result.legacy_holding_id,
                                                                price=int(current_price), logger=logger)
            except OrderOutcomeUnknown as error:
                self._link_position_entry_intent(
                    legacy_holding_id=buy_result.legacy_holding_id,
                    account_key=account_key,
                    intent_id=error.intent_id,
                )
                raise

            persisted_intent_id = trade_result.get("intent_id")
            if persisted_intent_id:
                self._link_position_entry_intent(
                    legacy_holding_id=buy_result.legacy_holding_id,
                    account_key=account_key,
                    intent_id=persisted_intent_id,
                )

            self._record_broker_entry_observation(ticker, source_decision_id, opened_position_id, trade_result.get("intent_id") or order_intent.id, trade_result)
            if trade_result['success']:
                logger.info(f"Actual purchase successful: {trade_result['message']}")
            else:
                logger.error(f"Actual purchase failed: {trade_result['message']}")
                from prism_core.ops_alert import alert_buy_rejected
                await alert_buy_rejected("KR", ticker, trade_result, "KR 매매 로그(Actual purchase failed)")

            # [Optional] Publish buy signal via Redis Streams
            # Auto-skipped if Redis not configured (requires UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN)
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

            # [Optional] Publish buy signal via GCP Pub/Sub
            # Auto-skipped if GCP not configured (requires GCP_PROJECT_ID, GCP_PUBSUB_TOPIC_ID)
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

        if buy_success:
            logger.info(f"Strategy entry recorded: {company_name}({ticker}) @ {current_price:,.0f} KRW")
            return 1
        logger.warning(f"Purchase failed: {company_name}({ticker})")
        return 0


    async def enter_reentry_candidate(self, *, ticker, company_name, current_price, scenario, sector,
                                      source_decision_id, rank_change_msg=""):
        """Re-entry v3 LIVE (prism_core/reentry_v3_live.py): the batch's deterministic entry checks for an
        approved re-entry recheck, then the batch entry pipeline (_enter_eligible_candidate).

        Runs under the KR entry lock shared with the batch (fail closed when busy). Checks, in order:
        already held and slots (strict reads: a DB error skips the buy), sector limit, the signal price
        band on a fresh quote, regime/trend stamp and the stop cap of the tracker regime, regime score
        floor (env-gated), micro-split score floor, buy score >= min score, final buy gate, re-entry
        cooldown, no official event in progress (prism_core.corporate_filings), an available micro-split plan (never a full slot). Emits the batch's
        candidate.evaluated / decision-input events. Returns {"bought", "reason", "holding_ids",
        "entry_price", "account_refs"}; no watchlist row or skip message is written for a refusal.
        """
        from prism_core import micro_split_live
        from prism_core import reentry_v3_live as live
        from prism_core.entry_lock import entry_lock
        effects = effects_for(self, "process_reports")
        if effects is None:
            require_execution_runtime(self)
        scenario = dict(scenario)
        scenario.setdefault("_decision_id", source_decision_id)
        meta = scenario.get("reentry") or {}
        if str(scenario.get("decision", "")).strip().lower() not in live.APPROVE:
            return {"bought": False, "reason": "not_an_entry"}
        async with entry_lock("KR", timeout=30) as locked:
            if not locked:
                return {"bought": False, "reason": "entry_lock_busy"}
            account_key = self._account_scope()[0]
            try:
                held, slots_used = live.strict_position_counts(self.cursor, "stock_holdings", ticker, account_key)
            except Exception as error:  # noqa: BLE001 - fail closed on the re-entry path
                logger.error("[REENTRY_V3][KR] holdings check failed closed: %s", type(error).__name__)
                return {"bought": False, "reason": "holdings_check_error"}
            if held:
                return {"bought": False, "reason": "already_held"}
            if self._rows_full(slots_used, scenario):
                return {"bought": False, "reason": "max_slots"}
            if not await self._check_sector_diversity(sector):
                return {"bought": False, "reason": "sector_limit"}
            try:
                current_price = float(effects.quote(ticker) if effects is not None
                                      else (await self._get_fresh_buy_quote(ticker))["price"])
            except Exception as error:  # noqa: BLE001 - no fresh quote, no order
                logger.warning("[REENTRY_V3][KR] %s fresh quote unavailable: %s", ticker, type(error).__name__)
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
            buy_score = _kr_effective_score(scenario)    # effective score, as in the batch
            min_score = scenario.get("min_score", 0) or 0
            # A rule-approved re-entry has no AI score: the score floors do not apply, every other check does.
            rule_approved = live.deterministic_approval(scenario)
            try:
                from cores.regime_policy import (effective_min_score, get_market_pulse_state,
                                                 regime_min_score_floor_enabled)
                if not rule_approved and regime_min_score_floor_enabled():
                    pulse = effects.market_pulse() if effects is not None else get_market_pulse_state("kr")
                    min_score = max(min_score, effective_min_score(min_score, self._buy_floor_regime(), pulse))
            except EffectsFailure:
                raise
            except Exception as floor_error:  # same fail-open as the batch
                logger.warning(f"[REGIME_MIN_SCORE_FLOOR] fail-open, LLM min_score 유지: {floor_error}")
            if effects is None and not rule_approved:
                min_score, scenario = micro_split_live.relaxed_min_score(
                    self, market="KR", ticker=ticker, current_price=current_price, scenario=scenario,
                    min_score=min_score, is_add=False, rebound_pilot=False, logger=logger)
            if not rule_approved and buy_score < min_score:
                return {"bought": False, "reason": f"score_below_min({buy_score}<{min_score})"}
            buy_gate = self._evaluate_production_buy_gate(scenario, current_price, score_override=buy_score,
                                                          is_add=False)
            if not buy_gate.get("allowed"):
                return {"bought": False, "reason": f"buy_gate:{buy_gate.get('reason', 'blocked')}"}
            try:
                from reentry_cooldown import COOLDOWN_LIVE, COOLDOWN_RISK_EXIT_LIVE, reentry_block
                cooldown = reentry_block("KR", ticker, account_key=account_key, db_path=self.db_path,
                                         fail_closed=True)
                enforce = bool(cooldown) and (bool(cooldown.get("check_error")) or (COOLDOWN_LIVE and (
                    COOLDOWN_RISK_EXIT_LIVE or not (cooldown.get("risk_exit") and not cooldown.get("after_loss")))))
            except Exception as cooldown_error:  # fail closed like the batch
                logger.error("[REENTRY_COOLDOWN][KR][reentry_v3] check failed closed: %s", cooldown_error)
                enforce = True
            if enforce:
                return {"bought": False, "reason": "reentry_cooldown"}
            # The batch BUY reads the official filing block (no entry while a control tender offer, a
            # delisting or a trading halt is in progress); a rule-approved re-entry has no AI to read it.
            from prism_core.corporate_filings import reentry_blocking_events_async
            filings = await reentry_blocking_events_async("KR", ticker)
            if filings["blocking"]:
                logger.warning("[REENTRY_V3][KR] %s official event in progress: %s", ticker,
                               "; ".join(filings["blocking"]))
                return {"bought": False, "reason": "corp_event_in_progress"}
            if not micro_split_live.live_enabled("KR") or not micro_split_live.plan_available(
                    self, market="KR", ticker=ticker, current_price=current_price,
                    stop_loss=scenario.get("stop_loss")):
                return {"bought": False, "reason": "no_micro_plan"}
            # A rule-approved re-entry has no AI score: record unknown, not 0 (MISSING stays MISSING).
            scenario["_decision_context"] = {"decision": "Enter", "buy_score": None if rule_approved else buy_score,
                                             "min_score": None if rule_approved else min_score,
                                             "gate_allowed": True, "gate_reason": buy_gate.get("reason"),
                                             "gate_findings": buy_gate.get("findings") or [], "sector_diverse": True,
                                             "is_add": False, "rebound_pilot": False, "slots_used": slots_used,
                                             "slots_max": getattr(self, "max_slots", 10), "source": "reentry_v3",
                                             "official_filings": filings["status"]}
            trigger_info = getattr(self, "trigger_info_map", {}).get(ticker, {}) or {}
            observe_or_emit(self, emit_trading_context, "candidate.evaluated", market="KR", ticker=ticker,
                            company_name=company_name, decision_id=source_decision_id,
                            trigger_type=trigger_info.get("trigger_type"), trigger_mode=trigger_info.get("trigger_mode"),
                            scenario=scenario,
                            decision_context={**scenario["_decision_context"], "selected_for_entry": True,
                                              "price": current_price},
                            portfolio_context={"slots_used": slots_used, "slots_max": getattr(self, "max_slots", 10)},
                            source="kr_reentry_v3_decision",
                            research_context=getattr(self, "_trend_research_snapshots", {}).get(ticker))
            from observability.decision_inputs import emit_decision_inputs
            emit_decision_inputs(self, market="KR", ticker=ticker, decision_id=source_decision_id, scenario=scenario,
                                 current_price=current_price, decision="Enter", source="kr_reentry_v3_decision")
            analysis_result = {"ticker": ticker, "company_name": company_name, "current_price": current_price,
                               "decision": "Enter", "scenario": scenario, "sector": sector}
            bought = await self._enter_eligible_candidate(
                ticker=ticker, company_name=company_name, current_price=current_price, scenario=scenario,
                analysis_result=analysis_result, buy_score=buy_score, min_score=min_score, is_add=False,
                rebound_pilot=False, entry_cash_amount=None, rank_change_msg=rank_change_msg,
                source_decision_id=source_decision_id, sector=sector, buy_gate=buy_gate, effects=effects,
                source="kr_reentry_v3", lock_held=True, require_micro_plan=True)
            if not bought:
                return {"bought": False, "reason": "entry_not_completed"}
            holding_ids, entry_price = [], None
            try:
                row = self.cursor.execute("SELECT id, buy_price FROM stock_holdings WHERE ticker = ? AND account_key = ? "
                                          "ORDER BY id DESC LIMIT 1", (ticker, account_key)).fetchone()
                if row:
                    holding_ids, entry_price = [int(row[0])], row[1]
            except Exception as link_error:  # noqa: BLE001 - the link is bookkeeping only (reconciled later)
                logger.warning("[REENTRY_V3][KR] %s holding link lookup failed (%s); ledger reconciles later",
                               ticker, type(link_error).__name__)
            return {"bought": True, "reason": "bought", "holding_ids": holding_ids, "entry_price": entry_price,
                    "account_refs": [live.account_ref(account_key)]}

    async def _buy_stock_with_position(self, ticker: str, company_name: str, current_price: float, scenario: Dict[str, Any], rank_change_msg: str = "", is_add: bool = False) -> LegacyPositionWriteResult:
        """
        Stock buy processing (override parent class method)

        is_add: pyramiding add (#288) — passed through to the parent buy path.
        """
        require_execution_runtime(self)
        try:
            # Calculate dynamically if target price/stop-loss is missing or 0 in scenario
            if scenario.get('target_price', 0) <= 0:
                target_price = await self._dynamic_target_price(ticker, current_price)
                scenario['target_price'] = target_price
                logger.info(f"{ticker} Dynamic target price calculated: {target_price:,.0f} KRW")

            if scenario.get('stop_loss', 0) <= 0:
                stop_loss = await self._dynamic_stop_loss(ticker, current_price)
                scenario['stop_loss'] = stop_loss
                logger.info(f"{ticker} Dynamic stop-loss calculated: {stop_loss:,.0f} KRW")

            return await super()._buy_stock_with_position(
                ticker,
                company_name,
                current_price,
                scenario,
                rank_change_msg,
                is_add=is_add,
            )

        except Exception as e:
            logger.error(f"{ticker} Error during purchase processing: {str(e)}")
            logger.error(traceback.format_exc())
            return LegacyPositionWriteResult(False, None)

    async def _save_watchlist_item_legacy(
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
        was_traded: bool = False
    ) -> bool:
        """
        Save stocks not purchased to watchlist_history table and analysis_performance_tracker

        Args:
            ticker: Stock ticker
            company_name: Company name
            current_price: Current price
            buy_score: Buy score
            min_score: Minimum required score
            decision: Decision (entry/watch)
            skip_reason: Deferral reason
            scenario: Complete scenario information
            sector: Sector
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
            investment_period = scenario.get('investment_period', 'Short-term')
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

            # Save to watchlist_history with trigger info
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
                    1 if was_traded else 0
                )
            )

            # Get the last inserted ID for foreign key reference
            watchlist_id = self.cursor.lastrowid

            # Also save to analysis_performance_tracker for tracking
            self.cursor.execute(
                """
                INSERT INTO analysis_performance_tracker
                (watchlist_id, ticker, company_name, trigger_type, trigger_mode,
                 analyzed_date, analyzed_price, decision, was_traded, skip_reason,
                 buy_score, min_score, target_price, stop_loss, risk_reward_ratio,
                 tracking_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    watchlist_id,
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
                    now
                )
            )

            self.conn.commit()

            logger.info(f"{ticker}({company_name}) Watchlist save complete - Score: {buy_score}/{min_score}, Reason: {skip_reason}, Trigger: {trigger_type}")
            return True

        except Exception as e:
            logger.error(f"{ticker} Error saving watchlist: {str(e)}")
            logger.error(traceback.format_exc())
            return False

    async def _analyze_trend(self, ticker, days=14):
        """Analyze stock's short-term trend"""
        try:
            # Fetch data
            today = datetime.now()
            start_date = (today - timedelta(days=days)).strftime("%Y%m%d")
            end_date = today.strftime("%Y%m%d")

            from cores.market_data import get_market_ohlcv_by_date
            df = get_market_ohlcv_by_date(start_date, end_date, ticker)

            if df.empty:
                return 0  # Neutral (no data)

            # Calculate trend
            prices = df['Close'].values
            x = np.arange(len(prices))

            # Calculate trend using linear regression
            slope, _, _, _, _ = stats.linregress(x, prices)

            # Calculate trend strength relative to price change
            price_range = np.max(prices) - np.min(prices)
            normalized_slope = slope * len(prices) / price_range if price_range > 0 else 0

            # Determine trend based on threshold
            if normalized_slope > 0.15:  # Strong upward trend
                return 2
            elif normalized_slope > 0.05:  # Weak upward trend
                return 1
            elif normalized_slope < -0.15:  # Strong downward trend
                return -2
            elif normalized_slope < -0.05:  # Weak downward trend
                return -1
            else:  # Neutral trend
                return 0

        except Exception as e:
            logger.error(f"{ticker} Error analyzing trend: {str(e)}")
            return 0  # Assume neutral trend on error

    async def _analyze_sell_decision(self, stock_data):
        """AI agent-based sell decision analysis"""
        try:
            ticker = stock_data.get('ticker', '')
            company_name = stock_data.get('company_name', '')
            buy_price = stock_data.get('buy_price', 0)
            buy_date = stock_data.get('buy_date', '')
            current_price = stock_data.get('current_price', 0)
            target_price = stock_data.get('target_price', 0)
            stop_loss = stock_data.get('stop_loss', 0)

            # ── TIER0: 법인 이벤트 강제청산 (AI 판단 이전, 결정론 안전망) ──────
            # KIS 관리종목(51) 자동탐지 + (선택)override 목록. AI 매도 프롬프트의
            # 핵심-0 뉴스 판단이 놓쳐도 명백한 부실/등록 건은 여기서 확정 청산한다.
            # _kis_stat_code는 update_holdings가 사이클당 주입 → 운영자 개입 불필요.
            try:
                effects = effects_for(self, "update_holdings") if getattr(self, "_no_order_effects", None) is not None else None
                if effects is not None:
                    ev_sell, ev_reason = effects.corporate_event(ticker)
                else:
                    from cores.corporate_status import check_event_exit
                    ev_sell, ev_reason = check_event_exit(
                        ticker,
                        kis_status_code=stock_data.get("_kis_stat_code"),
                        market="KR",
                    )
                if ev_sell:
                    logger.warning(f"{ticker} TIER0 event force-exit: {ev_reason}")
                    return True, ev_reason
            except EffectsFailure:
                raise
            except Exception as e:
                logger.warning(f"{ticker} TIER0 event check skipped: {e}")

            # Calculate profit rate
            profit_rate = ((current_price - buy_price) / buy_price) * 100

            # Days elapsed from buy date
            buy_datetime = datetime.strptime(buy_date, "%Y-%m-%d %H:%M:%S")
            days_passed = (datetime.now() - buy_datetime).days

            # Extract scenario information
            scenario_str = stock_data.get('scenario', '{}')
            period = "Medium-term"  # Default value
            sector = "Unknown"
            trading_scenarios = {}
            highest_price = max(buy_price, current_price)  # Default to max of buy/current
            highest_price_initialized = False  # Track if this is first run
            initial_stop_loss = stop_loss
            initial_target_price = target_price

            try:
                if isinstance(scenario_str, str):
                    scenario_data = json.loads(scenario_str)
                    period = scenario_data.get('investment_period', 'Medium-term')
                    sector = scenario_data.get('sector', 'Unknown')
                    trading_scenarios = scenario_data.get('trading_scenarios', {})
                    initial_stop_loss = scenario_data.get('stop_loss', stop_loss)
                    initial_target_price = scenario_data.get('target_price', target_price)

                    from prism_core.position_peak import ratchet_highest_price
                    highest_price_initialized = 'highest_price' not in scenario_data
                    from cores.oneil_fallback import peak_day_high_markets
                    peak_px = current_price
                    day_high = stock_data.get('_day_high')
                    # 2026-11-28 (SELL_PEAK_DAY_HIGH_MARKETS): from the session after the buy the peak also takes today's
                    # intraday high, as the research engine's PEAK=high mode (the buy session's own high is not a post-entry peak).
                    if ("KR" in peak_day_high_markets() and day_high and float(day_high) > 0
                            and buy_datetime.date() < datetime.now().date()):
                        peak_px = max(float(current_price), float(day_high))
                    highest_price, persist_peak = ratchet_highest_price(scenario_data, buy_price, peak_px)
                    if highest_price_initialized:
                        logger.info(f"{ticker} highest_price not in scenario, initialized to {highest_price:,.0f} KRW")

                    # Persist a raised OR newly initialised peak (initialised peaks were never saved before).
                    if persist_peak:
                        # Pyramiding (#288): scope by row id so only THIS row's
                        # scenario is updated (multi-row tickers). Fall back to
                        # ticker when id is unavailable (legacy callers).
                        row_id = stock_data.get('id')
                        from prism_core.micro_split_live import keep_fresh_record
                        keep_fresh_record(self.cursor, "KR", row_id, scenario_data)  # keep a worker add
                        updated_scenario_str = json.dumps(scenario_data, ensure_ascii=False)
                        if row_id is not None:
                            self.cursor.execute(
                                "UPDATE stock_holdings SET scenario = ? WHERE id = ?",
                                (updated_scenario_str, row_id)
                            )
                        else:
                            self.cursor.execute(
                                "UPDATE stock_holdings SET scenario = ? WHERE ticker = ?",
                                (updated_scenario_str, ticker)
                            )
                        self.conn.commit()
                        logger.info(f"{ticker} highest_price updated in scenario: {highest_price:,.0f} KRW")
            except:
                pass

            # Hard mechanical stop BEFORE AI — the intraday hard stop's own rule (stop x 0.995 or -7%),
            # so a touch inside the 0.5% wick buffer goes to the AI as the prompt says.
            from cores.oneil_fallback import SellInputs, evaluate_tier1_hardstop, intraday_stop
            # Same stop as the intraday loop: a raised stop waits for the close window (SELL_RAISED_STOP_CLOSE_MARKETS).
            hard_stop = intraday_stop(stop_loss, stock_data.get("scenario"), "KR")
            if evaluate_tier1_hardstop(SellInputs(buy_price=float(buy_price or 0), current_price=float(current_price or 0),
                                                  stop_loss=hard_stop))[0]:
                loss_pct = ((current_price - buy_price) / buy_price * 100) if buy_price > 0 else 0
                logger.info(f"{ticker} 기계적 손절 조건 도달 (손절가: {hard_stop:,.0f}원) — AI 판단 생략")
                return True, (
                    f"사전 설정 손절가({hard_stop:,.0f}원, 장중 0.5% 여유 포함) 또는 -7% 절대 손절 도달로 기계적 손절 실행.\n"
                    f"현재가 {current_price:,.0f}원 / 매수가 {buy_price:,.0f}원 / 손실률 {loss_pct:.1f}%.\n"
                    f"손절선 이탈 시 AI 판단 없이 즉시 매도하는 규칙에 따라 처리되었습니다."
                )

            # Collect current portfolio information
            self.cursor.execute("""
                SELECT ticker, company_name, buy_price, current_price, scenario
                FROM stock_holdings
            """)
            holdings = [dict(row) for row in self.cursor.fetchall()]

            # Analyze sector distribution
            sector_distribution = {}
            investment_periods = {"Short-term": 0, "Medium-term": 0, "Long-term": 0}

            for holding in holdings:
                holding_scenario_str = holding.get('scenario', '{}')
                try:
                    if isinstance(holding_scenario_str, str):
                        holding_scenario = json.loads(holding_scenario_str)
                    else:
                        holding_scenario = holding_scenario_str
                    # Collect sector information from each holding's scenario
                    holding_sector = holding_scenario.get('sector', 'Other')
                    sector_distribution[holding_sector] = sector_distribution.get(holding_sector, 0) + 1
                    # Collect investment period information from each holding's scenario
                    holding_period = holding_scenario.get('investment_period', 'Medium-term')
                    investment_periods[holding_period] = investment_periods.get(holding_period, 0) + 1
                except:
                    # If parsing fails, use default values
                    sector_distribution['Other'] = sector_distribution.get('Other', 0) + 1
                    investment_periods['Medium-term'] = investment_periods.get('Medium-term', 0) + 1

            # Portfolio information string
            portfolio_info = f"""
            Current Holdings: {len(holdings)}/{self._row_cap_now()}
            Sector Distribution: {json.dumps(sector_distribution, ensure_ascii=False)}
            Investment Period Distribution: {json.dumps(investment_periods, ensure_ascii=False)}
            """

            # Log portfolio_info for debugging sell decision agent's sector analysis
            logger.info(f"[_analyze_sell_decision] {ticker}({company_name}) portfolio_info for sell decision:")
            logger.info(f"  - Holdings count: {len(holdings)}/{self.max_slots}")
            logger.info(f"  - Sector distribution: {json.dumps(sector_distribution, ensure_ascii=False)}")
            logger.info(f"  - Investment periods: {json.dumps(investment_periods, ensure_ascii=False)}")

            # Fetch portfolio adjustment history for this ticker
            adjustment_history_section = ""
            try:
                acct_key = self._account_scope()[0] if hasattr(self, '_account_scope') else None
                if acct_key:
                    self.cursor.execute("""
                        SELECT adjusted_at, old_target_price, new_target_price,
                               old_stop_loss, new_stop_loss, adjustment_reason, urgency
                        FROM portfolio_adjustment_log
                        WHERE ticker = ? AND account_key = ?
                        ORDER BY adjusted_at DESC LIMIT 10
                    """, (ticker, acct_key))
                else:
                    self.cursor.execute("""
                        SELECT adjusted_at, old_target_price, new_target_price,
                               old_stop_loss, new_stop_loss, adjustment_reason, urgency
                        FROM portfolio_adjustment_log
                        WHERE ticker = ?
                        ORDER BY adjusted_at DESC LIMIT 10
                    """, (ticker,))
                adj_rows = self.cursor.fetchall()
                if adj_rows:
                    lines = ["### 📋 포트폴리오 조정 이력:"]
                    for r in adj_rows:
                        ot = r[1] or 0; nt = r[2] or 0; os_ = r[3] or 0; ns = r[4] or 0
                        reason = r[5] or "N/A"; urg = r[6] or "N/A"
                        lines.append(
                            f"- [{r[0][:16]}] 목표가: {ot:,.0f}→{nt:,.0f} / "
                            f"손절가: {os_:,.0f}→{ns:,.0f} ({urg}) — {reason}"
                        )
                    adjustment_history_section = "\n".join(lines)
                    logger.info(f"[_analyze_sell_decision] {ticker} adjustment history: {len(adj_rows)} records injected")
            except Exception:
                pass  # Table may not exist yet on first run

            # Dynamic trailing stop threshold: min 1.5%, max 5%, scales with price appreciation
            trailing_stop_threshold_pct = max(1.5, min(5.0, (highest_price - buy_price) / buy_price * 100 * 0.3)) if buy_price > 0 else 3.0

            # LIVE regime computed once per cycle in update_holdings; the deterministic
            # TIER2 loop trails on the same value, so the AI must not judge it separately.
            live_regime = getattr(self, "_live_regime_cache", None)
            live_regime_block = kr_live_regime_block(
                live_regime, getattr(self, "_live_market_context", None), self.language,
                entry_regime_of(stock_data.get("scenario"), "KR"))
            logger.info(f"[sell] {ticker} AI sell regime input: {live_regime or 'unavailable'}")

            # Prepare prompt based on language (Korean text preserved for language == "ko" blocks)
            if self.language == "ko":
                prompt_message = f"""
                다음 보유 종목에 대한 매도 의사결정을 수행해주세요.

                {live_regime_block}
                ### 종목 기본 정보:
                - 종목명: {company_name}({ticker})
                - 매수가: {buy_price:,.0f}원
                - 현재가: {current_price:,.0f}원
                - 목표가: {target_price:,.0f}원 (최초 시나리오: {initial_target_price:,.0f}원)
                - 손절가: {stop_loss:,.0f}원 (최초 시나리오: {initial_stop_loss:,.0f}원)
                - 진입 후 최고가: {highest_price:,.0f}원{' (첫 추적: 시스템 저장 고점입니다. 진입일 봉 고가는 매수 전에 찍혔을 수 있어 넣지 않으며, 도구로 고점을 다시 확인하지 말고 이 값을 그대로 쓰세요)' if highest_price_initialized else ''}
                - 트레일링 스탑 조정 임계값: {trailing_stop_threshold_pct:.1f}% (이 값 이상 상향 시만 손절가 조정 가능)
                - 수익률: {profit_rate:.2f}%
                - 보유기간: {days_passed}일
                - 투자기간: {period}
                - 섹터: {sector}

                ### 현재 포트폴리오 상황:
                {portfolio_info}

                ### 매매 시나리오 정보:
                {json.dumps(trading_scenarios, ensure_ascii=False) if trading_scenarios else "시나리오 정보 없음"}

                {adjustment_history_section}

                ### 분석 요청:
                위 정보를 바탕으로 kospi_kosdaq과 sqlite 도구를 활용하여 최신 데이터를 확인하고,
                매도할지 계속 보유할지 결정해주세요.
                **주의**: 손절가/목표가 조정이 필요하면 반드시 portfolio_adjustment JSON으로 응답하세요. DB를 직접 UPDATE하지 마세요.
                """
            else:  # English
                prompt_message = f"""
                Please make a sell decision for the following holding.

                {live_regime_block}
                ### Stock Basic Information:
                - Stock: {company_name}({ticker})
                - Buy Price: {buy_price:,.0f} KRW
                - Current Price: {current_price:,.0f} KRW
                - Target Price: {target_price:,.0f} KRW (initial scenario: {initial_target_price:,.0f} KRW)
                - Stop Loss: {stop_loss:,.0f} KRW (initial scenario: {initial_stop_loss:,.0f} KRW)
                - Highest Price Since Entry: {highest_price:,.0f} KRW{' (First tracking: this is the system-stored peak. Leave out the entry-day high, which may predate the buy; do not re-check the peak with tools, use this value as is)' if highest_price_initialized else ''}
                - Trailing Stop Adjustment Threshold: {trailing_stop_threshold_pct:.1f}% (adjust the stop only if the new value is at least this much higher)
                - Return: {profit_rate:.2f}%
                - Holding Period: {days_passed} days
                - Investment Period: {period}
                - Sector: {sector}

                ### Current Portfolio Status:
                {portfolio_info}

                ### Trading Scenario Information:
                {json.dumps(trading_scenarios, ensure_ascii=False) if trading_scenarios else "No scenario information"}

                {adjustment_history_section}

                ### Analysis Request:
                Based on the above information, use the kospi_kosdaq and sqlite tools to check the latest data,
                and decide whether to sell or continue holding.
                **Important**: If stop loss/target price adjustment is needed, return it via portfolio_adjustment JSON only. Do NOT directly UPDATE the DB.
                """

            # System-computed facts (trailing line, stop-raise eligibility, tier-3 conditions, sessions held,
            # micro-split average) from completed bars; skipped in the isolated runtime (no live fetch).
            if getattr(self, "_no_order_effects", None) is None:
                from prism_core.sell_facts import prompt_block_safe as sell_facts_block
                prompt_message += await asyncio.to_thread(
                    sell_facts_block, market="KR", language=self.language,
                    stock_data={**stock_data, "current_price": current_price, "stop_loss": stop_loss},
                    highest_price=highest_price, threshold_pct=trailing_stop_threshold_pct, regime=live_regime,
                    logger=logger)
            # Official disclosures (KIS 공시 titles) are the primary Core-0 evidence, read every check.
            from prism_core.corporate_filings import official_event_block_async
            prompt_message += await official_event_block_async(
                "KR", ticker, buy_date=buy_date, language=self.language, purpose="sell")
            # Micro-split holdings: next-session add plan request; '' unless micro-split LIVE is on.
            from prism_core.micro_split_live import review_prompt_block
            prompt_message += review_prompt_block(scenario_str, market="KR", language=self.language,
                                                  stop_loss=stop_loss)
            # Protected runner: per-holding hold-rule appendix (after the micro-split block it
            # supersedes); '' for every other holding, so their prompts stay byte-identical.
            from prism_core.runner_hold_live import prompt_block as runner_prompt_block
            prompt_message += runner_prompt_block(stock_data, market="KR", language=self.language)

            response = None
            codex_sell_enabled = os.environ.get(
                "PRISM_KR_CODEX_FAST_SELL",
                os.environ.get("PRISM_KR_CODEX_FAST_TRADING", "0"),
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
                        "[CODEX_FAST] KR sell requested_model=%s requested_effort=%s "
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
                        mcp_profile="kr_trading",
                        require_mcp_calls=True,
                    )
                    from prism_core.tool_evidence_log import record as record_tool_evidence
                    record_tool_evidence(market="KR", ticker=ticker, decision="sell",
                                         result=codex_result, model=settings.model)
                    if parse_llm_json(
                        codex_result.text,
                        context=f"{ticker} KR Codex Fast sell decision",
                    ) is not None:
                        response = codex_result.text
                        logger.info(
                            "[CODEX_FAST] KR sell ticker=%s latency_s=%.2f "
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
                            maxTokens=30000
                        )
                    )

                legacy_app = getattr(self, "_instance_mcp_app", None) or app
                if _kr_codex_runtime_enabled() or getattr(self, "_instance_mcp_app", None) is not None:
                    async with self._get_legacy_fallback_lock():
                        async with legacy_app.run():
                            response = await _legacy_sell_response()
                else:
                    response = await _legacy_sell_response()

            # JSON parsing (consolidated in cores/utils.py)
            try:
                if not response or not response.strip():
                    logger.warning(f"{ticker} Empty response from LLM, falling back to legacy algorithm")
                    return note_sell_fallback("KR", stock_data, "empty_response",
                                              await self._fallback_sell_decision(stock_data))

                decision_json = parse_llm_json(response, context=f'{ticker} sell decision')
                if decision_json is None:
                    logger.error(f"{ticker} sell decision parse failed. Full response: {response}")
                    return note_sell_fallback("KR", stock_data, "parse_failed",
                                              await self._fallback_sell_decision(stock_data))

                logger.info(f"Sell decision parse successful: {json.dumps(decision_json, ensure_ascii=False)[:500]}")
                # Runner hold guard before any side effect: a blocked sell takes the hold branch
                # (holding decision, add plan kept) and a trailing new_stop_loss is dropped.
                from prism_core.runner_hold_live import guard_decision
                decision_json = guard_decision(self, "KR", stock_data, decision_json, logger=logger)
                try:  # micro-split add plan for the next session (LIVE only; never affects the sell decision)
                    from prism_core.micro_split_live import apply_review
                    apply_review(self, market="KR", row_id=stock_data.get('id'), ticker=ticker,
                                 decision=decision_json, logger=logger)
                except Exception as plan_err:  # noqa: BLE001
                    logger.warning(f"{ticker} micro-split add plan not stored: {plan_err}")

                # Extract results - use existing single format
                should_sell = decision_json.get("should_sell", False)
                sell_reason = decision_json.get("sell_reason", "AI analysis result")
                confidence = decision_json.get("confidence", 5)
                analysis_summary = decision_json.get("analysis_summary", {})
                portfolio_adjustment = decision_json.get("portfolio_adjustment", {})

                logger.info(f"{ticker}({company_name}) AI sell decision: {'Sell' if should_sell else 'Hold'} (Confidence: {confidence}/10)")
                logger.info(f"Sell reason: {sell_reason}")

                # ===== Core: DB processing based on should_sell branch (main flow continues even if errors occur) =====
                try:
                    if should_sell:
                        # Broker-first pending exits keep decision context until the
                        # exact legacy position is durably CLOSED. Gate-off retains
                        # the legacy decision-time cleanup unchanged.
                        if not self._position_pending_kr_enabled():
                            await self._delete_holding_decision(ticker)

                        # Add analysis_summary to sell_reason when selling
                        if analysis_summary:
                            detailed_reason = self._format_sell_reason_with_analysis(sell_reason, analysis_summary)
                            return should_sell, detailed_reason
                    else:
                        # When hold decision: save/update to holding_decisions table
                        await self._save_holding_decision(ticker, current_price, decision_json)

                        # Process portfolio_adjustment
                        if portfolio_adjustment.get("needed", False):
                            await self._process_portfolio_adjustment(ticker, company_name, portfolio_adjustment, analysis_summary, current_price, row_id=stock_data.get('id'),
                                                                    applied=stock_data.setdefault("_review_applied", {}))
                except EffectsFailure:
                    raise
                except Exception as db_err:
                    if effects is not None:
                        raise EffectsFailure("Isolated holding adjustment did not complete") from None
                    # Main flow continues even if DB operation fails
                    logger.error(f"{ticker} Error processing holding_decisions DB (main flow continues): {str(db_err)}")
                    logger.error(traceback.format_exc())

                return should_sell, sell_reason

            except EffectsFailure:
                raise
            except Exception as json_err:
                logger.error(f"Sell decision JSON parse error: {json_err}")
                logger.error(f"Original response: {response}")

                # Fallback to legacy algorithm when parsing fails
                logger.warning(f"{ticker} AI analysis failed, falling back to legacy algorithm")
                return note_sell_fallback("KR", stock_data, "json_error",
                                          await self._fallback_sell_decision(stock_data))

        except EffectsFailure:
            raise
        except Exception as e:
            logger.error(f"{stock_data.get('ticker', '') if 'ticker' in locals() else 'Unknown stock'} Error in AI sell analysis: {str(e)}")
            logger.error(traceback.format_exc())

            # Fallback to legacy algorithm on error
            return note_sell_fallback("KR", stock_data, "analysis_error",
                                      await self._fallback_sell_decision(stock_data))

    async def _fallback_sell_decision(self, stock_data):
        """Rule-based sell decision when the AI reply is empty, unparsable or errored.

        Same O'Neil rules as the base tracker (cores/oneil_fallback.py with the live regime):
        stop / -7% / trailing only. The legacy rules below (target, +10%, 15/30/60/90-day holds)
        contradict the SELL prompt and run only if the O'Neil module fails.
        """
        try:
            from cores.oneil_fallback import evaluate_oneil_sell, from_stock_data
            should_sell, reason = evaluate_oneil_sell(
                from_stock_data(stock_data, live_regime=getattr(self, "_live_regime_cache", None), market="KR"))
            logger.info(f"{stock_data.get('ticker', '')} O'Neil rule-based sell (AI fallback): "
                        f"{'Sell' if should_sell else 'Hold'} | {reason}")
            return should_sell, reason
        except Exception as e:
            logger.error(f"O'Neil fallback error, using legacy rules: {e}")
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
            investment_period = "Medium-term"  # Default value

            try:
                if isinstance(scenario_str, str):
                    scenario_data = json.loads(scenario_str)
                    investment_period = scenario_data.get('investment_period', 'Medium-term')
            except:
                pass

            # Analyze stock trend (7-day linear regression)
            trend = await self._analyze_trend(ticker, days=7)

            # Check conditions according to sell decision priority

            # 1. Check stop-loss condition (highest priority)
            if stop_loss > 0 and current_price <= stop_loss:
                # Defer stop-loss in strong upward trend (exception case)
                if trend >= 2 and profit_rate > -7:  # Strong upward trend & loss < 7%
                    return False, "Stop-loss deferred (strong upward trend)"
                return True, f"Stop-loss triggered (stop-loss: {stop_loss:,.0f} KRW)"

            # 2. Check target price reached
            if target_price > 0 and current_price >= target_price:
                # Continue holding if strong upward trend (exception case)
                if trend >= 2:
                    return False, "Target price reached but maintaining hold due to strong upward trend"
                return True, f"Target price achieved (target: {target_price:,.0f} KRW)"

            # 3. Sell conditions based on market state and trend (market environment consideration)
            if self.simple_market_condition == -1 and trend < 0 and profit_rate > 3:
                return True, f"Securing profit in bear market + downtrend (return: {profit_rate:.2f}%)"

            # 4. Conditions by investment period (differentiation by investment type)
            if investment_period == "Short-term":
                # Short-term investment profit target achieved
                if days_passed >= 15 and profit_rate >= 5 and trend < 2:
                    return True, f"Short-term investment goal achieved (holding: {days_passed} days, return: {profit_rate:.2f}%)"

                # Short-term investment loss protection (but keep if strong upward trend)
                if days_passed >= 10 and profit_rate <= -3 and trend < 2:
                    return True, f"Short-term investment loss protection (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            # 5. General profit target achieved (general investment not in specific period)
            if profit_rate >= 10 and trend < 2:
                return True, f"Return over 10% achieved (current return: {profit_rate:.2f}%)"

            # 6. Status check after long-term holding (decision based on time elapsed)
            # Case where above stop-loss but loss persists long-term
            if days_passed >= 30 and profit_rate < 0 and trend < 1:
                return True, f"Holding 30+ days with loss (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            if days_passed >= 60 and profit_rate >= 3 and trend < 1:
                return True, f"Holding 60+ days with 3%+ profit (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            # 7. Long-term check by investment type (investment period specialization)
            if investment_period == "Long-term" and days_passed >= 90 and profit_rate < 0 and trend < 1:
                return True, f"Long-term investment loss cleanup (holding: {days_passed} days, return: {profit_rate:.2f}%)"

            # 8. Not stop-loss but severe loss occurred (emergency response)
            # General loss sell condition applies only when not below stop-loss
            # Case where stop-loss not set (0) or current price above stop-loss with large loss (-5%+)
            if (stop_loss == 0 or current_price > stop_loss) and profit_rate <= -5 and trend < 1:
                return True, f"Severe loss occurred (current return: {profit_rate:.2f}%)"

            # Continue holding by default
            trend_text = {
                2: "Strong upward trend", 1: "Weak upward trend", 0: "Neutral trend",
                -1: "Weak downward trend", -2: "Strong downward trend"
            }.get(trend, "Unknown trend")

            return False, f"Continue holding (trend: {trend_text}, return: {profit_rate:.2f}%)"

        except Exception as e:
            logger.error(f"Error in fallback sell analysis: {str(e)}")
            return False, "Analysis error"

    async def _process_portfolio_adjustment(self, ticker: str, company_name: str, portfolio_adjustment: Dict[str, Any], analysis_summary: Dict[str, Any], current_price: float = 0, row_id: int = None, applied: Optional[Dict[str, float]] = None):
        """Process DB updates and Telegram notifications based on portfolio_adjustment

        row_id: pyramiding (#288) — when provided, all UPDATEs/SELECT target only
                this specific holding row (multi-row correctness). Falls back to
                ticker-scoped queries when None (legacy/single-row).
        """
        try:
            # Return if adjustment not needed
            if not portfolio_adjustment.get("needed", False):
                return

            # Check urgency - if low, only log without actual update
            urgency = portfolio_adjustment.get("urgency", "low").lower()
            if urgency == "low":
                logger.info(f"{ticker} Portfolio adjustment suggestion (urgency=low): {portfolio_adjustment.get('reason', '')}")
                return

            # Verify holding exists in DB before processing
            if row_id is not None:
                self.cursor.execute(
                    "SELECT target_price, stop_loss FROM stock_holdings WHERE id = ?",
                    (row_id,)
                )
            else:
                self.cursor.execute(
                    "SELECT target_price, stop_loss FROM stock_holdings WHERE ticker = ?",
                    (ticker,)
                )
            row = self.cursor.fetchone()
            if row is None:
                logger.warning(f"{ticker} stock_holdings SELECT returned None - skipping adjustment")
                return
            old_target_price = row[0] or 0
            old_stop_loss = row[1] or 0

            db_updated = False
            update_message = ""
            adjustment_reason = portfolio_adjustment.get("reason", "AI analysis result")

            # Adjust target price
            new_target_price = portfolio_adjustment.get("new_target_price")
            if new_target_price is not None:
                # Safe number conversion (including comma removal)
                target_price_num = self._safe_number_conversion(new_target_price)
                if target_price_num > 0:
                    if row_id is not None:
                        self.cursor.execute(
                            "UPDATE stock_holdings SET target_price = ? WHERE id = ?",
                            (target_price_num, row_id)
                        )
                    else:
                        self.cursor.execute(
                            "UPDATE stock_holdings SET target_price = ? WHERE ticker = ?",
                            (target_price_num, ticker)
                        )
                    self.conn.commit()
                    db_updated = True
                    if applied is not None:
                        applied["target_price"] = target_price_num
                    if target_price_num == old_target_price:
                        direction = "유지"
                    elif target_price_num > old_target_price:
                        direction = "상향"
                    else:
                        direction = "하향"
                    update_message += f"목표가: {target_price_num:,.0f}원으로 {direction}조정\n"
                    logger.info(
                        f"{ticker} Target price AI {direction} adjustment: "
                        f"{target_price_num:,.0f} KRW (prev: {old_target_price:,.0f}, Urgency: {urgency})"
                    )

            # Adjust stop-loss
            new_stop_loss = portfolio_adjustment.get("new_stop_loss")
            if new_stop_loss is not None:
                # Safe number conversion (including comma removal)
                stop_loss_num = self._safe_number_conversion(new_stop_loss)
                if stop_loss_num > 0:
                    # Validation: reject stop_loss above current price
                    if current_price > 0 and stop_loss_num > current_price:
                        logger.warning(
                            f"{ticker} Portfolio adjustment REJECTED: new stop_loss {stop_loss_num:,.0f} > "
                            f"current_price {current_price:,.0f}. "
                            f"This indicates trailing stop breach — should trigger sell, not adjustment."
                        )
                    # Ratchet: reject stop_loss below current stop_loss (one-way ratchet)
                    elif old_stop_loss > 0 and stop_loss_num < old_stop_loss:
                        logger.warning(
                            f"{ticker} 래칫 규칙 위반 REJECTED: AI 손절가 하향 시도 "
                            f"{stop_loss_num:,.0f} < {old_stop_loss:,.0f} KRW — 무시합니다."
                        )
                    else:
                        if row_id is not None:
                            self.cursor.execute(
                                "UPDATE stock_holdings SET stop_loss = ? WHERE id = ?",
                                (stop_loss_num, row_id)
                            )
                        else:
                            self.cursor.execute(
                                "UPDATE stock_holdings SET stop_loss = ? WHERE ticker = ?",
                                (stop_loss_num, ticker)
                            )
                        self.conn.commit()
                        db_updated = True
                        if applied is not None:
                            applied["stop_loss"] = stop_loss_num
                        if stop_loss_num == old_stop_loss:
                            direction = "유지"
                        elif stop_loss_num > old_stop_loss:
                            direction = "상향"
                        else:
                            direction = "하향"
                        update_message += f"손절가: {stop_loss_num:,.0f}원으로 {direction}조정\n"
                        logger.info(
                            f"{ticker} Stop-loss AI {direction} adjustment: "
                            f"{stop_loss_num:,.0f} KRW (prev: {old_stop_loss:,.0f}, Urgency: {urgency})"
                        )

            # Generate Telegram message if DB was updated
            if db_updated:
                # Log adjustment history (single record for both target + stop_loss changes)
                try:
                    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    acct_key = self._account_scope()[0] if hasattr(self, '_account_scope') else 'default'
                    # Use explicit None check to avoid falsy-zero bug with `or`
                    new_tp_raw = portfolio_adjustment.get("new_target_price")
                    new_tp_log = self._safe_number_conversion(new_tp_raw) if new_tp_raw is not None else old_target_price
                    new_sl_raw = portfolio_adjustment.get("new_stop_loss")
                    new_sl_log = self._safe_number_conversion(new_sl_raw) if new_sl_raw is not None else old_stop_loss
                    self.cursor.execute("""
                        INSERT INTO portfolio_adjustment_log
                        (account_key, ticker, adjusted_at, old_target_price, new_target_price,
                         old_stop_loss, new_stop_loss, adjustment_reason, urgency)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (acct_key, ticker, now,
                          old_target_price, new_tp_log,
                          old_stop_loss, new_sl_log,
                          adjustment_reason, urgency))
                    self.conn.commit()
                except Exception as log_err:
                    logger.warning(f"{ticker} Failed to log portfolio adjustment (non-critical): {log_err}")

                urgency_emoji = {"high": "🚨", "medium": "⚠️", "low": "💡"}.get(urgency, "🔄")
                message = f"{urgency_emoji} 포트폴리오 조정: {company_name}({ticker})\n"
                message += update_message
                message += "처리 상태: 프로그램이 위 변경을 전략 원장 DB에 반영했습니다.\n"
                message += "아래 근거는 AI 제안 원문이며, AI의 ‘DB 미수정’ 표현은 프로그램의 반영 결과와 별개입니다.\n"
                message += f"AI 제안 근거: {adjustment_reason}\n"
                message += f"긴급도: {urgency.upper()}\n"

                # Add analysis summary
                if analysis_summary:
                    message += f"기술적 추세: {analysis_summary.get('technical_trend', 'N/A')}\n"
                    message += f"시장 환경 영향: {analysis_summary.get('market_condition_impact', 'N/A')}"

                self._msg_types.append("portfolio")
                self.message_queue.append(message)
                logger.info(f"{ticker} AI-based portfolio adjustment complete: {update_message.strip()}")
            else:
                # Case where adjustment was requested but no specific values provided
                logger.warning(f"{ticker} Portfolio adjustment requested but no specific values: {portfolio_adjustment}")
            
        except Exception as e:
            logger.error(f"{ticker} Error processing portfolio adjustment: {str(e)}")
            if getattr(self, "_no_order_effects", None) is not None:
                raise EffectsFailure("Isolated portfolio adjustment failed") from None
            logger.error(traceback.format_exc())

    def _safe_number_conversion(self, value) -> float:
        """Safely convert various value types to numbers.

        Delegates to prism_core.parsing.safe_number_conversion (issue #412 Phase 1).
        Behavior unchanged.
        """
        from prism_core.parsing import safe_number_conversion
        return safe_number_conversion(value)

    async def _save_holding_decision(self, ticker: str, current_price: float, decision_json: Dict[str, Any]) -> bool:
        """
        Save AI sell decision results for held stocks to holding_decisions table
        (Main flow continues even if fails)

        Args:
            ticker: Stock ticker
            current_price: Current price
            decision_json: AI decision result JSON

        Returns:
            bool: Save success status
        """
        try:
            now = datetime.now()
            decision_date = now.strftime("%Y-%m-%d")
            decision_time = now.strftime("%H:%M:%S")

            # Extract data from JSON
            should_sell = decision_json.get("should_sell", False)
            sell_reason = decision_json.get("sell_reason", "")
            confidence = decision_json.get("confidence", 0)

            analysis_summary = decision_json.get("analysis_summary", {})
            technical_trend = analysis_summary.get("technical_trend", "")
            volume_analysis = analysis_summary.get("volume_analysis", "")
            market_condition_impact = analysis_summary.get("market_condition_impact", "")
            time_factor = analysis_summary.get("time_factor", "")

            portfolio_adjustment = decision_json.get("portfolio_adjustment", {})
            adjustment_needed = portfolio_adjustment.get("needed", False)
            adjustment_reason = portfolio_adjustment.get("reason", "")
            new_target_price = self._safe_number_conversion(portfolio_adjustment.get("new_target_price"))
            new_stop_loss = self._safe_number_conversion(portfolio_adjustment.get("new_stop_loss"))
            adjustment_urgency = portfolio_adjustment.get("urgency", "low")

            # Save full JSON as string
            full_json_data = json.dumps(decision_json, ensure_ascii=False)

            # Delete existing data then insert new (keep only latest decision for same ticker)
            self.cursor.execute("DELETE FROM holding_decisions WHERE ticker = ?", (ticker,))

            # Insert new decision
            self.cursor.execute("""
                INSERT INTO holding_decisions (
                    ticker, decision_date, decision_time, current_price, should_sell,
                    sell_reason, confidence, technical_trend, volume_analysis,
                    market_condition_impact, time_factor, portfolio_adjustment_needed,
                    adjustment_reason, new_target_price, new_stop_loss, adjustment_urgency,
                    full_json_data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ticker, decision_date, decision_time, current_price, should_sell,
                sell_reason, confidence, technical_trend, volume_analysis,
                market_condition_impact, time_factor, adjustment_needed,
                adjustment_reason, new_target_price, new_stop_loss, adjustment_urgency,
                full_json_data
            ))

            self.conn.commit()
            logger.info(f"{ticker} Hold decision save complete - should_sell: {should_sell}, confidence: {confidence}")
            return True

        except Exception as e:
            logger.error(f"{ticker} Hold decision save failed (main flow continues): {str(e)}")
            if getattr(self, "_no_order_effects", None) is not None:
                raise EffectsFailure("Isolated holding decision write failed") from None
            logger.error(traceback.format_exc())
            return False

    async def _after_pending_kr_exit_closed(self, prepared) -> None:
        """Delete enhanced decision context only after durable KR CLOSED."""

        await self._delete_holding_decision(prepared.symbol)

    async def _delete_holding_decision(self, ticker: str) -> bool:
        """
        Delete decision data for sold stocks from holding_decisions table
        (Main flow continues even if fails)

        Args:
            ticker: Stock ticker

        Returns:
            bool: Delete success status
        """
        try:
            acct_key = self._account_scope()[0] if hasattr(self, '_account_scope') else None
            self.cursor.execute("DELETE FROM holding_decisions WHERE ticker = ?", (ticker,))
            # Also delete portfolio adjustment history (lifecycle cleanup)
            if acct_key:
                self.cursor.execute("DELETE FROM portfolio_adjustment_log WHERE ticker = ? AND account_key = ?", (ticker, acct_key))
            else:
                self.cursor.execute("DELETE FROM portfolio_adjustment_log WHERE ticker = ?", (ticker,))
            self.conn.commit()
            logger.info(f"{ticker} Sell decision data and adjustment history deleted")
            return True

        except Exception as e:
            logger.error(f"{ticker} Sell decision delete failed (main flow continues): {str(e)}")
            return False

    def _format_sell_reason_with_analysis(self, sell_reason: str, analysis_summary: Dict[str, Any]) -> str:
        """Add analysis summary to sell reason"""
        try:
            detailed_reason = sell_reason

            if analysis_summary:
                detailed_reason += "\n\n📊 Detailed Analysis:"

                if analysis_summary.get('technical_trend'):
                    detailed_reason += f"\n• Technical Trend: {analysis_summary['technical_trend']}"

                if analysis_summary.get('volume_analysis'):
                    detailed_reason += f"\n• Volume Analysis: {analysis_summary['volume_analysis']}"

                if analysis_summary.get('market_condition_impact'):
                    detailed_reason += f"\n• Market Condition: {analysis_summary['market_condition_impact']}"

                if analysis_summary.get('time_factor'):
                    detailed_reason += f"\n• Time Factor: {analysis_summary['time_factor']}"

            return detailed_reason

        except Exception as e:
            logger.error(f"Error formatting sell reason: {str(e)}")
            return sell_reason
