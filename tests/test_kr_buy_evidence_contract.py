"""KR buy evidence instructions; AST stubs avoid SDK, model, and network calls."""

import ast
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "cores/agents/trading_agents.py"


@pytest.fixture(params=["ko", "en"])
def prompt(request):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    tree.body = [n for n in tree.body if not isinstance(n, (ast.Import, ast.ImportFrom))]
    from prism_core.sector_names import KR_SECTOR_NAMES
    namespace = {"Agent": SimpleNamespace, "buy_scenario_prompt_contract": lambda _: "", "KR_SECTOR_NAMES": KR_SECTOR_NAMES}
    exec(compile(tree, str(SOURCE), "exec"), namespace)
    return request.param, namespace["create_trading_scenario_agent"](request.param).instruction


def test_missingness_is_provenance_not_invented_gate(prompt):
    _, text = prompt
    for marker in ("NOT_IN_INPUT", "NOT_REQUESTED", "SOURCE_UNAVAILABLE", "INCOMPARABLE"):
        assert marker in text
    assert "UNKNOWN" in text
    assert "fundamental_check" in text and "rationale" in text


def test_whole_input_checked_before_one_material_supplement(prompt):
    language, text = prompt
    for marker in ("quarterly EPS", "annual EPS", "industry_leadership", "price_RS"):
        assert marker in text
    for marker in (("전체 보고서", "주입된 팩트", "이미 반환된 MCP", "통합 질의 최대 1회", "차트 이미지", "연결/별도")
                   if language == "ko" else
                   ("whole report", "injected facts", "already returned MCP", "at most ONE consolidated query", "chart images", "consolidated/separate")):
        assert marker in text


def test_time_alone_cannot_finalize_today_bar(prompt):
    language, text = prompt
    assert "BAR_FINALITY_UNKNOWN" in text
    assert "today's data is settled" not in text
    assert "당일 데이터가 확정됩니다" not in text
    assert ("시각만으로" if language == "ko" else "time alone") in text


def test_decision_rules_and_json_schema_are_byte_preserved(prompt):
    language, text = prompt
    # Reviewed 2026-09-27 decision_inputs appendix is peeled off before the original hashes.
    from prism_core.decision_input_features import prompt_contract, prompt_facts_enabled
    from messaging.korean_trading_message import korean_rationale_style_contract
    # Reviewed 2026-09-28 wording-only Korean rationale style appendix is peeled off first.
    style = korean_rationale_style_contract(language)
    if style:
        assert text.count(style) == 1 and text.endswith(style)
        text = text[:-len(style)]
    appendix = prompt_contract("en" if language == "en" else "ko", market="KR")
    if prompt_facts_enabled():
        assert text.count(appendix) == 1 and text.endswith(appendix)
        text = text[:-len(appendix)]
    assert appendix not in text
    heading = "## 도구 사용" if language == "ko" else "## Tool Usage"
    json_heading = "## JSON 응답 형식" if language == "ko" else "## JSON Response Format"
    # Refreshed stale hashes against 9203306b; volume changes preserve these bytes.
    # 2026-09-27 reviewed O'Neil overhead-free breakout target (2a); JSON schema hash unchanged.
    # 2026-09-29 reviewed: +1 line only (today's open-bar high is not a major resistance); JSON unchanged.
    # 2026-09-30 reviewed: tail hash only — the appended KR flow contract now says to repeat the
    # raw-share caveat only when a corporate action is flagged or unknown. Decision rules and JSON unchanged.
    # 2026-10-01 reviewed: tail hash only — sell_triggers hard stop / -7% lines now describe the actual
    # intraday hard stop (live price <= stop_loss x 0.995, no close wait). Decision rules unchanged.
    # 2026-10-02 reviewed: rules hash only — the F4 table row now passes an identified business model and
    # revenue drivers without sourced structural decline (an unconfirmed edge is not a fail). JSON unchanged.
    # 2026-10-03 reviewed: rules hash only — buy_score rubric aligned with the Step 1.5/1.6 gates (a gated
    # no-entry scores at most 4 with no positive macro bonus; R/R stays out of the score). JSON unchanged.
    # 2026-10-03 reviewed: rules hash only — rubric consistency (zero-momentum 3~4 is a no-entry zone; the
    # Step 1 bull-regime compensation path scores by the bands, capped at 6). JSON unchanged.
    # 2026-10-10 reviewed: rules hash only — Step 1.5 T1/T2 judged at the current price from the facts block
    # (as the final gate does); the exception is the current price back above the 50-day MA. JSON unchanged.
    # 2026-10-10 reviewed: rules + JSON — text aligned with executed rules (distribution-day step-down ladder,
    # min_score source: micro-split appendix else matrix with the system regime floor). No rule change.
    # 2026-10-19 reviewed: rules + JSON — prompt/code alignment (audit tasks/research-20261019/prompt-audit):
    # constraints 1-4/6 state system sizing and the separate rule-based re-entry watch (user-approved direction),
    # 2a target is an R/R reference that never sells, parabolic copied from the system regime only, distribution
    # days from the Market Pulse line with the bull step-down and rebound-pilot cases, opening-hour exceptions,
    # ko MA-citation guard, en journal section, sell_triggers example = exit-code bands and SELL Tier 3.
    # 2026-10-19 reviewed: rules hash only — max_portfolio_size is decided from the system regime and the Market
    # Pulse line and is compared with slot-weighted usage (PR-C). JSON unchanged.
    # 2026-11-11 prompt diet (tasks/research-20261110/prompt-diet/AUDIT_ko.md, user-approved): rules + JSON —
    # regime self-classification (X2), portfolio guide (X6), contrarian analysis points (D13), "-10% support"
    # reason (M1, reasons renumbered 1-5), "7+ holdings" rule (M7), F4 cell shortened (D10), Step 1.5 exception /
    # account_id filter / opening-hour restatements (D11, D9, D8), JSON sell_triggers example replaced by the
    # template pointer (X3). The volume block is the shared prism_core/volume_prompt_block.py (D7). Thresholds,
    # matrix, stop, R/R and score bands unchanged.
    # 2026-12-03 reviewed (user decision): rules hash only — in strong_bull/moderate_bull the 2a target no longer
    # needs the chase limit (c); other regimes unchanged. JSON unchanged.
    # 2026-12-05 reviewed (user-approved prompt hygiene): rules hash only — the Macro Sector Leader point no longer
    # says weak short-term momentum is acceptable (it contradicted the matrix and buy-gate momentum floor); the sector
    # tailwind is the +1 extra confirmation only. Thresholds, matrix and JSON unchanged.
    # 2026-12-05 reviewed (user decision): rules hash only — the Contrarian Value trigger line is removed together
    # with the screening call (the trigger can no longer arrive). Thresholds, matrix and JSON unchanged.
    expected = {
        "ko": ("fe0537a9ca89cd88fbf56760ca0d05810c8088d221f015fdd7cfe1138f5bf9cb","e88da32df1ca5f154fdaa35a31f5576e0e9a5facb65037d374d61c551deb13f9"),
        "en": ("b0309535d3848368045ae97fb8de4d2640c84e1bff1a9b0c9b3167885d8814ee","485508136c680b285700c99fccd447a9167962c5b46e6d10cfee9650747e3e09"),
    }
    assert hashlib.sha256(text.split(heading)[0].encode()).hexdigest() == expected[language][0]
    assert hashlib.sha256(text[text.index(json_heading):].encode()).hexdigest() == expected[language][1]


def test_sell_factory_matches_reviewed_volume_prompt():
    # Intentional ko/en volume interpretation and KR completed-session guidance update.
    # 2026-09-28 reviewed: only appends the wording-only Korean rationale style rule.
    # 2026-10-01 reviewed: Core-1 / tier-1 wording matches the executed intraday hard stop
    # (stop_loss x 0.995, -7% on the live price); trailing stop stays closing-price based.
    # 2026-10-08 reviewed: Core-0 counts only control/delisting tender offers confirmed by an
    # official filing (Official filing check block); buybacks, debt tenders and mini-tenders are
    # not corporate events (MRVL sold on a 0.06% press-release mini-tender, 2026-10-07).
    # 2026-10-10 reviewed (contradiction sweep, tests/test_sell_prompt_consistency.py): sells are all-or-nothing
    # but micro-split adds exist; Step 0 defers to the system regime; the system trailing stop stays
    # close-confirmed while a raised stop_loss runs on the intraday hard stop; the dead -5~-7% grace
    # exception and -7.1% wording removed. Trailing bands and discretionary-sell wording unchanged.
    # 2026-10-10 reviewed: "close" wording matches operations — the AI sell run is before the close
    # (14:46 KST) and the trailing stop is confirmed by the pre-close trend-exit check (15:10~15:25 KST).
    # 2026-10-19 reviewed (prompt audit, tests/test_sell_prompt_consistency.py): trailing bands are the code values
    # (x0.92 / x0.95, x0.90 without a live regime), en gets the ko ratchet/threshold (dynamic 1.5~5%), the stop is
    # computed from the stored peak, the system 50-day exit is named, the example uses a confirmed close, and the
    # "re-entry cost" premise and the KR long-hold opportunity-cost sell, "-5% sharp decline" and "market shock" discretionary sells are dropped (user decisions); the raised-stop rule stays intraday (user decision, F2 replay).
    # 2026-10-19 reviewed: Core-4 adds one line deferring to the user message's system-computed facts block
    # (prism_core/sell_facts.py: trailing line, raise eligibility, tier-3 conditions, sessions held). No rule change.
    # 2026-10-22 reviewed (user decision after the FRO re-entry was sold 57 minutes after the buy): Tier 3 counts only
    # when all three lower closes are completed bars after the entry session; KR/US x ko/en and the stored
    # scenario trigger say the same (tests/test_sell_facts.py). Hard stop, -7%, trailing and the MA50 exit unchanged.
    # 2026-10-29 reviewed (user decision after 108490 was re-entered below its 50MA at 14:00 and sold by the MA50 exit at
    # 15:10): the system 50-day exit line adds its exception — a position bought below the 50-day MA is exempt until a
    # completed close above it (tools/trend_exit_seller.py ma50_exit_armed). KR/US x ko/en say the same.
    # 2026-10-30 reviewed (user decision after the LITE re-entry, bought 1% above its 50MA, was sold by the MA50 exit
    # two hours later): the MA50 exit also waits for the first close after entry (tools/trend_exit_seller.py
    # on_entry_session); stop_loss and -7% still apply on the entry day. KR/US x ko/en say the same.
    # 2026-10-30 reviewed: wording only — "applies from the next trading day" replaces "before the first close"
    # (the pre-close check runs before the close, so the rule first applies on the next session). No rule change.
    # 2026-10-30 reviewed (user decision after LLY was sold on yesterday's close against a line from today's peak): the
    # afternoon review's price counts as today's close (as the afternoon screening assumes) for Tier 2 trailing and
    # Tier 3, using the facts block's today bar; the morning review never sells on a trailing breach. KR/US x ko/en.
    # 2026-11-09 reviewed (user decision, H-1109-tight-nonbull): Core-3 adds one line deferring to the per-stock trailing
    # line when it differs from the defaults (a position bought in a sideways/bear regime may arm at +3%, x0.94/x0.96;
    # cores/oneil_fallback.trail_params). Defaults and every other rule unchanged. KR/US x ko/en.
    # 2026-11-11 prompt diet (tasks/research-20261110/prompt-diet/AUDIT_ko.md, user-approved): Step 0 self-check
    # removed (M4/X4; only the x0.90 / no-raise code fallback is stated), Priority 1 says the system already ran the
    # hard stop (M2), fundamental/rebalancing/portfolio_adjustment-fundamental wording removed (M3), restated target /
    # band / Tier-3 / ratchet / afternoon-close lines and the time-check, analysis-elements, prudent-adjustment and
    # DB-update lines removed (D1-D6, D14, D15, D17, X5, X7), ko-only lines dropped (M10), Core-1 indentation (S5);
    # the volume block is the shared prism_core/volume_prompt_block.py without the BUY-only closing sentence (D7, X8).
    # Bands, hard stop, MA50 exit, Tier 3 and every threshold unchanged. KR/US x ko/en.
    # 2026-11-11 reviewed (audit M9): the afternoon-review time states the actual AI sell-review time
    # (KR ~15:00 KST, US ~14:50 ET, ledger 2026-10-28..11-10) with the batch start as a note; wording only.
    # 2026-12-15 reviewed: the factory passes the instruction through raised_stop_sell_line (two lines). The
    # instruction text is unchanged unless SELL_RAISED_STOP_CLOSE_MARKETS lists the market, where the Core-1
    # raised-stop sentence says "sold in the pre-close check" (tests/test_sell_prompt_consistency.py).
    source = SOURCE.read_text(encoding="utf-8")
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "create_sell_decision_agent")
    assert hashlib.sha256(ast.get_source_segment(source, node).encode()).hexdigest() == "6b472d97e760a10fe309ef77bcab679748cf254813efb4c2d86dc79d24699a83"
