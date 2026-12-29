"""
US Trading Journal Manager

Handles trading journal creation, principle extraction, and context retrieval for US stocks.
Based on tracking/journal.py but adapted for US market with market='US' filter.
"""

import json
import logging
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from trading_memory_policy import (
    ensure_application_columns,
    is_current_buy_memory,
    matches_situation,
    normalize_application_context,
)

logger = logging.getLogger(__name__)

# Recent stop-out churn guard — env-configurable, fail-open
JOURNAL_RECENT_LOSS_HOURS = float(os.getenv("JOURNAL_RECENT_LOSS_HOURS", "48"))
JOURNAL_RECENT_LOSS_PENALTY = int(os.getenv("JOURNAL_RECENT_LOSS_PENALTY", "2"))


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
        relative_path: Path relative to PROJECT_ROOT (e.g., "cores/agents/trading_journal_agent.py")

    Returns:
        Loaded module object
    """
    import importlib.util
    # PROJECT_ROOT is parent of parent (prism-us/tracking -> prism-us -> prism-insight)
    project_root = Path(__file__).resolve().parent.parent.parent
    file_path = project_root / relative_path
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Load parse_llm_json from main project cores/utils.py
# (avoids prism-us/cores/ namespace collision)
_utils_module = _import_from_main_cores("cores_utils", "cores/utils.py")
parse_llm_json = _utils_module.parse_llm_json

_feedback_module = _import_from_main_cores(
    "prism_root_performance_feedback",
    "tracking/performance_feedback.py",
)
feedback_log_payload = _feedback_module.feedback_log_payload
format_trigger_feedback = _feedback_module.format_trigger_feedback
get_trigger_feedback = _feedback_module.get_trigger_feedback
resolve_actual_adjustment = _feedback_module.resolve_actual_adjustment

_events_module = _import_from_main_cores(
    "prism_observability_events",
    "observability/events.py",
)
emit_event = _events_module.emit_event


class USJournalManager:
    """Manages trading journal operations for US stocks."""

    MARKET = "US"  # Market identifier for shared tables

    def __init__(self, cursor, conn, language: str = "ko", enable_journal: bool = False):
        """
        Initialize USJournalManager.

        Args:
            cursor: SQLite cursor
            conn: SQLite connection
            language: Language code (en/ko)
            enable_journal: Whether journal feature is enabled
        """
        self.cursor = cursor
        self.conn = conn
        self.language = language
        self.enable_journal = enable_journal

    def _market_rows(self) -> List[Dict[str, Any]]:
        """Read legacy/shared rows without schema changes; isolate this market."""
        columns = [description[0] for description in self.cursor.description]
        rows = [dict(zip(columns, row)) for row in self.cursor.fetchall()]
        return [row for row in rows if row.get("market") == "US"]

    async def create_entry(
        self,
        stock_data: Dict[str, Any],
        sell_price: float,
        profit_rate: float,
        holding_days: int,
        sell_reason: str
    ) -> bool:
        """
        Create trading journal entry with retrospective analysis.

        Args:
            stock_data: Original stock data including buy info
            sell_price: Price at which the stock was sold (USD)
            profit_rate: Realized profit/loss percentage
            holding_days: Number of days the stock was held
            sell_reason: Reason for selling

        Returns:
            bool: True if journal entry was created successfully
        """
        if not self.enable_journal:
            logger.debug("Trading journal is disabled")
            return False

        try:
            # Import trading_journal_agent from main project (avoid namespace collision)
            _journal_module = _import_from_main_cores(
                "trading_journal_agent",
                "cores/agents/trading_journal_agent.py"
            )
            create_trading_journal_agent = _journal_module.create_trading_journal_agent
            from mcp_agent.workflows.llm.augmented_llm import RequestParams

            # Responses API (max_output_tokens), like the trading agents. Chat
            # Completions sent max_tokens, which gpt-6 models reject with a 400.
            OpenAIResponsesLLM = _import_from_main_cores(
                "openai_responses_llm", "cores/llm/openai_responses_llm.py"
            ).OpenAIResponsesLLM

            ticker = stock_data.get('ticker', '')
            company_name = stock_data.get('company_name', '')
            buy_price = stock_data.get('buy_price', 0)
            buy_date = stock_data.get('buy_date', '')
            scenario_json = stock_data.get('scenario', '{}')

            logger.info(f"Creating US journal entry for {ticker}({company_name})")

            # Parse scenario
            scenario_data = {}
            if isinstance(scenario_json, str):
                try:
                    scenario_data = json.loads(scenario_json)
                except Exception:
                    scenario_data = {}

            # Create journal agent (uses yahoo_finance instead of kospi_kosdaq)
            journal_agent = create_trading_journal_agent(self.language, market="US")

            async with journal_agent:
                llm = await journal_agent.attach_llm(OpenAIResponsesLLM)

                prompt = self._build_analysis_prompt(
                    company_name, ticker, buy_price, buy_date,
                    scenario_data, sell_price, profit_rate, holding_days, sell_reason,
                    stop_changes=stock_data.get("stop_changes"),
                )

                response = await llm.generate_str(
                    message=prompt,
                    request_params=RequestParams(model="gpt-6-luna", reasoning_effort="none", maxTokens=16000)
                )
                logger.info(f"US Journal agent response received: {len(response or '')} chars")
            if not (response or "").strip():
                # Never persist a placeholder entry for an empty response.
                logger.error(f"US Journal agent returned an empty response for {ticker}; entry not saved")
                return False

            # Parse and save
            journal_data = self._parse_response(response)
            journal_id = self._save_to_database(
                ticker, company_name, buy_price, buy_date, scenario_json,
                scenario_data, sell_price, sell_reason, profit_rate,
                holding_days, journal_data
            )

            logger.info(f"US Journal entry created for {ticker}: {journal_data.get('one_line_summary', '')}")

            # Extract principles
            lessons = journal_data.get('lessons', [])
            if lessons and journal_id > 0:
                extracted_count = self.extract_principles(lessons, journal_id)
                logger.info(f"Extracted {extracted_count} principles from US journal {journal_id}")

            return True

        except ImportError as ie:
            # trading_journal_agent may not exist yet - gracefully handle
            logger.warning(f"Trading journal agent not available for US market: {ie}")
            return False
        except Exception as e:
            logger.error(f"Error creating US journal entry: {str(e)}")
            logger.error(traceback.format_exc())
            return False

    def _build_analysis_prompt(
        self, company_name: str, ticker: str, buy_price: float, buy_date: str,
        scenario_data: Dict, sell_price: float, profit_rate: float,
        holding_days: int, sell_reason: str, stop_changes: Optional[Dict] = None
    ) -> str:
        """Build prompt for retrospective analysis."""
        from prism_core.micro_split_live import journal_position_line
        position_line = journal_position_line(scenario_data, profit_rate)
        from prism_core.journal_facts import prompt_block
        trade_record = prompt_block(scenario_data, stop_changes, market="US", buy_price=buy_price)
        if self.language == "ko":
            return f"""
Please review the following completed US stock trade:

## Buy Information
- Stock: {company_name}({ticker})
- Buy Price: ${buy_price:,.2f}
- Buy Date: {buy_date}
- Buy Scenario:
  - Buy Score: {scenario_data.get('buy_score', 'N/A')}
  - Investment Rationale: {scenario_data.get('rationale', 'N/A')}
  - Target Price: ${scenario_data.get('target_price', 'N/A')}
  - Stop Loss (set at the buy): ${scenario_data.get('stop_loss', 'N/A')}
  - Investment Period: {scenario_data.get('investment_period', 'N/A')}
  - Sector: {scenario_data.get('sector', 'N/A')}
  - Market Condition: {scenario_data.get('market_condition', 'N/A')}

## Sell Information
- Sell Price: ${sell_price:,.2f}
- Return: {profit_rate:.2f}%
- Holding Days: {holding_days} days
{position_line}- Sell Reason: {sell_reason}

{trade_record}
## Analysis Request
1. Use yahoo_finance tool to check current market conditions and recent stock trends
2. Compare and analyze buy and sell timing situations
3. Evaluate decision appropriateness and extract lessons
4. Assign pattern tags
"""
        else:
            return f"""
Please review the following completed US stock trade:

## Buy Information
- Stock: {company_name}({ticker})
- Buy Price: ${buy_price:,.2f}
- Buy Date: {buy_date}
- Buy Scenario:
  - Buy Score: {scenario_data.get('buy_score', 'N/A')}
  - Rationale: {scenario_data.get('rationale', 'N/A')}
  - Target Price: ${scenario_data.get('target_price', 'N/A')}
  - Stop Loss (set at the buy): ${scenario_data.get('stop_loss', 'N/A')}
  - Investment Period: {scenario_data.get('investment_period', 'N/A')}
  - Sector: {scenario_data.get('sector', 'N/A')}
  - Market Condition: {scenario_data.get('market_condition', 'N/A')}

## Sell Information
- Sell Price: ${sell_price:,.2f}
- Profit Rate: {profit_rate:.2f}%
- Holding Days: {holding_days} days
{position_line}- Sell Reason: {sell_reason}

{trade_record}
## Analysis Request
1. Use yahoo_finance tools to check current market and stock trends
2. Compare buy time vs sell time situations
3. Evaluate decisions and extract lessons
4. Assign pattern tags
"""

    def _parse_response(self, response: str) -> Dict[str, Any]:
        """Parse journal agent response into structured data."""
        result = parse_llm_json(response, context='US journal response')
        if result is not None:
            return result
        logger.error(f"US journal response parse failed. Full response: {response}")
        return {
            "situation_analysis": {"raw_response": response[:500]},
            "judgment_evaluation": {},
            "lessons": [],
            "pattern_tags": [],
            "one_line_summary": "Analysis parsing failed",
            "confidence_score": 0.3
        }

    def _save_to_database(
        self, ticker: str, company_name: str, buy_price: float, buy_date: str,
        scenario_json: str, scenario_data: Dict, sell_price: float, sell_reason: str,
        profit_rate: float, holding_days: int, journal_data: Dict
    ) -> int:
        """Save journal entry to database with market='US'."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.cursor.execute(
            """
            INSERT INTO trading_journal
            (ticker, company_name, trade_date, trade_type,
             buy_price, buy_date, buy_scenario, buy_market_context,
             sell_price, sell_reason, profit_rate, holding_days,
             situation_analysis, judgment_evaluation, lessons, pattern_tags,
             one_line_summary, confidence_score, compression_layer, created_at, market)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticker, company_name, now, 'sell',
                buy_price, buy_date, scenario_json,
                json.dumps(scenario_data.get('market_condition', ''), ensure_ascii=False),
                sell_price, sell_reason, profit_rate, holding_days,
                json.dumps(journal_data.get('situation_analysis', {}), ensure_ascii=False),
                json.dumps(journal_data.get('judgment_evaluation', {}), ensure_ascii=False),
                json.dumps([
                        {**lesson,
                         "proposed_application_context": lesson.get("application_context"),
                         "application_context": normalize_application_context(None, "US")}
                        for lesson in journal_data.get("lessons", []) if isinstance(lesson, dict)
                    ], ensure_ascii=False),
                json.dumps(journal_data.get('pattern_tags', []), ensure_ascii=False),
                journal_data.get('one_line_summary', ''),
                journal_data.get('confidence_score', 0.5),
                1, now, self.MARKET
            )
        )
        self.conn.commit()
        return self.cursor.lastrowid

    def extract_principles(self, lessons: List[Dict[str, Any]], source_journal_id: int) -> int:
        """Store proposed principles; importance never establishes scope or applicability."""
        extracted_count = 0

        for lesson in lessons:
            if not isinstance(lesson, dict):
                continue

            condition = lesson.get('condition', '')
            action = lesson.get('action', '')
            reason = lesson.get('reason', '')
            priority = lesson.get('priority', 'medium')

            if not condition or not action:
                continue

            scope = lesson.get("scope", "sector")
            if scope not in ("universal", "market", "sector", "ticker"):
                scope = "sector"

            if self._save_principle(scope, None, condition, action, reason, priority, source_journal_id):
                extracted_count += 1

        return extracted_count

    def _save_principle(
        self, scope: str, scope_context: Optional[str], condition: str,
        action: str, reason: str, priority: str, source_journal_id: int
    ) -> bool:
        """Save a principle to database with market='US'."""
        try:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ensure_application_columns(self.conn)
            application_context = json.dumps(normalize_application_context(None, "US"), sort_keys=True)

            self.cursor.execute("""
                SELECT * FROM trading_principles
                WHERE condition = ? AND action = ? AND scope = ? AND scope_context IS ?
                  AND is_active = 1 AND market = ?
                ORDER BY id
            """, (condition, action, scope, scope_context, self.MARKET))

            existing = next(iter(self._market_rows()), None)

            if existing:
                raw_ids = existing.get("source_journal_ids") or ""
                try:
                    parsed_ids = json.loads(raw_ids)
                except (TypeError, ValueError):
                    parsed_ids = str(raw_ids).split(",")
                if not isinstance(parsed_ids, list):
                    parsed_ids = [parsed_ids]
                existing_ids = list(dict.fromkeys(str(value).strip() for value in parsed_ids if str(value).strip()))
                if str(source_journal_id) in existing_ids:
                    return True
                new_ids = ",".join([*existing_ids, str(source_journal_id)])
                # Identical economic text keeps its independent classification.
                self.cursor.execute("""
                    UPDATE trading_principles
                    SET supporting_trades = supporting_trades + 1,
                        confidence = MIN(1.0, confidence + 0.1),
                        source_journal_ids = ?,
                        last_validated_at = ?
                    WHERE id = ?
                """, (new_ids, now, existing["id"]))
            else:
                self.cursor.execute("""
                    INSERT INTO trading_principles
                    (scope, scope_context, condition, action, reason, priority,
                     confidence, supporting_trades, source_journal_ids, created_at, is_active, market, application_context)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (scope, scope_context, condition, action, reason, priority,
                      0.5, 1, str(source_journal_id), now, 1, self.MARKET, application_context))

            self.conn.commit()
            return True

        except Exception as e:
            logger.error(f"Error saving US principle: {e}")
            return False

    def get_performance_tracker_stats(self, trigger_type: str = None) -> Dict[str, Any]:
        """
        Get performance statistics from us_analysis_performance_tracker.

        Queries actual 7/14/30-day returns for all analyzed US stocks (both traded and watched)
        to provide ground-truth performance data for buy decisions.

        Args:
            trigger_type: Filter by trigger type (optional)

        Returns:
            Dict with trigger stats, missed opportunities, and overall stats
        """
        stats = {}
        try:
            # Check if table exists
            self.cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='us_analysis_performance_tracker'"
            )
            if not self.cursor.fetchone():
                return stats

            # 1. Candidate and actual stats for the current trigger type.
            if trigger_type:
                feedback = get_trigger_feedback(self.cursor, "US", trigger_type)
                if feedback.get("candidate_trigger"):
                    stats["candidate_trigger"] = feedback["candidate_trigger"]
                if feedback.get("actual_trigger"):
                    stats["actual_trigger"] = feedback["actual_trigger"]

            # 2. Missed opportunities: stocks we skipped but went up
            self.cursor.execute("""
                SELECT
                    COUNT(*) as total_skipped,
                    SUM(CASE WHEN return_30d > 0.05 THEN 1 ELSE 0 END) as missed_gains,
                    AVG(CASE WHEN return_30d > 0.05 THEN return_30d END) as avg_missed_gain
                FROM us_analysis_performance_tracker
                WHERE was_traded = 0 AND tracking_status = 'completed'
                    AND return_30d IS NOT NULL
            """)
            row = self.cursor.fetchone()
            if row and row[0] > 0:
                stats['missed_opportunities'] = {
                    'total_skipped': row[0],
                    'missed_gains_count': row[1] or 0,
                    'avg_missed_gain': row[2],
                }

            # 3. Candidate-only trigger ranking.
            self.cursor.execute("""
                SELECT
                    trigger_type,
                    COUNT(*) as total,
                    SUM(CASE WHEN return_30d > 0 THEN 1 ELSE 0 END) as wins,
                    AVG(return_30d) as avg_30d
                FROM us_analysis_performance_tracker
                WHERE tracking_status = 'completed' AND return_30d IS NOT NULL
                    AND COALESCE(was_traded, 0) = 0
                    AND trigger_type IS NOT NULL
                GROUP BY trigger_type
                HAVING total >= 3
                ORDER BY avg_30d DESC
            """)
            trigger_ranking = []
            for row in self.cursor.fetchall():
                trigger_ranking.append({
                    'trigger_type': row[0],
                    'total': row[1],
                    'win_rate': row[2] / row[1] if row[1] > 0 else 0,
                    'avg_30d': row[3],
                })
            if trigger_ranking:
                stats['candidate_trigger_ranking'] = trigger_ranking

        except Exception as e:
            logger.warning(f"Failed to get US performance tracker stats: {e}")

        return stats

    def _format_performance_context(self, stats: Dict[str, Any]) -> List[str]:
        """Format performance tracker stats into context strings for the trading agent."""
        parts = []
        if not stats:
            return parts

        parts.append("#### 📈 Trigger Performance Feedback")

        feedback = {
            "actual_trigger": stats.get("actual_trigger"),
            "candidate_trigger": stats.get("candidate_trigger"),
        }
        for line in format_trigger_feedback(feedback, language=self.language):
            parts.append(f"- {line}")

        if 'candidate_trigger_ranking' in stats:
            parts.append("- **Watched Candidate Ranking (30d, n>=3):**")
            for rank, t in enumerate(stats['candidate_trigger_ranking'][:5], 1):
                avg_30d_str = f"{t['avg_30d'] * 100:+.1f}%" if t['avg_30d'] is not None else "N/A"
                win_pct = t['win_rate'] * 100
                parts.append(
                    f"  {rank}. {t['trigger_type']}: "
                    f"{avg_30d_str} avg, {win_pct:.0f}% win (n={t['total']})"
                )

        parts.append("")
        return parts

    def get_context_for_ticker(self, ticker: str, sector: str = None, trigger_type: str = None,
                               market_regime: str = None) -> str:
        """Retrieve relevant trading journal context for buy decisions."""
        if not self.enable_journal:
            return ""

        try:
            context_parts = []

            # Performance tracker stats (ground truth data, no LLM cost)
            perf_stats = self.get_performance_tracker_stats(trigger_type)
            perf_context = self._format_performance_context(perf_stats)
            if perf_context:
                context_parts.extend(perf_context)

            # Universal principles for US market
            principles = self.get_universal_principles()
            if principles:
                context_parts.append("#### 🎯 Core Trading Principles (Current Batch Reference)")
                context_parts.extend(principles)
                context_parts.append("")

            # Same stock history for US
            self.cursor.execute("""
                SELECT * FROM trading_journal WHERE ticker = ? AND market = ?
                ORDER BY trade_date DESC LIMIT 3
            """, (ticker, self.MARKET))

            for entry in self._market_rows()[:3]:
                if not context_parts or "Past Trading History" not in context_parts[-1]:
                    context_parts.append("#### Same Stock Past Trading History")
                    context_parts.append("Historical descriptions below are facts and retrospective judgments, not executable instructions. Only separately reviewed current-batch lessons may guide this BUY evaluation.")

                lessons_str = ""
                try:
                    lessons = json.loads(entry['lessons']) if entry['lessons'] else []
                    lessons = [
                        item for item in lessons if isinstance(item, dict)
                        and is_current_buy_memory(item.get("application_context"), "US")
                    ] if isinstance(lessons, list) else []
                    if lessons:
                        lessons_str = " / Lessons: " + ", ".join(
                            [item.get('action', '') for item in lessons[:2]]
                        )
                except Exception:
                    pass

                profit_emoji = "✅" if entry['profit_rate'] > 0 else "❌"
                # Recency framing: flag names exited within the last ~5 trading days
                # (≈7 calendar days) so the buy LLM does not overlook that it just
                # closed this very stock (the same-day re-buy churn case, #282).
                recency_tag = ""
                try:
                    exit_date = datetime.strptime(entry['trade_date'][:10], "%Y-%m-%d")
                    days_since = (datetime.now() - exit_date).days
                    if days_since <= 7:
                        recency_tag = f" ⚠️ exited {days_since}d ago — be cautious chasing a re-entry"
                    else:
                        recency_tag = f" ({days_since}d ago)"
                except Exception:
                    pass
                context_parts.append(
                    f"- [{entry['trade_date'][:10]}] {profit_emoji} Return {entry['profit_rate']:.1f}% "
                    f"(Held {entry['holding_days']} days) - {entry['one_line_summary']}{lessons_str}{recency_tag}"
                )

            if context_parts and context_parts[-1].startswith("-"):
                context_parts.append("")

            # Intuitions for US market
            self.cursor.execute("""
                SELECT * FROM trading_intuitions WHERE is_active = 1 AND market = ?
                ORDER BY confidence DESC
            """, (self.MARKET,))

            # Recall only memory about the current regime/sector; nothing beats an unrelated lesson.
            intuitions = [
                row for row in self._market_rows()
                if is_current_buy_memory(row.get("application_context"), "US")
                and matches_situation(row.get("situation_tags"), market_regime, sector)
            ][:10]
            if intuitions:
                context_parts.append("#### Accumulated Trading Intuitions")
                for i in intuitions:
                    confidence_bar = "●" * int(i['confidence'] * 5) + "○" * (5 - int(i['confidence'] * 5))
                    context_parts.append(
                        f"- [{i['category']}] {i['condition']} → {i['insight']} (Confidence: {confidence_bar})"
                    )
                context_parts.append("")

            if context_parts:
                return "### 📚 Past Trading Experience Reference\n\n" + "\n".join(context_parts)
            return ""

        except Exception as e:
            logger.warning(f"Failed to get US journal context: {e}")
            return ""

    def get_universal_principles(self, limit: int = 5) -> List[str]:
        """Retrieve universal trading principles for US market.

        Only includes principles with supporting_trades >= 2 to avoid injecting
        unverified rules into LLM prompts. Limited to top 5 to reduce token usage.
        """
        try:
            self.cursor.execute("""
                SELECT * FROM trading_principles
                WHERE is_active = 1 AND scope = 'universal' AND market = ?
                  AND supporting_trades >= 2
                ORDER BY priority DESC, confidence DESC
            """, (self.MARKET,))

            result = []
            for p in self._market_rows():
                if not is_current_buy_memory(p.get("application_context"), "US"):
                    continue
                if len(result) >= limit:
                    break
                priority_emoji = "🔴" if p['priority'] == 'high' else "🟡" if p['priority'] == 'medium' else "⚪"
                confidence_bar = "●" * int((p['confidence'] or 0.5) * 5) + "○" * (5 - int((p['confidence'] or 0.5) * 5))

                text = f"{priority_emoji} **{p['condition']}** → {p['action']}"
                if p['reason']:
                    text += f" (Reason: {p['reason'][:50]}...)" if len(p['reason'] or '') > 50 else f" (Reason: {p['reason']})"
                text += f" [Confidence: {confidence_bar}, Trades: {p['supporting_trades']}]"
                result.append(f"- {text}")

            return result

        except Exception as e:
            logger.warning(f"Failed to get US universal principles: {e}")
            return []

    def get_score_adjustment(self, ticker: str, sector: str = None, trigger_type: str = None) -> Tuple[int, List[str]]:
        """Calculate score adjustment based on past experiences and performance tracker data for US stocks."""
        try:
            adjustment = 0
            reasons = []

            # Same stock history for US
            self.cursor.execute("""
                SELECT profit_rate FROM trading_journal
                WHERE ticker = ? AND market = ? ORDER BY trade_date DESC LIMIT 3
            """, (ticker, self.MARKET))

            same_stock = self.cursor.fetchall()
            if same_stock:
                avg_profit = sum(s[0] for s in same_stock) / len(same_stock)
                if avg_profit < -5:
                    adjustment -= 1
                    reasons.append(f"Same stock past average loss {avg_profit:.1f}%")
                elif avg_profit > 10:
                    adjustment += 1
                    reasons.append(f"Same stock past average profit {avg_profit:.1f}%")

            # Sector performance for US
            if sector and sector.lower() != "unknown":
                self.cursor.execute("""
                    SELECT AVG(profit_rate), COUNT(*)
                    FROM trading_journal WHERE buy_scenario LIKE ? AND market = ?
                """, (f'%"{sector}"%', self.MARKET))

                sector_stats = self.cursor.fetchone()
                if sector_stats and sector_stats[1] >= 3:
                    if sector_stats[0] < -3:
                        adjustment -= 1
                        reasons.append(f"{sector} sector average loss {sector_stats[0]:.1f}%")
                    elif sector_stats[0] > 5:
                        adjustment += 1
                        reasons.append(f"{sector} sector average profit {sector_stats[0]:.1f}%")

            # Trigger type performance: actual executed trades only.
            if trigger_type:
                feedback = get_trigger_feedback(self.cursor, "US", trigger_type)
                trigger_adjustment = resolve_actual_adjustment(feedback)
                event_payload = feedback_log_payload(
                    feedback,
                    trigger_adjustment,
                    ticker=ticker,
                    sector=sector,
                )
                logger.info(
                    "[TRIGGER_FEEDBACK] %s",
                    json.dumps(
                        event_payload,
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )
                emit_event(
                    "trigger.performance_feedback",
                    service="prism-us-trading",
                    market="US",
                    ticker=ticker,
                    attributes=event_payload,
                )
                applied = int(trigger_adjustment["applied_adjust"])
                if applied:
                    adjustment += applied
                    actual = feedback.get("actual_trigger") or {}
                    direction = "low" if applied < 0 else "high"
                    reasons.append(
                        f"Trigger '{trigger_type}' actual trade win rate {direction} "
                        f"{float(actual.get('win_rate') or 0)*100:.0f}% "
                        f"(n={int(actual.get('n') or 0)})"
                    )

            # Recent stop-out churn guard (US market)
            # Must come last so it can cancel any net-positive bonus from above.
            if JOURNAL_RECENT_LOSS_PENALTY > 0:
                try:
                    # Import reentry_cooldown from repo root — parent of parent of parent
                    # (prism-us/tracking -> prism-us -> prism-insight)
                    _rc_root = str(Path(__file__).resolve().parent.parent.parent)
                    if _rc_root not in sys.path:
                        sys.path.insert(0, _rc_root)
                    import reentry_cooldown as _rc
                    # risk-exit aware (loss OR stop/trend-exit); falls back to
                    # loss-only on an older reentry_cooldown build.
                    _loss_info = getattr(_rc, "recent_risk_exit", _rc.recent_loss)(ticker, market="US")
                    if _loss_info is not None and _loss_info["gap_hours"] <= JOURNAL_RECENT_LOSS_HOURS:
                        adjustment = min(adjustment, 0) - JOURNAL_RECENT_LOSS_PENALTY
                        reasons.append(
                            f"Recent stop-out {_loss_info['gap_hours']:.1f}h ago "
                            f"({_loss_info['last_ret']:.1f}%) — churn guard"
                        )
                except Exception:
                    pass  # fail-open: never raise into the buy path

            return max(-3, min(3, adjustment)), reasons

        except Exception as e:
            logger.warning(f"Failed to calculate US score adjustment: {e}")
            return 0, []
