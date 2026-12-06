"""Leader first buy (KR, top KOSPI market caps): rank, doubled first leg, ledger record, unchanged adds."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from prism_core import leader_first_buy as leader
from prism_core import micro_split_live as live
from prism_core.loop_row_split import row_ledger_quantity
from prism_core.order_budget import whole_share_quantity
from prism_core.slot_weight import slot_fraction
from test_micro_split_live import _FakeTrading, _FrozenDateTime, _agent

MARKETS = {"A": "KOSPI", "B": "KOSDAQ", "C": "KOSPI", "D": "KOSPI", "E": "KOSPI"}
TOP, OTHER, UNKNOWN = (True, 1), (False, 37), (None, None)
SWITCHES = ("LEADER_FIRST_BUY_MARKETS", "LEADER_FIRST_BUY_TOP_N", "LEADER_FIRST_BUY_FACTOR",
            "LEADER_FIRST_BUY_MAX_SLOTS")


@pytest.fixture(autouse=True)
def _production_defaults(monkeypatch):
    import observability.b3_ae_capture as capture
    monkeypatch.setattr(capture, "datetime", _FrozenDateTime)   # the fixture bars never go stale
    for name in SWITCHES:  # the root conftest turns the rule off for every other test
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def live_on(monkeypatch):
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ADDS_ENABLED", "true")
    monkeypatch.delenv("MICRO_SPLIT_LIVE_MARKETS", raising=False)


# ---------------------------------------------------------------- rank

def test_rank_counts_kospi_names_only():
    caps = {"A": 400.0, "B": 900.0, "C": 150.0, "D": 100.0, "E": float("nan")}
    assert leader.leader_rank("A", caps, MARKETS) == (True, 1)
    assert leader.leader_rank("C", caps, MARKETS) == (True, 2)       # the larger KOSDAQ name is not ranked
    assert leader.leader_rank("D", caps, MARKETS) == (False, 3)
    assert leader.leader_rank("B", caps, MARKETS) == (False, None)   # KOSDAQ: known, never a leader
    assert leader.leader_rank("D", caps, MARKETS, 3) == (True, 3)
    assert leader.leader_rank("C", pd.Series(caps), MARKETS) == (True, 2)   # the KIS master column


def test_rank_ties_missing_caps_and_master_failure_stay_unknown():
    assert leader.leader_rank("C", {"A": 300, "C": 300, "D": 100}, MARKETS) == (True, 1)   # tie inside the top 2
    assert leader.leader_rank("C", {"A": 400, "C": 150, "D": 150}, MARKETS) == (None, 2)   # tie across the boundary
    assert leader.leader_rank("A", {"A": 400, "C": 150, "D": 150}, MARKETS) == (True, 1)
    assert leader.leader_rank("E", {"A": 400, "C": 150, "D": 150, "E": 100}, MARKETS) == (False, 4)
    for caps, markets in ((None, MARKETS), ({"A": 1}, None),                  # master download failed
                          ({"C": 5}, MARKETS), ({"A": float("nan"), "C": 5}, MARKETS), ({"A": 0, "C": 5}, MARKETS)):
        assert leader.leader_rank("A", caps, markets) == UNKNOWN
    assert leader.leader_rank("999999", {"A": 1}, MARKETS) == UNKNOWN         # not in the master


def test_switch_defaults_and_bad_values(monkeypatch):
    assert (leader.markets(), leader.top_n(), leader.factor(), leader.max_slots()) == ({"KR"}, 2, 2.0, 2.0)
    for name, value in zip(SWITCHES[1:], ("x", "-1", "nan")):
        monkeypatch.setenv(name, value)
    assert (leader.top_n(), leader.factor(), leader.max_slots()) == (2, 2.0, 2.0)
    monkeypatch.setenv("LEADER_FIRST_BUY_MARKETS", " ")
    assert leader.markets() == set() and leader.first_buy_size("0.35", "KR", *TOP) is None


# ---------------------------------------------------------------- first-leg size

def _buy(rank=TOP, market="KR", scenario=None, unit=1_000_000, agent=None, **kwargs):
    """A B3 first size of 0.7777 at 10,000 won (tests/test_micro_split_live._agent)."""
    return live.prepare_entry(
        agent or _agent(market), market=market, ticker="005930", current_price=10000,
        scenario=dict({"stop_loss": 9300, "sector": "IT"}, **(scenario or {})), decision_ref="report:x.pdf",
        account={"buy_amount_krw": unit, "buy_amount_usd": unit}, leader=rank, **kwargs)


def test_leader_first_buy_doubles_the_first_leg_and_records_it(live_on):
    plan, cash, scenario = _buy()
    block = scenario["micro_split"]
    assert plan["initial_nominal"] == "0.7777" and cash == 1_555_400               # 2 x 777,700
    assert block["leader_first_buy"] == {
        "applied": True, "rank": 1, "reason": "LEADER_FIRST_BUY", "base": "0.7777", "extra": "0.7777",
        "sized": "1.5554", "factor": "2.0", "max_slots": "2.0"}
    # The plan allocation stays the add basis; the extra sits on the first leg and every money view counts it.
    assert block["allocation"] == block["legs"][0]["allocation"] == "0.7777"
    assert block["legs"][0]["extra_allocation"] == "0.7777"
    assert slot_fraction(scenario) == pytest.approx(1.5554) and live.used_slots([scenario]) == pytest.approx(1.5554)
    assert row_ledger_quantity(scenario) == 155 == whole_share_quantity(cash, 10000)
    assert live.display(scenario) == "비중 156%"
    assert "1슬롯의 156%로 시작 (코스피 시가총액 1위 첫 매수 2배, 78%에서 상향)" in live.entry_message_block(scenario, "KR")[0]
    assert "initial 156% (leader first buy x2 of 78%)" in live.journal_position_line(scenario)


def test_other_names_and_unknown_rank_keep_the_usual_size(live_on):
    _, usual_cash, usual = _buy(rank=None)                       # outside the rule's scope: nothing recorded
    assert usual_cash == 777_700 and "leader_first_buy" not in usual["micro_split"]
    for rank, record in ((OTHER, {"applied": False, "rank": 37, "reason": "LEADER_FIRST_BUY"}),
                         (UNKNOWN, {"applied": None, "rank": None, "reason": "LEADER_FIRST_BUY"}),   # MISSING stays None
                         ((None, 2), {"applied": None, "rank": 2, "reason": "LEADER_FIRST_BUY"})):
        _, cash, scenario = _buy(rank)
        block = scenario["micro_split"]
        assert cash == usual_cash and block.pop("leader_first_buy") == record
        assert block == usual["micro_split"] and slot_fraction(scenario) == pytest.approx(0.7777)


def test_adds_reentries_us_and_the_switch_are_unchanged(live_on, monkeypatch):
    for kwargs in (dict(scenario={"reentry": {"version": "reentry_v3"}}),      # rule-approved re-entry (score_exempt)
                   dict(pyramid_row={"entry_no": 2}),                           # an add row
                   dict(market="US")):                                          # no US rule
        _, cash, scenario = _buy(**kwargs)
        _, usual_cash, usual = _buy(rank=None, **kwargs)
        assert cash == usual_cash and scenario["micro_split"] == usual["micro_split"]
        assert "leader_first_buy" not in scenario["micro_split"]
    monkeypatch.setenv("LEADER_FIRST_BUY_MARKETS", "")                           # rollback switch
    _, cash, scenario = _buy()
    assert cash == 777_700 and "leader_first_buy" not in scenario["micro_split"]
    monkeypatch.setenv("LEADER_FIRST_BUY_MARKETS", "KR")
    monkeypatch.setenv("LEADER_FIRST_BUY_FACTOR", "1")                           # a factor of 1 configures it off
    _, cash, scenario = _buy()
    assert cash == 777_700 and scenario["micro_split"]["leader_first_buy"]["applied"] is False


def test_half_size_entry_times_two_is_the_usual_size(live_on):
    """The 2026-12-03 extended-breakout half and the leader factor multiply: 0.5 x 2."""
    agent = _agent()
    agent._buy_risk_inputs = {"005930": {"high52": 9000}}   # 11% above the confirmed 52-week high
    _, cash, scenario = _buy(agent=agent, scenario={"_deterministic_market_regime": "strong_bull",
                                                    "target_provenance": {"source_type": "oneil_breakout"}})
    block = scenario["micro_split"]
    assert block["breakout_size"]["sized"] == block["allocation"] == "0.3888"
    assert (block["leader_first_buy"]["base"], block["leader_first_buy"]["sized"]) == ("0.3888", "0.7776")
    assert cash == 777_600   # the usual 777,700 less the half's rounding


def test_budget_floor_is_the_existing_whole_share_rule(live_on):
    """No new cash logic: the doubled amount is a strict budget, floored to whole shares or blocked below one."""
    from stock_tracking_agent import StockTrackingAgent

    _, cash, scenario = _buy(unit=12_000)
    assert cash == 18_664 and whole_share_quantity(cash, 10000) == 1
    assert StockTrackingAgent._pilot_broker_budget_block(scenario, cash, 10000) is None
    _, cash, scenario = _buy(unit=5_000)
    assert cash == 7_777
    assert StockTrackingAgent._pilot_broker_budget_block(scenario, cash, 10000)["reason_code"] == (
        "micro_split_budget_below_one_share")


def test_row_cost_cap_is_one_plan_slot_plus_the_extra_within_max_slots(live_on, monkeypatch):
    _, _, scenario = _buy()
    full, _ = live.apply_add(scenario, delta="0.2223", price=10400, at="t", bar_end="b1")
    assert slot_fraction(full) == pytest.approx(1.7777) and live.display(full) == "비중 178% (156%→178%)"
    with pytest.raises(ValueError, match="exceed one slot"):   # the plan slot is still the add cap
        live.apply_add(full, delta="0.05", price=10400, at="t", bar_end="b2")
    monkeypatch.setenv("LEADER_FIRST_BUY_FACTOR", "5")         # 0.7777 x 4 would pass two slots: clipped
    _, cash, scenario = _buy()
    assert scenario["micro_split"]["leader_first_buy"]["extra"] == "1.0000" and cash == 1_777_700
    full, _ = live.apply_add(scenario, delta="0.2223", price=10400, at="t", bar_end="b1")
    assert slot_fraction(full) == pytest.approx(2.0)
    monkeypatch.setenv("LEADER_FIRST_BUY_MAX_SLOTS", "1.5")
    assert _buy()[2]["micro_split"]["leader_first_buy"]["extra"] == "0.5000"


# ---------------------------------------------------------------- adds after a doubled first leg

RAW_PLAN = {"thesis_check": "intact", "scenarios": [
    {"id": "b1", "type": "breakout", "trigger": {"price_above": 10500}, "target_allocation": 0.90},
    {"id": "b2", "type": "breakout", "trigger": {"price_above": 10800}, "target_allocation": 1.00}]}


def _without_leader(block):
    plain = json.loads(json.dumps(block))
    plain.pop("leader_first_buy")
    plain["legs"][0].pop("extra_allocation")
    return plain


def test_add_plan_record_is_the_same_as_on_a_usual_row(live_on):
    """What the add worker reads (allocation, legs, add_plan) does not know about the doubled first leg."""
    _, _, usual = _buy(rank=None, scenario={"add_plan": RAW_PLAN})
    _, _, doubled = _buy(scenario={"add_plan": RAW_PLAN})
    assert [s["target_allocation"] for s in usual["micro_split"]["add_plan"]["scenarios"]] == ["0.90", "1.00"]
    assert _without_leader(doubled["micro_split"]) == usual["micro_split"]
    from prism_core import add_plan, rail_add
    state = lambda block: dict(allocation=block["allocation"], legs=block["legs"])  # noqa: E731 - b3_ae_worker._plan_step
    assert state(_without_leader(doubled["micro_split"])) == state(usual["micro_split"])
    assert add_plan.weighted_entry(doubled["micro_split"]["legs"]) == add_plan.weighted_entry(usual["micro_split"]["legs"])
    assert rail_add.target(doubled["micro_split"]) == rail_add.target(usual["micro_split"])


def _add_order(tmp_path, monkeypatch, name, block, held):
    """Run one plan add (0.5 -> 0.8 at 10,200) on a KR row whose broker holding is ``held`` shares."""
    from observability import events
    from prism_core import execution_service

    class _Held(_FakeTrading):
        def get_holding_quantity_checked(self, symbol):
            return held

    block["add_plan"] = {"plan_hash": "ph", "status": "ACTIVE", "valid_for": "2026-10-05"}
    conn = sqlite3.connect(tmp_path / f"{name}.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE stock_holdings (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                 "account_key TEXT, scenario TEXT, buy_price REAL, stop_loss REAL)")
    conn.execute("INSERT INTO stock_holdings VALUES (7, 'ABC', 'Abc', 'acc', ?, 10000, 9300)",
                 (json.dumps({"micro_split": block}),))
    conn.commit()
    agent = SimpleNamespace(conn=conn, cursor=conn.cursor(), db_path=str(tmp_path / f"{name}.sqlite"),
                            account_configs=[{"account_key": "acc", "name": "primary"}],
                            _set_active_account=lambda account: None, message_queue=[], _msg_types=[])
    emitted = []
    monkeypatch.setattr(events, "emit_event", lambda event, **kw: emitted.append(kw["attributes"]))
    monkeypatch.setattr(execution_service.ExecutionService, "domestic", _Held, raising=False)
    _FakeTrading.calls.clear()
    result = asyncio.run(live.execute_add(
        agent, market="KR", now="t1",
        campaign={"position_id": "legacy:KR:7", "account_key": "acc", "symbol": "ABC", "campaign_id": "c1"},
        decision={"target_allocation": "0.8", "price": 10200, "bar_end": "add-plan:2026-10-05:b1",
                  "add_plan": {"plan_hash": "ph", "scenario_id": "b1", "scenario_type": "breakout",
                               "session": "2026-10-05"}}))
    stored = json.loads(conn.execute("SELECT scenario FROM stock_holdings WHERE id=7").fetchone()[0])
    return result, list(_FakeTrading.calls), stored, emitted[-1], agent.message_queue


def _entry(extra=None):
    lead = extra and {"applied": True, "rank": 1, "reason": "LEADER_FIRST_BUY", "base": "0.5", "extra": extra,
                      "sized": "1.0", "factor": "2.0", "max_slots": "2.0"}
    return live.entry_record(plan={"initial_nominal": "0.5", "policy_version": "v3", "plan_hash": "h",
                                   "entry_reference": 10000}, unit_amount=1_000_000, market="KR", entered_at="t0",
                             leader=lead)


@pytest.mark.parametrize("usual_held,doubled_held", [
    (("HELD", 50), ("HELD", 100)),           # fill to the plan allocation: the extra 50 shares are not counted
    (("UNKNOWN", None), ("UNKNOWN", None)),  # unknown holding: the plan delta
])
def test_add_after_a_doubled_first_leg_orders_the_usual_amount(live_on, monkeypatch, tmp_path, usual_held,
                                                               doubled_held):
    usual, usual_calls, _, _, _ = _add_order(tmp_path, monkeypatch, "usual", _entry(), usual_held)
    result, calls, stored, event, messages = _add_order(tmp_path, monkeypatch, "doubled", _entry("0.5"), doubled_held)
    assert result["status"] == usual["status"] == "EXECUTED"
    assert calls[0]["buy_amount"] == usual_calls[0]["buy_amount"] == (290_000 if usual_held[1] else 300_000)
    block = stored["micro_split"]
    assert block["allocation"] == "0.8" and block["legs"][1]["allocation"] == "0.3"    # the usual plan step
    assert slot_fraction(stored) == pytest.approx(1.3)                                # cost: plan 0.8 + extra 0.5
    assert (event["allocation_before"], event["allocation_after"]) == (0.5, 0.8)
    assert "비중: 100% → 130%" in messages[0]
    # cost-weighted entry over what was really bought: 1.0 slot at 10,000 and 0.3 at 10,200
    assert live.exit_basis(sqlite3.connect(tmp_path / "doubled.sqlite").cursor(), "KR", [7], "{}")[0] == pytest.approx(
        1.3 / (1.0 / 10000 + 0.3 / 10200))


def test_one_share_floor_allows_the_doubled_row_up_to_its_own_cap(live_on, monkeypatch, tmp_path):
    """A plan step below one share: one share is allowed while the ticker stays within one slot plus the extra."""
    block = _entry("0.5")
    block["unit_amount"] = "20000"   # a 0.3 step = 6,000 won < one 10,200-won share
    result, calls, _, event, _ = _add_order(tmp_path, monkeypatch, "floor", block, ("HELD", 1))
    assert event["cash_basis"] == "one_share_floor" and calls[0]["buy_amount"] == 10_200   # 2 shares <= 30,000
    result, calls, _, event, _ = _add_order(tmp_path, monkeypatch, "over", dict(block), ("HELD", 2))
    assert calls == [] and result["broker"]["reason_code"] == "micro_split_add_below_one_share"   # 3 shares > 30,000


# ---------------------------------------------------------------- KR agent input

def test_kr_agent_reads_the_rank_once_and_keeps_failures_unknown(live_on, monkeypatch):
    from cores import kis_market_snapshot
    from stock_tracking_agent import StockTrackingAgent

    calls = []
    master = SimpleNamespace(cap_df=pd.DataFrame({"시가총액": {"005930": 400.0, "000660": 150.0, "373220": 90.0,
                                                               "247540": 500.0}}),
                             markets={"005930": "KOSPI", "000660": "KOSPI", "373220": "KOSPI", "247540": "KOSDAQ"})
    monkeypatch.setattr(kis_market_snapshot, "fetch_kis_master_data", lambda **kw: calls.append(kw) or master)
    agent = SimpleNamespace()
    read = lambda ticker: StockTrackingAgent._leader_first_buy_input(agent, ticker)  # noqa: E731
    assert [read(t) for t in ("005930", "000660", "373220", "247540")] == [(True, 1), (True, 2), (False, 3),
                                                                           (False, None)]
    assert calls == [{"timeout": 10}]                                  # one master download per process

    def broken(**kw):
        raise RuntimeError("master down")
    monkeypatch.setattr(kis_market_snapshot, "fetch_kis_master_data", broken)
    assert StockTrackingAgent._leader_first_buy_input(SimpleNamespace(), "005930") == UNKNOWN
    monkeypatch.setenv("LEADER_FIRST_BUY_MARKETS", "")                 # switch off: no download, out of scope
    assert StockTrackingAgent._leader_first_buy_input(SimpleNamespace(), "005930") is None
    monkeypatch.setenv("LEADER_FIRST_BUY_MARKETS", "KR")
    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "false")            # legacy full-slot entries are not resized
    assert StockTrackingAgent._leader_first_buy_input(SimpleNamespace(), "005930") is None


@pytest.mark.parametrize("require_micro_plan,handed", [(False, (True, 1)), (True, None)])   # regular buy, re-entry v3
def test_kr_entry_path_hands_the_rank_to_sizing_for_regular_first_buys_only(monkeypatch, require_micro_plan, handed):
    from prism_core.isolated_strategy_effects import EffectsFailure
    from test_reentry_v3_live import ROOT, _base_ns, _load_method

    class Sized(EffectsFailure):   # re-raised by the entry body: stop right after the sizing call
        pass

    seen = []

    def sizing(agent, **kwargs):
        seen.append(kwargs["leader"])
        raise Sized

    monkeypatch.setattr(live, "prepare_entry", sizing)
    method = _load_method(ROOT / "stock_tracking_enhanced_agent.py", "EnhancedStockTrackingAgent",
                          "_enter_eligible_candidate", dict(_base_ns(), asyncio=asyncio))

    class Agent:
        active_account = {"account_key": "acc", "buy_amount_krw": 1_000_000}

        async def _refresh_buy_boundary(self, *args, **kwargs):
            return 10000

        def _leader_first_buy_input(self, ticker):
            return (True, 1)

    with pytest.raises(Sized):
        asyncio.run(method(Agent(), ticker="005930", company_name="x", current_price=10000, scenario={},
                           analysis_result={}, buy_score=7, min_score=5, is_add=False, rebound_pilot=False,
                           entry_cash_amount=None, rank_change_msg="", source_decision_id=None, sector="x",
                           buy_gate={}, effects=None, lock_held=True, require_micro_plan=require_micro_plan))
    assert seen == [handed]
    us = (ROOT / "prism-us" / "us_stock_tracking_agent.py").read_text(encoding="utf-8")
    assert "leader_first_buy" not in us and "leader=" not in us   # the US tracker never passes a rank
