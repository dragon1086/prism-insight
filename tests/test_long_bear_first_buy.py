"""Long-bear first buy (US): S&P 500 below its falling 200-session average -> regular first leg x0.5."""
import asyncio
import logging
from decimal import Decimal
from statistics import mean

import pytest

from prism_core import deceptive_bull as D
from prism_core import micro_split_live as live
from prism_core import rail_add
from test_micro_split_live import _FrozenDateTime, _wide_agent

SWITCHES = ("LONG_BEAR_FIRST_BUY_HALF_MARKETS", "LONG_BEAR_FIRST_BUY_FACTOR")
FALLING = [300 - 0.5 * i for i in range(221)]                 # below a falling average
BEAR = {"long_bear": True, "index_vs_ma200": -0.08, "ma200_change_20": -0.01}
NOT_BEAR = {"long_bear": False, "index_vs_ma200": 0.03, "ma200_change_20": -0.01}
UNKNOWN = {"long_bear": None, "index_vs_ma200": None, "ma200_change_20": None}
ADDS = {"thesis_check": "intact", "scenarios": [
    {"id": "to15", "type": "breakout", "trigger": {"price_above": 10500}, "target_allocation": 0.15},
    {"id": "to25", "type": "breakout", "trigger": {"price_above": 10800}, "target_allocation": 0.25}]}


@pytest.fixture(autouse=True)
def _production_defaults(monkeypatch):
    import observability.b3_ae_capture as capture
    monkeypatch.setattr(capture, "datetime", _FrozenDateTime)   # the fixture bars never go stale
    for name in SWITCHES + ("MICRO_SPLIT_FIRST_HALF_MARKETS",):  # the root conftest turns the rule off elsewhere
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ADDS_ENABLED", "true")
    monkeypatch.delenv("MICRO_SPLIT_LIVE_MARKETS", raising=False)


# ---------------------------------------------------------------- index state

def test_below_a_falling_average_is_a_long_bear():
    gap, slope = D.long_bear_measures(FALLING)
    assert gap == pytest.approx(FALLING[-1] / mean(FALLING[-200:]) - 1) and gap < 0
    assert slope == pytest.approx(mean(FALLING[-200:]) / mean(FALLING[-220:-20]) - 1) and slope < 0
    assert D.long_bear(FALLING) is True
    assert D.long_bear([4, 3, 2, 1], ma_sessions=2, slope_sessions=1) is True


def test_a_rising_average_or_a_close_above_it_is_not():
    rising = [100 + 0.5 * i for i in range(221)]
    dip = rising[:-1] + [50.0]                 # below the average, which is still higher than 20 sessions ago
    gap, slope = D.long_bear_measures(dip)
    assert gap < 0 < slope and D.long_bear(dip) is False
    assert D.long_bear(rising) is False        # above a rising average
    bounce = FALLING[:-1] + [400.0]            # above the average, which is still falling
    gap, slope = D.long_bear_measures(bounce)
    assert slope < 0 < gap and D.long_bear(bounce) is False
    # boundaries are strict: a close on the average, or an unchanged average, is not a long bear
    assert D.long_bear_measures([100.0] * 221) == (0, 0) and D.long_bear([100.0] * 221) is False
    assert D.long_bear([100.0] * 220 + [99.0]) is True    # one lower close is below the average and pulls it down


def test_short_or_unusable_history_is_unknown():
    assert D.long_bear(FALLING[1:]) is None and D.long_bear_measures(FALLING[1:]) == (None, None)   # 220 closes
    assert D.long_bear(None) is None and D.long_bear([]) is None
    assert D.long_bear([0.0] * 221) is None and D.long_bear([float("nan")] * 221) is None


def test_switch_defaults_and_bad_values(monkeypatch):
    assert (D.long_bear_markets(), D.long_bear_factor()) == ({"US"}, 0.5)
    for value in ("x", "0", "1", "1.5", "-0.5", "nan"):   # only a real reduction is accepted
        monkeypatch.setenv("LONG_BEAR_FIRST_BUY_FACTOR", value)
        assert D.long_bear_factor() == 0.5
    monkeypatch.setenv("LONG_BEAR_FIRST_BUY_FACTOR", "0.25")
    assert D.long_bear_factor() == 0.25
    monkeypatch.setenv("LONG_BEAR_FIRST_BUY_HALF_MARKETS", " ")
    assert D.long_bear_markets() == set() and live.long_bear_first_size("0.35", "US", BEAR) is None


# ---------------------------------------------------------------- first-leg size

def _buy(market="US", long_bear=BEAR, scenario=None, unit=1_000_000, agent=None, **kwargs):
    """A B3 first size of 0.3888 at 10,000 (tests/test_micro_split_live._wide_agent)."""
    return live.prepare_entry(
        agent or _wide_agent(market), market=market, ticker="005930", current_price=10000,
        scenario=dict({"stop_loss": 9300, "sector": "IT"}, **(scenario or {})), decision_ref="report:x.pdf",
        account={"buy_amount_krw": unit, "buy_amount_usd": unit}, long_bear=long_bear, **kwargs)


def test_long_bear_halves_the_first_leg_and_records_it(monkeypatch):
    monkeypatch.setenv("MICRO_SPLIT_FIRST_HALF_MARKETS", "")     # the rule alone
    plan, cash, scenario = _buy()
    block = scenario["micro_split"]
    assert plan["initial_nominal"] == "0.3888" and block["allocation"] == block["legs"][0]["allocation"] == "0.1944"
    assert cash == live.scaled_cash(1_000_000, "0.1944", "US") == 194_400.0
    assert block["long_bear_first_buy"] == {
        "applied": True, "factor": "0.5", "index_vs_ma200": -0.08, "ma200_change_20": -0.01,
        "reason": "LONG_BEAR_FIRST_BUY", "base": "0.3888", "sized": "0.1944"}
    assert "extra_allocation" not in block["legs"][0]            # the allocation itself is reduced
    assert "지수가 내려가는 200일선 아래, 첫 매수 0.5배, 39%에서 하향" in live.entry_message_block(scenario, "US")[0]
    assert "long-bear first buy x0.5 of 39%" in live.journal_position_line(scenario)
    monkeypatch.setenv("LONG_BEAR_FIRST_BUY_FACTOR", "0.25")
    assert _buy()[2]["micro_split"]["allocation"] == "0.0972"


def test_long_bear_multiplies_with_the_other_first_size_adjustments():
    _, cash, scenario = _buy()                                   # 12/3 first-buy half (default US) x 0.5
    block = scenario["micro_split"]
    assert block["first_half_size"]["sized"] == block["long_bear_first_buy"]["base"] == "0.1944"
    assert block["allocation"] == block["long_bear_first_buy"]["sized"] == "0.0972" and cash == 97_200.0
    _, _, scenario = _buy(scenario={"buy_score": 8}, trigger_type="Gap Up Momentum Top")
    block = scenario["micro_split"]                              # tilt 0.5888 -> half 0.2944 -> 0.1472
    assert block["conviction_tilt"]["tilted"] == "0.5888" and block["allocation"] == "0.1472"
    agent = _wide_agent("US")
    agent._buy_risk_inputs = {"005930": {"high52": 9000}}        # the extended-breakout half, then x 0.5
    _, _, scenario = _buy(agent=agent, scenario={"_deterministic_market_regime": "strong_bull",
                                                 "target_provenance": {"source_type": "oneil_breakout"}})
    block = scenario["micro_split"]
    assert block["breakout_size"]["sized"] == "0.1944" and block["allocation"] == "0.0972"


@pytest.mark.parametrize("state,applied", [(NOT_BEAR, False), (UNKNOWN, None)])
def test_not_a_long_bear_or_unknown_keeps_the_size_and_is_recorded(state, applied):
    _, usual_cash, usual = _buy(long_bear=None)
    _, cash, scenario = _buy(long_bear=state)
    block = dict(scenario["micro_split"])
    assert block.pop("long_bear_first_buy") == {
        "applied": applied, "factor": "0.5", "index_vs_ma200": state["index_vs_ma200"],
        "ma200_change_20": state["ma200_change_20"], "reason": "LONG_BEAR_FIRST_BUY"}
    assert cash == usual_cash == 194_400.0 and block == usual["micro_split"]


def test_switch_off_kr_reentry_and_pyramid_rows_are_untouched(monkeypatch):
    for kwargs in ({"scenario": {"reentry": {"version": "reentry_v3"}}}, {"pyramid_row": {"entry_no": 2}},
                   {"market": "KR"}):
        _, usual_cash, usual = _buy(long_bear=None, **kwargs)
        _, cash, scenario = _buy(**kwargs)
        assert cash == usual_cash and scenario == usual and "long_bear_first_buy" not in scenario["micro_split"]
    monkeypatch.setenv("LONG_BEAR_FIRST_BUY_HALF_MARKETS", "")
    _, cash, scenario = _buy()
    assert cash == 194_400.0 and "long_bear_first_buy" not in scenario["micro_split"]
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "false")      # legacy full slot: nothing to resize
    assert _buy() == (None, None, {"stop_loss": 9300, "sector": "IT"})


def test_adds_follow_the_reduced_first_leg_like_the_first_buy_half():
    """Same add rules as on any row: the steps are judged from the first leg that was really bought (#1454)."""
    _, _, usual = _buy(long_bear=None, scenario={"add_plan": ADDS})
    _, _, bear = _buy(scenario={"add_plan": ADDS})
    assert [s["id"] for s in usual["micro_split"]["add_plan"]["scenarios"]] == ["to25"]   # 0.15 is below 0.1944
    assert [s["id"] for s in bear["micro_split"]["add_plan"]["scenarios"]] == ["to15"]    # 0.25 is a step > 0.0972
    assert "rebased" not in bear["micro_split"]["add_plan"]
    assert (rail_add.target(usual["micro_split"]), rail_add.target(bear["micro_split"])) == (
        Decimal("0.35"), Decimal("0.15"))
    grown, _ = live.apply_add(bear, delta="0.0528", price=10500, at="2026-10-05T00:00:00+00:00", bar_end="b1")
    assert grown["micro_split"]["allocation"] == "0.1500"        # an add still grows the row toward one slot


def test_leader_first_buy_multiplies_the_reduced_size(monkeypatch):
    monkeypatch.setenv("LONG_BEAR_FIRST_BUY_HALF_MARKETS", "KR")   # not a production setting: KR has no index source
    monkeypatch.delenv("LEADER_FIRST_BUY_MARKETS", raising=False)
    _, cash, scenario = _buy(market="KR", leader=(True, 1))
    block = scenario["micro_split"]
    assert block["allocation"] == block["leader_first_buy"]["base"] == "0.1944" and cash == 388_800


# ---------------------------------------------------------------- US buy path

@pytest.mark.parametrize("kwargs,handed", [({}, BEAR), ({"require_micro_plan": True}, None)])   # regular, re-entry v3
def test_us_entry_path_hands_the_index_reading_to_sizing_for_regular_first_buys_only(monkeypatch, kwargs, handed):
    from prism_core import oneil_routing
    from test_reentry_v3_live import ROOT, _load_method

    class Sized(Exception):   # stop right after the sizing call
        pass

    seen = []

    def sizing(agent, **kw):
        seen.append(kw["long_bear"])
        raise Sized

    async def not_routed(*args, **kw):
        return {"handled": False}

    monkeypatch.setattr(live, "prepare_entry", sizing)
    monkeypatch.setattr(oneil_routing, "route_initial", not_routed)
    method = _load_method(ROOT / "prism-us" / "us_stock_tracking_agent.py", "USStockTrackingAgent",
                          "_enter_eligible_candidate", {"asyncio": asyncio, "logger": logging.getLogger(__name__)})

    class Agent:
        def _long_bear_first_buy_input(self):
            return BEAR

    with pytest.raises(Sized):
        asyncio.run(method(Agent(), account={}, state={"report_path": "x.pdf"}, ticker="AAPL", company_name="x",
                           current_price=100.0, scenario={}, analysis_result={}, is_add=False, rebound_pilot=False,
                           entry_cash_amount=None, rank_change_msg="", source_decision_id=None, adjusted_score=7,
                           trigger_type="Gap Up Momentum Top", trigger_info={}, scenario_slot_limit=10,
                           signaled_tickers=set(), effects=None, lock_held=True, **kwargs))
    assert seen == [handed]


def test_the_buy_gates_and_the_kr_tracker_do_not_read_the_rule():
    from test_reentry_v3_live import ROOT
    for path in ("cores/buy_gate.py", "stock_tracking_agent.py", "stock_tracking_enhanced_agent.py",
                 "prism_core/add_plan.py", "prism_core/rail_add.py", "prism_core/reentry_v3_live.py"):
        assert "long_bear" not in (ROOT / path).read_text(encoding="utf-8"), path   # a size rule, never a block
