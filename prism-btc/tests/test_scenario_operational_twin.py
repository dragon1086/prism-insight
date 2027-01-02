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
    return dict(zip(SETTING_KEYS, ("1", "0.9", "5", "2", None, None, None, None, None, None, None), strict=True))


def test_twin_contract_uses_live_arguments_and_rejects_implicit_settings():
    bundle, _ = inputs()
    args = (bundle, "OHLC", 1., 10000.)
    with pytest.raises(ValueError, match="explicit_demo_deployment"):
        contract_for(*args, policy_profile=OPERATIONAL_REPLAY_PROFILE)
    with pytest.raises(ValueError, match="explicit_demo_replay_settings"):
        contract_for(*args, policy_profile=OPERATIONAL_REPLAY_PROFILE,
                     deployment=deployment(dict(observed_settings(), secret="disallowed")))
    incomplete = observed_settings()
    incomplete.pop("BTC_HOLDING_COMPARISON_FRACTION")
    with pytest.raises(ValueError, match="explicit_demo_replay_settings"):
        contract_for(*args, policy_profile=OPERATIONAL_REPLAY_PROFILE, deployment=deployment(incomplete))
    contract = contract_for(*args, deployment=deployment(observed_settings()))
    assert contract["runtime_flags"] == runtime_flags(
        calculated_review=True, entry_contract_enabled=True, convergence_entry_enabled=True)
    assert contract["broker_flags"] == broker_flags(
        calculated_review=True, demo_fee_reference=True, prepared_entry_plans=True)
    assert contract["prepared_reaction_room"] is True
    assert contract["deployment"]["settings"] == observed_settings()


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
        settings["BTC_REGIME_FRAMING"] = "true"
        settings["BTC_FIRST_BREAK_REVIEW"] = "2:0.5"
        start = bundle["start_ms"] // 1000
        settings["BTC_RESIDUAL_PROTECTION_WINDOW"] = f"{start}:{start + 300}"
        settings["BTC_BREAKOUT_SIZE_TRIAL"] = f"{start}:{start + 300}:0.5:0.001"
    kwargs = dict(tape_path=tmp_path/"tape.gz", deployment=deployment(settings))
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
                   policy_profile=OPERATIONAL_REPLAY_PROFILE, deployment=deployment(observed_settings()))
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
    with pytest.raises(ValueError, match="deployment_requires_operational_replay_profile"):
        contract_for(bundle, "OHLC", 1., 10000., policy_profile="current-live-v2", deployment=pin)


@pytest.mark.parametrize("framing", [False, True])
def test_default_twin_draft_select_native_stop_and_settlement(tmp_path, framing):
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
        assert ("review_focus" in ctx) is framing
        assert ("Review emphasis only" in request["system_prompt"]) is framing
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

    settings = observed_settings()
    if framing:
        settings["BTC_REGIME_FRAMING"] = "true"
    kwargs = dict(tape_path=tmp_path/"tape.gz", deployment=deployment(settings))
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


@pytest.mark.parametrize("bad", [None, {"bid": True, "ask": 100.1},
                                 {"bid": 101., "ask": 100.}, {"bid": 99., "ask": 100., "observed_at_ms": 0}])
def test_observed_twin_rejects_missing_or_invalid_book_before_output(tmp_path, bad):
    from tests.test_calculated_observed_data import replay_packet, reseal, write_packet
    bundle, market = inputs(300_000)
    packet = replay_packet(bundle)
    if bad:
        packet["rows"][0]["quote_evidence"].update(bad)
    path, pin = write_packet(tmp_path, reseal(packet))
    with pytest.raises(ValueError, match="observed_bid_ask_required|invalid_observed_book"):
        run_replay(bundle, market, tmp_path/"out", mode="fixture", tape_path=tmp_path/"tape",
                   deployment=deployment(observed_settings()), market_input_mode="observed",
                   observed_packet=path, observed_packet_sha256=pin,
                   model_generator=lambda **kw: pytest.fail("unexpected request"))
    assert not (tmp_path/"out").exists()


def test_observed_twin_replays_original_flat_quote_without_refreshing_age(tmp_path):
    from tests.test_calculated_observed_data import replay_packet, reseal, write_packet
    from tests.test_scenario_calculated_replay import wire
    bundle, market = inputs(300_000)
    packet = replay_packet(bundle)
    row = packet["rows"][0]
    stamp = bundle["start_ms"] + 1000
    row["available_at_ms"] += 20_000
    row["quote_evidence"].update(mark_price=99.75, observed_at_ms=stamp, bid=99.7, ask=99.8)
    path, pin = write_packet(tmp_path, reseal(packet))
    seen = []

    def generate(**req):
        body = restore_model_input(json.loads(req["user_prompt"]))
        ctx = body["contract_context"]
        seen.append((ctx["mark_price"], ctx["limit_price_quotes"]))
        assert not body.get("prepared_entry_plans", {}).get("layouts")
        wait = wire(ctx, "WAIT")
        wait.update(entry_contract=None, thesis_assessment=None, expires_at=ctx["now"]+60)
        return SimpleNamespace(text=json.dumps(dict(wait_proposal=wait, candidates=[],
                                                    no_candidate_reason="Synthetic observation.")))

    kwargs = dict(deployment=deployment(observed_settings()), market_input_mode="observed",
                  observed_packet=path, observed_packet_sha256=pin, tape_path=tmp_path/"tape")
    with network_boundary("frozen") as denied:
        a = run_replay(bundle, market, tmp_path/"one", mode="fixture",
                       model_generator=generate, clock_monotonic=lambda: 0., **kwargs)
        b = run_replay(bundle, market, tmp_path/"two", mode="frozen", **kwargs)
    assert not denied and a["execution_status"] == "COMPLETE"
    assert seen == [(99.75, dict(bid=99.7, ask=99.8, captured_at=stamp/1000))]
    assert a["result_hash"] == b["result_hash"]


def test_observed_quote_never_reaches_order_recheck_or_holding(monkeypatch):
    from analysis.scenario_replay import _ObservedDecisionRuntime
    from live.scenario_runtime import ScenarioRuntime

    ctx = dict(positions=[], pending_entries=[], mark_price=42.)
    monkeypatch.setattr(ScenarioRuntime, "_context", lambda *args, **kwargs: dict(ctx))
    runtime = object.__new__(_ObservedDecisionRuntime)
    runtime.decision_quote = dict(mark_price=41.)
    assert runtime._context({"active": None})["mark_price"] == 41.
    assert runtime._context({"active": None})["mark_price"] == 42.
    for state, field in (({"active": {}}, "positions"), ({"active": None}, "pending_entries")):
        ctx[field] = [{}]
        runtime.decision_quote = dict(mark_price=41.)
        assert runtime._context(state)["mark_price"] == 42.
        ctx[field] = []
        assert runtime._context({"active": None})["mark_price"] == 42.
