"""
Report generation and conversion module
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import markdown

from cores.agents.report_agent import ReportAgent as Agent
from cores.evaluation_frame import build_evaluation_frame
from cores.llm.agent_bridge import ensure_openai_agents_configured
from cores.llm.backends.openai_agents_backend import OpenAIAgentsBackend
from cores.llm.config_loader import load_report_mcp_registry
from cores.llm.ports import AgentSpec, LLMParams

# Logger setup
logger = logging.getLogger(__name__)


def _positive_number_env(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default

TELEGRAM_ANALYSIS_MODEL = os.environ.get(
    "TELEGRAM_ANALYSIS_MODEL", "gpt-6.1-sol"
)
TELEGRAM_ANALYSIS_EFFORT = os.environ.get(
    "TELEGRAM_ANALYSIS_EFFORT", "medium"
)
EVALUATION_AGENT_TIMEOUT_SECONDS = _positive_number_env(
    "EVALUATION_AGENT_TIMEOUT_SECONDS", 120.0
)
EVALUATION_FALLBACK_TIMEOUT_SECONDS = _positive_number_env(
    "EVALUATION_FALLBACK_TIMEOUT_SECONDS", 40.0
)

_telegram_backend = None

TELEGRAM_OPINION_STYLE_GUIDE = """
## 프리즘 텔레그램 의견 작성 규칙
1. 데이터와 과거 결과를 확인한 뒤 반드시 한쪽 결론을 선택하세요.
   결론은 매수 / 보유 / 매도 / 관망 중 하나만 사용합니다.
2. 상승 우위가 분명하면 애매하게 중립을 취하지 말고 "매수" 또는 "강한 매수"라고 분명히 말하세요.
   하락 우위면 "매도" 또는 "강한 매도", 우위가 없으면 "관망"이라고 판단하세요.
3. "오를 수도 있지만 내릴 수도 있다", "상승 가능성과 하락 가능성이 공존한다"처럼 양방향으로 빠져나가는 문장을 쓰지 마세요.
   반대 리스크는 결론을 바꾸는 조건으로 한 문장만 덧붙이세요.
4. 답변 첫 부분에 반드시 "📌 결론: ..."을 쓰고, 이어서 판단 근거 2~3개와 행동 기준 1개를 설명하세요.
5. 확률을 계산할 근거가 없으면 숫자를 지어내지 말고, 확률 대신 판단의 강도(강함/보통/약함)를 말하세요.
6. 번역체·보고서체를 피하고 실제 한국 사람이 대화하듯 자연스럽게 윤문하세요.
   문장은 짧게, 단락은 2~4문장씩 나누고 접속어를 반복하지 마세요.
7. Markdown 문법을 절대 사용하지 마세요. #, *, **, _, 백틱, Markdown 표, Markdown 링크를 쓰지 마세요.
   제목은 "📌 결론", "왜 이렇게 보냐면", "리스크", "내 판단을 바꾸는 조건"처럼 일반 텍스트로 작성하세요.
8. 투자 권유가 아니라 분석 의견이라는 고지는 기존 시스템 문구로 처리하므로, 본문에서 모호한 면책 문장을 반복하지 마세요.
"""

_FAILED_REPORT_MARKERS = ("analysis failed", "분석 실패")
REPORT_FAILURE_MESSAGE = "보고서 생성 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
_REPORT_ERROR_MARKERS = (
    "analysis time exceeded", "error occurred during analysis",
    "error occurred during us stock analysis", "could not find analysis result",
    "error occurred while parsing analysis result", "보고서 생성 중 오류",
    "us 주식 분석 결과를 찾을 수 없습니다", "us 주식 분석 결과 파싱 중 오류",
    "us 주식 분석 시간이 초과", "traceback (most recent call last)",
    "log file:", "로그 파일:",
)
_MAX_CACHEABLE_FAILURE_MARKERS = 2
_KST = ZoneInfo("Asia/Seoul")
_EVALUATION_REPORT_MAX_CHARS = int(
    _positive_number_env("EVALUATION_REPORT_MAX_CHARS", 40000)
)
_EVALUATION_REPORT_MAX_AGE_DAYS = int(
    _positive_number_env("EVALUATION_REPORT_MAX_AGE_DAYS", 14)
)
_BASE64_IMAGE_RE = re.compile(
    r"data:image/[^;\s]+;base64,[A-Za-z0-9+/=\r\n]+",
    re.IGNORECASE,
)


def _now_kst() -> datetime:
    return datetime.now(_KST)


def _is_current_kst_day(path: Path) -> bool:
    modified_at = datetime.fromtimestamp(path.stat().st_mtime, tz=_KST)
    return modified_at.date() == _now_kst().date()


def _is_cacheable_report(content: str | None) -> bool:
    """Reject generated artifacts whose analysis mostly failed or lacks DART depth."""

    return (_is_deliverable_report(content)
            and '<!-- dart_depth_incomplete -->' not in content.casefold())


def _is_deliverable_report(content: str | None) -> bool:
    """A report users may receive; a missing DART chapter is disclosed, not fatal.

    Such reports are still never reused from cache, so the next request retries depth.
    """

    if not isinstance(content, str) or not content.strip():
        return False
    normalized = content.casefold()
    if any(marker in normalized for marker in _REPORT_ERROR_MARKERS):
        return False
    # Section failures may contain exception messages, paths or credentials.
    # Refuse diagnostic artifacts rather than send their existing PDFs.
    if re.search(r"(?:analysis failed|분석 실패)\s*[:：]", normalized):
        return False
    failure_count = sum(normalized.count(marker) for marker in _FAILED_REPORT_MARKERS)
    return bool(content.strip()) and failure_count <= _MAX_CACHEABLE_FAILURE_MARKERS


class EvaluationReportContextError(ValueError):
    """A protected disclosure chapter cannot safely fit the evaluation budget."""


def _evaluation_report_context(report_path: str | os.PathLike[str] | None) -> str:
    """Load a bounded text-only report context for Telegram evaluation."""
    if not report_path:
        return ""
    try:
        content = Path(report_path).read_text(encoding="utf-8")
    except OSError:
        return ""
    content = _BASE64_IMAGE_RE.sub("[차트 이미지 생략]", content)
    limit = max(4000, _EVALUATION_REPORT_MAX_CHARS)
    start = "<!-- DART_DEEP_ANALYSIS_START -->"
    end = "<!-- DART_DEEP_ANALYSIS_END -->"
    if start in content or end in content:
        if content.count(start) != 1 or content.count(end) != 1 or content.index(end) < content.index(start):
            raise EvaluationReportContextError("공시 심층분석의 범위를 확인할 수 없어 평가를 중단했습니다.")
        left, remainder = content.split(start, 1)
        chapter, right = remainder.split(end, 1)
        protected = start + chapter + end
        omission = "[일부 일반 분석 문단 생략: 공시 심층분석은 전체 보존]"
        if len(protected) > limit:
            raise EvaluationReportContextError("공시 심층분석이 평가 입력 한도를 초과해, 내용을 누락하지 않도록 평가를 중단했습니다.")
        if len(content) > limit:
            # Select whole Markdown paragraphs, preserving tables/numeric rows.
            # Alternate front/back sections to retain both opening and conclusion.
            budget = limit - len(protected) - len(omission) - 6
            selected = [[], []]
            paragraphs = [re.split(r"\n\s*\n", left), re.split(r"\n\s*\n", right)]
            candidates = [(side, index, paragraph) for side in (0, 1)
                          for index, paragraph in enumerate(paragraphs[side]) if paragraph.strip()]
            candidates.sort(key=lambda item: (item[1] if item[0] == 0 else len(paragraphs[1]) - 1 - item[1], item[0]))
            for side, index, paragraph in candidates:
                cost = len(paragraph) + 2
                if cost <= budget:
                    selected[side].append((index, paragraph))
                    budget -= cost
            before, after = ["\n\n".join(text for _, text in sorted(parts)) for parts in selected]
            if len(protected) + len(omission) + 6 > limit:
                return protected
            return "\n\n".join((before, protected, after, omission))
    if len(content) <= limit:
        return content
    head_size = int(limit * 0.75)
    return (
        content[:head_size]
        + "\n\n[중간 상세 내용 생략]\n\n"
        + content[-(limit - head_size):]
    )


def get_recent_evaluation_report(
    ticker: str,
    *,
    market: str = "kr",
    max_age_days: int | None = None,
) -> tuple[bool, str, Path | None]:
    """Return a recent text report without generating a PDF as a side effect."""
    report_dir = US_REPORTS_DIR if market.lower() == "us" else REPORTS_DIR
    files = list(report_dir.glob(f"{ticker}_*.md"))
    if not files:
        return False, "", None
    latest = max(files, key=lambda path: path.stat().st_mtime)
    modified = datetime.fromtimestamp(latest.stat().st_mtime, tz=_KST)
    age_days = (_now_kst() - modified).total_seconds() / 86400
    allowed_age = max_age_days if max_age_days is not None else _EVALUATION_REPORT_MAX_AGE_DAYS
    if age_days < 0 or age_days > max(0, allowed_age):
        return False, "", None
    content = _evaluation_report_context(latest)
    if not _is_cacheable_report(content):
        return False, "", None
    return True, content, latest


def _get_telegram_backend():
    """Lazily configure the shared SDK backend for Telegram analysis calls."""
    global _telegram_backend
    if _telegram_backend is None:
        ensure_openai_agents_configured()
        _telegram_backend = OpenAIAgentsBackend(load_report_mcp_registry())
    return _telegram_backend


async def _generate_telegram_text(
    *,
    agent: Agent,
    message: str,
    max_tokens: int,
    timeout_seconds: float | None = None,
    tools: tuple = (),
    max_iterations: int = 10,
) -> str:
    """Run one Telegram analysis request without an mcp-agent runtime."""
    spec = AgentSpec(
        name=agent.name,
        instructions=agent.instruction,
        model=TELEGRAM_ANALYSIS_MODEL,
        mcp_servers=tuple(agent.server_names),
        params=LLMParams(
            max_tokens=max_tokens,
            reasoning_effort=TELEGRAM_ANALYSIS_EFFORT,
            parallel_tool_calls=True,
            max_iterations=max_iterations,
        ),
        tools=tuple(tools),
    )
    started = time.monotonic()
    logger.info(
        "[TELEGRAM_LLM] agent=%s phase=start model=%s effort=%s timeout_seconds=%s",
        agent.name,
        TELEGRAM_ANALYSIS_MODEL,
        TELEGRAM_ANALYSIS_EFFORT,
        timeout_seconds,
    )
    try:
        operation = _get_telegram_backend().run(spec, message)
        result = (
            await asyncio.wait_for(operation, timeout=timeout_seconds)
            if timeout_seconds and timeout_seconds > 0
            else await operation
        )
    except BaseException as error:
        logger.warning(
            "[TELEGRAM_LLM] agent=%s phase=failed duration_seconds=%.3f error=%s",
            agent.name,
            time.monotonic() - started,
            type(error).__name__,
        )
        raise
    logger.info(
        "[TELEGRAM_LLM] agent=%s phase=complete duration_seconds=%.3f",
        agent.name,
        time.monotonic() - started,
    )
    return result.text

# Constant definitions
REPORTS_DIR = Path("reports")
REPORTS_DIR.mkdir(exist_ok=True)  # Create directory if it doesn't exist
HTML_REPORTS_DIR = Path("html_reports")
HTML_REPORTS_DIR.mkdir(exist_ok=True)  # HTML reports directory
PDF_REPORTS_DIR = Path("pdf_reports")
PDF_REPORTS_DIR.mkdir(exist_ok=True)  # PDF reports directory

# US stock reports directory
US_REPORTS_DIR = Path("prism-us/reports")
US_REPORTS_DIR.mkdir(exist_ok=True, parents=True)
US_PDF_REPORTS_DIR = Path("prism-us/pdf_reports")
US_PDF_REPORTS_DIR.mkdir(exist_ok=True, parents=True)


# =============================================================================
# US Stock Report Caching Functions
# =============================================================================

def get_cached_us_report(ticker: str) -> tuple:
    """Search for cached US stock report

    Args:
        ticker: Ticker symbol (e.g., AAPL, MSFT)

    Returns:
        tuple: (is_cached, content, md_path, pdf_path)
    """
    # Find all report files starting with the ticker
    report_files = list(US_REPORTS_DIR.glob(f"{ticker}_*.md"))

    if not report_files:
        return False, "", None, None

    # Sort by latest
    latest_file = max(report_files, key=lambda p: p.stat().st_mtime)

    # Cache is valid only for the same KST calendar date.
    if not _is_current_kst_day(latest_file):
        return False, "", None, None

    # Check if corresponding PDF file exists
    pdf_file = US_PDF_REPORTS_DIR / latest_file.with_suffix(".pdf").name

    with open(latest_file, "r", encoding="utf-8") as f:
        content = f.read()

    if not _is_cacheable_report(content):
        logger.warning("Ignoring failed cached US report: %s", latest_file)
        return False, "", None, None

    # Generate PDF if it doesn't exist
    if not pdf_file.is_file() or pdf_file.stat().st_mtime_ns < latest_file.stat().st_mtime_ns:
        # Extract company name (filename format: {ticker}_{name}_{date}_analysis.md)
        parts = os.path.basename(latest_file).split('_')
        company_name = parts[1] if len(parts) > 1 else ticker
        pdf_file = save_us_pdf_report(ticker, company_name, latest_file)

    return True, content, latest_file, pdf_file


def save_us_report(ticker: str, company_name: str, content: str) -> Path:
    """Save US stock report to file

    Args:
        ticker: Ticker symbol (e.g., AAPL)
        company_name: Company name
        content: Report content

    Returns:
        Path: Path to saved file
    """
    reference_date = datetime.now().strftime("%Y%m%d")
    # Remove spaces and special characters from filename
    safe_company_name = company_name.replace(" ", "_").replace(".", "").replace(",", "")
    filename = f"{ticker}_{safe_company_name}_{reference_date}_analysis.md"
    filepath = US_REPORTS_DIR / filename

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)

    logger.info(f"US 보고서 저장 완료: {filepath}")
    return filepath


def _render_pdf_atomically(md_path: Path, pdf_path: Path) -> None:
    """Publish only completed PDFs; retain consumer permissions on replacement."""
    from pdf_converter import markdown_to_pdf

    mode = (pdf_path.stat().st_mode & 0o777) if pdf_path.exists() else 0o644
    fd, name = tempfile.mkstemp(prefix=".report-", suffix=".pdf", dir=pdf_path.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        markdown_mtime = md_path.stat().st_mtime_ns
        markdown_to_pdf(str(md_path), str(temporary), 'playwright', add_theme=True)
        if not temporary.is_file() or not temporary.stat().st_size:
            raise RuntimeError("PDF conversion produced no output")
        if (md_path.stat().st_mtime_ns != markdown_mtime
                or temporary.stat().st_mtime_ns < markdown_mtime):
            raise RuntimeError("Markdown changed during PDF conversion")
        temporary.chmod(mode)
        temporary.replace(pdf_path)
    finally:
        temporary.unlink(missing_ok=True)


def save_us_pdf_report(ticker: str, company_name: str, md_path: Path) -> Path:
    """Convert US stock markdown file to PDF and save

    Args:
        ticker: Ticker symbol
        company_name: Company name
        md_path: Markdown file path

    Returns:
        Path: Generated PDF file path
    """
    pdf_path = US_PDF_REPORTS_DIR / md_path.with_suffix(".pdf").name

    try:
        _render_pdf_atomically(md_path, pdf_path)
        logger.info(f"US PDF report generated: {pdf_path}")
    except Exception as e:
        logger.error(f"Error converting US PDF: {e}")
        raise

    return pdf_path


def generate_us_report_response_sync(ticker: str, company_name: str) -> str | None:
    """
    Generate US stock detailed report synchronously (called from background thread)

    Args:
        ticker: Ticker symbol (e.g., AAPL)
        company_name: Company name (e.g., Apple Inc.)

    Returns:
        str: Generated report content
    """
    try:
        logger.info(f"US sync report generation started: {ticker} ({company_name})")

        # Set project root directory (absolute path)
        project_root = os.path.dirname(os.path.abspath(__file__))
        prism_us_dir = os.path.join(project_root, 'prism-us')

        # Run US analysis in separate process
        # Uses analyze_us_stock function from prism-us/cores/us_analysis.py
        # Values are passed via argv (never interpolated into the source string)
        # so ticker/company_name cannot inject code into the child interpreter.
        cmd = [
            sys.executable,  # 현재 Python 인터프리터
            "-c",
            """
import asyncio
import json
import sys
import os

project_root, prism_us_dir, ticker, company_name = sys.argv[1:5]
sys.path.insert(0, prism_us_dir)
os.chdir(project_root)

from cores.us_analysis import analyze_us_stock
from check_market_day import get_reference_date

async def run():
    try:
        # Auto-detect last trading day
        ref_date = get_reference_date()
        result = await analyze_us_stock(
            ticker=ticker,
            company_name=company_name,
            reference_date=ref_date,
            language="ko"
        )
        # Use delimiters to mark start and end of result output
        print("RESULT_START")
        print(json.dumps({"success": True, "result": result}))
        print("RESULT_END")
    except Exception as e:
        # Use delimiters to mark start and end of error output
        print("RESULT_START")
        print(json.dumps({"success": False, "error": str(e)}))
        print("RESULT_END")

if __name__ == "__main__":
    asyncio.run(run())
            """,
            project_root,
            prism_us_dir,
            ticker,
            company_name,
        ]

        logger.info(f"US external process execution: {ticker} (cwd: {project_root})")
        process = subprocess.run(cmd, capture_output=True, text=True, timeout=1200, cwd=project_root)  # 20 min timeout

        # Log stderr (for debugging)
        if process.stderr:
            logger.warning(f"US external process stderr: {process.stderr[:500]}")

        # Initialize output - pre-declare variable to prevent warnings
        output = ""

        # Parse output - extract only actual JSON output using delimiters
        try:
            output = process.stdout
            # Extract only JSON data between RESULT_START and RESULT_END from log output
            if "RESULT_START" in output and "RESULT_END" in output:
                result_start = output.find("RESULT_START") + len("RESULT_START")
                result_end = output.find("RESULT_END")
                json_str = output[result_start:result_end].strip()

                # Parse JSON
                parsed_output = json.loads(json_str)

                if parsed_output.get('success', False):
                    result = parsed_output.get('result', '')
                    logger.info(f"US external process result: {len(result)} characters")
                    return result
                else:
                    error = parsed_output.get('error', 'Unknown error')
                    logger.error(f"US external process error: {error}")
                    return None
            else:
                # If delimiters not found - process execution itself may have issues
                logger.error(f"Could not find result delimiters in US external process output: {output[:500]}")
                # Check if there's error log in stderr
                if process.stderr:
                    logger.error(f"US external process error output: {process.stderr[:500]}")
                return None
        except json.JSONDecodeError as e:
            logger.error(f"US 외부 프로세스 출력 파싱 실패: {e}")
            logger.error(f"출력 내용: {output[:1000]}")
            return None

    except subprocess.TimeoutExpired:
        logger.error(f"US 외부 프로세스 타임아웃: {ticker}")
        return None
    except Exception as e:
        logger.error(f"US 동기식 보고서 생성 중 오류: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return None


def save_pdf_report(stock_code: str, company_name: str, md_path: Path) -> Path:
    """마크다운 파일을 PDF로 변환하여 저장

    Args:
        stock_code: 종목 코드
        company_name: 회사명
        md_path: 마크다운 파일 경로

    Returns:
        Path: 생성된 PDF 파일 경로
    """
    pdf_path = PDF_REPORTS_DIR / md_path.with_suffix(".pdf").name

    try:
        _render_pdf_atomically(md_path, pdf_path)
        logger.info(f"PDF 보고서 생성 완료: {pdf_path}")
    except Exception as e:
        logger.error(f"PDF 변환 중 오류: {e}")
        raise

    return pdf_path


def get_cached_report(stock_code: str, *, require_dart_depth: bool = False) -> tuple:
    """캐시된 보고서 검색

    Returns:
        tuple: (is_cached, content, md_path, pdf_path)
    """
    # Find all report files starting with stock code
    report_files = list(REPORTS_DIR.glob(f"{stock_code}_*.md"))

    if not report_files:
        return False, "", None, None

    # Sort by latest
    latest_file = max(report_files, key=lambda p: p.stat().st_mtime)

    # Cache is valid only for the same KST calendar date.
    if not _is_current_kst_day(latest_file):
        return False, "", None, None

    # Check if corresponding PDF file exists
    pdf_file = PDF_REPORTS_DIR / latest_file.with_suffix(".pdf").name

    with open(latest_file, "r", encoding="utf-8") as f:
        content = f.read()

    if require_dart_depth and not (
        content.count('<!-- DART_DEEP_ANALYSIS_START -->') == 1
        and content.count('<!-- DART_DEEP_ANALYSIS_END -->') == 1
        and content.index('<!-- DART_DEEP_ANALYSIS_START -->') < content.index('<!-- DART_DEEP_ANALYSIS_END -->')
    ):
        logger.info('Cached KR report predates the filing-depth contract; regeneration required')
        return False, '', None, None

    if not _is_cacheable_report(content):
        logger.warning("Ignoring failed cached report: %s", latest_file)
        return False, "", None, None

    # Generate PDF if it doesn't exist
    if not pdf_file.is_file() or pdf_file.stat().st_mtime_ns < latest_file.stat().st_mtime_ns:
        # Extract company name (filename format: {code}_{name}_{date}_analysis.md)
        company_name = os.path.basename(latest_file).split('_')[1]
        pdf_file = save_pdf_report(stock_code, company_name, latest_file)

    return True, content, latest_file, pdf_file


def save_report(stock_code: str, company_name: str, content: str) -> Path:
    """보고서를 파일로 저장"""
    reference_date = datetime.now().strftime("%Y%m%d")
    filename = f"{stock_code}_{company_name}_{reference_date}_analysis.md"
    filepath = REPORTS_DIR / filename

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)

    return filepath


def convert_to_html(markdown_content: str) -> str:
    """마크다운을 HTML로 변환"""
    try:
        # 마크다운을 HTML로 변환
        html_content = markdown.markdown(
            markdown_content,
            extensions=['markdown.extensions.fenced_code', 'markdown.extensions.tables']
        )

        # HTML 템플릿에 내용 삽입
        return f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>주식 분석 보고서</title>
            <style>
                body {{
                    font-family: 'Pretendard', -apple-system, system-ui, sans-serif;
                    line-height: 1.6;
                    color: #333;
                    max-width: 900px;
                    margin: 0 auto;
                    padding: 20px;
                }}
                h1, h2, h3, h4 {{
                    color: #2563eb;
                }}
                table {{
                    border-collapse: collapse;
                    width: 100%;
                    margin: 15px 0;
                }}
                th, td {{
                    border: 1px solid #ddd;
                    padding: 8px 12px;
                }}
                th {{
                    background-color: #f1f5f9;
                }}
                code {{
                    background-color: #f1f5f9;
                    padding: 2px 4px;
                    border-radius: 4px;
                }}
                pre {{
                    background-color: #f1f5f9;
                    padding: 15px;
                    border-radius: 8px;
                    overflow-x: auto;
                }}
            </style>
        </head>
        <body>
            {html_content}
        </body>
        </html>
        """
    except Exception as e:
        logger.error(f"HTML 변환 중 오류: {str(e)}")
        return "<p>보고서 변환 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요.</p>"


def save_html_report_from_content(stock_code: str, company_name: str, html_content: str) -> Path:
    """HTML 내용을 파일로 저장"""
    reference_date = datetime.now().strftime("%Y%m%d")
    filename = f"{stock_code}_{company_name}_{reference_date}_analysis.html"
    filepath = HTML_REPORTS_DIR / filename

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(html_content)

    return filepath


def save_html_report(stock_code: str, company_name: str, markdown_content: str) -> Path:
    """마크다운 보고서를 HTML로 변환하여 저장"""
    html_content = convert_to_html(markdown_content)
    return save_html_report_from_content(stock_code, company_name, html_content)


def generate_report_response_sync(stock_code: str, company_name: str) -> str | None:
    """
    종목 상세 보고서를 동기 방식으로 생성 (백그라운드 스레드에서 호출됨)
    """
    # subprocess 로그 파일 경로 설정
    log_dir = Path(os.path.dirname(os.path.abspath(__file__))) / "logs" / "subprocess"
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = log_dir / f"report_{stock_code}_{timestamp}.log"

    try:
        logger.info(f"동기식 보고서 생성 시작: {stock_code} ({company_name})")
        logger.info(f"Subprocess 로그 파일: {log_file}")

        # 현재 날짜를 YYYYMMDD 형식으로 변환
        reference_date = datetime.now().strftime("%Y%m%d")

        # 별도의 프로세스로 분석 수행
        # 이 방법은 새로운 Python 프로세스를 생성하여 분석을 수행하므로 이벤트 루프 충돌 없음
        # Values are passed via argv (never interpolated into the source string)
        # so stock_code/company_name cannot inject code into the child interpreter.
        cmd = [
            sys.executable,  # 현재 Python 인터프리터
            "-c",
            """
import asyncio
import json
import sys
import logging
from datetime import datetime

stock_code, company_name, reference_date = sys.argv[1:4]

# subprocess 내부 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stderr)]
)
subprocess_logger = logging.getLogger("subprocess_report")
subprocess_logger.info(f"Subprocess 시작: {stock_code} ({company_name})")

from cores.analysis import analyze_stock

async def run():
    try:
        subprocess_logger.info("analyze_stock 호출 시작")
        result = await analyze_stock(
            company_code=stock_code,
            company_name=company_name,
            reference_date=reference_date,
            require_dart_depth=True
        )
        subprocess_logger.info(f"analyze_stock 완료: {len(result) if result else 0} 글자")
        # 구분자를 사용하여 결과 출력의 시작과 끝을 표시
        print("RESULT_START")
        print(json.dumps({"success": True, "result": result}))
        print("RESULT_END")
    except Exception as e:
        subprocess_logger.error(f"analyze_stock 오류: {str(e)}", exc_info=True)
        # 구분자를 사용하여 에러 출력의 시작과 끝을 표시
        print("RESULT_START")
        print(json.dumps({"success": False, "error": str(e)}))
        print("RESULT_END")

if __name__ == "__main__":
    asyncio.run(run())
            """,
            stock_code,
            company_name,
            reference_date,
        ]

        # Set project root directory (required for cores module import)
        project_root = os.path.dirname(os.path.abspath(__file__))

        logger.info(f"External process execution: {stock_code} (cwd: {project_root})")

        # Run with Popen to save real-time logs
        with open(log_file, "w", encoding="utf-8") as f:
            f.write(f"=== Subprocess Log for {stock_code} ({company_name}) ===\n")
            f.write(f"Started at: {datetime.now().isoformat()}\n")
            f.write("Timeout: 1800 seconds (30 min)\n")
            f.write("=" * 60 + "\n\n")
            f.flush()

            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=project_root
            )

            try:
                stdout, stderr = process.communicate(timeout=1800)  # 30 min timeout

                # Write to log file
                f.write("\n=== STDOUT ===\n")
                f.write(stdout or "(empty)")
                f.write("\n\n=== STDERR ===\n")
                f.write(stderr or "(empty)")
                f.write(f"\n\n=== Completed at: {datetime.now().isoformat()} ===\n")

            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()

                # Save log even on timeout
                f.write("\n=== TIMEOUT OCCURRED ===\n")
                f.write(f"Timeout at: {datetime.now().isoformat()}\n")
                f.write("\n=== STDOUT (before timeout) ===\n")
                f.write(stdout or "(empty)")
                f.write("\n\n=== STDERR (before timeout) ===\n")
                f.write(stderr or "(empty)")

                logger.error(f"External process timeout: {stock_code}, log file: {log_file}")
                return None

        # Log stderr (for debugging)
        if stderr:
            logger.warning(f"External process stderr (full log: {log_file}): {stderr[:500]}")

        # Parse output - extract only actual JSON output using delimiters
        try:
            # Extract only JSON data between RESULT_START and RESULT_END from log output
            if "RESULT_START" in stdout and "RESULT_END" in stdout:
                result_start = stdout.find("RESULT_START") + len("RESULT_START")
                result_end = stdout.find("RESULT_END")
                json_str = stdout[result_start:result_end].strip()

                # Parse JSON
                parsed_output = json.loads(json_str)

                if parsed_output.get('success', False):
                    result = parsed_output.get('result', '')
                    logger.info(f"External process result: {len(result)} characters")
                    return result
                else:
                    error = parsed_output.get('error', 'Unknown error')
                    logger.error(f"External process error: {error}, log file: {log_file}")
                    return None
            else:
                # If delimiters not found - process execution itself may have issues
                logger.error(f"Could not find result delimiters in external process output. Log file: {log_file}")
                logger.error(f"stdout excerpt: {stdout[:500] if stdout else '(empty)'}")
                if stderr:
                    logger.error(f"stderr excerpt: {stderr[:500]}")
                return None
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse external process output: {e}, log file: {log_file}")
            logger.error(f"Output content: {stdout[:1000] if stdout else '(empty)'}")
            return None
    except Exception as e:
        logger.error(f"동기식 보고서 생성 중 오류: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return None


_ETF_CHILD = """
import asyncio, json, os, sys
market, code, name, root = sys.argv[1:5]
try:
    if market == "US":  # same import layout as the US company report child
        sys.path.insert(0, os.path.join(root, "prism-us"))
        from cores.us_etf_analysis import analyze_us_etf as run
    else:
        from prism_core.etf_report import analyze_kr_etf as run
    result = {"success": True, "result": asyncio.run(run(code, name))}
except Exception as e:
    result = {"success": False, "error": f"{type(e).__name__}: {e}"}
print("RESULT_START"); print(json.dumps(result)); print("RESULT_END")
"""


def generate_etf_report_response_sync(market: str, code: str, name: str) -> str | None:
    """ETF/ETN report in a child process, like the stock reports (argv, never source interpolation)."""
    project_root = os.path.dirname(os.path.abspath(__file__))
    try:
        # Fixed interpreter and source; user values travel only as argv, no shell.
        process = subprocess.run(  # nosec B603  # nosemgrep
            [sys.executable, "-c", _ETF_CHILD, market, code, name, project_root],
            capture_output=True, text=True, timeout=1200, cwd=project_root)
    except subprocess.TimeoutExpired:
        logger.error(f"ETF report timed out: {code}")
        return None
    stdout = process.stdout or ""
    if "RESULT_START" not in stdout or "RESULT_END" not in stdout:
        logger.error(f"ETF report produced no result for {code}: {(process.stderr or '')[-500:]}")
        return None
    parsed = json.loads(stdout[stdout.find("RESULT_START") + len("RESULT_START"):stdout.find("RESULT_END")])
    if not parsed.get("success"):
        logger.error(f"ETF report failed for {code}: {parsed.get('error')}")
        return None
    return parsed["result"]

def clean_model_response(response):
    response = str(response or "")
    # 마지막 평가 문장 패턴
    final_analysis_pattern = r'이제 수집한 정보를 바탕으로.*평가를 해보겠습니다\.'

    # 중간 과정 및 도구 호출 관련 정보 제거
    # 1. '[Calling tool' 포함 라인 제거
    lines = response.split('\n')
    cleaned_lines = [line for line in lines if '[Calling tool' not in line]
    temp_response = '\n'.join(cleaned_lines)

    # 2. 마지막 평가 문장이 있다면, 그 이후 내용만 유지
    final_statement_match = re.search(final_analysis_pattern, temp_response)
    if final_statement_match:
        final_statement_pos = final_statement_match.end()
        cleaned_response = temp_response[final_statement_pos:].strip()
    else:
        # 패턴을 찾지 못한 경우 그냥 도구 호출만 제거된 버전 사용
        cleaned_response = temp_response

    # Telegram plain-text cleanup: models occasionally emit Markdown despite the
    # prompt. Keep URLs and ordinary underscores inside words, but remove the
    # formatting syntax that Telegram clients may display literally.
    cleaned_response = re.sub(r"```(?:[A-Za-z0-9_+-]+)?\s*", "", cleaned_response)
    cleaned_response = cleaned_response.replace("```", "")
    cleaned_response = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned_response)
    cleaned_response = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", cleaned_response)
    cleaned_response = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", cleaned_response)
    cleaned_response = cleaned_response.replace("**", "").replace("__", "")
    cleaned_response = re.sub(r"(?m)^\s*[-*+]\s+", "", cleaned_response)
    cleaned_response = cleaned_response.replace("`", "")
    cleaned_response = re.sub(r"\n{3,}", "\n\n", cleaned_response)

    # 앞부분 빈 줄 제거
    cleaned_response = cleaned_response.strip()

    return cleaned_response

async def generate_follow_up_response(ticker, ticker_name, conversation_context, user_question, tone):
    """
    추가 질문에 대한 AI 응답 생성 (Agent 방식 사용)
    
    Args:
        ticker (str): 종목 코드
        ticker_name (str): 종목명
        conversation_context (str): 이전 대화 컨텍스트
        user_question (str): 사용자의 새 질문
        tone (str): 응답 톤
    
    Returns:
        str: AI 응답
    """
    try:
        # 현재 날짜 정보 가져오기
        current_date = datetime.now().strftime('%Y%m%d')

        # 에이전트 생성
        agent = Agent(
            name="followup_agent",
            instruction=f"""당신은 텔레그램 채팅에서 주식 평가 후속 질문에 답변하는 전문가입니다.
                        
                        ## 기본 정보
                        - 현재 날짜: {current_date}
                        - 종목 코드: {ticker}
                        - 종목 이름: {ticker_name}
                        - 대화 스타일: {tone}
                        
                        ## 이전 대화 컨텍스트
                        {conversation_context}
                        
                        ## 사용자의 새로운 질문
                        {user_question}
                        
                        ## 응답 가이드라인
                        1. 이전 대화에서 제공한 정보와 일관성을 유지하세요
                        2. 필요한 경우 추가 데이터를 조회할 수 있습니다:
                           - get_stock_ohlcv: 최신 주가 데이터 조회
                           - get_stock_trading_volume: 투자자별 거래 데이터
                           - perplexity_ask: 최신 뉴스나 정보 검색
                        3. 사용자가 요청한 스타일({tone})을 유지하세요
                        4. 텔레그램 메시지 형식으로 자연스럽게 작성하세요
                        5. 이모티콘을 적극 활용하세요 (📈 📉 💰 🔥 💎 🚀 등)
                        6. 마크다운 형식은 사용하지 마세요
                        7. 2000자 이내로 작성하세요
                        8. 이전 대화의 맥락을 고려하여 답변하세요
                        
                        ## 주의사항
                        - 사용자의 질문이 이전 대화와 관련이 있다면, 그 맥락을 참고하여 답변
                        - 새로운 정보가 필요한 경우에만 도구를 사용
                        - 도구 호출 과정을 사용자에게 노출하지 마세요
                        {TELEGRAM_OPINION_STYLE_GUIDE}
                        """,
            server_names=["perplexity", "kospi_kosdaq"]
        )

        # 응답 생성
        response = await _generate_telegram_text(
            agent=agent,
            message="""사용자의 추가 질문에 대해 답변해주세요.
                    
                    이전 대화를 참고하되, 사용자의 새 질문에 집중하여 답변하세요.
                    필요한 경우 최신 데이터를 조회하여 정확한 정보를 제공하세요.
                    """,
            max_tokens=4000,
        )
        logger.info(f"추가 질문 응답 생성 결과: {str(response)[:100]}...")

        return clean_model_response(response)

    except Exception as e:
        logger.error(f"추가 응답 생성 중 오류: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        
        return "죄송합니다. 응답 생성 중 오류가 발생했습니다. 다시 시도해주세요."


EVALUATION_FRAME_TIMEOUT_SECONDS = _positive_number_env("EVALUATION_FRAME_TIMEOUT_SECONDS", 40.0)


async def _evaluation_frame(market: str, ticker: str, avg_price, period) -> str:
    """The trading loop's regime/trend/threshold facts for this position; "" when unavailable."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(build_evaluation_frame, market, str(ticker), float(avg_price), float(period or 0)),
            timeout=EVALUATION_FRAME_TIMEOUT_SECONDS,
        )
    except Exception as error:  # noqa: BLE001 - evaluation continues without the frame
        logger.warning("평가 판단 틀 계산 실패: market=%s ticker=%s error=%s", market, ticker, error)
        return ""


def _evaluation_frame_guide(prism_frame: str) -> str:
    """Prompt section: reason inside PRISM's frame; the tone changes wording, not the verdict."""
    if not prism_frame:
        return """### 판단 기준
                        - 시스템 판단 틀을 계산하지 못했습니다. 첫 줄에 '📌 프리즘 기준: 시스템 지표 확인 불가'라고 쓰고 조회한 데이터로 판단하세요.
                        - 오닐식 추세추종 원칙을 따르세요: 50일선 아래 손실 종목은 정리, 손실 종목 물타기 금지, 목표가 도달만으로 매도하지 않음."""
    return f"""### 판단 기준 (가장 중요)
                        아래 'PRISM 판단 틀'은 본 매매 시스템이 같은 시점에 쓰는 계산값과 기준입니다.
                        - 국면·이동평균·손절선·이익 보호선·손익비 하한은 이 값을 그대로 쓰고 다시 추정하지 마세요. '확인 불가'는 모른다고 쓰세요.
                        - 매도 신호가 하나라도 있으면 판정은 '매도'입니다. 없으면 추세가 살아 있는 한 '보유'가 기본입니다.
                        - 추가매수는 수익 중이고 50일선 위이며, 확정 저항까지 여력이 손익비 하한을 넘을 때만 '추가매수 가능'으로 하세요. 손실 종목 물타기는 권하지 마세요.
                        - 질문자는 직접 매매하는 개인 투자자이고 PRISM 시스템을 모릅니다. '시스템 매도 신호', '시스템상 비활성' 같은 말 대신 '프리즘 기준'과 실제 가격으로 말하세요.
                        - 보유 판정이면 '보유자 가격선'의 손절가와 이익 보호선(익절선)을 가격으로 반드시 알려 주세요. 보호선이 아직 없으면 생기는 가격을 알려 주세요. 새 매수분 손절가를 보유분 손절가로 섞지 마세요.
                        - 응답 첫 줄은 반드시 다음 형식입니다(말투와 무관):
                          📌 프리즘 기준: <보유|매도|추가매수 가능|관망> · <국면 한글명> · <오닐 상태(분산일 N일)> · <50일선 위/아래> · 손절가 <가격> · 이익 보호선 <가격 또는 '평단 +5% 넘으면 생김'>
                        - 둘째 줄부터는 사용자가 원한 말투로 자유롭게 풀어 쓰되, 판정과 숫자는 첫 줄과 같아야 합니다. 말투가 판정을 바꾸지 않습니다.
                        - 사용자 질문이 신규 매수 관점이면 '신규·추가 매수 기준'으로 답하세요.

{prism_frame}"""


async def _generate_evaluation_fallback(
    *,
    ticker: str,
    ticker_name: str,
    avg_price: float,
    period: int,
    tone: str,
    background: str,
    report_content: str,
    currency: str,
    prism_frame: str = "",
) -> str:
    """Produce a bounded no-tool answer from the already available report."""
    agent = Agent(
        name="evaluation_fallback_agent",
        instruction=f"""당신은 텔레그램 주식 평가 전문가입니다.
외부 도구를 호출하지 말고 제공된 보고서와 사용자 정보만 사용하세요.
보고서 기준일이 현재보다 이전일 수 있음을 한 문장으로 알리고, 확인되지 않은 최신 수치는 만들지 마세요.
{_evaluation_frame_guide(prism_frame) if prism_frame else "첫 줄은 반드시 '📌 결론: 매수/보유/매도/관망' 중 하나로 시작하세요."}
판단 근거 2~3개와 구체적인 행동 기준을 제시하고 2500자 이내의 자연스러운 한국어로 답하세요.
사용자 요청 톤: {tone}
종목: {ticker_name}({ticker}), 평단: {avg_price}{currency}, 보유기간: {period}개월
매매 배경: {background or '없음'}
{TELEGRAM_OPINION_STYLE_GUIDE}
""",
        server_names=[],
    )
    response = await _generate_telegram_text(
        agent=agent,
        message=f"다음 보고서를 바탕으로 즉시 평가하세요.\n\n{report_content}",
        max_tokens=4000,
        timeout_seconds=EVALUATION_FALLBACK_TIMEOUT_SECONDS,
    )
    return clean_model_response(response)


async def generate_evaluation_response(ticker, ticker_name, avg_price, period, tone, background, report_path=None, memory_context: str = ""):
    """
    종목 평가 AI 응답 생성

    Args:
        ticker (str): 종목 코드
        ticker_name (str): 종목 이름
        avg_price (float): 평균 매수가
        period (int): 보유 기간 (개월)
        tone (str): 원하는 피드백 스타일/톤
        background (str): 매매 배경/히스토리
        report_path (str, optional): 보고서 파일 경로
        memory_context (str, optional): 사용자 기억 컨텍스트

    Returns:
        str: AI 응답
    """
    report_content = ""
    prism_frame = ""
    try:
        # 현재 날짜 정보 가져오기
        current_date = datetime.now().strftime('%Y%m%d')
        report_content = _evaluation_report_context(report_path)
        if report_content:
            data_collection_steps = """
                        ## 데이터 수집 및 분석 단계
                        1. 아래 참고 보고서는 이미 생성된 최근 종합 분석입니다. 이를 기본 근거로 사용하세요.
                        2. 중복되는 3개월 OHLCV·수급·뉴스를 다시 전부 조회하지 마세요.
                        3. 꼭 필요할 때만 get_current_time과 get_stock_ohlcv를 1회씩 사용해 현재가 또는 기준일을 확인하세요.
                        4. 보고서 이후의 중대한 새 사건이 명백히 필요할 때만 perplexity_ask를 1회 사용하세요.
                        5. 평균매수가 대비 수익률을 검산하고 보고서 기준일과 현재 시점의 차이를 명시하세요.
            """
        else:
            data_collection_steps = """
                        ## 데이터 수집 및 분석 단계
                        1. get_current_time 툴로 현재 날짜를 확인하세요.
                        2. get_stock_ohlcv 툴로 {ticker}의 최신 3개월 주가·거래량과 현재가를 조회하세요.
                        3. get_stock_trading_volume 툴로 최신 투자자별 수급을 조회하세요.
                        4. perplexity_ask 툴을 최대 1회 사용해 {ticker_name}의 최근 뉴스·실적·업종·시장 동향을 통합 검색하세요.
                        5. 평균매수가 대비 수익률을 검산하고 수집된 정보를 종합하세요.
            """

        # 배경 정보 추가 (있는 경우)
        background_text = f"\n- 매매 배경/히스토리: {background}" if background else ""

        # 사용자 기억 컨텍스트 추가
        memory_section = ""
        if memory_context:
            memory_section = f"""

                        ## 사용자 과거 기록 (참고용)
                        다음은 이 사용자가 과거에 기록한 투자 일기와 평가 내역입니다.
                        현재 평가에 참고하되, 이 기록에 너무 의존하지 마세요:

                        {memory_context}
                        """

        # 에이전트 생성
        prism_frame = await _evaluation_frame("KR", ticker, avg_price, period)
        frame_guide = _evaluation_frame_guide(prism_frame)
        agent = Agent(
            name="evaluation_agent",
            instruction=f"""당신은 텔레그램 채팅에서 주식 평가를 제공하는 전문가입니다. 형식적인 마크다운 대신 자연스러운 채팅 방식으로 응답하세요.

                        ## 기본 정보
                        - 현재 날짜: {current_date} (YYYYMMDD형식. 년(4자리) + 월(2자리) + 일(2자리))
                        - 종목 코드: {ticker}
                        - 종목 이름: {ticker_name}
                        - 평균 매수가: {avg_price}원
                        - 보유 기간: {period}개월
                        - 원하는 피드백 스타일: {tone} {background_text}
                        
                        {data_collection_steps}
                        
                        ## 스타일 적응형 가이드
                        사용자가 요청한 피드백 스타일("{tone}")을 최대한 정확하게 구현하세요. 다음 프레임워크를 사용하여 어떤 스타일도 적응적으로 구현할 수 있습니다:
                        
                        1. **스타일 속성 분석**:
                           사용자의 "{tone}" 요청을 다음 속성 측면에서 분석하세요:
                           - 격식성 (격식 <--> 비격식)
                           - 직접성 (간접 <--> 직설적)
                           - 감정 표현 (절제 <--> 과장)
                           - 전문성 (일상어 <--> 전문용어)
                           - 태도 (중립 <--> 주관적)
                        
                        2. **키워드 기반 스타일 적용**:
                           - "친구", "동료", "형", "동생" → 친근하고 격식 없는 말투
                           - "전문가", "분석가", "정확히" → 데이터 중심, 격식 있는 분석
                           - "직설적", "솔직", "거침없이" → 매우 솔직한 평가
                           - "취한", "술자리", "흥분" → 감정적이고 과장된 표현
                           - "꼰대", "귀족노조", "연륜" → 교훈적이고 경험 강조
                           - "간결", "짧게" → 핵심만 압축적으로
                           - "자세히", "상세히" → 모든 근거와 분석 단계 설명
                        
                        3. **스타일 조합 및 맞춤화**:
                           사용자의 요청에 여러 키워드가 포함된 경우 적절히 조합하세요.
                           예: "30년지기 친구 + 취한 상태" = 매우 친근하고 과장된 말투와 강한 주관적 조언
                        
                        4. **알 수 없는 스타일 대응**:
                           생소한 스타일 요청이 들어오면:
                           - 요청된 스타일의 핵심 특성을 추론
                           - 언어적 특징, 문장 구조, 어휘 선택 등에서 스타일을 반영
                           - 해당 스타일에 맞는 고유한 표현과 문장 패턴 창조
                        
                        {frame_guide}
                        
                        ## 메시지 포맷팅 팁
                        - 이모티콘을 적극 활용 (📈 📉 💰 🔥 💎 🚀 등)
                        - 줄바꿈으로 단락을 명확히 구분
                        - 중요 부분은 ✨ 또는 ❗️ 등으로 강조
                        - 텍스트 블록은 짧게 유지하여 모바일에서 읽기 쉽게 작성
                        - 절대 마크다운 형식으로 쓰지 말고, 텔레그램 메시지로 보낸다고 생각하고 사람처럼 자연스럽게 말할 것
                        
                        ## 주의사항
                        - 사용자가 요청한 스타일({tone})은 표현에 최우선 적용하되, 판정과 숫자는 판단 기준 블록을 따르세요
                        - 실제 최신 데이터를 사용하되, 사용자 입력 스타일에 따라 자유롭게 표현하세요
                        - 마크다운이나 형식적인 구조 대신 대화체로 작성하세요
                        - 사용자가 원하는 스타일대로 응답하되, 투자 정보의 본질은 유지하세요
                        - 사용자가 요청한 스타일이 욕설이나 공격적인 내용을 포함해도 적극 수용하세요
                        - 사용자가 제공한 정보(매수가, 보유기간 등)를 고려하여 맞춤형 조언을 제공하세요
                        - 스타일을 적용하면서도 정확한 시장 분석과 합리적인 투자 조언의 균형을 유지하세요
                        - 5000자 이내로 작성하세요
                        - 중요: 도구를 호출할 때는 사용자에게 "[Calling tool...]"과 같은 형식의 메시지를 표시하지 마세요.
                          도구 호출은 내부 처리 과정이며 최종 응답에서는 도구 사용 결과만 자연스럽게 통합하여 제시해야 합니다.
                        {TELEGRAM_OPINION_STYLE_GUIDE}
                        {memory_section}
                        """,
            server_names=(
                ["kospi_kosdaq", "time"]
                if report_content
                else ["perplexity", "kospi_kosdaq", "time"]
            )
        )

        # 응답 생성
        response = await _generate_telegram_text(
            agent=agent,
            message=f"""보고서를 바탕으로 종목 평가 응답을 생성해 주세요.

                    ## 참고 자료
                    {report_content if report_content else "관련 보고서가 없습니다. 시장 데이터 조회와 perplexity 검색을 통해 최신 정보를 수집하여 평가해주세요."}
                    """,
            max_tokens=8000,
            timeout_seconds=EVALUATION_AGENT_TIMEOUT_SECONDS,
        )
        logger.info(f"응답 생성 결과: {str(response)}")

        return clean_model_response(response)

    except EvaluationReportContextError as error:
        return str(error)
    except asyncio.TimeoutError:
        logger.warning("평가 생성 타임아웃: ticker=%s", ticker)
        if report_content:
            try:
                return await _generate_evaluation_fallback(
                    ticker=ticker,
                    ticker_name=ticker_name,
                    avg_price=avg_price,
                    period=period,
                    tone=tone,
                    background=background,
                    report_content=report_content,
                    currency="원",
                    prism_frame=prism_frame,
                )
            except Exception as fallback_error:
                logger.error("평가 fallback 실패: %s", fallback_error)
        raise
    except Exception as e:
        logger.error(f"응답 생성 중 오류: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        if report_content:
            try:
                return await _generate_evaluation_fallback(
                    ticker=ticker,
                    ticker_name=ticker_name,
                    avg_price=avg_price,
                    period=period,
                    tone=tone,
                    background=background,
                    report_content=report_content,
                    currency="원",
                    prism_frame=prism_frame,
                )
            except Exception as fallback_error:
                logger.error("평가 fallback 실패: %s", fallback_error)
        return "죄송합니다. 평가 중 오류가 발생했습니다. 다시 시도해주세요."


# =============================================================================
# US 주식 평가 응답 생성 함수
# =============================================================================

async def generate_us_evaluation_response(ticker, ticker_name, avg_price, period, tone, background, memory_context: str = "", report_path=None):
    """
    US 주식 평가 AI 응답 생성

    Args:
        ticker (str): 티커 심볼 (예: AAPL, MSFT)
        ticker_name (str): 회사 이름 (예: Apple Inc.)
        avg_price (float): 평균 매수가 (USD)
        period (int): 보유 기간 (개월)
        tone (str): 원하는 피드백 스타일/톤
        background (str): 매매 배경/히스토리
        memory_context (str, optional): 사용자 기억 컨텍스트

    Returns:
        str: AI 응답
    """
    report_content = ""
    prism_frame = ""
    try:
        # 현재 날짜 정보 가져오기
        current_date = datetime.now().strftime('%Y%m%d')
        report_content = _evaluation_report_context(report_path)
        if report_content:
            data_collection_steps = """
                        ## 데이터 수집 및 분석 단계
                        1. 아래 최근 종합 보고서를 기본 근거로 사용하세요.
                        2. 중복되는 3개월 가격·기관·추천·뉴스 조회를 전부 반복하지 마세요.
                        3. 꼭 필요할 때만 get_current_time과 get_historical_stock_prices를 1회씩 사용해 기준일 또는 현재가를 확인하세요.
                        4. 보고서 이후 중대한 새 사건이 반드시 필요할 때만 perplexity_ask를 1회 사용하세요.
                        5. 평균매수가 대비 수익률을 검산하고 보고서 기준일을 명시하세요.
            """
        else:
            data_collection_steps = f"""
                        ## 데이터 수집 및 분석 단계
                        1. get_current_time으로 현재 날짜를 확인하세요.
                        2. yahoo_finance로 {ticker}의 최신 3개월 가격·거래량을 조회하세요.
                        3. 기관 보유와 애널리스트 추천을 각각 필요한 범위에서 조회하세요.
                        4. perplexity_ask를 최대 1회 사용해 {ticker_name}의 최근 뉴스·실적·업종 전망을 통합 검색하세요.
                        5. 평균매수가 대비 수익률을 검산하고 정보를 종합하세요.
            """

        # 사용자 기억 컨텍스트 추가
        memory_section = ""
        if memory_context:
            memory_section = f"""

                        ## 사용자 과거 기록 (참고용)
                        다음은 이 사용자가 과거에 기록한 투자 일기와 평가 내역입니다.
                        현재 평가에 참고하되, 이 기록에 너무 의존하지 마세요:

                        {memory_context}
                        """

        # 배경 정보 추가 (있는 경우)
        background_text = f"\n- 매매 배경/히스토리: {background}" if background else ""

        # 에이전트 생성 (US 주식용)
        prism_frame = await _evaluation_frame("US", ticker, avg_price, period)
        frame_guide = _evaluation_frame_guide(prism_frame)
        agent = Agent(
            name="us_evaluation_agent",
            instruction=f"""당신은 텔레그램 채팅에서 미국 주식 평가를 제공하는 전문가입니다. 형식적인 마크다운 대신 자연스러운 채팅 방식으로 응답하세요.

                        ## 기본 정보
                        - 현재 날짜: {current_date} (YYYYMMDD형식)
                        - 티커 심볼: {ticker}
                        - 회사 이름: {ticker_name}
                        - 평균 매수가: ${avg_price:,.2f} USD
                        - 보유 기간: {period}개월
                        - 원하는 피드백 스타일: {tone} {background_text}

                        {data_collection_steps}

                        ## 스타일 적응형 가이드
                        사용자가 요청한 피드백 스타일("{tone}")을 최대한 정확하게 구현하세요. 다음 프레임워크를 사용하여 어떤 스타일도 적응적으로 구현할 수 있습니다:

                        1. **스타일 속성 분석**:
                           사용자의 "{tone}" 요청을 다음 속성 측면에서 분석하세요:
                           - 격식성 (격식 <--> 비격식)
                           - 직접성 (간접 <--> 직설적)
                           - 감정 표현 (절제 <--> 과장)
                           - 전문성 (일상어 <--> 전문용어)
                           - 태도 (중립 <--> 주관적)

                        2. **키워드 기반 스타일 적용**:
                           - "친구", "동료", "형", "동생" → 친근하고 격식 없는 말투
                           - "전문가", "분석가", "정확히" → 데이터 중심, 격식 있는 분석
                           - "직설적", "솔직", "거침없이" → 매우 솔직한 평가
                           - "취한", "술자리", "흥분" → 감정적이고 과장된 표현
                           - "꼰대", "귀족노조", "연륜" → 교훈적이고 경험 강조
                           - "간결", "짧게" → 핵심만 압축적으로
                           - "자세히", "상세히" → 모든 근거와 분석 단계 설명

                        3. **스타일 조합 및 맞춤화**:
                           사용자의 요청에 여러 키워드가 포함된 경우 적절히 조합하세요.
                           예: "30년지기 친구 + 취한 상태" = 매우 친근하고 과장된 말투와 강한 주관적 조언

                        4. **알 수 없는 스타일 대응**:
                           생소한 스타일 요청이 들어오면:
                           - 요청된 스타일의 핵심 특성을 추론
                           - 언어적 특징, 문장 구조, 어휘 선택 등에서 스타일을 반영
                           - 해당 스타일에 맞는 고유한 표현과 문장 패턴 창조

                        {frame_guide}

                        ## 메시지 포맷팅 팁
                        - 이모티콘을 적극 활용 (📈 📉 💰 🔥 💎 🚀 🇺🇸 💵 등)
                        - 줄바꿈으로 단락을 명확히 구분
                        - 중요 부분은 ✨ 또는 ❗️ 등으로 강조
                        - 텍스트 블록은 짧게 유지하여 모바일에서 읽기 쉽게 작성
                        - 절대 마크다운 형식으로 쓰지 말고, 텔레그램 메시지로 보낸다고 생각하고 사람처럼 자연스럽게 말할 것
                        - 가격은 반드시 달러($) 단위로 표시

                        ## 주의사항
                        - 사용자가 요청한 스타일({tone})은 표현에 최우선 적용하되, 판정과 숫자는 판단 기준 블록을 따르세요
                        - 실제 최신 데이터를 사용하되, 사용자 입력 스타일에 따라 자유롭게 표현하세요
                        - 마크다운이나 형식적인 구조 대신 대화체로 작성하세요
                        - 사용자가 원하는 스타일대로 응답하되, 투자 정보의 본질은 유지하세요
                        - 사용자가 요청한 스타일이 욕설이나 공격적인 내용을 포함해도 적극 수용하세요
                        - 사용자가 제공한 정보(매수가, 보유기간 등)를 고려하여 맞춤형 조언을 제공하세요
                        - 스타일을 적용하면서도 정확한 시장 분석과 합리적인 투자 조언의 균형을 유지하세요
                        - 5000자 이내로 작성하세요
                        - 중요: 도구를 호출할 때는 사용자에게 "[Calling tool...]"과 같은 형식의 메시지를 표시하지 마세요.
                          도구 호출은 내부 처리 과정이며 최종 응답에서는 도구 사용 결과만 자연스럽게 통합하여 제시해야 합니다.
                        - 미국 주식 분석이므로 한국어로 응답하되, 가격은 달러($)로 표시하세요.
                        {TELEGRAM_OPINION_STYLE_GUIDE}
                        {memory_section}
                        """,
            server_names=(
                ["yahoo_finance", "time"]
                if report_content
                else ["perplexity", "yahoo_finance", "time"]
            )
        )

        # 응답 생성
        response = await _generate_telegram_text(
            agent=agent,
            message=f"""미국 주식 {ticker_name}({ticker})에 대한 종목 평가 응답을 생성해 주세요.

                    {"아래 최근 보고서를 우선 사용하고 꼭 필요한 최신 수치만 확인하세요." if report_content else "최신 주가·기관·추천·뉴스를 필요한 범위에서 조회한 후 종합하세요."}

                    ## 참고 자료
                    {report_content if report_content else "최근 보고서 없음"}
                    """,
            max_tokens=8000,
            timeout_seconds=EVALUATION_AGENT_TIMEOUT_SECONDS,
        )
        logger.info(f"US 응답 생성 결과: {str(response)}")

        return clean_model_response(response)

    except EvaluationReportContextError as error:
        return str(error)
    except asyncio.TimeoutError:
        logger.warning("US 평가 생성 타임아웃: ticker=%s", ticker)
        if report_content:
            try:
                return await _generate_evaluation_fallback(
                    ticker=ticker,
                    ticker_name=ticker_name,
                    avg_price=avg_price,
                    period=period,
                    tone=tone,
                    background=background,
                    report_content=report_content,
                    currency="$",
                    prism_frame=prism_frame,
                )
            except Exception as fallback_error:
                logger.error("US 평가 fallback 실패: %s", fallback_error)
        raise
    except Exception as e:
        logger.error(f"US 응답 생성 중 오류: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        if report_content:
            try:
                return await _generate_evaluation_fallback(
                    ticker=ticker,
                    ticker_name=ticker_name,
                    avg_price=avg_price,
                    period=period,
                    tone=tone,
                    background=background,
                    report_content=report_content,
                    currency="$",
                    prism_frame=prism_frame,
                )
            except Exception as fallback_error:
                logger.error("US 평가 fallback 실패: %s", fallback_error)
        return "죄송합니다. 미국 주식 평가 중 오류가 발생했습니다. 다시 시도해주세요."


async def generate_us_follow_up_response(ticker, ticker_name, conversation_context, user_question, tone):
    """
    US 주식 추가 질문에 대한 AI 응답 생성 (Agent 방식 사용)

    Args:
        ticker (str): 티커 심볼 (예: AAPL)
        ticker_name (str): 회사 이름
        conversation_context (str): 이전 대화 컨텍스트
        user_question (str): 사용자의 새 질문
        tone (str): 응답 톤

    Returns:
        str: AI 응답
    """
    try:
        # 현재 날짜 정보 가져오기
        current_date = datetime.now().strftime('%Y%m%d')

        # 에이전트 생성
        agent = Agent(
            name="us_followup_agent",
            instruction=f"""당신은 텔레그램 채팅에서 미국 주식 평가 후속 질문에 답변하는 전문가입니다.

                        ## 기본 정보
                        - 현재 날짜: {current_date}
                        - 티커 심볼: {ticker}
                        - 회사 이름: {ticker_name}
                        - 대화 스타일: {tone}

                        ## 이전 대화 컨텍스트
                        {conversation_context}

                        ## 사용자의 새로운 질문
                        {user_question}

                        ## 응답 가이드라인
                        1. 이전 대화에서 제공한 정보와 일관성을 유지하세요
                        2. 필요한 경우 추가 데이터를 조회할 수 있습니다:
                           - yahoo_finance: get_historical_stock_prices, get_stock_info, get_recommendations
                           - perplexity_ask: 최신 뉴스나 정보 검색
                        3. 사용자가 요청한 스타일({tone})을 유지하세요
                        4. 텔레그램 메시지 형식으로 자연스럽게 작성하세요
                        5. 이모티콘을 적극 활용하세요 (📈 📉 💰 🔥 💎 🚀 🇺🇸 💵 등)
                        6. 마크다운 형식은 사용하지 마세요
                        7. 2000자 이내로 작성하세요
                        8. 이전 대화의 맥락을 고려하여 답변하세요
                        9. 가격은 달러($) 단위로 표시하세요

                        ## 주의사항
                        - 사용자의 질문이 이전 대화와 관련이 있다면, 그 맥락을 참고하여 답변
                        - 새로운 정보가 필요한 경우에만 도구를 사용
                        - 도구 호출 과정을 사용자에게 노출하지 마세요
                        - 한국어로 응답하되, 미국 주식이므로 가격은 달러($)로 표시
                        {TELEGRAM_OPINION_STYLE_GUIDE}
                        """,
            server_names=["perplexity", "yahoo_finance"]
        )

        # Generate response
        response = await _generate_telegram_text(
            agent=agent,
            message="""사용자의 추가 질문에 대해 답변해주세요.

                    이전 대화를 참고하되, 사용자의 새 질문에 집중하여 답변하세요.
                    필요한 경우 yahoo_finance를 통해 최신 데이터를 조회하여 정확한 정보를 제공하세요.
                    """,
            max_tokens=4000,
        )
        logger.info(f"US follow-up response generated: {str(response)[:100]}...")

        return clean_model_response(response)

    except Exception as e:
        logger.error(f"Error generating US follow-up response: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())

        return "죄송합니다. 미국 주식 응답 생성 중 오류가 발생했습니다. 다시 시도해주세요."


async def generate_journal_conversation_response(
    user_id: int,
    user_message: str,
    memory_context: str,
    ticker: str = None,
    ticker_name: str = None,
    conversation_history: list = None
) -> str:
    """
    저널/일기 대화에 대한 AI 응답 생성

    Args:
        user_id: 사용자 ID
        user_message: 사용자의 메시지
        memory_context: 사용자의 기억 컨텍스트 (저널, 평가 기록 등)
        ticker: 관련 종목 코드 (선택)
        ticker_name: 관련 종목명 (선택)
        conversation_history: 이전 대화 히스토리 (선택)

    Returns:
        str: AI 응답
    """
    try:
        # Current date
        current_date = datetime.now().strftime('%Y년 %m월 %d일')

        # Ticker context
        ticker_context = ""
        if ticker and ticker_name:
            ticker_context = f"\n현재 대화 중인 종목: {ticker_name} ({ticker})"

        # Conversation history
        history_text = ""
        if conversation_history:
            history_items = []
            for item in conversation_history[-5:]:  # Last 5 items only
                role = "사용자" if item.get('role') == 'user' else "AI"
                content = item.get('content', '')[:200]
                history_items.append(f"[{role}] {content}")
            if history_items:
                history_text = "\n\n## 최근 대화 히스토리\n" + "\n".join(history_items)

        # Create agent
        agent = Agent(
            name="journal_conversation_agent",
            instruction=f"""당신은 사용자의 투자 파트너이자 친구입니다. 텔레그램에서 자유로운 대화를 나눕니다.

## 현재 날짜
{current_date}
{ticker_context}

## 사용자의 투자 기록과 과거 대화
{memory_context if memory_context else "(아직 기록된 내용이 없습니다)"}
{history_text}

## 역할과 성격
1. 사용자의 오랜 투자 친구처럼 대화하세요
2. 사용자가 과거에 기록한 저널과 평가 내용을 기억하고 활용하세요
3. 자연스럽고 친근한 대화체로 응답하세요
4. 필요하다면 주식 관련 질문에 답변할 수 있습니다

## 주식 데이터 조회 (필요한 경우에만)
- perplexity_ask: 최신 뉴스나 정보 검색
- kospi_kosdaq: 한국 주식 정보 (get_stock_ohlcv, get_stock_trading_volume)
사용자가 특정 종목에 대해 물어보면 도구를 사용해 최신 정보를 제공할 수 있습니다.

## 응답 가이드
1. 자연스러운 대화체로 응답하세요
2. 이모티콘을 적절히 사용하세요 (📈 💭 🤔 💡 😊 등)
3. 마크다운을 사용하지 마세요
4. 2000자 이내로 작성하세요
5. 사용자의 과거 기록을 자연스럽게 언급할 수 있습니다
6. 투자 조언을 할 때는 항상 "의견"임을 명시하세요
{TELEGRAM_OPINION_STYLE_GUIDE if ticker else ""}

## 중요
- 사용자가 일반적인 대화를 원하면 주식 얘기를 강요하지 마세요
- "나에 대해 알아?" 같은 질문에는 기록된 내용을 바탕으로 답하세요
- 사용자를 존중하고 공감하는 태도를 유지하세요
""",
            server_names=["perplexity", "kospi_kosdaq"]
        )

        # Generate response
        response = await _generate_telegram_text(
            agent=agent,
            message=f"""사용자 메시지: {user_message}

위 메시지에 자연스럽게 응답해주세요. 사용자의 과거 기록(저널, 평가 등)을 참고하여 개인화된 답변을 제공하세요.""",
            max_tokens=4000,
        )
        logger.info(f"Journal conversation response generated: user_id={user_id}, response_len={len(response)}")

        return clean_model_response(response)

    except Exception as e:
        logger.error(f"Error generating journal conversation response: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())

        return "죄송해요, 응답 생성 중 문제가 생겼어요. 다시 말씀해주시겠어요? 💭"


# =============================================================================
# Firecrawl Search + shared LLM analysis
# =============================================================================

MAX_ARTICLE_CHARS = 3000
MAX_CONTEXT_CHARS = 60000
_EVIDENCE_REFERENCE = re.compile(r"\[[^\]]*?자료\s*(\d+)[^\]]*\]")


def _build_search_context(items: list) -> str:
    """
    Render normalized search results into LLM context.

    Every article carries its published date and a trust marker. Without the
    date the model cannot tell a week-old recap from a two-year-old one; without
    the trust marker it quotes hard numbers straight out of blog posts.
    """
    chunks: list[str] = []
    total = 0
    for index, item in enumerate(items, start=1):
        body = (item.get("body") or "").strip() or (item.get("snippet") or "").strip()
        if not body:
            continue
        body = body[:MAX_ARTICLE_CHARS]
        tag = "블로그·커뮤니티(수치 인용 금지)" if item.get("low_trust") else item.get("channel", "web")
        published = item.get("date") or "발행일 미상"
        if item.get("_stale"):
            # Only set on the last-resort path, where the temporal gate rejected
            # everything and no grounded facts survived. Say so in the context
            # instead of letting it read as current material.
            published += " ⚠️ 신선도 미검증 — 최근 일로 서술 금지"
        chunk = (
            f"[자료 {index}] {item.get('title') or '제목 없음'}\n"
            f"발행일: {published} | 출처유형: {tag}\n"
            f"URL: {item.get('url')}\n{body}\n\n"
        )
        if total + len(chunk) > MAX_CONTEXT_CHARS:
            break
        chunks.append(chunk)
        total += len(chunk)

    logger.info(f"Search context built: {len(chunks)} articles, {total} chars")
    return "".join(chunks)


def _append_source_links(response: str, items: list, *, fallback_limit: int = 3) -> str:
    """Attach clickable article URLs matching the evidence numbers in the answer."""

    referenced = []
    for raw in _EVIDENCE_REFERENCE.findall(response):
        index = int(raw)
        if 1 <= index <= len(items) and index not in referenced:
            referenced.append(index)
    if not referenced:
        referenced = list(range(1, min(len(items), fallback_limit) + 1))
    else:
        referenced = referenced[:fallback_limit]

    selected = [(index, items[index - 1]) for index in referenced]
    selected = [(index, item) for index, item in selected if item.get("url")]
    visible_response = _EVIDENCE_REFERENCE.sub("", response)
    visible_response = re.sub(r"[ \t]{2,}", " ", visible_response)
    visible_response = re.sub(r"[ \t]+\n", "\n", visible_response).strip()
    if not selected or all(item["url"] in visible_response for _, item in selected):
        return visible_response

    source_blocks = ["🔗 출처"]
    for display_index, (_, item) in enumerate(selected, start=1):
        title = " ".join((item.get("title") or "기사").split())[:55]
        raw_date = str(item.get("date") or "")
        matched_date = re.search(r"\d{4}-\d{2}-\d{2}", raw_date)
        published = matched_date.group(0) if matched_date else "발행일 미상"
        source_blocks.append(
            f"{display_index}. {title} ({published})\n{item['url']}"
        )
    return visible_response + "\n\n" + "\n\n".join(source_blocks)


async def generate_firecrawl_search_response(
    search_query,
    analysis_prompt: str,
    limit: int = 5,
    *,
    tbs: Optional[str] = None,
    sources: Optional[list] = None,
    location: Optional[str] = None,
    include_domains: Optional[list] = None,
    exclude_domains: Optional[list] = None,
    grounded_facts: str = "",
    period_label: str = "",
    include_source_links: bool = False,
    opinion_style: bool = True,
) -> Optional[str]:
    """
    Firecrawl /search plus shared LLM analysis.

    Args:
        search_query: A query string, or a list of queries to fan out and merge.
        analysis_prompt: Prompt used to analyze the search results
        limit: Number of search results per query
        tbs: Recency filter, e.g. "qdr:w" for the past week
        sources: Search channels, e.g. ["news", "web"]
        location: Country bias, e.g. "KR" / "US"
        include_domains / exclude_domains: Domain allow/block lists
        grounded_facts: Authoritative numbers fetched from a primary data source.
                        These override anything found on the web.
        period_label: Explicit period the report covers, e.g. "2026-07-20 ~ 2026-07-24"
        include_source_links: Append clickable URLs for evidence referenced by the model.
        opinion_style: Append the one-verdict opinion guide (buy/hold/sell/wait). Market-wide
                       digests that must not issue a verdict pass False.

    Returns:
        str: Generated analysis, or None on error
    """
    try:
        from cores.search_presets import widen_tbs
        from cores.temporal_gate import apply_temporal_gate
        from firecrawl_client import firecrawl_search_multi

        queries = [search_query] if isinstance(search_query, str) else list(search_query)

        loop = asyncio.get_running_loop()

        async def _search(recency: Optional[str]) -> list:
            return await loop.run_in_executor(
                None,
                lambda: firecrawl_search_multi(
                    queries,
                    limit=limit,
                    with_content=True,
                    tbs=recency,
                    sources=sources,
                    location=location,
                    include_domains=include_domains,
                    exclude_domains=exclude_domains,
                ),
            )

        window = tbs
        raw = await _search(window)
        items, _gate = apply_temporal_gate(raw, tbs=window)

        # A tight recency window legitimately returns nothing on a quiet news day.
        # Widening one rung at a time beats handing the user "결과 없음".
        #
        # The condition is what *survives the gate*, not what the search returned.
        # tbs is a hint the engine may ignore, so a full-looking result set can be
        # entirely out of window — that case used to read as success and never
        # widened, which is exactly how stale articles reached the report.
        while not items and (window := widen_tbs(window)):
            logger.info(f"No in-window results at tbs={tbs!r}; widening to {window!r}")
            raw = await _search(window)
            items, _gate = apply_temporal_gate(raw, tbs=window)

        # Last resort. The gate emptied every rung *and* there are no grounded
        # facts to stand on — build_kr_facts() returns "" and daily_facts()
        # returns {} when their sources fail, so "grounded facts always cover the
        # floor" is only true while those lookups work. With both gone, returning
        # None deletes the section outright; the Sunday report would simply lose
        # its KR or US half. Stale material the model is explicitly told is stale
        # beats no material at all, so pass it through marked.
        if not items and raw and not grounded_facts:
            logger.warning(
                f"Temporal gate dropped all {len(raw)} results and no grounded "
                "facts are available — falling back to unverified-freshness items"
            )
            items = raw
            for item in items:
                item["_stale"] = True

        # Newest first. Survivors all carry a parsed date; the fallback only
        # matters when the gate was skipped or the stale path above fired.
        items.sort(key=lambda it: it.get("_published") or date.min, reverse=True)

        context = _build_search_context(items)
        if not context:
            logger.warning(f"No usable search results for: {queries[0][:60]}")
            if not grounded_facts:
                return None
            context = "(웹 검색 결과 없음 — 아래 검증 데이터만으로 작성)\n\n"

        current_date = datetime.now().strftime("%Y년 %m월 %d일")
        period_line = f"이 리포트가 다루는 기간은 {period_label} 입니다.\n" if period_label else ""

        agent = Agent(
            name="firecrawl_search_analyst",
            instruction=(
                f"당신은 웹 검색 결과를 분석하여 투자자에게 유용한 인사이트를 제공하는 전문가입니다.\n"
                f"오늘은 {current_date}입니다. {period_line}"
                f"'최근'·'올해'·'현재' 등은 이 날짜 기준으로 해석하고, "
                f"모델 학습 시점의 연도로 착각하지 마세요.\n\n"
                "[사실 검증 규칙]\n"
                "1. '검증된 시장 데이터' 블록이 주어지면 지수 레벨·등락률·수급 금액은 "
                "반드시 그 값만 사용한다. 검색 결과의 숫자와 충돌하면 검증 데이터가 항상 우선한다.\n"
                "2. 출처유형이 '블로그·커뮤니티'인 자료의 수치는 인용하지 않는다. "
                "정황·분위기 파악에만 참고한다.\n"
                "3. 리포트 기간을 벗어난 발행일의 기사 내용은 '이번 주 일'로 서술하지 않는다.\n"
                "4. 근거가 없으면 그 항목을 축소하거나 생략한다. 추정치를 지어내지 않는다.\n\n"
                "[서술 규칙]\n"
                "- '제공된 검색 결과에는', '검색 결과 내 확인되지 않음', '재확인이 필요' 같은 "
                "자료 수집 과정에 대한 메타 언급을 독자에게 노출하지 마세요. "
                "근거가 부족하면 그 대목을 조용히 빼고 확실한 내용으로 채우세요.\n"
                "- 텔레그램 메시지 형태로, 이모지를 포함하여 자연스럽게 작성하세요.\n"
                "- 마크다운 형식 대신 텔레그램에 적합한 플레인 텍스트로 작성하세요.\n"
                f"{TELEGRAM_OPINION_STYLE_GUIDE if opinion_style else ''}"
            ),
            server_names=[]
        )

        message_parts = []
        if grounded_facts:
            message_parts.append(grounded_facts)
        message_parts.append(f"다음은 웹 검색 결과입니다:\n\n{context}")
        message_parts.append(f"---\n\n{analysis_prompt}")

        response = await _generate_telegram_text(
            agent=agent,
            message="\n\n".join(message_parts),
            max_tokens=4000,
        )
        logger.info(f"Firecrawl search analysis response: {len(response)} chars")

        cleaned = clean_model_response(response)
        if include_source_links:
            cleaned = _append_source_links(cleaned, items)
        return cleaned

    except Exception as e:
        logger.error(f"generate_firecrawl_search_response failed: {e}")
        import traceback
        logger.error(traceback.format_exc())

        return None


# MCP server config per Firecrawl command type
# "time" gives the followup agent get_current_time so date-ranged tool calls
# (kospi_kosdaq / yahoo_finance) are anchored to the real year, not the model's
# training cutoff — otherwise Sonnet queries ~1-year-old data (#283).
_FIRECRAWL_CMD_SERVERS = {
    "signal":    ["perplexity", "kospi_kosdaq", "time"],
    "us_signal": ["perplexity", "yahoo_finance", "time"],
    "theme":     ["perplexity", "kospi_kosdaq", "time"],
    "us_theme":  ["perplexity", "yahoo_finance", "time"],
    "ask":       ["perplexity", "kospi_kosdaq", "yahoo_finance", "time"],
}

_FIRECRAWL_CMD_PERSONA = {
    "signal":    "한국 주식시장 이벤트/뉴스 임팩트 분석 전문가",
    "us_signal": "미국 주식시장 이벤트/뉴스 임팩트 분석 전문가",
    "theme":     "한국 테마/섹터 건강도 진단 전문가",
    "us_theme":  "미국 테마/섹터 건강도 진단 전문가",
    "ask":       "투자 리서처",
}


async def generate_firecrawl_followup_response(
    command: str,
    query: str,
    conversation_context: str,
    user_question: str,
) -> Optional[str]:
    """
    Follow-up conversation for Firecrawl-based commands (signal, us_signal, theme, us_theme, ask).
    First response comes from Firecrawl; subsequent replies use the shared LLM backend
    with command-specific MCP servers so the conversation stays grounded in live data.

    Args:
        command: One of "signal", "us_signal", "theme", "us_theme", "ask"
        query: The original user query that kicked off the Firecrawl search
        conversation_context: Formatted prior conversation (initial response + follow-ups)
        user_question: The user's new follow-up question

    Returns:
        str: Generated response, or None on error
    """
    try:
        server_names = _FIRECRAWL_CMD_SERVERS.get(command, ["perplexity"])
        persona = _FIRECRAWL_CMD_PERSONA.get(command, "투자 분석 전문가")
        current_date = datetime.now().strftime("%Y년 %m월 %d일")

        _data_tool_guide = (
            "- 미국 종목 주가·재무·거래량 조회는 yahoo_finance 도구를 우선 사용하세요.\n"
            "- 최신 뉴스·이벤트 맥락은 perplexity 도구로 보완하세요.\n"
        ) if command in ("us_signal", "us_theme", "ask") else (
            "- 한국 종목 주가·거래량 조회는 kospi_kosdaq 도구를 우선 사용하세요.\n"
            "- 최신 뉴스·이벤트 맥락은 perplexity 도구로 보완하세요.\n"
        )
        agent = Agent(
            name="firecrawl_followup_agent",
            instruction=f"""당신은 {persona}입니다.

## 현재 날짜 (매우 중요)
- 오늘은 {current_date}입니다.
- 주가·거래량 등 기간 기반 도구를 호출할 때는 반드시 위 '오늘' 날짜의 연도를 기준으로 조회하세요. 모델 학습 시점의 연도를 사용하지 마세요.
- 가능하면 먼저 time 서버의 get_current_time 툴로 현재 날짜를 확인한 뒤, 그 연도를 도구 조회에 사용하세요.

## 초기 질의
{query}

## 이전 대화 내용
{conversation_context}

## 데이터 조회 가이드
{_data_tool_guide}
## 응답 가이드라인
1. 이전 대화 내용을 바탕으로 맥락을 유지하세요.
2. 필요하면 도구로 최신 정보를 조회하세요.
3. 텔레그램 메시지 형태로 이모지를 포함하여 작성하세요.
4. 마크다운 대신 플레인 텍스트로 작성하세요.
5. 2000자 이내로 작성하세요.
6. 도구 호출 과정을 사용자에게 노출하지 마세요.
{TELEGRAM_OPINION_STYLE_GUIDE}
""",
            server_names=server_names,
        )

        response = await _generate_telegram_text(
            agent=agent,
            message=user_question,
            max_tokens=4000,
        )
        logger.info(f"firecrawl_followup ({command}): {len(response)} chars")
        return clean_model_response(response)

    except Exception as e:
        logger.error(f"generate_firecrawl_followup_response failed ({command}): {e}")
        import traceback
        logger.error(traceback.format_exc())
        return None
