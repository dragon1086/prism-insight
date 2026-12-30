"""Production values the full-ops research engine mirrors (user rule 2026-11-18).

The engine (local `tasks/research-20261117/full-ops/`, current baseline = `ops_now.BASE_NOW` + `SEC_NOW` run by
`m127_acct.py`, checklist `FIDELITY_CHECKLIST_ko.md`) is the baseline for strategy research and copies these production numbers. When one of them
changes, this test fails on purpose: update the engine to the new rule, rerun its
`revalidate.sh` until the scorecard passes, then update the value here in the same PR.
Rules that live only in server `.env`/crontab are not covered; check `tools/feature_status.py`.
"""
import re
from decimal import Decimal
from pathlib import Path

from cores import oneil_fallback as sell
from prism_core import add_plan, micro_split_live, reentry_campaign, reentry_v3_live
from prism_core.oneil_adaptive_policy import initial_sizing
from tracking import helpers

ROOT = Path(__file__).resolve().parents[1]
WHY = "production rule changed: update the full-ops research engine, rerun revalidate.sh, then this value"


def test_first_size_formula():
    # (entry, ATR14) -> first allocation: floor 0.30, mid, cap 0.80
    got = [initial_sizing(100, atr)[1] for atr in (10, 4, 1)]
    assert got == [Decimal("0.3500"), Decimal("0.5833"), Decimal("0.8000")], WHY


def test_add_rails():
    assert (add_plan.GRID, add_plan.MAX_STEP, add_plan.MIN_CHASE_PCT, add_plan.MAX_CHASE_PCT) == (
        Decimal("0.05"), Decimal("0.25"), Decimal("1.5"), Decimal("2.0")), WHY
    assert (add_plan.ACCELERATION_GAIN, add_plan.ACCELERATION_PACE, add_plan.ADDS_PER_SESSION,
            add_plan.ACCELERATION_ADDS_PER_SESSION) == (Decimal("0.08"), Decimal("1.5"), 1, 2), WHY


def test_pyramid_rows():
    assert (helpers.PYRAMID_ALLOWED_REGIMES, helpers.PYRAMID_MIN_PROFIT_PCT, helpers.PYRAMID_MAX_ROWS) == (
        ("strong_bull", "parabolic"), 5.0, 3), WHY
    assert (micro_split_live.PYRAMID_RESERVE_DEFAULT, micro_split_live.PYRAMID_RESERVE_BELOW_DEFAULT) == (2, 8), WHY


def test_sell_lines(monkeypatch):
    # 2026-12-15: a raised stop judged at the close (SELL_RAISED_STOP_CLOSE_MARKETS) is off in the code; turning
    # it on for a market is a production rule change the engine must carry (intraday_stop, RAISED_STOP_CLOSE).
    monkeypatch.delenv("SELL_RAISED_STOP_CLOSE_MARKETS", raising=False)
    assert sell.intraday_stop(110, {"stop_loss": 95}, "US") == sell.intraday_stop(110, {"stop_loss": 95}, "KR") == 110, WHY
    assert (sell.ABS_STOP_LOSS_PCT, sell.STOP_WICK_BUFFER, sell.TRAIL_ACTIVATION_PCT, sell.TRAIL_DROP_BULL,
            sell.TRAIL_DROP_WEAK) == (-7.0, 0.005, 5.0, 0.92, 0.95), WHY
    assert (sell.TIGHT_ACTIVATION_PCT, sell.TIGHT_DROP_BULL, sell.TIGHT_DROP_WEAK) == (3.0, 0.94, 0.96), WHY
    assert sell.BULL_REGIMES == {"parabolic", "strong_bull", "moderate_bull"}, WHY


def test_reentry_and_slots():
    assert (reentry_v3_live.DAILY_CAP, reentry_campaign.MAX_ATTEMPTS) == (2, 3), WHY
    for path in ("stock_tracking_agent.py", "prism-us/us_stock_tracking_agent.py"):
        assert re.search(r"^\s+MAX_SLOTS = 10\b", (ROOT / path).read_text(encoding="utf-8"), re.M), WHY


def test_kr_account_slots_switch_matches_the_engine_formulas(monkeypatch):
    """KR_ACCOUNT_SLOTS="SLN:CN" (default off = 10:10, the pins above) derives every capacity value with the engine's
    account-stage formulas (full-ops m194_acct.py, SLOTS197 / CNT197): names cap CN*16//10, a new bull row needs SLN/CN
    money slots, pyramid reserve 0.2*SLN below 0.8*CN names, sector cap 3*CN//10 names and the share check from
    4*CN//10 holdings, the AI's holding cap x SLN/10, one slot = fund / SLN."""
    from prism_core import account_slots
    monkeypatch.delenv(account_slots.SWITCH, raising=False)
    assert account_slots.kr_slots() == account_slots.DEFAULT == (10, 10), WHY
    for sln, cn in ((15, 20), (12, 24), (10, 10)):
        monkeypatch.setenv(account_slots.SWITCH, f"{sln}:{cn}")
        slots = account_slots.kr_slots()
        assert (slots.money, slots.count, slots.row_cap, slots.new_row_room) == (sln, cn, cn * 16 // 10, sln / cn), WHY
        assert slots.pyramid_reserve == (0.2 * sln, 0.8 * cn) and slots.sector == (3 * cn // 10, 4 * cn // 10), WHY
        assert account_slots.ai_cap(8, sln) == 8 * sln / 10 and account_slots.unit_amount(300) == 300 * 10 / sln, WHY
    assert (account_slots.DEFAULT.row_cap, account_slots.DEFAULT.pyramid_reserve, account_slots.DEFAULT.sector) == (
        micro_split_live.MONEY_SLOT_ROW_CAP,
        (micro_split_live.PYRAMID_RESERVE_DEFAULT, micro_split_live.PYRAMID_RESERVE_BELOW_DEFAULT),
        (3, helpers.MIN_HOLDINGS_FOR_RATIO_CHECK)), WHY


def test_kr_reentry_nh52_20261207(monkeypatch):
    """KR stop-exit re-entry: the first session at a new 252-session closing high within 120 sessions of the stop,
    only after a bull-labelled session, up to 3 tries, stop 7 %, half first size; held-off watches keep the level rules."""
    for name in ("REENTRY_V3_NH52_LIVE_MARKETS", "REENTRY_V3_MA20R_LIVE_MARKETS"):
        monkeypatch.delenv(name, raising=False)
    assert reentry_campaign.nh52_live_markets() == {"KR"}, WHY
    assert (reentry_campaign.NH52_BARS, reentry_campaign.NH52_HORIZON, reentry_campaign.NH52_STOP,
            reentry_campaign.MAX_ATTEMPTS) == (252, 120, 0.07, 3), WHY
    assert reentry_campaign.BULL_REGIMES == ("parabolic", "strong_bull", "moderate_bull"), WHY
    policy = reentry_campaign.policy_for("KR", source="STOP_EXIT")
    assert policy["primary_rule"] == "NH52" and reentry_campaign.rule_horizon("NH52", policy) == 120, WHY
    assert reentry_campaign.policy_for("KR", source="LOCATION_SKIP") is reentry_campaign.POLICY, WHY
    assert reentry_campaign.policy_for("US", source="STOP_EXIT") is reentry_campaign.POLICY, WHY
    # Half even after a bull label: the default re-entry factor (ops REENTRY_V3_FIRST_SIZE_FACTOR=0.5), never the
    # REENTRY_V3_BULL_FULL_SIZE exception.
    monkeypatch.setenv("REENTRY_V3_BULL_FULL_SIZE", "KR")
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    scenario = {"_deterministic_market_regime": "strong_bull", "reentry": {"version": "reentry_v3", "signal": "NH52"}}
    size = micro_split_live.reentry_first_size(Decimal("0.6"), scenario, "KR")
    assert (size["factor"], Decimal(size["sized"]), size["reason"]) == ("0.5", Decimal("0.3"), "REENTRY_FIRST_SIZE"), WHY


def test_sector_cap_20261204():
    """Same-sector cap on first and re-entry buys: 3 names, or a share >= 30 % once 4+ holdings (engine SEC127=p, ops_now.SEC_NOW)."""
    from prism_core import sector_cap
    assert helpers.MIN_HOLDINGS_FOR_RATIO_CHECK == sector_cap.MIN_HOLDINGS_FOR_RATIO_CHECK == 4, WHY
    for path in ("stock_tracking_agent.py", "prism-us/us_stock_tracking_agent.py"):
        text = (ROOT / path).read_text(encoding="utf-8")
        assert re.search(r"^\s+MAX_SAME_SECTOR = 3\b", text, re.M), WHY
        assert re.search(r"^\s+SECTOR_CONCENTRATION_RATIO = 0\.3\b", text, re.M), WHY
    assert re.search(r"^MIN_HOLDINGS_FOR_RATIO_CHECK = 4\b", (ROOT / "prism-us/us_stock_tracking_agent.py").read_text(encoding="utf-8"), re.M), WHY


def test_sideways_from_bull_gate_20261203(monkeypatch):
    """Regular first buy refused while the previous session is sideways in a run that began right after a bull label."""
    from cores import buy_gate
    from prism_core import sideways_from_bull
    monkeypatch.delenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", raising=False)
    assert buy_gate.sideways_from_bull_markets() == {"KR", "US"}, WHY
    assert sideways_from_bull.BULL == {"strong_bull", "moderate_bull"}, WHY
    assert sideways_from_bull.LOOKBACK_SESSIONS == 250, WHY
    assert '"sideways_from_bull_first_buy"' in (ROOT / "cores" / "buy_gate.py").read_text(encoding="utf-8"), WHY


def test_deceptive_bull_gates_20261206(monkeypatch):
    """Regular first buy refused after a bull-labelled session that is narrow (KR breadth) or extended (US index return)."""
    from cores import buy_gate
    from prism_core import deceptive_bull, market_breadth
    for name in ("BUY_GATE_NARROW_BULL_MARKETS", "BUY_GATE_EXTENDED_BULL_MARKETS",
                 "BUY_GATE_NARROW_BULL_MAX_BREADTH", "BUY_GATE_EXTENDED_BULL_MIN_RETURN"):
        monkeypatch.delenv(name, raising=False)
    assert (buy_gate.narrow_bull_markets(), buy_gate.extended_bull_markets()) == ({"KR"}, {"US"}), WHY
    assert (deceptive_bull.narrow_bull_max_breadth(), deceptive_bull.extended_bull_min_return()) == (0.54, 0.07), WHY
    assert deceptive_bull.EXTENDED_BULL_SESSIONS == 120, WHY
    # 2026-12-12: the US measure is the close over its 200-session average (engine twin: MKT132="m200>0.088").
    monkeypatch.delenv("BUY_GATE_EXTENDED_BULL_MEASURE", raising=False)
    monkeypatch.delenv("BUY_GATE_EXTENDED_BULL_MIN_MA200_GAP", raising=False)
    assert (deceptive_bull.extended_bull_measure(), deceptive_bull.extended_bull_min_ma200_gap()) == ("ma200", 0.088), WHY
    assert deceptive_bull.BULL == {"strong_bull", "moderate_bull"}, WHY
    # breadth = share of screening-universe stocks (cap >= 5000억) closing above their 200-session average
    assert (market_breadth.MA_SESSIONS, market_breadth.MIN_SESSIONS, market_breadth.MIN_COVERAGE) == (200, 150, 0.9), WHY
    text = (ROOT / "cores" / "buy_gate.py").read_text(encoding="utf-8")
    assert '"narrow_bull_first_buy"' in text and '"extended_bull_first_buy"' in text, WHY


def test_bear_rally_first_buy_20261209(monkeypatch):
    """US regular first buy refused after a bull-labelled session while the S&P 500 200-session average is lower
    than 20 sessions earlier (engine twin: full-ops BRG178="r" on the US baseline)."""
    from cores import buy_gate
    from prism_core import deceptive_bull
    monkeypatch.delenv("BUY_GATE_BEAR_RALLY_MARKETS", raising=False)
    assert buy_gate.bear_rally_markets() == {"US"}, WHY
    assert (deceptive_bull.LONG_BEAR_MA_SESSIONS, deceptive_bull.LONG_BEAR_SLOPE_SESSIONS) == (200, 20), WHY
    assert deceptive_bull.BULL == {"strong_bull", "moderate_bull"}, WHY
    assert '"bear_rally_first_buy"' in (ROOT / "cores" / "buy_gate.py").read_text(encoding="utf-8"), WHY


def test_sustained_bear_buy_20261212(monkeypatch):
    """US regular first buys and re-entry buys refused while the S&P 500 has been below its falling 200-session
    average for 40 sessions with a 252-session closing low in the last 40 (engine twin: full-ops
    BEAR151="f:40:40r" on the US baseline)."""
    from cores import buy_gate
    from prism_core import deceptive_bull
    monkeypatch.delenv("BUY_GATE_SUSTAINED_BEAR_MARKETS", raising=False)
    assert buy_gate.sustained_bear_markets() == {"US"}, WHY
    assert (deceptive_bull.SUSTAINED_BEAR_SESSIONS, deceptive_bull.SUSTAINED_BEAR_LOW_SESSIONS,
            deceptive_bull.SUSTAINED_BEAR_LOW_WITHIN) == (40, 252, 40), WHY
    assert (deceptive_bull.LONG_BEAR_MA_SESSIONS, deceptive_bull.LONG_BEAR_SLOPE_SESSIONS) == (200, 20), WHY
    assert '"sustained_bear_buy"' in (ROOT / "cores" / "buy_gate.py").read_text(encoding="utf-8"), WHY


def test_reentry_reopen_on_stop_switch(monkeypatch):
    """Production default: one stop-exit watch per ticker at a time (a stop inside a live watch opens none). The
    switch REENTRY_V3_REOPEN_ON_STOP_MARKETS opens an NH52 watch per stop exit; flipping its default means the
    engine baseline (a watch per parent stop, 3 tries each) has to move with it."""
    monkeypatch.delenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", raising=False)
    monkeypatch.delenv("REENTRY_V3_NH52_LIVE_MARKETS", raising=False)
    monkeypatch.delenv("REENTRY_V3_MA20R_LIVE_MARKETS", raising=False)
    assert reentry_campaign.reopen_on_stop_markets() == set(), WHY
    assert not reentry_campaign.reopens_on_stop("KR", "STOP_EXIT"), WHY
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "KR,US")
    assert reentry_campaign.reopens_on_stop("KR", "STOP_EXIT"), WHY
    assert not reentry_campaign.reopens_on_stop("KR", "LOCATION_SKIP"), WHY          # held-off watches keep the dedupe
    assert not reentry_campaign.reopens_on_stop("US", "STOP_EXIT"), WHY              # only where NH52 is the stop-exit rule
    assert reentry_campaign.reopens_on_stop("US", "STOP_EXIT", "NH52"), WHY          # US: the pinned NH52 watch (engine: every stop its own NH52 watch)


def test_us_reentry_nh52_add_20261209(monkeypatch):
    """US stop exits keep MA20R and add a watch pinned to the 52-week new-high rule (bull session before, 120 sessions,
    3 tries, stop 7 %, half first size, no early-bull rest); on one ticker and session MA20R goes first (engine twin:
    full-ops ops_now.POS_NOW["US"] = the m163_pos.py MODE163=addbullh position files, REF_NOW["US"] u184nh)."""
    for name in ("REENTRY_V3_NH52_ADD_MARKETS", "REENTRY_V3_NH52_LIVE_MARKETS"):
        monkeypatch.delenv(name, raising=False)
    assert (reentry_campaign.nh52_add_markets(), reentry_campaign.nh52_live_markets()) == ({"US"}, {"KR"}), WHY
    pinned = reentry_campaign.policy_for("US", source="STOP_EXIT", rule="NH52")
    assert (pinned["primary_rule"], pinned["campaign_rules"], pinned["max_attempts"]) == ("NH52", ("NH52",), 3), WHY
    assert (reentry_campaign.rule_horizon("NH52", pinned), reentry_campaign.NH52_STOP) == (120, 0.07), WHY
    live = (ROOT / "prism_core" / "reentry_v3_live.py").read_text(encoding="utf-8")
    assert 'k8b_early_bull(market, item) and item.get("trigger") != "NH52"' in live, WHY
    assert 'key=lambda c: (bool(c[1].get("watch_rule")), c[0])' in live, WHY


def test_leader_first_buy_20261207(monkeypatch):
    """KR regular first buy of a top-2 KOSPI market-cap name: first leg x2, adds unchanged, row cost cap 2 slots."""
    from prism_core import leader_first_buy
    for name in ("LEADER_FIRST_BUY_MARKETS", "LEADER_FIRST_BUY_TOP_N", "LEADER_FIRST_BUY_FACTOR",
                 "LEADER_FIRST_BUY_MAX_SLOTS"):
        monkeypatch.delenv(name, raising=False)
    assert (leader_first_buy.SWITCH, leader_first_buy.markets()) == ("LEADER_FIRST_BUY_MARKETS", {"KR"}), WHY
    assert (leader_first_buy.top_n(), leader_first_buy.factor(), leader_first_buy.max_slots()) == (2, 2.0, 2.0), WHY
    assert leader_first_buy.RANK_MARKET == "KOSPI", WHY  # KOSDAQ names are never ranked
    assert leader_first_buy.REASON == "LEADER_FIRST_BUY", WHY


def test_us_long_bear_first_buy_20261207(monkeypatch):
    """US regular first entry x0.5 (on top of the 12/3 half) after a session with the S&P 500 price index below
    its 200-session average while that average is lower than 20 sessions earlier; adds follow the reduced leg."""
    from prism_core import deceptive_bull
    for name in ("LONG_BEAR_FIRST_BUY_HALF_MARKETS", "LONG_BEAR_FIRST_BUY_FACTOR"):
        monkeypatch.delenv(name, raising=False)
    assert (deceptive_bull.LONG_BEAR_SWITCH, deceptive_bull.long_bear_markets()) == (
        "LONG_BEAR_FIRST_BUY_HALF_MARKETS", {"US"}), WHY
    assert deceptive_bull.long_bear_factor() == 0.5, WHY
    assert (deceptive_bull.LONG_BEAR_MA_SESSIONS, deceptive_bull.LONG_BEAR_SLOPE_SESSIONS) == (200, 20), WHY
    assert micro_split_live.LONG_BEAR_REASON == "LONG_BEAR_FIRST_BUY", WHY
    # ^GSPC (price index, no dividends): the same closes the extended-bull gate reads
    assert '("^GSPC", "^IXIC", "^VIX")' in (ROOT / "prism-us/cores/data_prefetch.py").read_text(encoding="utf-8"), WHY


def test_rules_live_since_20261121():
    """Non-bull 52-week gate and bull-regime money slots (H-1121); the engine mirrors both in ops_now.py."""
    from cores import buy_gate
    assert buy_gate.NONBULL_52W_MIN_RATIO == 0.75, WHY
    assert micro_split_live.MONEY_SLOT_ROW_CAP == 16, WHY
    assert micro_split_live._MONEY_SLOT_BULL == buy_gate._BULL_REGIMES == {"parabolic", "strong_bull", "moderate_bull"}, WHY


def test_market_band_switches_20261128():
    """Widened trail per market (KR bull, US non-bull) behind switches; engine sets sl_hibc (KR, PEAK=high) / sl_bwo (US)."""
    assert (sell.WIDE_DROP_BULL, sell.WIDE_DROP_WEAK) == (0.90, 0.93), WHY


def test_core_hold_cap_20261130():
    """Core long-term seats: default 2, per-market override CORE_HOLD_CAP_BY_MARKET (0 = no promotion); engine ops_now.CORE_CAP."""
    from prism_core import core_hold
    assert core_hold.CAP == 2, WHY
    assert "CORE_HOLD_CAP_BY_MARKET" in (ROOT / "prism_core" / "core_hold_live.py").read_text(encoding="utf-8"), WHY


def test_core_hold_prove_point_20261215(monkeypatch):
    """Staged-trust proof: default 20 sessions and +15 %, per-market override CORE_HOLD_PROVE_BY_MARKET (new proofs only)."""
    from prism_core import core_hold_live
    monkeypatch.delenv("CORE_HOLD_PROVE_BY_MARKET", raising=False)
    assert (core_hold_live.PROVE_SESSIONS, core_hold_live.PROVE_GAIN) == (20, 0.15), WHY
    assert core_hold_live.prove_point("KR") == core_hold_live.prove_point("US") == (20, 0.15), WHY
    monkeypatch.setenv("CORE_HOLD_PROVE_BY_MARKET", "KR=20:0.10,US=30:0.20")
    assert (core_hold_live.prove_point("KR"), core_hold_live.prove_point("US")) == ((20, 0.10), (30, 0.20)), WHY


def test_us_first_buy_half_20261203(monkeypatch):
    """Regular first entry x0.5 after the conviction tilt in MICRO_SPLIT_FIRST_HALF_MARKETS; never after the breakout half."""
    monkeypatch.delenv("MICRO_SPLIT_FIRST_HALF_MARKETS", raising=False)
    assert micro_split_live.first_half_markets() == {"US"}, WHY
    assert micro_split_live.FIRST_HALF_FACTOR == Decimal("0.5"), WHY
    assert micro_split_live.FIRST_HALF_REASON == "FIRST_HALF_SIZE", WHY


def test_us_bull_add_rail_20261203():
    """Bull add rail (user decision 2026-12-03): close steps over the first fill after a bull previous
    session, bought at the next session's close, min(MAX_STEP, previous rail step, room) up to one slot."""
    from prism_core import rail_add
    assert (rail_add.SWITCH, rail_add.DEFAULT_MARKETS) == ("MICRO_SPLIT_RAIL_ADD_MARKETS", "US"), WHY
    assert (rail_add.FIRST_GAIN, rail_add.STEP_GAIN, rail_add.MAX_STEP, rail_add.SLOT, rail_add.MIN_STEP) == (
        Decimal("0.05"), Decimal("0.05"), Decimal("0.25"), Decimal(1), Decimal("0.01")), WHY
    assert rail_add.BULL_PREVIOUS == {"strong_bull", "moderate_bull"}, WHY
    worker = (ROOT / "prism_core" / "b3_ae_worker.py").read_text(encoding="utf-8")
    assert 'pending["session"] == previous' in worker, WHY  # executed in the session after the trigger


def test_add_catch_up_is_off_until_switched_on(monkeypatch):
    monkeypatch.delenv(micro_split_live.ADD_CATCH_UP_SWITCH, raising=False)
    assert micro_split_live.ADD_CATCH_UP_SWITCH == "MICRO_SPLIT_ADD_CATCH_UP_MARKETS", WHY
    assert not any(micro_split_live.add_catch_up_enabled(market) for market in ("KR", "US")), WHY


def test_us_weight_cap_and_late_add_20261227(monkeypatch):
    """Per-stock weight cap and late add (research rules, off until switched on): the values the engine measured."""
    from prism_core import rail_add, weight_cap
    monkeypatch.delenv(weight_cap.SWITCH, raising=False)
    monkeypatch.delenv(rail_add.LATE_SWITCH, raising=False)
    assert (weight_cap.SWITCH, weight_cap.markets()) == ("WEIGHT_CAP_MARKETS", set()), WHY
    assert (weight_cap.CAP, weight_cap.MIN_EXCESS, weight_cap.MAX_ROW_SHARE) == (
        Decimal("0.35"), Decimal("0.1"), Decimal("0.95")), WHY
    assert (rail_add.LATE_SWITCH, rail_add.late_enabled("US")) == ("MICRO_SPLIT_LATE_ADD_MARKETS", False), WHY
    assert (rail_add.LATE_GAIN, rail_add.LATE_STEP, rail_add.LATE_ROW_MAX, rail_add.LATE_STOP) == (
        Decimal("0.20"), Decimal("0.30"), Decimal("1.5"), Decimal("0.05")), WHY
    assert rail_add.LATE_BULL_PREVIOUS == {"strong_bull", "parabolic", "moderate_bull"}, WHY
