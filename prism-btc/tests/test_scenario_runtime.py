import json
import sqlite3

import pytest

from live.scenario_runtime import REQUIRED_CAPABILITIES, ScenarioRuntime


class Broker:
    environment = "demo"
    lane = "MAIN"
    capabilities = REQUIRED_CAPABILITIES

    def __init__(self):
        self.reconciles = 0
        self.executed = []
        self.evidence = {}
        self.fail = False
        self.ctx = dict(account_version="1", legacy_fenced=False, protection_ok=True,
            new_risk_blocked=False, day="2026-10-03", day_start_equity=10000,
            daily_net_pnl=0, initial_equity=10000, positions=[], pending_entries=[],
            previous_hard_stop=None, realized_loss=0, fees_paid=0, funding_paid=0,
            estimated_cost_rate=.002, slippage_bps=10, mark_price=100)

    def context(self):
        return dict(self.ctx)

    def reconcile(self):
        self.reconciles += 1
        return self.evidence

    def execute(self, payload, ident):
        self.executed.append(ident)
        if self.fail:
            raise TimeoutError("accepted_then_timeout")


def proposal(_snapshot, ctx):
    return dict(schema_version=1, scenario_id=ctx["scenario_id"] or "scenario-1",
        revision=ctx["revision"]+1, input_id=ctx["input_id"], action_id="action-1",
        action="OPEN", side="LONG", confidence=.5, expires_at=ctx["now"]+90,
        hard_stop=90, entries=[dict(id="e1", price=100, quantity=1)],
        take_profits=[dict(id="tp1", price=120, fraction=.5)], partial_stops=[],
        chase=dict(max_bps=10, max_reprices=1), rationale="test", leverage=10)


def wait_proposal(s, c, **changes):
    result = dict(proposal(s, c), action="WAIT", entries=[], take_profits=[], **changes)
    for key in ("hard_stop", "side", "chase"):
        result.pop(key)
    return result


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "runtime.db"
    broker = Broker()
    now = [1800000000.]
    runtime = ScenarioRuntime(sqlite3.connect(path), broker, proposal,
        lambda: {"valid": True, "as_of_ms": now[0]*1000}, clock=lambda: now[0])
    return runtime, broker, now, path


def terminal():
    return dict(intent_id="action-1", terminal=True, protection_ok=True,
        orders_reconciled=True, executions_complete=True, execution_ids=["fill-1"], filled_quantity=1)


def settlement(**overrides):
    value = dict(scenario_id="scenario-1", flat_confirmed=True, orders_terminal=True,
        executions_complete=True, fees_complete=True, funding_complete=True,
        execution_ids=["fill-1", "exit-1"], gross_pnl=-10, fees=1, funding_net=-1, net_pnl=-12)
    return dict(value, **overrides)


def test_unknown_submission_survives_restart_without_resubmit(setup):
    r, b, now, path = setup
    b.fail = True
    assert r.tick()["reason"] == "submission_unknown"
    r.conn.close()
    now[0] += 300
    restarted = ScenarioRuntime(sqlite3.connect(path), b, proposal, lambda: {}, clock=lambda: now[0])
    assert restarted.tick()["status"] == "intent_pending"
    assert b.executed == ["action-1"]


@pytest.mark.parametrize('message,expected', [
    ('exact_order_not_found_or_ambiguous', 'exact_order_not_found_or_ambiguous'),
    ('secret from exchange', 'other'),
])
def test_pending_execution_diagnostic_is_allowlisted(setup, message, expected):
    from live.scenario_broker import BrokerNotReady
    r, b, _, _ = setup
    def execute(payload, ident):
        b.executed.append(ident)
        raise BrokerNotReady(message)
    b.execute = execute
    result = r.tick()
    assert result['reason'] == 'submission_unknown'
    assert result['execution_diagnostic'] == expected
    saved = r.conn.execute('SELECT outcome FROM llm_scenario_decisions ORDER BY slot DESC LIMIT 1').fetchone()
    assert json.loads(saved[0])['execution_diagnostic'] == expected
    assert r.conn.execute("SELECT status FROM llm_scenario_intents WHERE id='action-1'").fetchone() == ('PENDING',)
    assert b.executed == ['action-1']


@pytest.mark.parametrize("action", ["EXIT", "ADJUST"])
@pytest.mark.parametrize("known_pending", [True, False])
def test_acknowledged_management_cancellation_is_pending_not_unknown(setup, action, known_pending):
    from live.scenario_broker import BrokerCancellationPending, BrokerNotReady
    r,b,now,_=setup
    assert r.tick()["status"] == "intent_pending"
    b.ctx["positions"]=[dict(price=100,quantity=1)]
    b.evidence=dict(intents=[terminal()])
    now[0]+=300
    r.propose=lambda s,c: (dict(wait_proposal(s,c),action="EXIT",action_id="action-2")
                          if action == "EXIT" else dict(proposal(s,c),action=action,action_id="action-2",entries=[]))
    def execute(payload, ident):
        raise (BrokerCancellationPending if known_pending else BrokerNotReady)("cancel_not_confirmed")
    b.execute=execute
    result=r.tick()
    assert result["status"] == "intent_pending"
    assert result["reason"] == ("awaiting_cancellation" if known_pending else "submission_unknown")
    assert r.conn.execute("SELECT status FROM llm_scenario_intents WHERE id='action-2'").fetchone() == ("PENDING",)


def test_adjust_with_new_entry_does_not_reclassify_cancellation(setup):
    from live.scenario_broker import BrokerCancellationPending
    r, b, now, _ = setup
    assert r.tick()["status"] == "intent_pending"
    b.ctx["positions"] = [dict(price=100, quantity=1)]
    b.evidence = dict(intents=[terminal()])
    now[0] += 300
    r.propose = lambda s, c: dict(proposal(s, c), action="ADJUST", action_id="action-2")
    def execute(payload, ident):
        raise BrokerCancellationPending("cancel_not_confirmed")
    b.execute = execute
    result = r.tick()
    assert result["reason"] == "submission_unknown"
    assert r.conn.execute("SELECT status FROM llm_scenario_intents WHERE id='action-2'").fetchone() == ("PENDING",)


@pytest.mark.parametrize("batch_status,expected", [
    ("REJECTED_TARGET_PREWRITE", "target_revision_rejected"),
    ("ABORTED", "submission_unknown"),
    (None, "submission_unknown"),
])
def test_target_preflight_reports_rejection_only_with_durable_no_write_proof(setup,batch_status,expected):
    from live.scenario_broker import BrokerTargetPreflightRejected
    r,b,now,_=setup
    notices=[]
    r._notice=lambda ident,event: notices.append(event) or True
    assert r.tick()["status"]=="intent_pending"
    b.ctx["positions"]=[dict(price=100,quantity=1)]
    b.evidence=dict(intents=[terminal()])
    now[0]+=300
    r.propose=lambda s,c:dict(proposal(s,c),action="ADJUST",action_id="action-2",entries=[])
    def execute(payload,ident):
        if batch_status is not None:
            from live.scenario_execution import target_rejection_status
            r.conn.execute("CREATE TABLE IF NOT EXISTS llm_scenario_execution_batches(intent_id TEXT PRIMARY KEY,status TEXT)")
            stored=target_rejection_status(payload) if batch_status=="REJECTED_TARGET_PREWRITE" else batch_status
            r.conn.execute("INSERT INTO llm_scenario_execution_batches VALUES(?,?)",(ident,stored))
            r.conn.commit()
        raise BrokerTargetPreflightRejected("exit_decision_targets_missing")
    b.execute=execute
    notices.clear()
    result=r.tick()
    assert result["reason"]==expected
    assert any(event["kind"]=="PENDING" for event in notices)==(batch_status!="REJECTED_TARGET_PREWRITE")


def test_intent_is_committed_before_submit(setup):
    r, b, _, path = setup
    def execute(payload, ident):
        with sqlite3.connect(path) as other:
            assert other.execute("SELECT status FROM llm_scenario_intents WHERE id=?", (ident,)).fetchone() == ("PENDING",)
    b.execute = execute
    assert r.tick()["status"] == "intent_pending"


def test_plan_notice_distinguishes_held_quantity_from_requested_addition(setup):
    r,b,now,_=setup
    notices=[]
    r._notice=lambda ident,event: notices.append(event) or True
    assert r.tick()["status"] == "intent_pending"
    first=next(x for x in notices if x["kind"]=="PLAN")
    assert first["plan_action"] == "OPEN"
    assert first["quantity"] == 1 and first["before_quantity"] == 0
    assert first["scenario_initial_equity"] == 10000
    b.ctx["positions"]=[dict(price=100,quantity=1)]
    b.evidence=dict(intents=[terminal()])
    now[0]+=300
    r.propose=lambda s,c: dict(proposal(s,c),action="ADJUST",action_id="action-2",entries=[],hard_stop=95)
    assert r.tick()["status"] == "intent_pending"
    last=[x for x in notices if x["kind"]=="PLAN"][-1]
    assert last["quantity"] == 0 and last["before_quantity"] == 1
    assert last["before_hard_stop"] == 90 and last["hard_stop"] == 95
    assert last["reference_entry_price"] == 100


def test_slot_claim_blocks_second_runtime_during_llm(setup):
    r, b, now, path = setup
    other = ScenarioRuntime(sqlite3.connect(path), b, proposal, lambda: {}, clock=lambda: now[0])
    def model(s, ctx):
        assert other.tick()["status"] == "duplicate_slot"
        return wait_proposal(s, ctx)
    r.propose = model
    assert r.tick()["status"] == "wait"
    assert other.tick()["status"] == "duplicate_slot"


def test_account_change_while_llm_runs_rejects_proposal(setup):
    r, b, _, _ = setup
    def model(s, ctx):
        b.ctx["account_version"] = "2"
        return proposal(s, ctx)
    r.propose = model
    assert r.tick()["status"] == "stale_proposal"
    assert not b.executed


@pytest.mark.parametrize("change", [{"environment": "live"}, {"lane": "SWING"}, {"capabilities": set()}])
def test_capability_and_demo_fence_keeps_protection(setup, change):
    r, b, _, _ = setup
    for key, value in change.items():
        setattr(b, key, value)
    assert r.tick()["status"] == "execution_disabled"
    assert b.reconciles == (1 if "capabilities" in change else 0)
    assert not b.executed


def test_legacy_and_protection_fences(setup):
    r, b, _, _ = setup
    b.ctx["legacy_fenced"] = True
    assert r.tick()["status"] == "fenced"
    b.ctx.update(legacy_fenced=False, protection_ok=False)
    assert r.tick()["status"] == "fenced"
    assert b.reconciles == 2


def test_llm_failure_preserves_slot_and_protection(setup):
    r, b, _, _ = setup
    r.propose = lambda *_: (_ for _ in ()).throw(TimeoutError())
    assert r.tick()["status"] == "blocked"
    assert r.tick()["status"] == "duplicate_slot"
    assert b.reconciles == 2


@pytest.mark.parametrize("stage", ["initial_reconcile", "snapshot_collection",
    "snapshot_validation", "snapshot_persist", "proposal_call", "proposal_persist",
    "post_model_reconcile", "validation", "execution"])
def test_generic_failure_records_fixed_stage_without_exception_data(setup, monkeypatch, stage):
    import json
    import live.scenario_runtime as module
    r, b, _, _ = setup
    def fail(*_args, **_kwargs):
        raise ValueError("private account or transport data")
    if stage == "initial_reconcile":
        b.reconcile = fail
    elif stage == "snapshot_collection":
        r.snapshot = fail
    elif stage == "snapshot_validation":
        r.snapshot = lambda: {"valid": False, "error": "private account data"}
    elif stage in {"snapshot_persist", "proposal_persist"}:
        # Non-serializable optional data exercises audit persistence, not orders.
        if stage == "snapshot_persist":
            r.snapshot = lambda: {"valid": True, "as_of_ms": r.clock()*1000, "bad": object()}
        else:
            r.propose = lambda s, c: dict(proposal(s, c), bad=object())
    elif stage == "proposal_call":
        r.propose = fail
    elif stage == "post_model_reconcile":
        def model(s, c):
            b.reconcile = fail
            return proposal(s, c)
        r.propose = model
    elif stage == "validation":
        monkeypatch.setattr(module, "validate_execution_prices", fail)
    else:
        original = r._save
        def save(state):
            if state["active"]:
                fail()
            original(state)
        r._save = save
    expected = {"status": "blocked", "reason": "reconciliation_or_proposal_failed",
                "failure_stage": stage}
    if stage == "snapshot_validation":
        expected["failure_code"] = "invalid_market_snapshot"
    assert r.tick() == expected
    rows = r.conn.execute("SELECT outcome FROM llm_scenario_decisions").fetchall()
    if stage != "initial_reconcile":
        assert json.loads(rows[0][0]) == expected
    assert not b.executed


@pytest.mark.parametrize("code", ["empty_public_data", "collection_too_slow",
    "candle_boundary_crossed_during_collection", "future_public_candle", "public_rate_limited"])
def test_collection_failure_code_requires_exact_value_error_and_stage(setup, code):
    import json
    r, b, _, _ = setup
    def fail():
        raise ValueError(code)
    r.snapshot = fail
    result = r.tick()
    assert result == {"status": "blocked", "reason": "reconciliation_or_proposal_failed",
                      "failure_stage": "snapshot_collection", "failure_code": code}
    assert json.loads(r.conn.execute("SELECT outcome FROM llm_scenario_decisions").fetchone()[0]) == result
    assert not b.executed


@pytest.mark.parametrize("error", [ValueError(), ValueError("private account data"),
    ValueError("empty_public_data private account data"),
    ValueError("empty_public_data", "private account data"),
    RuntimeError("empty_public_data"), ValueError("invalid_snapshot_time")])
def test_unknown_collection_error_never_adds_failure_code(setup, error):
    r, b, _, _ = setup
    def fail():
        raise error
    r.snapshot = fail
    assert r.tick() == {"status": "blocked", "reason": "reconciliation_or_proposal_failed",
                       "failure_stage": "snapshot_collection"}
    assert not b.executed


def test_collection_code_not_exposed_from_other_stages(setup):
    r, b, _, _ = setup
    def fail(*_args):
        raise ValueError("empty_public_data")
    r.propose = fail
    assert r.tick() == {"status": "blocked", "reason": "reconciliation_or_proposal_failed",
                       "failure_stage": "proposal_call"}
    assert not b.executed


def test_invalid_snapshot_time_has_fixed_validation_code(setup):
    r, b, _, _ = setup
    r.snapshot = lambda: {"valid": True, "as_of_ms": "private account data"}
    assert r.tick() == {"status": "blocked", "reason": "reconciliation_or_proposal_failed",
                       "failure_stage": "snapshot_validation", "failure_code": "invalid_snapshot_time"}
    assert not b.executed


@pytest.fixture
def lock_clock(monkeypatch):
    from types import SimpleNamespace
    import live.scenario_runtime as module
    elapsed = [0.]
    sleeps = []
    def sleep(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds
    monkeypatch.setattr(module, "time", SimpleNamespace(
        monotonic=lambda: elapsed[0], sleep=sleep))
    return elapsed, sleeps


@pytest.mark.parametrize("hold_seconds", [.25, 9, 14])
def test_post_model_transient_contention_reconciles_and_executes_once(setup, monkeypatch, lock_clock, hold_seconds):
    from contextlib import contextmanager
    import live.scenario_runtime as module
    from live.entry_reservations import LockBusy
    r, b, _, _ = setup
    original = module.mutation_lock
    returned = []
    attempts = []
    @contextmanager
    def lock(conn):
        if returned:
            attempts.append(True)
            if lock_clock[0][0] < hold_seconds:
                raise LockBusy("protection finishing")
        with original(conn):
            yield
    def model(s, c):
        returned.append(True)
        return proposal(s, c)
    monkeypatch.setattr(module, "mutation_lock", lock)
    r.propose = model
    assert r.tick()["reason"] == "awaiting_exact_evidence"
    assert len(returned) == 1 and len(attempts) == int(hold_seconds/.25) + 1
    assert b.reconciles == 2 and b.executed == ["action-1"]
    assert lock_clock[0][0] == hold_seconds
    assert r.tick()["status"] == "intent_pending"
    assert b.executed == ["action-1"]


def test_protection_contention_after_model_keeps_safe_outcome_audit(setup, monkeypatch, lock_clock):
    from contextlib import contextmanager
    import json
    import live.scenario_runtime as module
    from live.entry_reservations import LockBusy
    r, b, _, _ = setup
    busy = [False]
    original = module.mutation_lock
    @contextmanager
    def lock(conn):
        if busy[0]:
            raise LockBusy("independent protection owns lock")
        with original(conn):
            yield
    monkeypatch.setattr(module, "mutation_lock", lock)
    def model(s, c):
        busy[0] = True
        return wait_proposal(s, c)
    r.propose = model
    result = r.tick()
    assert result == {"status": "lock_busy", "reason": "another_protection_or_execution_tick"}
    outcome = json.loads(r.conn.execute("SELECT outcome FROM llm_scenario_decisions").fetchone()[0])
    assert outcome == result
    assert json.loads(r.conn.execute("SELECT proposal FROM llm_scenario_decisions").fetchone()[0])["action"] == "WAIT"
    assert not b.executed
    assert lock_clock[0][0] == 20
    assert b.reconciles == 1


@pytest.mark.parametrize("change,expected", [
    ("account", "stale_proposal"), ("scenario", "stale_proposal"),
    ("input_expired", "blocked"), ("proposal_expired", "blocked"),
    ("protection", "stale_proposal"),
])
def test_post_model_wait_rechecks_freshness_and_state(setup, monkeypatch, lock_clock, change, expected):
    from contextlib import contextmanager
    import live.scenario_runtime as module
    from live.entry_reservations import LockBusy
    r, b, now, _ = setup
    original = module.mutation_lock
    returned = []
    attempted = []
    @contextmanager
    def lock(conn):
        if returned and not attempted:
            attempted.append(True)
            if change == "account":
                b.ctx["account_version"] = "changed"
            elif change == "scenario":
                state = r.state()
                state["version"] += 1
                r._save(state)
            elif change == "protection":
                b.ctx["protection_ok"] = False
            else:
                now[0] += 1
            raise LockBusy("protection finishing")
        with original(conn):
            yield
    def model(s, c):
        result = proposal(s, c)
        if change == "input_expired":
            result["expires_at"] = now[0] + 300
            now[0] += 119.5
        elif change == "proposal_expired":
            now[0] += 89.5
        returned.append(True)
        return result
    monkeypatch.setattr(module, "mutation_lock", lock)
    r.propose = model
    assert r.tick()["status"] == expected
    assert b.reconciles == 2 and not b.executed
    assert r.conn.execute("SELECT count(*) FROM llm_scenario_intents").fetchone()[0] == 0
    assert len(returned) == 1 and lock_clock[0][0] == .25


def test_pre_model_contention_still_skips_without_retry(setup, monkeypatch, lock_clock):
    from contextlib import contextmanager
    import live.scenario_runtime as module
    from live.entry_reservations import LockBusy
    r, b, _, _ = setup
    @contextmanager
    def lock(conn):
        raise LockBusy("protection owns lock")
        yield  # pragma: no cover
    monkeypatch.setattr(module, "mutation_lock", lock)
    assert r.tick()["status"] == "lock_busy"
    assert b.reconciles == 0 and not lock_clock[1]
    assert r.conn.execute("SELECT count(*) FROM llm_scenario_slots").fetchone()[0] == 0


def test_post_model_guarded_reconcile_lock_error_is_not_retried(setup, lock_clock):
    from live.entry_reservations import LockBusy
    r, b, _, _ = setup
    def reconcile():
        b.reconciles += 1
        if b.reconciles == 2:
            raise LockBusy("guarded body failed")
        return {}
    b.reconcile = reconcile
    assert r.tick()["status"] == "lock_busy"
    assert b.reconciles == 2 and not lock_clock[1] and not b.executed


def test_post_model_wait_cancellation_propagates_without_execution(setup, monkeypatch, lock_clock):
    from contextlib import contextmanager
    import live.scenario_runtime as module
    from live.entry_reservations import LockBusy
    r, b, _, _ = setup
    original = module.mutation_lock
    returned = []
    @contextmanager
    def lock(conn):
        if returned:
            raise LockBusy("protection owns lock")
        with original(conn):
            yield
    def model(s, c):
        returned.append(True)
        return proposal(s, c)
    def cancelled(_seconds):
        raise KeyboardInterrupt()
    monkeypatch.setattr(module, "mutation_lock", lock)
    monkeypatch.setattr(module.time, "sleep", cancelled)
    r.propose = model
    with pytest.raises(KeyboardInterrupt):
        r.tick()
    assert b.reconciles == 1 and not b.executed
    assert r.conn.execute("SELECT count(*) FROM llm_scenario_slots").fetchone()[0] == 1


def test_post_model_retries_real_process_lock_after_protection_releases(setup, monkeypatch):
    import subprocess
    import sys
    from types import SimpleNamespace
    import live.scenario_runtime as module
    r, b, _, path = setup
    holders, sleeps = [], []
    code = (
        "import fcntl,sys; "
        "f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); "
        "print('locked',flush=True); sys.stdin.readline(); "
        "fcntl.flock(f,fcntl.LOCK_UN)"
    )
    def model(s, c):
        child = subprocess.Popen([sys.executable, "-c", code,
            str(path.resolve()) + ".btc-execution.lock"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        holders.append(child)
        assert child.stdout.readline().strip() == "locked"
        return proposal(s, c)
    def release(seconds):
        sleeps.append(seconds)
        child = holders[0]
        child.communicate("release\n", timeout=5)
        assert child.returncode == 0
    monkeypatch.setattr(module, "time", SimpleNamespace(
        monotonic=module.time.monotonic, sleep=release))
    r.propose = model
    try:
        assert r.tick()["reason"] == "awaiting_exact_evidence"
        assert sleeps == [.25] and len(holders) == 1
        assert b.executed == ["action-1"] and b.reconciles == 2
    finally:
        for child in holders:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)


@pytest.mark.parametrize("error,reason", [
    ("response_contract_mismatch", "llm_output_contract_failed"),
    ("invalid_json", "llm_output_contract_failed"),
    ("oauth_model_failed", "llm_call_failed"),
    ("late_response", "llm_call_failed"),
])
def test_llm_failure_has_safe_audit_category_and_no_orders(setup, error, reason):
    from live.scenario_llm import ScenarioModelError
    r, b, _, _ = setup
    r.propose = lambda *_: (_ for _ in ()).throw(ScenarioModelError(error))
    assert r.tick() == {"status": "blocked", "reason": reason}
    assert reason in r.conn.execute("SELECT outcome FROM llm_scenario_decisions").fetchone()[0]
    assert not b.executed
    assert r.tick()["status"] == "duplicate_slot"


@pytest.mark.parametrize('code', ['snapshot_unavailable', 'snapshot_stale', 'invalid_contract_context', 'invalid_input', 'input_size'])
def test_model_input_failure_is_not_output_failure_and_has_no_raw(setup, code):
    import json
    from live import scenario_recovery as recovery
    from live.scenario_llm import ScenarioModelError
    r, broker, _, _ = setup
    r.recovery_enabled = True
    recovery.ensure_schema(r.conn)
    r.propose = lambda *_: (_ for _ in ()).throw(ScenarioModelError(code))
    result = r.tick()
    assert result == dict(status='blocked', reason='llm_input_preparation_failed',
                         failure_stage='model_input_preparation', failure_code=code, model_called=False)
    assert not broker.executed
    rows = r.conn.execute('SELECT kind,body FROM llm_scenario_recovery_events').fetchall()
    errors = [json.loads(body) for kind, body in rows if kind == 'MODEL_INPUT_ERROR']
    assert errors and errors[-1]['code'] == code and errors[-1]['model_called'] is False
    assert not any(kind in ('MODEL_REQUEST', 'MODEL_RAW') for kind, _ in rows)


def test_recent_wait_context_is_bounded_causal_and_excludes_rejections(setup):
    r, b, now, _ = setup
    seen = []
    def model(s, ctx):
        seen.append(ctx.get("recent_waits"))
        return wait_proposal(s, ctx, rationale=f"watch {len(seen)}")
    r.propose = model
    for _ in range(5):
        assert r.tick()["status"] == "wait"
        now[0] += 300
    assert seen[0] == []
    assert [x["rationale"] for x in seen[-1]] == ["watch 2", "watch 3", "watch 4"]
    assert all(x["as_of_ms"] < now[0] * 1000 for x in seen[-1])
    r.propose = lambda s, c: wait_proposal(s, c, rationale="invalid", revision=99)
    assert r.tick()["status"] == "blocked"
    now[0] += 300
    r.propose = model
    assert r.tick()["status"] == "wait"
    assert "invalid" not in [x["rationale"] for x in seen[-1]]
    now[0] += 2100
    assert r.tick()["status"] == "wait"
    assert seen[-1] == []
    assert not b.executed


@pytest.mark.parametrize("missing", ["fees_complete", "funding_complete", "executions_complete", "flat_confirmed"])
def test_incomplete_settlement_never_completes(setup, missing):
    r, b, _, _ = setup
    r.tick()
    b.evidence = dict(intents=[terminal()], settlement=settlement(**{missing: False}))
    r.tick()
    assert r.state()["active"] is not None
    assert not r.state()["breaker"].get("completed_ids")


def test_confirmed_settlement_counts_once_and_latches_three_losses(setup):
    r, b, now, _ = setup
    r.tick()
    state = r.state()
    state["breaker"] = dict(consecutive_losses=2, completed_ids=["old-1", "old-2"])
    r._save(state)
    b.evidence = dict(intents=[terminal()], settlement=settlement())
    r.tick()
    assert r.state()["active"] is None
    assert r.state()["breaker"]["consecutive_losses"] == 3
    assert r.state()["breaker"]["blocked"]
    now[0] += 86400
    b.ctx["day"] = "2026-10-04"
    r.tick()
    assert r.state()["breaker"]["blocked"]
    assert r.state()["breaker"]["consecutive_losses"] == 3
    assert len(b.executed) == 1


@pytest.mark.parametrize("daily", [False, True])
def test_new_halt_replaces_prior_notice_once_without_reopening_risk(setup, daily):
    runtime, broker, now, _ = setup
    runtime.tick()
    state = runtime.state()
    previous = now[0] - 86400
    state.update(halt_notified=True, halted_at=previous, incident_normal_resume="prior")
    state["breaker"] = dict(blocked=False, reasons=[], consecutive_losses=0 if daily else 2)
    runtime._save(state)
    runtime.automatic_normalization_enabled = True
    runtime.recovery_enabled = True
    if daily:
        broker.ctx["daily_net_pnl"] = -400
    else:
        broker.evidence = dict(intents=[terminal()], settlement=settlement())
    runtime.tick()
    first = runtime.state()
    assert first["breaker"]["reasons"] == ["daily_loss" if daily else "three_losses"]
    assert first["halted_at"] == now[0] and first["halt_notified"]
    now[0] += 300
    runtime.tick()
    notices = runtime.conn.execute(
        "SELECT event_id,body FROM llm_scenario_outbox WHERE kind='HALTED'").fetchall()
    assert len(notices) == 1
    assert notices[0][0] == f"halt:{first['halted_at']}"
    assert "자동 재평가" not in notices[0][1]
    assert "승인 전 자동 재개하지 않습니다" in notices[0][1]
    assert runtime.state()["breaker"] == first["breaker"]
    assert broker.executed == ["action-1"]


def test_halt_with_prior_manual_resume_cannot_advertise_automatic_recovery(setup):
    runtime, broker, _, _ = setup
    runtime.automatic_normalization_enabled = runtime.recovery_enabled = True
    state = runtime.state()
    state.update(incident_normal_resume="prior",
                 breaker=dict(blocked=True, reasons=["three_losses"], consecutive_losses=3))
    runtime._save(state)
    assert runtime.tick()["reason"] == "new_risk_halted"
    body, = runtime.conn.execute(
        "SELECT body FROM llm_scenario_outbox WHERE kind='HALTED'").fetchone()
    assert "자동 재평가" not in body
    assert not broker.executed


def test_halt_retry_keeps_identity_and_only_queues_once(setup, monkeypatch):
    runtime, broker, now, _ = setup
    broker.ctx["daily_net_pnl"] = -400
    notice = runtime._notice
    monkeypatch.setattr(runtime, "_notice", lambda *args, **kwargs: False)
    assert runtime.tick()["reason"] == "new_risk_halted"
    stamp = runtime.state()["halted_at"]
    assert not runtime.state()["halt_notified"]
    monkeypatch.setattr(runtime, "_notice", notice)
    for _ in range(2):
        now[0] += 300
        assert runtime.tick()["reason"] == "new_risk_halted"
    assert runtime.conn.execute(
        "SELECT event_id FROM llm_scenario_outbox WHERE kind='HALTED'").fetchall() == [
            (f"halt:{stamp}",)]
    assert not broker.executed


def test_daily_loss_blocks_entry_not_reconciliation(setup):
    r, b, _, _ = setup
    b.ctx["daily_net_pnl"] = -400
    assert r.tick()["status"] == "blocked"
    assert r.state()["breaker"]["blocked"]
    assert b.reconciles == 1
    assert not b.executed


def test_acceptance_cannot_release_intent(setup):
    r, b, _, _ = setup
    r.tick()
    b.evidence = {"intents": [dict(intent_id="action-1", terminal=True)]}
    assert r.tick()["status"] == "intent_pending"


def test_stale_market_snapshot_rejected(setup):
    r, b, now, _ = setup
    r.snapshot = lambda: {"as_of_ms": (now[0]-121)*1000}
    assert r.tick()["status"] == "blocked"
    assert not b.executed


def test_wait_is_audited(setup):
    r, _, _, _ = setup
    r.propose = wait_proposal
    assert r.tick()["status"] == "wait"
    row = r.conn.execute("SELECT snapshot, context, proposal, outcome FROM llm_scenario_decisions").fetchone()
    assert all(row)


def test_abandoned_zero_fill_does_not_reset_loss_streak(setup):
    r, b, _, _ = setup
    r.tick()
    state = r.state()
    state["breaker"] = dict(consecutive_losses=2, completed_ids=["old1", "old2"])
    r._save(state)
    b.evidence = dict(intents=[dict(terminal(), execution_ids=[], filled_quantity=0)],
        settlement=settlement(execution_ids=[], no_fills_confirmed=True, gross_pnl=0, fees=0, funding_net=0, net_pnl=0))
    r.tick()
    assert r.state()["active"] is None
    assert r.state()["breaker"]["consecutive_losses"] == 2


def test_wait_cancel_is_durable_action(setup):
    r, b, now, _ = setup
    r.tick()
    b.evidence = dict(intents=[terminal()])
    b.ctx["pending_entries"] = [dict(id="pending1", price=100, quantity=1)]
    now[0] += 300
    r.propose = lambda s, c: wait_proposal(s, c, action_id="cancel-1", cancel_entry_ids=["pending1"])
    assert r.tick()["status"] == "intent_pending"
    assert b.executed == ["action-1", "cancel-1"]


def live_evidence():
    return dict(terminal(), terminal=False, exchange_order_ids=["exchange-1"],
                open_entries=[dict(id="e1", price=100, quantity=.5)])


def test_reconciled_live_entry_allows_cancel_without_waiting_for_terminal(setup):
    r, b, now, _ = setup
    r.tick()
    b.evidence = dict(intents=[live_evidence()])
    b.ctx["pending_entries"] = live_evidence()["open_entries"]
    now[0] += 300
    r.propose = lambda s, c: wait_proposal(s, c, action_id="cancel-1", cancel_entry_ids=["e1"])
    assert r.tick()["status"] == "intent_pending"
    assert b.executed == ["action-1", "cancel-1"]
    assert r.state()["active"]["hard_stop"] == 90
    assert r.conn.execute("SELECT status FROM llm_scenario_intents WHERE id='action-1'").fetchone()[0] == "LIVE_RECONCILED"


def test_live_risk_missing_blocks_and_live_cannot_settle(setup):
    r, b, now, _ = setup
    r.tick()
    b.evidence = dict(intents=[live_evidence()], settlement=settlement())
    now[0] += 300
    assert r.tick()["status"] == "blocked"
    assert r.state()["active"] is not None
    assert len(b.executed) == 1


def test_missing_live_evidence_returns_to_unknown_fence(setup):
    r, b, now, _ = setup
    r.tick()
    b.evidence = dict(intents=[live_evidence()])
    b.ctx["pending_entries"] = live_evidence()["open_entries"]
    r.tick()
    b.evidence = {}
    now[0] += 300
    assert r.tick()["status"] == "intent_pending"
    assert len(b.executed) == 1


def test_live_evidence_capture_metadata_does_not_stale_model(setup):
    r, b, now, _ = setup
    r.tick()
    b.ctx["pending_entries"] = live_evidence()["open_entries"]
    def reconcile():
        b.reconciles += 1
        return dict(intents=[dict(live_evidence(), request_id=str(b.reconciles), captured_at=b.reconciles)])
    b.reconcile = reconcile
    now[0] += 300
    r.propose = lambda s, c: wait_proposal(s, c, action_id="wait-2")
    assert r.tick()["status"] == "wait"


@pytest.mark.parametrize("action", ["WAIT", "EXIT"])
def test_wait_exit_cannot_poison_stop_then_widen_adjust(setup, action):
    r, b, now, _ = setup
    r.tick()
    b.evidence = dict(intents=[terminal()])
    now[0] += 300
    r.propose = lambda s, c: dict(proposal(s, c), action=action, action_id="poison",
        entries=[], take_profits=[], hard_stop=50)
    assert r.tick()["status"] == "blocked"
    assert r.state()["active"]["hard_stop"] == 90
    now[0] += 300
    r.propose = lambda s, c: dict(proposal(s, c), action="ADJUST", action_id="widen",
        entries=[], take_profits=[], hard_stop=80)
    assert r.tick()["status"] == "blocked"
    assert r.state()["active"]["hard_stop"] == 90
    assert len(b.executed) == 1


def test_invalid_optional_notice_does_not_rollback_confirmed_settlement(setup):
    r, b, _, _ = setup
    r.tick()
    b.evidence = dict(intents=[terminal()], settlement=settlement(),
                      notices=[dict(event_id="bad", kind="FILLED", timestamp=1)])
    r.tick()
    assert r.state()["active"] is None
    assert r.conn.execute("SELECT count(*) FROM llm_scenario_notice_errors").fetchone()[0] == 1


def test_reconciled_notice_is_queued_without_network(setup):
    r, b, now, _ = setup
    b.evidence = dict(notices=[dict(event_id="pending1", kind="PENDING", timestamp=now[0])])
    r.propose = wait_proposal
    assert r.tick()["status"] == "wait"
    assert r.conn.execute("SELECT status FROM llm_scenario_outbox").fetchone()[0] == "QUEUED"
    assert r.conn.execute("SELECT count(*) FROM llm_scenario_outbox").fetchone()[0] == 1


def test_adjust_stop_is_not_confirmed_from_submission(setup):
    r,b,now,_=setup
    r.tick()
    b.evidence={"intents":[terminal()]}
    b.ctx.update(side="LONG",mark_price=100)
    now[0]+=300
    r.propose=lambda s,c:dict(proposal(s,c),action="ADJUST",action_id="tighten",entries=[],hard_stop=95)
    assert r.tick()["status"]=="intent_pending"
    assert r.state()["active"]["hard_stop"]==90
    assert r.state()["active"]["desired_hard_stop"]==95
    b.evidence.update(scenario_id="scenario-1",protection_confirmed=True,confirmed_hard_stop=95)
    r.tick()
    assert r.state()["active"]["hard_stop"]==95


def test_live_reduce_orders_do_not_fence_llm_management(setup):
    r,b,now,_=setup
    r.tick()
    b.evidence={"intents":[dict(live_evidence(),open_entries=[])]}
    now[0]+=300
    r.propose=lambda s,c:wait_proposal(s,c,action_id="wait-2")
    assert r.tick()["status"]=="wait"


def test_oldest_primary_observation_bounds_final_validation(setup):
    r,b,now,_=setup
    r.snapshot=lambda:{"valid":True,"as_of_ms":now[0]*1000,
        "timeframes":{"30m":{"forming":{"observed_at_ms":(now[0]-100)*1000}}}}
    def model(s,c):
        value=proposal(s,c)
        now[0]+=30
        return value
    r.propose=model
    assert r.tick()["status"]=="blocked"
    assert b.executed==[]


def test_flat_halt_skips_llm_but_still_reconciles(setup):
    r,b,now,_=setup
    b.ctx["daily_net_pnl"]=-500
    r.propose=lambda *args:pytest.fail("halted flat account must not call LLM")
    assert r.tick()=={"status":"blocked","reason":"new_risk_halted","verified_flat_halt":False}
    assert b.reconciles>0
    assert r.state()["breaker"]["blocked"]


def test_next_judgment_receives_previous_plan_and_verified_action_history(setup):
    r,b,now,_=setup
    r.tick()
    b.evidence={'intents':[terminal()]}
    now[0]+=300
    def model(s,c):
        assert c['current_plan']['action']=='OPEN'
        assert c['current_plan']['take_profits'][0]['price']==120
        assert c['recent_actions'][-1]['verified_executed_quantity']==1
        return wait_proposal(s,c,action_id='wait-2')
    r.propose=model
    assert r.tick()['status']=='wait'


def test_closed_history_read_does_not_hold_execution_lock(setup, monkeypatch):
    import os
    import subprocess
    import sys
    from pathlib import Path
    from live import scenario_position_flow

    runtime, broker, _, path = setup
    assert runtime.conn.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    runtime.conn.execute('CREATE TABLE protection_probe (value INTEGER)')
    runtime.conn.commit()
    probes = []
    script = ("import sqlite3,sys\n"
              "from live.shared_entry_coordinator import mutation_lock\n"
              "conn=sqlite3.connect(sys.argv[1], timeout=1)\n"
              "with mutation_lock(conn):\n"
              " conn.execute('INSERT INTO protection_probe VALUES (1)')\n"
              " conn.commit()\n print('acquired')\n")

    def slow_history(conn, _state, _now):
        conn.execute('BEGIN')
        conn.execute('SELECT body FROM llm_scenario_state WHERE id=1').fetchone()
        try:
            root = Path(__file__).resolve().parents[2]
            env = dict(os.environ, PYTHONPATH=str(root) + os.pathsep + str(root / 'prism-btc'),
                       PRISM_DISABLE_SIGNAL_PUBLISH='1')
            child = subprocess.run([sys.executable, '-c', script, str(path)],
                                   env=env, capture_output=True, text=True, timeout=5)
            probes.append((child.returncode, child.stdout.strip(), child.stderr[-500:]))
        finally:
            conn.rollback()
        return {'version': 1, 'status': 'MISSING'}

    monkeypatch.setattr(scenario_position_flow, 'build_closed_continuity', slow_history)
    result = runtime.tick()
    assert probes == [(0, 'acquired', '')]
    assert runtime.conn.execute('SELECT COUNT(*) FROM protection_probe').fetchone()[0] == 1
    assert result.get('reason') == 'awaiting_exact_evidence'
    assert broker.executed == ['action-1']


@pytest.mark.parametrize("bump_version", [True, False])
def test_state_change_during_closed_history_rejects_stale_snapshot(setup, monkeypatch, bump_version):
    import json
    from live import scenario_position_flow

    runtime, broker, _, path = setup
    calls = []

    def change_history(_conn, _state, _now):
        other = sqlite3.connect(path)
        state = json.loads(other.execute('SELECT body FROM llm_scenario_state WHERE id=1').fetchone()[0])
        if bump_version:
            state['version'] += 1
        else:
            state.setdefault('breaker', {})['completed_ids'] = ['new-completion']
        other.execute('UPDATE llm_scenario_state SET body=? WHERE id=1', (json.dumps(state),))
        other.commit()
        other.close()
        return {'version': 1, 'status': 'MISSING'}

    monkeypatch.setattr(scenario_position_flow, 'build_closed_continuity', change_history)
    runtime.propose = lambda *args: calls.append(True)
    result = runtime.tick()
    assert result['status'] == 'stale_proposal'
    assert result['reason'] == 'snapshot_state_changed'
    assert calls == [] and broker.executed == []


def test_account_snapshot_expiring_during_closed_history_skips_model(setup, monkeypatch):
    from live import scenario_position_flow

    runtime, broker, now, _ = setup
    broker.ctx['account_captured_at'] = now[0] - 119
    calls = []

    def slow_history(_conn, _state, _now):
        now[0] += 3
        return {'version': 1, 'status': 'MISSING'}

    monkeypatch.setattr(scenario_position_flow, 'build_closed_continuity', slow_history)
    runtime.propose = lambda *args: calls.append(True)
    result = runtime.tick()
    assert result['status'] == 'stale_proposal'
    assert result['reason'] == 'snapshot_account_stale'
    assert calls == [] and broker.executed == []


@pytest.mark.parametrize('durable,child,expected', [
    (True, False, 'conditional_entry_stale_prewrite'),
    (True, True, 'submission_unknown'),
    (False, False, 'submission_unknown'),
])
def test_crossed_conditional_entry_requires_no_transport_proof(setup, durable, child, expected):
    from live.scenario_broker import BrokerConditionalEntryPreflightRejected

    runtime, broker, _, _ = setup
    runtime.conn.row_factory = sqlite3.Row
    notices = []
    runtime._notice = lambda ident, event: notices.append(event) or True

    def reject(payload, ident):
        if durable:
            runtime.conn.execute('CREATE TABLE llm_scenario_execution_batches (intent_id TEXT,status TEXT)')
            runtime.conn.execute('CREATE TABLE llm_scenario_children (intent_id TEXT)')
            runtime.conn.execute("INSERT INTO llm_scenario_execution_batches VALUES (?,'ABORTED')", (ident,))
            if child:
                runtime.conn.execute('INSERT INTO llm_scenario_children VALUES (?)', (ident,))
            runtime.conn.commit()
        raise BrokerConditionalEntryPreflightRejected('conditional_entry_price_direction')

    broker.execute = reject
    result = runtime.tick()
    assert result['status'] == 'intent_pending' and result['reason'] == expected
    assert any(event['kind'] == 'PENDING' for event in notices) == (expected == 'submission_unknown')


@pytest.mark.parametrize('enabled', [False, True])
def test_runtime_routes_exact_post_approval_rejection_to_one_in_slot_attempt(setup, monkeypatch, enabled):
    from live import scenario_approved_rearm
    from live.scenario_broker import BrokerConditionalEntryPreflightRejected

    runtime, broker, now, _ = setup
    runtime.conn.row_factory = sqlite3.Row
    runtime.approved_rearm_enabled = enabled
    broker.ctx.update(conditional_entry_version=1,price_tick=.1)
    runtime.propose=lambda s,c:dict(proposal(s,c),
        entries=[dict(id="e1",price=102,quantity=.1,trigger_price=101)],
        chase=dict(max_bps=0,max_reprices=0))
    observed=[]
    def reject(payload, ident):
        runtime.conn.execute('CREATE TABLE llm_scenario_execution_batches (intent_id TEXT,status TEXT)')
        runtime.conn.execute('CREATE TABLE llm_scenario_children (intent_id TEXT)')
        runtime.conn.execute("INSERT INTO llm_scenario_execution_batches VALUES (?,'ABORTED')",(ident,))
        runtime.conn.commit()
        raise BrokerConditionalEntryPreflightRejected('conditional_entry_price_direction')
    def park(adapter, payload, ident, snapshot, slot):
        assert adapter is broker and ident==payload['action_id'] and slot==now[0]//300
        assert payload['entries'][0]['trigger_price']==101 and snapshot['valid'] is True
        observed.append(ident)
        return True
    def attempt(adapter, ident):
        assert adapter is broker and observed==[ident]
        observed.append(ident)
        return 'conditional_entry_rearm_submitted'
    broker.execute=reject
    monkeypatch.setattr(scenario_approved_rearm,'park',park)
    monkeypatch.setattr(scenario_approved_rearm,'attempt',attempt)
    result=runtime.tick()
    assert observed==(['action-1','action-1'] if enabled else [])
    assert result['reason']==('awaiting_exact_evidence' if enabled else 'conditional_entry_stale_prewrite')
    assert '_approved_rearm_intent' not in result


def test_demo_streak_tracking_preserves_history_and_reaches_review(setup):
    r, b, now, _ = setup
    r.tick()
    state = r.state()
    state["breaker"] = dict(consecutive_losses=2, completed_ids=["old-1", "old-2"])
    state["incident_normal_resume"] = "previous"
    r._save(state)
    b.evidence = dict(intents=[terminal()], settlement=settlement())
    r.observe_loss_streak = True
    r.propose = lambda s, c: wait_proposal(s, c, action_id=f"wait-{int(c['now'])}")
    now[0] += 300
    result = r.tick()
    assert result["status"] == "wait", result
    breaker = r.state()["breaker"]
    assert breaker["consecutive_losses"] == 3 and not breaker["blocked"]
    assert breaker["completed_ids"] == ["old-1", "old-2", "scenario-1"]
    b.evidence = {}
    now[0] += 300
    result = r.tick()
    assert result["status"] == "wait", result
    assert r.state()["breaker"] == breaker
    assert b.executed == ["action-1"]
    r.observe_loss_streak = False
    now[0] += 300
    assert r.tick()["reason"] == "new_risk_halted"


@pytest.mark.parametrize("prior,daily", [(True, False), (False, True), (True, True)])
def test_observation_cannot_release_latches_or_ignore_daily_loss(setup, prior, daily):
    r, b, _, _ = setup
    state = r.state()
    state["breaker"] = dict(consecutive_losses=4, blocked=prior, reasons=["three_losses"] if prior else [])
    r._save(state)
    r.observe_loss_streak = True
    if daily:
        b.ctx["daily_net_pnl"] = -400
    assert r.tick()["reason"] == "new_risk_halted"
    assert set(r.state()["breaker"]["reasons"]) == (
        ({"three_losses"} if prior else set()) | ({"daily_loss"} if daily else set()))
    assert not b.executed


@pytest.mark.parametrize("fault", ["zero_after_fill", "contradictory", "changed_fills", "previous"])
def test_contradictory_settlement_never_releases_active_scenario(setup, fault):
    runtime, broker, _, _ = setup
    runtime.tick()
    bad = settlement()
    if fault == "zero_after_fill":
        bad.update(execution_ids=[], no_fills_confirmed=True, gross_pnl=0, fees=0, funding_net=0, net_pnl=0)
    elif fault == "contradictory":
        bad.update(no_fills_confirmed=True)
    elif fault == "changed_fills":
        bad.update(execution_ids=["other"])
    else:
        runtime.conn.execute("INSERT INTO llm_scenario_settlements VALUES (?,?)",
                             ("scenario-1", json.dumps(settlement(gross_pnl=5, net_pnl=3))))
        runtime.conn.commit()
    broker.evidence = dict(intents=[terminal()], settlement=bad)
    outcome = runtime.tick()
    assert outcome["failure_code"] == "settlement_evidence_conflict"
    assert runtime.state()["active"] is not None
    assert not runtime.state()["breaker"].get("completed_ids")
    assert broker.executed == ["action-1"]
    if fault != "previous":
        assert not runtime.conn.execute("SELECT * FROM llm_scenario_settlements").fetchall()
        broker.evidence = dict(intents=[terminal()], settlement=settlement())
        runtime.tick()
        assert runtime.state()["active"] is None
        assert runtime.state()["breaker"]["completed_ids"] == ["scenario-1"]


def test_conflicting_settlement_does_not_emit_closure_before_repair(setup, monkeypatch):
    from live import scenario_outbox
    runtime, broker, _, _ = setup
    runtime.tick()
    notices = []
    monkeypatch.setattr(scenario_outbox, "enqueue", lambda db, key, event: notices.append(event["kind"]))
    broker.evidence = dict(intents=[terminal()], settlement=settlement(execution_ids=["wrong"]),
                           notices=[dict(event_id="scenario-closed-scenario-1", kind="CLOSED",
                                         net_pnl=-12, fees=1, funding=-1)])
    runtime.tick()
    assert "CLOSED" not in notices
    broker.evidence["settlement"] = settlement()
    runtime.tick()
    assert notices.count("CLOSED") == 1


@pytest.mark.parametrize("bad_field", ["net_pnl", "fees", "funding", "event_id"])
def test_closed_backlog_requires_its_own_recorded_totals(setup, monkeypatch, bad_field):
    from live import scenario_outbox
    from live.scenario_protection_cycle import run_protection_cycle

    runtime, broker, _, _ = setup
    runtime.conn.execute("INSERT INTO llm_scenario_settlements VALUES (?,?)",
                         ("scenario-1", json.dumps(settlement())))
    runtime.conn.commit()
    closed = dict(event_id="scenario-closed-scenario-1", kind="CLOSED", net_pnl=-12, fees=1, funding=-1)
    broken = dict(closed)
    broken[bad_field] = "scenario-closed-other" if bad_field == "event_id" else 0
    notices = []
    monkeypatch.setattr(scenario_outbox, "enqueue", lambda db, key, event: notices.append(event))
    broker.evidence = dict(notices=[broken], protection_confirmed=True)
    run_protection_cycle(runtime.conn, broker)
    assert not notices
    broker.evidence["notices"] = [closed]
    run_protection_cycle(runtime.conn, broker)
    assert notices == [closed]


@pytest.mark.parametrize('change', ['fresh', 'live', 'expired', 'fenced', 'blocked', 'version', 'slot', 'position', 'pending'])
def test_flat_review_uses_one_consistent_quote_after_slow_snapshot(setup, change):
    runtime, broker, now, _ = setup
    start = now[0]
    broker.ctx.update(prepared_entry_plans_version=1, accounting_status='confirmed',
                      account_captured_at=start, limit_price_quotes=dict(captured_at=start, bid=99, ask=101))
    calls, inputs = [], []

    def context():
        calls.append(now[0])
        result = dict(broker.ctx)
        if len(calls) == 2:
            result.update(mark_price=104, account_captured_at=now[0],
                          limit_price_quotes=dict(captured_at=now[0], bid=103, ask=105))
            result.update({
                'fenced': dict(legacy_fenced=True), 'blocked': dict(new_risk_blocked=True),
                'version': dict(account_version='other'), 'position': dict(positions=[dict(price=100, quantity=1)]),
                'pending': dict(pending_entries=[dict(id='new')]),
            }.get(change, {}))
            now[0] += {'expired': 11, 'slot': 300}.get(change, 0)
        return result

    def snapshot():
        now[0] += 10 if change == 'live' else 11
        return dict(valid=True, as_of_ms=now[0]*1000)

    def review(snap, ctx, **kwargs):
        inputs.append(ctx)
        raise RuntimeError('end_at_review_boundary')

    runtime.calculated_review_enabled = True
    runtime.calculated_review_propose = review
    broker.context = context
    runtime.snapshot = snapshot
    result = runtime.tick()
    assert not broker.executed
    assert len(calls) == (1 if change == 'live' else 2)
    if change in ('live', 'fresh'):
        ctx, = inputs
        assert ctx['mark_price'] == (100 if change == 'live' else 104)
        assert ctx['limit_price_quotes']['bid'] == (99 if change == 'live' else 103)
        assert ctx['account_captured_at'] == ctx['limit_price_quotes']['captured_at']
        assert ctx['input_captured_at'] == start + (10 if change == 'live' else 11)
        saved = runtime.conn.execute("SELECT context FROM llm_scenario_decisions").fetchone()[0]
        assert json.loads(saved) == ctx
    else:
        assert not inputs and result['status'] == 'stale_proposal'
