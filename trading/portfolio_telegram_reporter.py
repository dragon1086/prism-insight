#!/usr/bin/env python3
"""
Portfolio Telegram Reporter
- Periodically sends account and portfolio status to Telegram
- Supports both Korean (KR) and US stock portfolios
- Can be executed via crontab
"""

import asyncio
import os
import sqlite3
import sys
import logging
import datetime
import yaml
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from dotenv import load_dotenv

# Set paths based on current script directory
SCRIPT_DIR = Path(__file__).parent.resolve()
TRADING_DIR = SCRIPT_DIR

# Add paths for importing trading module
# IMPORTANT: Order matters! PARENT_DIR must come BEFORE prism-us
# because prism-us/trading/ exists and would shadow the main trading/ package
PARENT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(PARENT_DIR / "prism-us" / "trading"))  # prism-us/trading for us_stock_trading
sys.path.insert(0, str(PARENT_DIR / "prism-us"))  # prism-us for US modules
sys.path.insert(0, str(TRADING_DIR))              # trading/ for local imports
sys.path.insert(0, str(PARENT_DIR))               # project root - MUST be first for 'from trading.xxx'

# Load configuration file
CONFIG_FILE = TRADING_DIR / "config" / "kis_devlp.yaml"
with open(CONFIG_FILE, encoding="UTF-8") as f:
    _cfg = yaml.safe_load(f)

# Import local modules
from trading.domestic_stock_trading import DomesticStockTrading
from trading import kis_auth as ka
from telegram_bot_agent import TelegramBotAgent
from prism_core.log_redaction import install as _install_log_redaction  # noqa: E402
from prism_core import season as season3  # noqa: E402
from prism_core.safe_sleeve import split_rows, value_and_profit  # noqa: E402
_install_log_redaction()

# Import US trading module (optional - may not be available)
try:
    from us_stock_trading import USStockTrading
    US_TRADING_AVAILABLE = True
except ImportError:
    US_TRADING_AVAILABLE = False

# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(SCRIPT_DIR / 'portfolio_reporter.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Load .env file
SCRIPT_DIR = Path(__file__).parent.absolute()  # trading/
PROJECT_ROOT = SCRIPT_DIR.parent              # project_root/
ENV_FILE = PROJECT_ROOT / ".env"
load_dotenv(dotenv_path=str(ENV_FILE))
NAV_DB = PROJECT_ROOT / "stock_tracking_db.sqlite"  # account_nav_daily

def _index_closes(market: str, code: str, start: str, end: str) -> Dict[str, float]:
    """Daily index closes {YYYY-MM-DD: close} from start to end (same sources as the dashboard)."""
    if market == "kr":
        from cores.market_data import get_index_ohlcv_by_date
        df = get_index_ohlcv_by_date(start.replace("-", ""), end.replace("-", ""), code)
    else:
        from prism_core.us_market_data import history
        end_next = (datetime.date.fromisoformat(end) + datetime.timedelta(days=1)).isoformat()
        df = history(code, start=start, end=end_next)
    return {idx.strftime("%Y-%m-%d"): float(row["Close"]) for idx, row in df.iterrows()}


class PortfolioTelegramReporter:
    """Class for reporting portfolio status to Telegram"""

    # Season 2 constants
    SEASON2_START_DATE = "2025.09.29"
    SEASON2_START_AMOUNT = season3.SEASON2_START_AMOUNT["kr"]  # Starting capital in KRW

    # US account start constants
    # Funding ran 2026.01.26~2026.03.20 ($1,373.34 -> $10,036 total converted);
    # simplified to a single start date/amount, consistent with the KR season model.
    US_START_DATE = "2026.01.20"
    US_START_AMOUNT = season3.SEASON2_START_AMOUNT["us"]  # Starting capital in USD

    def __init__(self, telegram_token: str = None, chat_id: str = None, trading_mode: str = None, broadcast_languages: list = None):
        """
        Initialize

        Args:
            telegram_token: Telegram bot token
            chat_id: Telegram channel ID
            trading_mode: Trading mode ('demo' or 'real', uses yaml config if None)
            broadcast_languages: List of languages to broadcast in parallel (e.g., ['en', 'ja', 'zh'])
        """
        # Telegram configuration
        self.telegram_token = telegram_token or os.environ.get("TELEGRAM_BOT_TOKEN")
        self.chat_id = chat_id or os.environ.get("TELEGRAM_CHANNEL_ID")
        self.broadcast_languages = broadcast_languages or []
        self.broadcast_channel_ids = {}

        if not self.telegram_token:
            raise ValueError("Telegram bot token is required. Please provide via environment variable TELEGRAM_BOT_TOKEN or parameter.")

        if not self.chat_id:
            raise ValueError("Telegram channel ID is required. Please provide via environment variable TELEGRAM_CHANNEL_ID or parameter.")

        # Load broadcast channel IDs
        self._load_broadcast_channels()

        # Trading configuration - use yaml default_mode as default value
        self.trading_mode = trading_mode if trading_mode is not None else _cfg["default_mode"]
        self.telegram_bot = TelegramBotAgent(token=self.telegram_token)

        logger.info("PortfolioTelegramReporter initialized")
        logger.info(f"Trading mode: {self.trading_mode} (yaml config: {_cfg['default_mode']})")

    def _load_broadcast_channels(self):
        """
        Load telegram channel IDs for broadcast languages
        """
        for lang in self.broadcast_languages:
            lang_upper = lang.upper()
            env_key = f"TELEGRAM_CHANNEL_ID_{lang_upper}"
            channel_id = os.getenv(env_key)

            if channel_id:
                self.broadcast_channel_ids[lang] = channel_id
                logger.info(f"Broadcast channel loaded: {lang} -> {channel_id[:10]}...")
            else:
                logger.warning(f"Broadcast channel ID not configured for language: {lang} (env var: {env_key})")

    def format_currency(self, amount: float, currency: str = "KRW") -> str:
        """Format amount in specified currency"""
        if currency == "USD":
            return f"${amount:,.2f}" if amount else "$0.00"
        else:  # KRW
            return f"{amount:,.0f}원" if amount else "0원"

    def format_percentage(self, rate: float) -> str:
        """Format percentage"""
        return f"{rate:+.2f}%" if rate else "0.00%"

    def format_currency_with_sign(self, amount: float, currency: str = "KRW") -> str:
        """Format amount with +/- sign"""
        if currency == "USD":
            sign = "+" if amount >= 0 else ""
            return f"{sign}${amount:,.2f}" if amount else "$0.00"
        else:  # KRW
            sign = "+" if amount >= 0 else ""
            return f"{sign}{amount:,.0f}원" if amount else "0원"

    def _get_primary_account_config(self, market: str) -> Optional[Dict[str, Any]]:
        """Resolve the representative account for the active mode and market."""
        svr = "vps" if self.trading_mode == "demo" else "prod"
        try:
            return ka.resolve_account(svr=svr, product="01", market=market)
        except ValueError:
            return None

    def _season2_profit_line(self, market: str, start_amount: float, total_assets: float,
                             cash: float, quantities: Dict[str, float], currency: str) -> str:
        """Season 2 profit line with recorded deposits/withdrawals taken out."""
        try:
            conn = sqlite3.connect(f"file:{NAV_DB}?mode=ro", uri=True)
            try:
                result = season3.season2_result(conn, market, start_amount, total_assets, cash, quantities)
            finally:
                conn.close()
        except sqlite3.Error as e:
            logger.error(f"Season 2 flows unavailable for {market}: {e}")
            result = {"known": False}
        if not result["known"]:
            return "📈 시즌 수익: 입출금 확인 중이라 이번에는 표시하지 않습니다\n"
        emoji = "📈" if result["profit"] >= 0 else "📉"
        line = (f"{emoji} 시즌 수익: `{self.format_currency_with_sign(result['profit'], currency)}` "
                f"({self.format_percentage(result['return_pct'])})\n")
        if result["net_flow"]:
            line += f"🏦 입출금: `{self.format_currency_with_sign(result['net_flow'], currency)}` (수익에서 제외)\n"
        return line

    def _parked_line(self, parked: List[Dict[str, Any]], total_assets: float, currency: str,
                     label: str = "🅿️ 대기 자금(단기채)") -> str:
        """One line for money parked in short-term bill funds; empty without such a holding."""
        if not parked:
            return ""
        value = value_and_profit(parked)[0]
        share = f" ({value / total_assets * 100:.1f}%)" if total_assets > 0 else ""
        return f"{label}: `{self.format_currency(value, currency)}`{share}\n"

    def create_portfolio_message(
        self,
        kr_portfolio: List[Dict[str, Any]],
        kr_account_summary: Dict[str, Any],
        us_portfolio: List[Dict[str, Any]] = None,
        us_account_summary: Dict[str, Any] = None,
        season3_perf: Optional[Dict[str, Any]] = None
    ) -> str:
        """
        Generate telegram message based on KR and US portfolio data

        Args:
            kr_portfolio: Korean stock portfolio data
            kr_account_summary: Korean account summary data
            us_portfolio: US stock portfolio data (optional)
            us_account_summary: US account summary data (optional)
            season3_perf: {"kr": perf, "us": perf} from prism_core.season.account_performance once
                Season 3 has started; None keeps the Season 2 layout

        Returns:
            Formatted telegram message
        """
        us_portfolio = us_portfolio or []
        us_account_summary = us_account_summary or {}
        # Parked short-term bill funds are waiting money: own line, out of the stock list, count and P&L.
        # The season return below still gets the full portfolio, as the daily valuation does.
        kr_stocks, kr_parked = split_rows("KR", kr_portfolio)
        us_stocks, us_parked = split_rows("US", us_portfolio)

        current_time = datetime.datetime.now().strftime("%m/%d %H:%M")
        mode_emoji = "🧪" if self.trading_mode == "demo" else "💰"
        mode_text = "모의투자" if self.trading_mode == "demo" else "실전투자"

        # Header
        message = f"📊 포트폴리오 리포트 {mode_emoji}\n"
        message += f"🕐 {current_time} | {mode_text}\n\n"

        s3 = season3_perf is not None
        if s3:
            message += f"🏆 *시즌3* (시작: {season3.SEASON3_START.replace('-', '.')})\n"
            message += f"{season3.ACCOUNT_BASIS}\n\n"
        else:
            # Season 2 info
            message += f"🏆 *시즌2* (시작: {self.SEASON2_START_DATE})\n"
            message += f"💵 시작금액: `{self.format_currency(self.SEASON2_START_AMOUNT)}`\n\n"

        # ========== KR Account Summary ==========
        if kr_account_summary:
            total_eval = kr_account_summary.get('total_eval_amount', 0)
            total_profit = kr_account_summary.get('total_profit_amount', 0)
            total_profit_rate = kr_account_summary.get('total_profit_rate', 0)
            deposit = kr_account_summary.get('deposit', 0)
            total_cash = kr_account_summary.get('total_cash', deposit)
            if kr_parked:
                _, total_profit, total_profit_rate = value_and_profit(kr_stocks)

            total_assets = total_eval

            # Calculate cash ratio
            cash_ratio = (total_cash / total_assets * 100) if total_assets > 0 else 0

            message += "🇰🇷 *한국주식 계좌*\n"
            message += f"💰 총 자산: `{self.format_currency(total_assets)}`\n"
            if s3:
                message += season3.account_performance_block(season3_perf.get("kr"), self.format_currency)
            else:
                message += self._season2_profit_line(
                    "kr", self.SEASON2_START_AMOUNT, total_assets, total_cash,
                    {s.get('stock_code'): float(s.get('quantity') or 0) for s in kr_portfolio}, "KRW")
            message += f"📊 평가손익: `{self.format_currency_with_sign(total_profit)}` "
            message += f"({self.format_percentage(total_profit_rate)})\n"
            message += f"💳 현금: `{self.format_currency(total_cash)}` ({cash_ratio:.1f}%)\n"
            message += self._parked_line(kr_parked, total_assets, "KRW")
        else:
            message += "🇰🇷 *한국주식 계좌*\n"
            message += "❌ 계좌 정보를 가져올 수 없습니다\n"

        message += "\n"

        # ========== US Account Summary ==========
        if us_portfolio or us_account_summary:
            message += "🇺🇸 *미국주식 계좌*\n"
            if not s3:
                message += f"🗓 시작: {self.US_START_DATE} | 💵 시작금액: `{self.format_currency(self.US_START_AMOUNT, 'USD')}`\n"

            if us_account_summary:
                us_total_eval = us_account_summary.get('total_eval_amount', 0)
                us_total_profit = us_account_summary.get('total_profit_amount', 0)
                us_total_profit_rate = us_account_summary.get('total_profit_rate', 0)
                if us_parked:
                    us_stock_eval, us_total_profit, us_total_profit_rate = value_and_profit(us_stocks)
                else:
                    us_stock_eval = us_total_eval
                us_cash = us_account_summary.get('usd_cash', 0)
                exchange_rate = us_account_summary.get('exchange_rate', 0)
                us_net_unsettled = us_account_summary.get('net_unsettled_usd', 0)

                # USD-denominated total assets = stock eval + USD cash + net unsettled trades
                # (excludes KRW cash). The net-unsettled term keeps cash on the same
                # trade-date basis as the eval so the season return does not see-saw with
                # D+2 settlement; falls back to eval+cash if the field is unavailable.
                us_total_asset_usd = us_account_summary.get('total_asset_usd', 0) or 0
                us_total_assets = us_total_asset_usd if us_total_asset_usd > 0 else (us_total_eval + us_cash)

                message += f"💰 총 자산: `{self.format_currency(us_total_assets, 'USD')}`\n"
                if s3:
                    message += season3.account_performance_block(
                        season3_perf.get("us"), lambda v: self.format_currency(v, 'USD'))
                else:
                    message += self._season2_profit_line(
                        "us", self.US_START_AMOUNT, us_total_assets, us_cash + us_net_unsettled,
                        {s.get('ticker'): float(s.get('quantity') or 0) for s in us_portfolio}, "USD")

                # Show stock evaluation if any holdings
                if us_stock_eval > 0:
                    profit_emoji = "📈" if us_total_profit >= 0 else "📉"
                    message += f"📊 보유주식: `{self.format_currency(us_stock_eval, 'USD')}`\n"
                    message += f"{profit_emoji} 평가손익: `{self.format_currency_with_sign(us_total_profit, 'USD')}` "
                    message += f"({self.format_percentage(us_total_profit_rate)})\n"

                # Always show USD cash
                message += f"💵 USD 현금: `{self.format_currency(us_cash, 'USD')}`"
                if exchange_rate > 0:
                    krw_value = us_cash * exchange_rate
                    message += f" (≈{krw_value:,.0f}원)\n"
                    message += f"📈 환율: `{exchange_rate:,.2f}원/USD`\n"
                else:
                    message += "\n"

                message += self._parked_line(us_parked, us_total_assets, "USD")

                # In-transit settlement so 총자산 reconciles with 보유주식 + USD현금
                if abs(us_net_unsettled) >= 0.01:
                    message += f"🔄 정산중(미결제): `{self.format_currency_with_sign(us_net_unsettled, 'USD')}`\n"
            else:
                message += "❌ 계좌 정보를 가져올 수 없습니다\n"

            message += "\n"

        # ========== KR Holdings ==========
        message += "━" * 20 + "\n"

        if kr_stocks:
            message += f"🇰🇷 *한국 보유종목* ({len(kr_stocks)}개)\n"

            for i, stock in enumerate(kr_stocks, 1):
                stock_name = stock.get('stock_name', 'Unknown')
                stock_code = stock.get('stock_code', '')
                quantity = stock.get('quantity', 0)
                profit_amount = stock.get('profit_amount', 0)
                profit_rate = stock.get('profit_rate', 0)
                eval_amount = stock.get('eval_amount', 0)
                avg_price = stock.get('avg_price', 0)

                # Return status
                if profit_rate > 0:
                    status_emoji = "⬆️"
                elif profit_rate < 0:
                    status_emoji = "⬇️"
                else:
                    status_emoji = "➖"

                # Stock information
                message += f"\n*{i}. {stock_name}* ({stock_code}) {status_emoji}\n"
                message += f"  평가: `{self.format_currency(eval_amount)}`\n"
                message += f"  단가: `{self.format_currency(avg_price)}` ({quantity}주)\n"
                message += f"  손익: `{self.format_currency_with_sign(profit_amount)}`  |  {self.format_percentage(profit_rate)}\n"

        else:
            message += "🇰🇷 *한국 보유종목*: 없음\n"

        # ========== US Holdings ==========
        if us_stocks:
            message += "\n" + "━" * 20 + "\n"
            message += f"🇺🇸 *미국 보유종목* ({len(us_stocks)}개)\n"

            for i, stock in enumerate(us_stocks, 1):
                ticker = stock.get('ticker', '???')
                stock_name = stock.get('stock_name', 'Unknown')
                quantity = stock.get('quantity', 0)
                profit_amount = stock.get('profit_amount', 0)
                profit_rate = stock.get('profit_rate', 0)
                eval_amount = stock.get('eval_amount', 0)
                avg_price = stock.get('avg_price', 0)
                exchange = stock.get('exchange', '')

                # Return status
                if profit_rate > 0:
                    status_emoji = "⬆️"
                elif profit_rate < 0:
                    status_emoji = "⬇️"
                else:
                    status_emoji = "➖"

                # Stock information
                exchange_tag = f"[{exchange}]" if exchange else ""
                message += f"\n*{i}. {ticker}* {exchange_tag} {status_emoji}\n"
                message += f"  {stock_name[:20]}{'...' if len(stock_name) > 20 else ''}\n"
                message += f"  평가: `{self.format_currency(eval_amount, 'USD')}`\n"
                message += f"  단가: `{self.format_currency(avg_price, 'USD')}` ({quantity}주)\n"
                message += f"  손익: `{self.format_currency_with_sign(profit_amount, 'USD')}`  |  {self.format_percentage(profit_rate)}\n"

        if s3:
            message += "\n" + season3.ACCOUNT_DISCLAIMER + "\n"
        return message

    def season3_performance(self) -> Optional[Dict[str, Any]]:
        """Season 3 account performance per market, or None before the season starts."""
        if not season3.season3_active():
            return None
        out: Dict[str, Any] = {}
        conn = sqlite3.connect(NAV_DB)
        try:
            for market, names in (("kr", {"KOSPI": "1001", "KOSDAQ": "2001"}),
                                  ("us", {"S&P 500": "^GSPC", "NASDAQ": "^IXIC"})):
                rows = season3.season_rows(conn, market)
                closes = {}
                if len(rows) > 1:
                    for name, code in names.items():
                        try:
                            closes[name] = _index_closes(market, code, rows[0]["date"], rows[-1]["date"])
                        except Exception as e:  # index line shows 없음; the account return stays
                            logger.warning(f"Index fetch failed for {name}: {type(e).__name__}")
                            closes[name] = {}
                out[market] = season3.account_performance(rows, closes)
        finally:
            conn.close()
        return out


    async def get_trading_data(self) -> Tuple[List, Dict, List, Dict]:
        """
        Fetch trading data for both KR and US markets

        Returns:
            (kr_portfolio, kr_account_summary, us_portfolio, us_account_summary) tuple
        """
        kr_portfolio = []
        kr_account_summary = {}
        us_portfolio = []
        us_account_summary = {}

        # Fetch KR trading data from the representative account only
        kr_account = self._get_primary_account_config("kr")
        if kr_account:
            try:
                kr_trader = DomesticStockTrading(
                    mode=self.trading_mode,
                    account_name=kr_account["name"],
                    product_code=kr_account["product"],
                )

                logger.info(f"Fetching KR portfolio data for representative account '{kr_account['name']}'...")
                kr_portfolio = kr_trader.get_portfolio()

                logger.info(f"Fetching KR account summary for representative account '{kr_account['name']}'...")
                kr_account_summary = kr_trader.get_account_summary() or {}

                logger.info(f"KR data fetch complete: {len(kr_portfolio)} holdings")

            except Exception as e:
                logger.error(f"Error fetching KR trading data for representative account '{kr_account['name']}': {str(e)}")

        # Fetch US trading data (if available)
        if US_TRADING_AVAILABLE:
            us_account = self._get_primary_account_config("us")
            if us_account:
                try:
                    us_trader = USStockTrading(
                        mode=self.trading_mode,
                        account_name=us_account["name"],
                        product_code=us_account["product"],
                    )

                    logger.info(f"Fetching US portfolio data for representative account '{us_account['name']}'...")
                    us_portfolio = us_trader.get_portfolio()

                    logger.info(f"Fetching US account summary for representative account '{us_account['name']}'...")
                    us_account_summary = us_trader.get_account_summary() or {}

                    logger.info(f"US data fetch complete: {len(us_portfolio)} holdings")
                except Exception as e:
                    logger.error(f"Error fetching US trading data for representative account '{us_account['name']}': {str(e)}")
        else:
            logger.info("US trading module not available, skipping US portfolio")

        return kr_portfolio, kr_account_summary, us_portfolio, us_account_summary

    async def send_portfolio_report(self) -> bool:
        """
        Send portfolio report to Telegram

        Returns:
            Success status
        """
        try:
            logger.info("Starting portfolio report generation...")

            # Fetch trading data (KR + US)
            kr_portfolio, kr_account_summary, us_portfolio, us_account_summary = await self.get_trading_data()

            # Generate message
            try:
                season3_perf = self.season3_performance()
            except Exception as e:
                logger.error(f"Season 3 performance unavailable: {e}")
                season3_perf = {} if season3.season3_active() else None
            message = self.create_portfolio_message(
                kr_portfolio, kr_account_summary,
                us_portfolio, us_account_summary,
                season3_perf=season3_perf,
            )

            logger.info("Sending telegram message...")
            # Send to main channel
            success = await self.telegram_bot.send_message(self.chat_id, message)

            if success:
                logger.info("Portfolio report sent successfully!")
            else:
                logger.error("Failed to send portfolio report!")

            # Send to broadcast channels and await completion before returning
            if self.broadcast_languages:
                try:
                    await self._send_translated_portfolio_report(message)
                except Exception as e:
                    logger.error(f"Broadcast portfolio report failed: {e}")

            return success

        except Exception as e:
            logger.error(f"Error sending portfolio report: {str(e)}")
            return False

    async def _send_translated_portfolio_report(self, original_message: str):
        """
        Send translated portfolio report to additional language channels

        Args:
            original_message: Original Korean message
        """
        try:
            import sys
            from pathlib import Path

            # Add cores directory to path for importing translator agent
            cores_path = Path(__file__).parent.parent / "cores"
            if str(cores_path) not in sys.path:
                sys.path.insert(0, str(cores_path))

            from agents.telegram_translator_agent import translate_telegram_message

            for lang in self.broadcast_languages:
                try:
                    # Get channel ID for this language
                    channel_id = self.broadcast_channel_ids.get(lang)
                    if not channel_id:
                        logger.warning(f"No channel ID configured for language: {lang}")
                        continue

                    logger.info(f"Translating portfolio report to {lang}")

                    # Translate message
                    translated_message = await translate_telegram_message(
                        original_message,
                        model="gpt-6-luna",
                        from_lang="ko",
                        to_lang=lang
                    )

                    # Send translated message
                    success = await self.telegram_bot.send_message(channel_id, translated_message, broadcast=True)

                    if success:
                        logger.info(f"Portfolio report sent successfully to {lang} channel")
                    else:
                        logger.error(f"Failed to send portfolio report to {lang} channel")

                except Exception as e:
                    logger.error(f"Error sending portfolio report to {lang}: {str(e)}")

        except Exception as e:
            logger.error(f"Error in _send_translated_portfolio_report: {str(e)}")

    async def send_simple_status(self, status_type: str = "morning") -> bool:
        """
        Send simple status message

        Args:
            status_type: Status type ('morning', 'evening', 'market_close', etc.)

        Returns:
            Success status
        """
        try:
            current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            mode_emoji = "🧪" if self.trading_mode == "demo" else "💰"

            # Status message settings
            status_messages = {
                "morning": "🌅 **Pre-Market Check**",
                "evening": "🌆 **Post-Market Summary**",
                "market_close": "🔔 **Market Close**",
                "weekend": "🏖️ **Weekend Status Check**"
            }

            title = status_messages.get(status_type, "📊 **Status Check**")

            # Fetch account summaries (KR + US)
            kr_portfolio, kr_account_summary, us_portfolio, us_account_summary = await self.get_trading_data()
            kr_stocks, kr_parked = split_rows("KR", kr_portfolio)
            us_stocks, us_parked = split_rows("US", us_portfolio)

            message = f"{title} {mode_emoji}\n"
            message += f"📅 {current_time}\n\n"

            # KR account summary
            if kr_account_summary:
                total_eval = kr_account_summary.get('total_eval_amount', 0)
                total_profit = kr_account_summary.get('total_profit_amount', 0)
                total_profit_rate = kr_account_summary.get('total_profit_rate', 0)
                if kr_parked:
                    _, total_profit, total_profit_rate = value_and_profit(kr_stocks)

                profit_emoji = "📈" if total_profit >= 0 else "📉"

                message += "🇰🇷 *Korea*\n"
                message += f"💼 Total Value: {self.format_currency(total_eval)}\n"
                message += f"{profit_emoji} P/L: {self.format_currency_with_sign(total_profit)} ({self.format_percentage(total_profit_rate)})\n"
                message += self._parked_line(kr_parked, total_eval, "KRW", "🅿️ Parked (T-bill funds)")
            else:
                message += "🇰🇷 ❌ Failed to retrieve account info\n"

            # US account summary
            if us_account_summary:
                us_total_eval = us_account_summary.get('total_eval_amount', 0)
                us_total_profit = us_account_summary.get('total_profit_amount', 0)
                us_total_profit_rate = us_account_summary.get('total_profit_rate', 0)
                if us_parked:
                    us_total_eval, us_total_profit, us_total_profit_rate = value_and_profit(us_stocks)
                us_cash = us_account_summary.get('usd_cash', 0)

                message += "\n🇺🇸 *USA*\n"
                if us_total_eval > 0:
                    us_profit_emoji = "📈" if us_total_profit >= 0 else "📉"
                    message += f"📊 Holdings: {self.format_currency(us_total_eval, 'USD')}\n"
                    message += f"{us_profit_emoji} P/L: {self.format_currency_with_sign(us_total_profit, 'USD')} ({self.format_percentage(us_total_profit_rate)})\n"
                message += f"💵 USD Cash: {self.format_currency(us_cash, 'USD')}\n"
                message += self._parked_line(us_parked, us_account_summary.get('total_asset_usd') or 0, "USD",
                                             "🅿️ Parked (T-bill funds)")

            message += "\n🤖 Automated Status Check"

            success = await self.telegram_bot.send_message(self.chat_id, message)

            if success:
                logger.info(f"{status_type} status message sent successfully!")
                return True
            else:
                logger.error(f"Failed to send {status_type} status message!")
                return False

        except Exception as e:
            logger.error(f"Error sending status message: {str(e)}")
            return False


async def main():
    """Main function"""
    import argparse

    parser = argparse.ArgumentParser(description="Portfolio Telegram Reporter")
    parser.add_argument("--mode", choices=["demo", "real"],
                       help=f"Trading mode (demo: paper trading, real: live trading, default: {_cfg['default_mode']})")
    parser.add_argument("--type", choices=["full", "simple", "morning", "evening", "market_close", "weekend"],
                       default="full", help="Report type")
    parser.add_argument("--token", help="Telegram bot token")
    parser.add_argument("--chat-id", help="Telegram channel ID")
    parser.add_argument("--broadcast-languages", type=str, default="",
                       help="Additional languages for parallel telegram channel broadcasting (comma-separated, e.g., 'en,ja,zh')")

    args = parser.parse_args()

    # Parse broadcast languages
    broadcast_languages = [lang.strip() for lang in args.broadcast_languages.split(",") if lang.strip()]

    try:
        # Initialize reporter (uses yaml config if mode is None)
        reporter = PortfolioTelegramReporter(
            telegram_token=args.token,
            chat_id=args.chat_id,
            trading_mode=args.mode,  # Uses yaml's default_mode if None
            broadcast_languages=broadcast_languages
        )

        # Execute based on report type
        if args.type == "full":
            success = await reporter.send_portfolio_report()
        else:
            # Simple or specific status message
            status_type = args.type if args.type != "simple" else "morning"
            success = await reporter.send_simple_status(status_type)

        if success:
            logger.info("Program completed successfully")
            sys.exit(0)
        else:
            logger.error("Program completed with failure")
            sys.exit(1)

    except Exception as e:
        logger.error(f"Error during program execution: {str(e)}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
