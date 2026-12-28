# PRISM Trading Observatory

> 데이터 생성부터 ClickStack 적재, 대시보드, AI 검증 루프까지 이어지는 한국어
> 설명은 [PRISM Logging Intelligence Architecture](LOGGING_ARCHITECTURE_ko.md)를
> 참고하세요.
>
> 진입품질은 별도 SHADOW 시스템이 아니라 기존 관측 원장을 먼저 확장합니다. CAPTURE에서
> 구체 규칙 SHADOW와 LIVE까지의 단계 계약은
> [Entry Quality Evolution](ENTRY_QUALITY_EVOLUTION_ko.md)을 참고하세요.
> 반복 가능한 분석 절차, exact join, 결측·체결·표본·holdout 기준은
> [Entry Quality Data Analysis Harness](ENTRY_QUALITY_DATA_ANALYSIS_HARNESS.md)를
> 따릅니다.

## Contract

Trading processes append versioned JSON events to `logs/prism_events.jsonl`.
The append is fail-open and performs no network I/O. A separate shipper converts
events to OTLP/HTTP and advances its checkpoint only after a successful batch.

Required correlation fields:

- `event_id`, `event_type`, `timestamp`
- `trace_id`, `span_id`, optional `parent_event_id`
- optional `decision_id`, `position_id`
- `git_sha`, `policy_version`, `config_hash`
- `market`, `ticker`, `service`, `environment`

Sensitive attribute keys such as account, token, password, secret, cookie, and
authorization are replaced with `[REDACTED]` before the local append.

## Failure boundary

- ClickStack, network, tunnel, or shipper failure never blocks trading.
- Failed batches do not advance the checkpoint.
- One corrupt JSONL record is skipped and cannot block later records.
- ClickStack is not queried from any buy, sell, hard-stop, or fill path.

## Operations watchdog (maintenance chat)

`tools/ops_watchdog.py` (db-server cron, every 5 minutes, added 2026-10-21 after US re-entry
orders failed silently from 10/13 to 10/20) reads the job logs incrementally and sends one grouped
message to the private maintenance chat (`prism_core.ops_alert`):

- `[장애]`: Traceback/CRITICAL, failed sell/amend/cancel orders, a market a loop skipped (trading
  context or holdings failed), failed re-entry orders, a loop with no completed run inside its session
  window, a daily job past its deadline.
- `[주의]`: data a check could not get (price, daily bars, live regime, sell facts) and other ERROR lines.
- The same signature is held for 6 hours, then re-sent with its count; a stopped job that runs again
  sends `[복구]`; a daily summary at 08:30 KST lists runs and re-entry signals → orders. No morning
  summary means the watchdog itself is down.
- Since 2026-11-07 (user decision) the chat gets only `[장애]`/`[복구]` and the disk alert: the daily summary
  and `[주의]`-only messages are off (`OPS_WATCHDOG_SUMMARY_ENABLED`, `OPS_WATCHDOG_NOTICES_ENABLED`, default
  false) and the biweekly review (`tools/two_week_review.py --every 14`, every other Sunday 19:00 KST)
  replaces them; its first section shows when the watchdog last ran.

Jobs and their heartbeat lines are listed in `JOBS` (the loops' own summary lines, pinned in
`tests/test_ops_watchdog.py`). Add a job there when a new scheduled job is added. Jobs under systemd
(the B3 worker `prism-b3-ae-shadow@kr|us`, which also runs the LIVE in-slot adds) are read from journald
(`journalctl -u <unit>` after a cursor kept in the state file); its per-minute `b3-ae-worker-v1` line is
the heartbeat. Without a readable journal such a job is skipped, never alerted. Rollback:
`OPS_WATCHDOG_ENABLED=false` or remove the cron line. State: `runtime/ops_watchdog_state.json`.

## Holdings reconcile (corporate actions)

`tools/holdings_reconcile.py` (db-server cron, KR 09:06 KST and US 09:36 ET on weekdays, added
2026-11-18 after Black Hills became Bright Horizon Energy on 11/16: KIS renamed the position to HZN
the same day, our tables kept BKH, the KIS quote for BKH froze at the 11/13 close and the hard-stop
loop watched that frozen price for two sessions) compares each configured account's broker balance
(inquiry TR only, never an order) with the ledger's holdings and classifies the difference:

- `RENAME` (one ledger ticker gone, one broker ticker new, same share count as the previous run's
  snapshot, broker average price within 5% of our buy price): applied automatically to the live
  tables (`*_stock_holdings`, `*_holding_decisions`, `us_pending_orders`, `loop_a/b_position_state`,
  open `positions`) and the runtime state files (core hold, O'Neil watchlist, US eligibility,
  re-entry v3 state); history tables and the ClickStack ledger keep the old code (`legacy_holding_id`
  links them). Reported to the maintenance chat with the rows changed.
- `RENAME_RATIO` (share count changed, or no snapshot yet, or prices differ: a 0.98-for-1 merger moves
  the price only 2%, so the share count decides), `SPLIT` (same ticker, count or price ratio changed),
  `GONE` (not at the broker: cash merger, delisting, a sale outside the system), `OUTSIDE` (broker
  ticker the ledger does not know: manual buy, spin-off shares), `AMBIGUOUS` (several at once),
  `STALE_QUOTE` (0.00% change and zero volume during the session): reported only, with the exact
  `--apply-rename OLD NEW --ratio R` command where one applies. The ratio scales `buy_price`,
  `current_price`, `target_price`, `stop_loss` and the scenario `highest_price`, and records
  `scenario.corporate_action`. `MISSING` stays missing: a failed balance inquiry classifies nothing.
- Dedupe: one alert per finding per market day (`OUTSIDE` once). State and the broker share-count
  snapshot: `runtime/holdings_reconcile_state.json`. Rollback: `HOLDINGS_RECONCILE_ENABLED=false` or
  remove the cron lines. Tests: `tests/test_holdings_reconcile.py`.

## Screening inputs

Each KR/US trigger batch saves the market frames its triggers scored (`snapshot`, `prev_snapshot`, KR
market cap) to `screening_inputs/<MARKET>_<date>_<mode>.csv.gz` beside the candidate ledger file (`runtime/`),
so that day's screening can be replayed from the same inputs. Each line carries the run's `run_id`, also written to the ledger rows that run recorded; a replay check uses only rows with the file's `run_id` (a re-run or an interrupted run otherwise mixes two runs). Observation only, fail-open, switched with
`CANDIDATE_LEDGER_ENABLED`. Files are not pruned; one batch is well under 1 MB.

## Order book snapshots (not scheduled)

`tools/record_orderbook_snapshot.py --market kr|us` saves the resting quote sizes around the price, as
input for estimating how far a large order would move it. It only reads quotes and writes a file: no
decision, order, channel message or feature flag is involved. Tests: `tests/test_orderbook_snapshot.py`.

- **Targets**: tickers in `stock_holdings` / `us_stock_holdings` (SQLite opened `mode=ro`) plus the day's
  trigger-batch candidates (`trigger_results_<mode>_<date>.json`, US under `prism-us/`), holdings first,
  capped by `--max-tickers` (default 40). Without a candidate file only holdings are recorded.
  KR then adds every stock whose previous-session market cap is at or above the screening floor
  (5000억 KRW, KIS master files — public downloads, no API quota), largest first, capped by
  `--universe-limit` (default 600, `0` = off). The day's list is cached as
  `logs/orderbook/kr_universe_<YYYYMMDD>.json`; if it cannot be built the run records holdings and
  candidates only. `--dry-run` prints the targets, calls no KIS API and writes no file.
- **Source**: one KIS quotation call per ticker through the existing read-only client
  (`cores.market_data.kis_source.KisSource`, saved token, 0.2 s between calls for KR, 0.5 s for US).
  The KR universe part gives way: after a quota error (`EGW00201`) or 480 s it skips the rest of
  that sweep (`skipped` / `stopped` in the `run_summary` line), so it cannot crowd out the trading
  loops on the same app key or overlap the next 10-minute run. KR `FHKST01010200`
  (KRX book, market code `J`); US `HHDFS76200100`, tried on the cached exchange first, then the other two.
  Both returned 10 levels per side when checked on 2026-12-06.
- **Output**: `logs/orderbook/<market>_<YYYYMMDD>.jsonl` (the market's own session date), one `snapshot`
  line per ticker — `fetched_at` (KST), `reason` (`holding`, `candidate`, `holding+candidate`, `universe`),
  `ask_prices` / `ask_sizes` / `bid_prices` / `bid_sizes` (level 1 first), `depth_levels`, totals, `price`,
  the quote's own time, `error` — and one `run_summary` line with target, ok and failed counts (also
  printed). A failed ticker keeps its line with `error` set and the rest continue.
- **Unknown stays null**: blank KIS fields are `null`, never 0. `volume` and `trade_value` are `null`
  because these two calls do not return them. `delayed` is `null` for both markets: whether the US feed
  (`feed_symbol`, e.g. `DNAS…`) lags or covers every venue is not verified; compare `quote_date` /
  `quote_time` with `fetched_at` in a live session before trusting US sizes.
- Outside the regular session (`prism_core.time_windows`, `prism_core.add_plan.is_session`) it exits without output.
- **Size**: about 0.75 KB per line; 40 tickers every 10 minutes is roughly 1.2 MB per market per session.
  The KR universe (458 stocks on 2026-12-18) makes a KR session roughly 14 MB, about 300 MB a month.
  Nothing prunes these files yet.
- **Suggested cron (KST), not registered** — the deployer adds it only after the user decides, on the
  server that already runs the KIS jobs, at minutes that do not coincide with the trading loops (the KIS
  per-second quota is shared per app key):
  `3-59/10 9-15 * * 1-5 … tools/record_orderbook_snapshot.py --market kr` and
  `3-59/10 22-23 * * 1-5` + `3-59/10 0-6 * * 2-6 … --market us` (the tool drops runs outside the session).

## Safe-asset sleeve

**Observation (hypothetical, no orders).** `tools/safe_sleeve_observe.py --market kr|us` (off unless
`SAFE_SLEEVE_MODE=observe`, or `live` for a market with no live account) writes one row per market
and day to `runtime/safe_sleeve.sqlite` and one `sleeve.observe` event (service `prism-sleeve`: date, reason,
target / trade / deferred as shares of account value, leg count). Every figure is hypothetical: no order is
placed and the virtual sleeve is not marked to price. Reasons: `OK`, `CAPPED` (traded-value limit), `IN_BAND`,
`BELOW_THRESHOLD`, `MISSING_LIQUIDITY`, `MISSING_YIELD`, `YIELD_BELOW_MIN`, `NO_ACCOUNT_VALUE`; unknown inputs stay
unknown. Rows written before the cash band (5 % / 20 % / 40 %) followed the older rule: everything above 20 % parked.

**Orders (off by default).** `prism_core/safe_sleeve_live.py` keeps its own ledger, `runtime/safe_sleeve_live.sqlite`,
and emits, with units, shares and reasons but never money or an account name:

| Event | When |
|---|---|
| `sleeve.rebalance` | each daily pass: `reason`, `live`, `dry_run`, `side`, `orders`, `resolved`, `short` (broker shows fewer units than the ledger), cash / parked / target shares |
| `sleeve.order` | an order was sent: `side`, `quantity`, `status` (`SUBMITTED`, `UNKNOWN`, or `REJECTED` when it never left), `reason` (`BAND`, `WIND_DOWN`, `STOCK_BUY`) |
| `sleeve.fill` | its final filled quantity, read back from the broker's execution list |
| `sleeve.adjust` | the broker showed fewer units than the ledger on two sessions in a row (sold by hand): the ledger was cut to match |
| `sleeve.cancel` | the unfilled rest of a buy was cancelled |
| `sleeve.shortage` | a stock buy lacked cash: sleeve orders sent, and whether the broker then showed enough cash (`covered`) |

`UNKNOWN` or `resolved=false` means the broker's answer is missing, never "not filled". Reasons and the on / off
procedure: `docs/SAFE_SLEEVE_LIVE_ko.md`.

## Virtual capacity ledger (simulated, not scheduled)

`tools/virtual_capacity_ledger.py --market kr|us` answers one question: if the same real trade decisions
had been made in a far larger book, how many sessions would each order have needed and at what price.
**Every number it writes is simulated.** They are hypothetical fills computed from daily bars and an
assumed impact model: not broker fills, not realised profit. Do not add them to, average them with or
chain them after real results; real-ledger figures appear next to them only for comparison, in fields
named `real_*`. It reads trade rows and daily bars and writes two files: no decision, order, channel
message or feature flag is involved, and the trading path is unchanged.
Tests: `tests/test_virtual_capacity_ledger.py`.

- **Inputs**: `trading_history` / `us_trading_history` rows sold on or after `--since` (default 60 days
  ago) plus every row in `stock_holdings` / `us_stock_holdings`, SQLite opened `mode=ro`. Buy legs come
  from the row's `scenario.micro_split.legs` (slot fraction, price and time of the first buy and each add);
  a row without that block is one buy of `prism_core.slot_weight.slot_fraction` of a slot at `buy_price`.
  Each row is one trade, so a pyramid row sold on its own is its own line. When several accounts hold the
  same decisions, only the account with the most rows is used; account keys are never written.
  `real_ledger_profit_rate_pct` is the strategy ledger's `profit_rate`, not a broker-confirmed result.
- **Daily bars**: `cores.market_data.get_market_ohlcv_by_date(adjusted=False)` (KR) and
  `prism_core.us_market_data.daily_history` (US), from 45 days before the first buy, completed sessions
  only (`prism_core.runner_hold.completed_bars`). Traded value is close x volume. Roughly 2-3 KIS calls
  per KR ticker and 4-6 per US ticker, one ticker every 0.5 s.
- **Sizing**: virtual book sizes default to KRW 10 billion / 100 billion / 1 trillion and USD 100 million /
  1 billion / 3 billion (`--aum`). One slot is the book / 10; each leg orders `slot x its real slot fraction`.
- **Fills**: a session fills at most `--participation` (default 10%; `--stress-participation` 5% is
  computed alongside) of that session's traded value, shared by all rows of the ticker. An unfilled buy
  carries to later sessions until the session before the real sale, then is dropped. A sale starts on the
  real sell session and may take 20 sessions; what is left on the 20th is sold there regardless of the cap.
- **Price**: `base x (1 +/- Y x sigma20 x sqrt(fill / traded value))`, plus for buys and minus for sells.
  `base` is the real ledger price on the first session and that session's close afterwards; `sigma20` is
  the standard deviation of the 20 daily returns before the session; `Y` is recorded as both 1.0 and 0.5.
  No fee or tax is applied. A book as small as the real one therefore reproduces the real-ledger return.
- **Output** (`--out-dir`, default `logs/virtual_capacity/`; a rerun on the same KST date overwrites):
  `ledger_<market>_<YYYYMMDD>.jsonl`, one line per trade and book size with `simulated: true`, the
  `real_*` dates, prices and legs, `sim_order_value`, `sim_order_to_median_value20` (order / median traded
  value of the 20 sessions before the buy), and `base` / `stress` blocks: `fill_ratio`, `buy_fills` per
  session, `buy_sessions`, and per `Y` the average buy and sell price, `sell_fills`, `sell_sessions`, `pnl_pct`.
  `summary_<market>_<YYYYMMDD>.json` (also printed, every line prefixed `[SIMULATED]`) gives per book size:
  status counts, value-weighted fill ratio, share of sales that took 2+ sessions, and win rate with count /
  average win / average loss / payoff ratio, simulated per `Y` beside the real ledger for the same trades.
- **Status**: `DONE`, `HOLDING` (buy fills only), `SELL_IN_PROGRESS` (bars end before the sale does: return
  unknown), `NO_FILL`, `MISSING_BARS` (no completed bar for a buy or sell session, fewer than 21 bars before
  it, or the provider failed), `MISSING_TRADE` (unreadable row). Unknown stays `null`, never 0.
- **Order book reference**: when `logs/orderbook/<market>_<YYYYMMDD>.jsonl` holds a snapshot of the ticker
  on the first buy session, `sim_order_to_ask10_value` is the order / resting ask value of the recorded
  levels at the last snapshot before the buy (else the day's first); otherwise `null`. It changes no fill.
- **Limits**: daily bars only, so the time of day, intraday liquidity, price limits, halts and queue
  position are not modelled, and the whole day's traded value stands in for what was available after the
  decision. The impact coefficient and the participation cap are assumptions, not measurements. The
  per-trade return covers only the part that filled, so read it with the fill ratio. US bars are
  split-adjusted: a split after the buy makes that trade wrong. Not validated on production data yet.
- **Suggested cron (KST), not registered** — the deployer adds it only after the user decides, after each
  close plus the 30-minute completed-bar buffer and away from the trading loops' minutes:
  `10 16 * * 1-5 … tools/virtual_capacity_ledger.py --market kr` and `40 6 * * 2-6 … --market us`.
  `--dry-run` lists the target trades without fetching bars or writing files.

## Deployment topology

- `db-server`: PRISM pipeline, JSONL spool, shipper, SSH local-forward tunnel.
- `prism-backend`: resource-limited ClickStack container and an independent,
  token-authenticated ClickStack OTel Collector.
- ClickStack UI: backend localhost `18080`, proxied by authenticated Nginx `8443`.
- OTLP/HTTP: backend localhost `14318`, reachable from db-server only through SSH.

The tunnel target is supplied outside Git through
`/etc/prism-observability/tunnel.env` as `PRISM_BACKEND_HOST=...`.
The ingestion token is supplied outside Git through
`/etc/prism-observability/clickstack.env` as `OTLP_AUTH_TOKEN=...` and is also
configured on db-server as `PRISM_OBSERVABILITY_OTLP_TOKEN`.
The shipper sends this exact value in the `Authorization` header, matching the
ClickStack static bearer-token extension contract.
db-server loads the value from `/etc/prism-observability/shipper.env`, which
must remain mode `0600`.
The same environment file holds the dedicated `prism_otel` ClickHouse password;
only its SHA-256 hash is written to the mounted ClickHouse user configuration.
Since 2026-10-18 the XML users carry explicit grants on `default.*` only: `prism_otel`
(collector writer) has SELECT, INSERT, SHOW, CREATE DATABASE/TABLE/VIEW and ALTER TTL,
no DROP/TRUNCATE/SYSTEM; `prism_reader` (dashboard exporter, `tools/clickstack_query.py`)
has SELECT and SHOW only, with its password in `/etc/prism-observability/reader.env` (0600).
Write the XML in place (`cat > file`): it is a single-file bind mount, and ClickHouse
reloads it without a restart.
The mounted XML contains no plaintext password and must be readable by the
ClickHouse process (mode `0644`).

## Trading context ledger

- `deployment.applied`
- `trigger.performance_feedback`
- `market.regime_snapshot` (live on every computed KR/US regime observation)
- `candidate.evaluated`
- `candidate.outcome` (live when 30-day tracking completes)
- `screening.third_slot_shadow_evaluated` (KR weak-regime 2-vs-3 candidates)
- `screening.third_slot_shadow_outcome` (exact 1/3/5/10 trading-day returns)
- `micro_split.shadow_batch_completed` (US analysis/tracking completion, exact batch linkage;
  not translation delivery or confirmed fills)
- `entry.executed`
- `entry.fill_reconciled` (US CAPTURE: 제출과 실제 체결을 구분하는 주문 provenance)
- `exit.executed`
- `exit.partial_executed` (part of an open position sold, the rest kept: `sale_key`, `reason`,
  `allocation_sold` and `slot_allocation` (slot weight at cost, sold and left), `entry_price`,
  `sell_price`, `profit_rate` of the sold part, `shares` decided and `ordered_shares` sent to the
  broker, `broker_success`. The position's later `exit.executed` carries the return of the whole
  position, sold parts included. No broker fill confirmation yet: absent means unconfirmed.
  `reason` is `WEIGHT_CAP_TRIM`, or `LATE_ADD_STOP` when a late add's own stop sold that add alone; the
  late add itself is a `micro_split.add_executed` with `rail=LATE_ADD` and `above_slot` (slot weight bought
  on top of the row's allocation), after `micro_split.late_add_triggered`, and its stop is signalled by
  `micro_split.late_add_stop_signalled` one session before the sale.)
- `exit.fill_reconciled` (post-close broker confirmation of each sell; see "Broker sell-fill confirmation")
- `pyramid.gate_evaluated`, `pyramid.row_opened`, `entry.slot_blocked` (KR) — #288 pyramid
  rows, see "Pyramid rows" under Trace linkage
- `holding.evaluated` (every KR/US hold-or-sell review after the runner guard; shares the
  position's `trace_id`, because the holding-decision tables keep only the latest row)
- `broker.order_request` (every KIS order TR from `trading/kis_auth._url_fetch`: accepted,
  rejected, HTTP error or exception; account numbers dropped, `execution_profile_ref` kept;
  acceptance is not a fill)
- `job.run_completed` (run heartbeat for the analysis batches, hard-stop, trend-exit,
  fill-chaser and US pending orders, so a missing run shows up as a time gap)
- `btc.scenario.decision_input` / `intent_committed` / `exchange_call` /
  `settlement_recorded` (bounded summaries of committed `llm_scenario_audit_events`; raw
  exchange order IDs and response bodies stay in SQLite, only `order_id_hash` ships),
  `btc.scenario.notice` (HALTED, MODEL_ERROR, fills… as queued) and
  `job.run_completed` with `job=btc-scenario` (one per runner invocation; the runner's
  stdout status lines carry no timestamp)

`candidate.evaluated`, `entry.executed`, and `exit.executed` use context schema
version 1. The entry scenario keeps the authoritative deterministic market
snapshot, security trend facts, gate findings, score adjustments, and portfolio
slot state. `decision_id` links the candidate to the entry, `position_id` links
entry to exit, and a stable `trace_id` ties the complete lifecycle together.

The exit snapshot uses the live computed market context when available and
falls back to the latest local regime-history row without network I/O. Long
reports and prompts are not copied into ClickHouse; the event retains the
structured decision facts and source identifiers needed for reconstruction.
Every append remains fail-open and happens only after the simulator database
transaction has committed.

US `candidate.evaluated` events may include versioned `entry_quality_context`
when `ENTRY_QUALITY_CAPTURE_ENABLED` is not explicitly disabled. The capture is
enabled by default; setting the variable to `0`, `false`, `no`, or `off` is the
single kill switch. It uses only the existing scenario and local trigger
feedback tables. Missing daily/weekly base or structured event evidence remains
`MISSING`, and broker acceptance remains `SUBMITTED_ONLY` until an authoritative
fill source confirms it.

Entry-quality analysis must be derived with
`tools/build_entry_quality_evidence_packet.py` from a local sanitized JSONL
export. The tool performs no network or database access, excludes legacy and
backfill candidates from prospective evidence, deduplicates event and decision
identities, enforces exact `decision_id`/`position_id` joins, and emits explicit
coverage, missingness, fill, linkage, leakage, cohort, and insufficiency facts.
Future sessions should use `skills/prism-entry-quality-analysis/SKILL.md` rather
than ad-hoc SQL. The packet never enables SHADOW or LIVE behavior.

KR weak-regime third-slot analysis remains outside the candidate-performance
tables so it cannot influence trigger priors or trading prompts. The screening
event stores the unchanged live ranks 1 and 2 beside the counterfactual rank 3.
`tools/track_third_slot_shadow.py` later appends exact 1/3/5/10 KRX trading-day
close, MFE, and MAE outcomes. `tools/build_third_slot_evidence_packet.py`
deduplicates and compares these cohorts without claiming fills or account PnL.

## Trace linkage

One `trace_id` reads a decision end to end. Read it with `tools/clickstack_query.py`
(`ticker <TICKER>`, `trace <trace_id>`; read-only, through db-server); review steps are in
`skills/prism-trade-review/SKILL.md`. The id is
`sha256("trade-trace|<MARKET>|<decision_id>")[:32]` (`observability.trading_context`).

- **Screening → position**: when `candidate.evaluated` is emitted for a `report:<pdf>`
  decision, `screening.candidate_linked` copies the matching
  `runtime/candidate_ledger.sqlite` rows (market, trade date, session, ticker parsed from
  the report name) onto the same trace, timestamped at the screening run.
- **Position lifecycle**: `candidate.evaluated` → `entry.executed` → `entry.fill_reconciled`
  → every `holding.evaluated` → `exit.executed` → `exit.fill_reconciled`
  (an `exit.partial_executed` may come in between, on the same trace).
- **Re-entry campaign**: every `reentry_v3.*` watch event (trigger, recheck, live
  entry/skip, exit, campaign end) uses the trace of the stopped-out or skipped original
  decision, falling back to a watch-scoped trace when it is unknown. A live re-entry buy
  is a new position with its own trace. `reentry_v3.live_entry` carries its
  `entry_trace_id`, and that position's context events carry `origin_trace_id`.
- **Pyramid rows (2026-11-08, `PYRAMID_ROWS_MICRO_SPLIT_ENABLED`)**: a pyramid row (2nd/3rd row of a
  ticker) is a new position with its own trace. Its context events from `entry.executed` on (the BUY-time `candidate.evaluated` comes before the row is sized)
  context events and `pyramid.row_opened` carry `origin_trace_id` (the ticker's first row) and
  `parent_trace_ids` (every earlier row), read from `scenario.micro_split.pyramid_row`.
  `clickstack_query.py trace <trace>` lists every trace whose `origin_trace_id` is that trace (re-entry
  buys and pyramid rows). Events (`prism_core/pyramid_ledger.py`, unknown values `null`, never 0):
  - `pyramid.gate_evaluated` (on the first row's trace; emitted with the flag on or off): `stage`
    (`pre_gate` before the BUY LLM, `gate`, `sizing` after the B3 plan), `allowed`, `reason_code`
    (`ALLOWED`, `LEGACY_PYRAMID_BLOCKED_MICRO_SPLIT` = flag off, `REGIME_NOT_ALLOWED`, `PROFIT_BELOW_MIN`,
    `MAX_ROWS`, `PRICE_MISSING`, `PILOT_FREEZE`, `PYRAMID_ROW_NO_MICRO_PLAN`, `PYRAMID_RESERVE_SLOTS`,
    `PYRAMID_MAX_SLOTS`), `reason`, `flag_enabled`, `regime`, `entry_basis` (`cost_weighted`/`simple_mean`),
    `existing_entry`, `current_price`, `profit_pct`, `ticker_rows`, `ownership`, `rows_held`,
    `distinct_tickers`, `pyramid_rows_held`, `free_rows`, `reserve_applied`, `planned_allocation`
    (sizing stage), `candidate_decision_id`. The sector cap never blocks a pyramid row with the flag on
    (same-ticker rows are exempt), so it has no code here.
  - `pyramid.row_opened` (new row's trace): `row_id`, `row_number`, `allocation`, `micro_split`,
    `stop_loss`, `parent_row_ids`, `origin_trace_id`, `parent_trace_ids`.
  - Crowded-out new names: KR `entry.slot_blocked` (`limit` MAX_SLOTS/AI_CAP, `buy_score`,
    `decision_price`, `slots_max`, `rows_held`, `distinct_tickers`, `pyramid_rows_held`, `free_rows`);
    US extends the existing skip `candidate.evaluated` decision context with
    `skip_reason_codes: ["SLOT_FULL"]`, `slot_limit` and the same row counts.
  - Row exits log `reason=` `PYRAMID_ROW_LEDGER_QTY` / `PYRAMID_ROW_QTY_RESIDUAL` /
    `PYRAMID_ROW_QTY_UNKNOWN` / `LAST_ROW_REMAINDER` / `LEGACY_EQUAL_SPLIT` (batch and loop logs).
- **Buy decision quarterly EPS (2026-10-23)**: `decision_inputs.shadow_captured` (same trace as
  the decision's `candidate.evaluated`) carries `quarterly_eps` (`quarterly_eps_v1`,
  `prism_core/decision_snapshot.quarterly_eps`): `period`, `eps`, `prior_year_period`,
  `prior_year_eps`, `yoy_pct` (only on a positive base), `turnaround` (base <= 0 < eps),
  `change` (`yoy`, `turned_to_profit`, `turned_to_loss`, `loss_continued`, `zero_base`,
  `fell_to_zero`), `currency`, `eps_basis`, `statement_basis`, `source`, `asof`, `status`,
  `missing`. Reported quarters only, taken from the table the report step already collected in
  the same run (KR WiseReport quarterly Financial Summary, period `YYYY/MM`, reported EPS in KRW;
  US yfinance quarterly income statement, period = quarter-end date, diluted EPS in USD). No
  extra fetch at decision time; a block collected after the decision or absent from the report
  run is `MISSING` (`not_in_report_meta`, `collected_after_decision`). Observation only.
- **Re-entry observe-only arms (state file, not events)**: every v3 watch ledger carries `controls.PIVOT` (pivot
  breakout control) and, from 2026-11-16, `controls.MA20R` (first close back above the 20-session average on an up day
  with volume >= the 20-session average; virtual E1 trade; KR records `SKIPPED_NON_BULL_ANCHOR` unless the anchor
  regime is bull). Read them from `runtime/reentry_v3_state_{kr,us}.json`; `tools/two_week_review.py` section 5 sums them.
- **Re-entry evidence (2026-10-21)**: `reentry_v3.shadow_trigger` and
  `reentry_v3.shadow_near_miss` (the primary rule missed only on its own filters: R/R floor,
  no target, chase, below the level, shakeout volume) carry a `snapshot`
  (`prism_core/decision_snapshot.py`, `decision_snapshot_v1`). It holds MA10/20/50/200 values (MA10 from 2026-11-09),
  distances and 10-bar slopes, the 50-day line flags, ATR14, the 60/252-day high distance,
  50-day volume ratios and RS60. Uncomputable values are `null` and listed in `missing`.
  The events also carry the level basis, previous close, day low, prior attempts and the
  original decision. `reentry_v3.shadow_exit` adds `max_gain_pct`/`max_loss_pct` while held.
  Every signal and near miss is also a `runtime/candidate_ledger.sqlite` row
  (`mode=reentry_v3_signal|reentry_v3_near_miss`). The weekly outcome pass emits
  `candidate.forward_outcome` (MFE/MAE over 5/10/20/30 sessions, `hit_50`, 7/14/30 returns,
  descriptors) on the same trace once the row is final.
- **Pocket Pivot Base observation (2026-10-22, default off)**: with
  `POCKET_PIVOT_TRIGGER_MODE=observe` the KR/US afternoon batches write every detector pass
  (`prism_core/pocket_pivot.py`) as a candidate-ledger row, `mode=pocket_pivot_observe`,
  `trigger_type="Pocket Pivot Base"`, `selected=0`, `trade_date` = the completed signal session
  (features: pivots, structural stop, depth, dry-up, kind, rank; `earnings_within_5d` stays null).
  The same block is in the trigger JSON as `metadata.pocket_pivot_observe`. It never feeds selection.
- **Steady Leader Pullback (T-B, 2026-10-22, default off)**: with
  `STEADY_LEADER_TRIGGER_MODE=observe` the KR/US afternoon batches write every detector pass
  (`prism_core/steady_leader.py`) as a candidate-ledger row, `mode=steady_leader_observe`,
  `trigger_type` = the market's trigger key (KR "꾸준 상승 주도주 눌림", US "Steady Leader Pullback"),
  `selected=0`, `trade_date` = the completed signal session (features: MAs, 252-session high,
  pullback date, steadiness, 120-session return, natural stop MA20 x 0.99, rank). With `live`
  the rows use `mode=steady_leader_live` and the one pick has `selected=1`; a regular pick it
  replaced loses its `selected` flag in the afternoon rows. The block, including the live
  decision (`applied`, `reason`, `displaced_ticker`, `max_selections`), is in the trigger JSON as
  `metadata.steady_leader`.
- **Broker fill confirmation (2026-10-21)**: `tools/reconcile_fills.py --market KR|US`
  runs after the close. It reads each BUY in `order_intents`/`broker_orders` for that
  market-local day (read-only), queries the sending account's daily executions (KR
  TTTC0081R, US TTTS3035R; inquiry only), and appends `entry.fill_reconciled` on the
  trade trace. Micro-split adds use the entry decision's trace, found through
  `positions.entry_intent_id`. The event carries `fill_status` CONFIRMED / PARTIAL /
  NOT_FILLED / MISSING, filled and ordered quantity, average fill price, `fill_vs_limit_pct`
  and `match_basis` (order number, amend chain, or a unique symbol/quantity/time match).
  It also carries a `fill_provenance` that the evidence packet reads (NOT_FILLED →
  CANCELLED, MISSING → UNKNOWN). A failed or ambiguous inquiry stays MISSING. KIS gives
  no per-execution time, so `confirmed_fill_at` stays null.
  `runtime/fill_reconciliation_state.json` prevents a final status from being emitted
  twice. Suggested cron (KST): `10 16 * * 1-5 … --market KR`, `10 7 * * 2-6 … --market US`.
- **Broker sell-fill confirmation (2026-12-06)**: the same run then makes a second,
  separate pass for SELL rows in `order_intents` (every sell path sends through it: batch
  AI sells, hard stop, trend exit, queued US orders) and appends one `exit.fill_reconciled`
  per sold position on that position's trade trace. The decision id comes from
  `positions.entry_intent_id`, as for adds. It is observation only: inquiry TRs, no write to
  the trading database, and a failure in this pass leaves the buy result untouched.
  - Fields: `fill_status`, `reason_code`, `match_basis`, `ordered_qty`, `filled_qty`,
    `remaining_qty`, `avg_fill_price`, `filled_amount`, `order_date`/`order_time` (broker
    order time), `exit_kind` and `decision_sell_price` (what `exit.executed` booked, read
    from `positions`), `fill_vs_decision_pct` (below 0 = sold lower than booked),
    `intent_source` (`kr_batch`, `us_batch`, `hardstop`, `trend_exit` …), `order_style`
    (`market` / `smart` / `reserved`), `submitted_limit_price` (the limit on our order
    record; a regular-session KR `smart` sell still goes out as a market order),
    `broker_order_price` (the broker's order price, 0 = market or market-on-open),
    `fill_vs_limit_pct`, `positions_in_order` (a US full exit sells several rows in one
    order: each row gets an event with the order's totals) and the same `fill_provenance`.
  - `fill_status`: CONFIRMED / PARTIAL / NOT_FILLED / MISSING as for buys, plus REJECTED
    when the order record says the broker never accepted the sell (`ORDER_NOT_ACCEPTED`;
    no quantity or price). MISSING reasons specific to sells: `LOCAL_QUEUE_NOT_SUBMITTED`
    (a US sell still waiting for the 10:05 KST pending batch) and
    `LOCAL_FLAT_NO_BROKER_ORDER` (the broker account was already flat, so no order was sent).
  - Next-session fills: each run looks back 5 calendar days, so a reserved sell that fills
    at the next open (also after a weekend or holiday) moves from MISSING to its final
    status on a later run. A queued US sell is followed to the pending batch's own order.
    When the executed order number differs from the one we stored, the match falls back to
    the only unclaimed sell of that symbol and quantity on or after the order day
    (`match_basis=symbol_side_qty_unique`; a same-day KR order must also be within 15
    minutes). Two candidates stay MISSING.
  - Limits: no per-execution time (`confirmed_fill_at` null) and one average price per
    order, not per partial fill. A sell still MISSING after the lookback stays MISSING.
    Without a `positions` row or its entry link the event keeps the position-id trace and
    `decision_sell_price`/`exit_kind` are null. Sells outside `order_intents` (the inverse
    ETF lane's own ledger, manual orders) get no event.
- **BTC**: `btc.scenario.*` share `sha256("scenario:<id>")`. A `decision_input` joins the
  scenario trace when its run touched exactly one scenario (`scenario_inferred=true`).
- **BTC replay observations**: new `btc.research.source` account events may include
  `ticker_observation` with only BTCUSDT Mark, Last, bid, ask, and the local HTTP request/response
  times plus Bybit's response timestamp. `exchange_call` events may include `exchange_observation`
  with local wrapper times and hashed order references. The wrapper starts before the final guard;
  neither timestamp is an exchange fill time, and proximity alone does not link a quote to an order.
  Clock regression, missing prices, or crossed quotes remain partial/unknown. The exporter does not
  backfill historical account or audit events; this is prospective evidence, not fill or P&L proof.
- Not linked by design: `broker.order_request` (HTTP layer; join by ticker, time and
  `execution_profile_ref`) and `job.run_completed` (run level).

## Historical baseline

tools/backfill_observability.py backfills only verifiable facts:

- realized KR/US rows from the production trading-history tables
- completed watched-candidate 7/14/30-day outcomes
- recorded regime snapshots
- actual db-server pull timestamps from Git reflog

Every row is marked ingestion_mode=backfill, includes its source table or
reflog provenance, and receives a deterministic event ID. Historical prompts,
gates, and decision traces are not reconstructed.

## Curated dashboard snapshot

tools/export_observability_insights.py aggregates ClickHouse events into a
credential-free JSON snapshot. tools/publish_observability_insights.py
publishes it atomically to app-server every five minutes through the systemd
timer template.

The publisher uses a dedicated SSH identity and the unprivileged prism account
on app-server. Host, port, user, identity path, and destination stay outside Git
in /etc/prism-observability/dashboard-export.env.

The existing dashboard reads /observability_insights.json independently from
its portfolio JSON. Missing or delayed observability data hides only the new
panel and never breaks the existing dashboard.

## Rollback

1. Stop and disable `prism-observability-shipper` and tunnel units.
2. The trading pipeline continues; local event appends remain harmless.
3. Stop ClickStack with `docker compose down` without deleting its volumes.
4. Remove the Nginx `8443` site and firewall rule if external UI access is no
   longer needed.
