"""Native replay shares the live decision wiring without contacting the venue."""
import json
from types import SimpleNamespace

import pytest

from analysis.scenario_replay import contract_for, network_boundary, run_replay
from backtest.scenario_exchange import OfflineBybitSession
from live.scenario_contract import identity_fields
from live.scenario_demo_policy import (
    OPERATIONAL_REPLAY_PROFILE, SETTING_KEYS, broker_flags, runtime_flags,
)
from live.scenario_model_input import restore_model_input
from live.scenario_profit_protection import completed_mark_bar
from tests.test_scenario_replay import inputs


def observed_settings():
    return dict(zip(SETTING_KEYS, ("1", "0.9", "5", "2", None, None, None, None, None), strict=True))


def test_twin_contract_uses_live_arguments_and_rejects_implicit_settings():
    bundle, _ = inputs()
    args = (bundle, "OHLC", 1., 10000.)
    with pytest.raises(ValueError, match="explicit_demo_deployment"):
        contract_for(*args, policy_profile=OPERATIONAL_REPLAY_PROFILE)
    with pytest.raises(ValueError, match="explicit_demo_replay_settings"):
        contract_for(*args, policy_profile=OPERATIONAL_REPLAY_PROFILE,
                     demo_settings=dict(observed_settings(), secret="disallowed"))
    incomplete = observed_settings()
    incomplete.pop("BTC_HOLDING_COMPARISON_FRACTION")
    with pytest.raises(ValueError, match="explicit_demo_replay_settings"):
        contract_for(*args, policy_profile=OPERATIONAL_REPLAY_PROFILE, demo_settings=incomplete)
    contract = contract_for(*args, deployment=deployment(observed_settings()))
    assert contract["runtime_flags"] == runtime_flags(
        calculated_review=True, entry_contract_enabled=True, convergence_entry_enabled=True)
    assert contract["broker_flags"] == broker_flags(
        calculated_review=True, demo_fee_reference=True, prepared_entry_plans=True)
    assert contract["prepared_reaction_room"] is True
    assert contract["demo_settings"] == observed_settings()


def test_twin_mark_endpoint_has_only_completed_exact_candles():
    bundle, market = inputs()
    anchor = bundle["start_ms"]
    session = OfflineBybitSession(start_ms=anchor, mark_history=market.completed_mark_bar)
    broker = SimpleNamespace(_call=lambda name, **kwargs: getattr(session, name)(**kwargs))
    old = completed_mark_bar(broker, {"as_of_ms": anchor})
    market.mark.loc[market.mark.index[-1], "high"] = 10_000
    assert old == completed_mark_bar(broker, {"as_of_ms": anchor})
    with pytest.raises(ValueError, match="future_replay_mark"):
        completed_mark_bar(broker, {"as_of_ms": anchor + 1_800_000})
    market.mark = market.mark.drop(market.mark.index[market.mark.index.asi8 // 1_000_000 == anchor - 60_000])
    with pytest.raises(ValueError, match="candle_incomplete"):
        completed_mark_bar(broker, {"as_of_ms": anchor})


@pytest.mark.parametrize("with_window", [False, True])
def test_operational_twin_runs_native_review_and_frozen_replay(tmp_path, with_window):
    bundle, market = inputs(300_000)

    def wait(**request):
        payload = restore_model_input(json.loads(request["user_prompt"]))
        context = payload["contract_context"]
        schema = request["response_schema"]["properties"]["wait_proposal"]
        branch = next(b for b in schema["anyOf"] if b["properties"]["action"]["enum"] == ["WAIT"])
        values = dict(**identity_fields(context), action="WAIT", confidence=.5,
                      expires_at=context["now"]+60, rationale="Synthetic native fixture.",
                      leverage=10, entries=[], take_profits=[], partial_stops=[], cancel_entry_ids=[],
                      side=None, hard_stop=None, chase=None, recovery=None, review=None,
                      reduce_fraction=None, entry_contract=None, thesis_assessment=None,
                      stop_revision=None, pending_renewal=None)
        return SimpleNamespace(text=json.dumps(dict(wait_proposal={k:values[k] for k in branch["required"]},
                                                   candidates=[], no_candidate_reason="Synthetic native fixture.")))

    settings = observed_settings()
    if with_window:
        settings["BTC_DEMO_OBSERVE_LOSS_STREAK"] = "true"
        settings["BTC_FIRST_BREAK_REVIEW"] = "2:0.5"
        start = bundle["start_ms"] // 1000
        settings["BTC_RESIDUAL_PROTECTION_WINDOW"] = f"{start}:{start + 300}"
        settings["BTC_BREAKOUT_SIZE_TRIAL"] = f"{start}:{start + 300}:0.5:0.001"
    kwargs = dict(tape_path=tmp_path/"tape.gz", deployment=deployment(settings),
                  demo_settings=settings)
    with network_boundary("frozen") as blocked:
        live_style = run_replay(bundle, market, tmp_path/"one", mode="fixture",
                                model_generator=wait, clock_monotonic=lambda:0., **kwargs)
        assert live_style["execution_status"] == "COMPLETE", live_style.get("failure_evidence")
        frozen = run_replay(bundle, market, tmp_path/"two", mode="frozen", **kwargs)
        assert not blocked
    assert live_style["result_hash"] == frozen["result_hash"]
    assert live_style["runtime_event_hash"] == frozen["runtime_event_hash"]
    assert live_style["economic"]["completed_scenarios"] == 0


def test_operational_fresh_replay_requires_explicit_guard_before_output(tmp_path):
    bundle, market = inputs()
    with pytest.raises(ValueError, match="operational_replay_requires_explicit_model_guard"):
        run_replay(bundle, market, tmp_path/"untouched", mode="fresh", tape_path=tmp_path/"unused",
                   policy_profile=OPERATIONAL_REPLAY_PROFILE, demo_settings=observed_settings())
    assert not (tmp_path/"untouched").exists()


@pytest.mark.parametrize("value,expected", [(None, False), ("false", False), ("invalid", False), ("true", True)])
def test_streak_setting_is_explicit_in_operational_twin(value, expected):
    from live.scenario_demo_policy import decision_protection_options
    settings = observed_settings()
    settings["BTC_DEMO_OBSERVE_LOSS_STREAK"] = value
    assert decision_protection_options(settings)["observe_loss_streak"] is expected


def deployment(settings):
    from analysis.scenario_replay import ROOT
    from analysis.scenario_twin import source_digest
    return dict(head="1"*40, source=source_digest(ROOT), schedule="2"*64, settings=settings)


def test_default_twin_rejects_drift_before_writing(tmp_path):
    bundle, market = inputs()
    pin = deployment(observed_settings())
    with pytest.raises(ValueError, match="demo_source_mismatch"):
        run_replay(bundle, market, tmp_path/"run", mode="fixture", tape_path=tmp_path/"tape",
                   model_generator=lambda **kw: pytest.fail("model called"), deployment=dict(pin, source="0"*64))
    assert not list(tmp_path.iterdir())
    with pytest.raises(ValueError, match="demo_settings_mismatch"):
        contract_for(bundle, "OHLC", 1., 10000., deployment=pin,
                     demo_settings=dict(observed_settings(), BTC_FIRST_BREAK_REVIEW="2:0.5"))


def test_default_twin_draft_select_native_stop_and_settlement(tmp_path):
    from backtest.scenario_tape import digest
    from tests.test_scenario_calculated_replay import wire
    from tests.test_scenario_review_guard import model_receipt_hash

    bundle, market = inputs(300_000)
    for frame in (market.source, market.mark):
        frame.loc[frame.index[-3]:, ["low", "close"]] = 95.
    bundle["data_hash"] = digest(market.manifest())
    phases = []

    def generate(**request):
        payload = restore_model_input(json.loads(request["user_prompt"]))
        ctx = payload["contract_context"]
        if "selection_token" in request["response_schema"]["properties"]:
            phases.append("SELECT")
            candidate = next(x for x in payload["calculated_candidates"]["candidates"] if x["eligible"])
            response = dict(selection_token=f"{candidate['id']}:{model_receipt_hash(candidate)}",
                            rationale="Synthetic selection.")
        else:
            phases.append("DRAFT")
            layout = next(x for x in payload["prepared_entry_plans"]["layouts"]
                          if x["side"] == "LONG" and x["entry_kind"] == "CURRENT_LIMIT")
            wait, entry = wire(ctx, "WAIT"), wire(ctx, "OPEN")
            for plan in (wait, entry):
                plan.update(expires_at=ctx["now"] + 60, entry_contract=None, thesis_assessment=None)
            entry.update(
                hard_stop=layout["hard_stop"], take_profits=layout["take_profits"],
                entries=[dict(id=layout["id"], price=layout["entry_price"],
                              allocation_fraction=.5, trigger_price=None)],
                entry_readiness=dict(status="SUPPORTED_NOW", reason="Synthetic trigger."),
                entry_contract=dict(version=2, regime="TREND", premise="Synthetic trend.",
                    goal=dict(mode="NO_MA_BOUND", reference=None),
                    explicit_failure=dict(source="MARK_PRICE", operator="le",
                                          price=layout["hard_stop"], minimum_observations=2)))
            response = dict(wait_proposal=wait, candidates=[entry], no_candidate_reason="")
        return SimpleNamespace(text=json.dumps(response))

    kwargs = dict(tape_path=tmp_path/"tape.gz", deployment=deployment(observed_settings()))
    with network_boundary("frozen") as denied:
        recorded = run_replay(bundle, market, tmp_path/"record", mode="fixture",
                              model_generator=generate, clock_monotonic=lambda: 0., **kwargs)
        replay = run_replay(bundle, market, tmp_path/"verify", mode="frozen", **kwargs)
    assert not denied and phases == ["DRAFT", "SELECT"]
    assert replay["result_hash"] == recorded["result_hash"]
    assert replay["contract"]["policy_profile"] == OPERATIONAL_REPLAY_PROFILE
    assert replay["protection_outcomes"]["confirmed"] > 0
    assert replay["economic"]["completed_scenarios"] == replay["economic"]["losses"] == 1
    assert replay["economic"]["open_quantity"] == replay["economic"]["pending_intents"] == 0


def test_twin_rejects_sparse_or_duplicate_runner_jobs():
    from analysis.scenario_twin import check_schedule
    decision = ("*/5 * * * * python -m live.scenario_runner --execute --calculated-review "
                "--entry-contract --prepared-entry-plans --demo-fee-reference")
    protection = "* * * * * python -m live.scenario_runner --protect-only"
    cron = decision + "\n" + protection
    check_schedule(cron)
    for bad in (decision, cron.replace("*/5", "*/10"), cron + "\n" + decision,
                cron.replace("--entry-contract", "")):
        with pytest.raises(ValueError, match="demo_schedule_mismatch"):
            check_schedule(bad)
