# AGENTS.md — PRISM-INSIGHT (Codex · Claude Code 공통)

This is the shared guide for coding agents working in this public repository. Codex reads it directly and
Claude Code imports it from `CLAUDE.md`. It holds general development rules only. If your setup loads a
personal guide (`AGENTS.override.md` or `CLAUDE.local.md`, neither tracked), that guide takes precedence.

## Trading design across KR, US and BTC

Keep policy decisions separate from order I/O and settlement. Reuse the same policy in production
and replay. Trace callers and consumers before changing behavior. Check actual model messages,
schemas and final validation together for each position and permission state. Regime guidance
must stay within the permitted actions. Test unaffected paths, mirrored directions and recovery
as well as the changed case. Separate behavior-preserving refactors from strategy experiments.

## Project

PRISM-INSIGHT is an AI stock analysis and automated trading system for Korea (KR) and the US,
plus a separate BTC lane on Bybit demo (`prism-btc/`). Python 3.10+, mcp-agent, OpenAI models
(defaults in `report_model_config.py`; read the call site before changing a model), SQLite, Telegram,
KIS broker API.

```
trigger_batch.py / prism-us/us_trigger_batch.py      surge·momentum screening → candidates JSON
  → stock_analysis_orchestrator.py (KR) / prism-us/us_stock_analysis_orchestrator.py (US)
      data prefetch → 6 analysis agents in order (technical, trading flow, financial, industry,
      news, market) → investment strategist → PDF report → Telegram summary (Korean)
  → stock_tracking_agent.py / prism-us/us_stock_tracking_agent.py   BUY/SELL decision → KIS order
      every account in trading/config/kis_devlp.yaml; Telegram report from the primary account only
```

`python tools/feature_status.py` shows which feature switches are on where it runs. Public documents describe
what a switch means, not its current value or when it was turned on. Agent roles and prompts:
`docs/CLAUDE_AGENTS.md`. Release notes: `docs/RELEASE_NOTES_v*.md`.

## Repository map

- `cores/` analysis engine, report generation, `cores/agents/` agent prompts, `cores/chatgpt_proxy/` OAuth proxy
- `prism_core/` shared trading policy modules · `trading/` KR broker integration
- `prism-us/` US mirror (own `cores/`, `trading/`, `tests/`) · `prism-btc/` BTC lane
- `tracking/` journal, memory, trading state · `messaging/` Redis / GCP Pub/Sub signal publishing
- `tools/` batch runners, sellers and review tools · `tests/` regression tests · `docs/` public documents

## Commands

```bash
pip install -r requirements.txt && python3 -m playwright install chromium   # setup
python stock_analysis_orchestrator.py --mode morning --no-telegram          # KR run, no Telegram
python prism-us/us_stock_analysis_orchestrator.py --mode morning            # US run
python trigger_batch.py morning INFO / python prism-us/us_trigger_batch.py morning INFO   # screening only
python demo.py 005930 / python demo.py AAPL --market us                     # single report
python prism-us/us_pending_order_batch.py --dry-run                         # US queued orders
python weekly_insight_report.py --dry-run
python -m pytest tests/test_<area>.py -q                                    # focused tests
```

- Run tests through `pytest` only: the root `conftest.py` blocks real signal publishing that importing
  trading modules would otherwise trigger. Ad-hoc scripts that import trading agents must set
  `PRISM_DISABLE_SIGNAL_PUBLISH=1`.
- KR and US packages shadow each other's module names: run `prism-us/tests` in a separate pytest
  process (as `.github/workflows/ci.yml` does).
- Prefer `--no-telegram`, `--dry-run`, demo mode and isolated tests. Avoid production-like runs unless the task needs them.

## Configuration

| File | Holds |
|---|---|
| `.env` | Telegram tokens/channels, Redis/GCP, feature switches, `PRISM_OPENAI_AUTH_MODE` (`api_key` or `chatgpt_oauth`) |
| `mcp_agent.secrets.yaml` | API keys |
| `mcp_agent.config.yaml` | MCP servers |
| `trading/config/kis_devlp.yaml` | KIS credentials, `accounts:` list (first = primary) |

Copy the `*.example` files to set up. Never change or commit real credentials, tokens or secrets, and
never print them in logs or messages. Troubleshooting: `docs/CLAUDE_TROUBLESHOOTING.md`.

## Code conventions

- **Async**: no blocking network calls (`requests.get`) inside async paths; use the repo's async clients
  (`async with AsyncTradingContext(mode="demo") as trader: await trader.async_buy_stock(...)`).
- **Sequential agents**: keep LLM report sections sequential; do not swap in `asyncio.gather(...)`
  (rate limits and section order matter). Market analysis is cached — keep that when editing orchestration.
- **KIS numbers**: the API may return `''`; use `_safe_float` / `_safe_int` helpers, not direct casts.
- **Korean text**: every Korean report/message uses formal polite style (합쇼체: "~습니다"), enforced in
  `cores/report_generation.py` and each agent instruction. Code comments and logs are English;
  broadcast languages come from the translation agent.
- Keep changes narrow and in the existing pattern — much behavior lives in prompts and orchestration order.
  Look for something to delete or reuse before adding code or prompt text.
- Treat logs, PDFs, JSON outputs and SQLite databases as user data unless the task targets them.

## Trading and data safety

- Default to demo. Keep portfolio limits (`MAX_SLOTS`, `MAX_SAME_SECTOR` in the KR/US tracking agents) and
  stop-loss logic unless the task changes trading rules. Never turn on live trading without the owner's explicit approval.
- A rule change is traced through screening, report inputs, BUY/SELL prompts, deterministic gates, execution
  and exits before it is implemented. Check the KR/US and Korean/English versions of a prompt together.
- An unknown value stays unknown: never fill missing data with 0, a pass or a failure.
- Keep execution and data bug repair separate from strategy changes.
- US orders outside market hours are reserved orders: buys need `limit_price`; sells use `limit_price`
  or `use_moo=True`.
- News and themes are reference material, never a buy, hold or sell rule.
- BTC work follows `skills/prism-btc-change-review/SKILL.md` and stays on Bybit demo.

## What stays out of this repository

- 가설, 연구 결론, 켠 날짜, 운영 값은 이 저장소에 쓰지 않는다. 내부 기록 위치는 로컬 지침을 따른다.
- PR·이슈·커밋의 제목과 본문에 운영 값, 켠 날짜·승인 문구, 연구 수치, 보유 종목, 서버 이름·경로를 쓰지 않는다.
  코드가 무엇을 하게 됐는지와 확인 방법만 일반적인 말로 적는다.

## Git and pull requests

- Code changes go through a feature branch from `origin/main` and a PR (`feat/`, `fix/`, `refactor/`, `test/`, `docs/`).
  Docs-only `.md` changes may commit to main. Commit prefixes: `feat:`, `fix:`, `docs:`, `refactor:`, `test:`.
- `git stash` is shared by all worktrees: use a WIP commit or `git worktree add --detach <tmp> <base>`
  for base comparisons, never bare stash/pop.
- Before merging, check the exact PR head, dependency order, relevant tests and that **every** status check
  is SUCCESS (`gh pr view N --json statusCheckRollup`, including the license job).
- Deploy a verified commit to a clean target with fast-forward only; no destructive reset, stash or clean,
  and no credential or runtime-data edits.

## Before finishing

- Run the smallest test or command that validates the change; for a pipeline component, run the
  pipeline (e.g. the batch to its candidate count), not only the function.
- Screening/provider changes also need real-module KR consumer and US morning/afternoon batch-to-JSON
  integration tests (network, orders and channel sends disabled). Never rerun live orders as a test.
- Implementation, tests, CI, deployment and the first scheduled run are separate states; report them separately.
- If you could not validate, say so and why. Report changed files and any trading, messaging or credential
  risk in short, plain Korean.
