"""Explicit opt-in DEMO MAIN scenario entrypoint. Never edits cron/legacy policy.

Activation requires a verified broker adapter and a separately verified legacy
handoff. No implicit fallback to the old strategy or to real-money credentials.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
import uuid
from pathlib import Path

from live.scenario_llm import propose
from live.scenario_preview import collect_snapshot, response_contract
from live.scenario_runtime import ScenarioRuntime
from live.shared_entry_coordinator import mutation_lock
from live.entry_reservations import LockBusy
from live.scenario_provenance import run_capture
from live.scenario_protection_cycle import run_protection_cycle
from live.scenario_ledger import forward_run

from live.scenario_demo_policy import (CALCULATED_REVIEW_MODE, PREPARED_REACTION_ROOM_ENABLED, broker_flags,
                                       decision_protection_options, runtime_flags)

def operational_propose(*args, **kwargs):
    """Only the production runner opts into one audited transport retry."""
    from functools import partial
    from live.scenario_oauth import generate_scenario
    return propose(*args, **kwargs, generate=partial(generate_scenario, retry_transport=True))


def operational_calculated_propose(snapshot, context, *, record):
    """DEMO-only caller supplies durable recording; no retry or legacy fallback."""
    from live.scenario_oauth import generate_scenario
    from live.scenario_review_adapter import make_calculated_review_proposer
    return make_calculated_review_proposer(generate=generate_scenario, clock=time.time,
        research_mode=CALCULATED_REVIEW_MODE,
        prepared_reaction_room_enabled=PREPARED_REACTION_ROOM_ENABLED)(snapshot, context, record=record)


_FAILURE_STAGES = {"database_init", "control", "broker_init", "activation", "run", "model_input_preparation"}
_ERROR_TYPES = {"Exception", "ValueError", "RuntimeError", "PermissionError", "TimeoutError",
                "OperationalError", "IntegrityError", "DatabaseError", "LockBusy"}


def run_once(conn, broker, *, execute=False, protect_only=False,
             snapshot=collect_snapshot, proposal=propose, calculated_review=False, entry_contract_enabled=False,
             convergence_entry_enabled=False, opposed_entry_room_ratio=None, pre_target_protection=None, first_close_slots=0,
             holding_comparison_fraction=None, residual_window=None, size_trial=None, observe_loss_streak=False, first_break=None, regime_framing=False,
             extension_fraction=None):
    with run_capture(conn):
        return _run_once(conn, broker, execute=execute, protect_only=protect_only,
                         snapshot=snapshot, proposal=proposal, calculated_review=calculated_review,
                         entry_contract_enabled=entry_contract_enabled, convergence_entry_enabled=convergence_entry_enabled,
                         opposed_entry_room_ratio=opposed_entry_room_ratio, pre_target_protection=pre_target_protection,
                         first_close_slots=first_close_slots, holding_comparison_fraction=holding_comparison_fraction,
                         residual_window=residual_window, size_trial=size_trial,
                         observe_loss_streak=observe_loss_streak, first_break=first_break, regime_framing=regime_framing,
                         extension_fraction=extension_fraction)


def _provider_retry_at(conn, now):
    """Read only confirmed provider advice from the latest failed decision."""
    from live.scenario_review_storage import review_text
    from utils.btc_review_event_references import read_event
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('llm_scenario_decisions','llm_scenario_review_events')")}
    if len(tables) != 2:
        return None
    row = conn.execute('SELECT slot,outcome FROM llm_scenario_decisions ORDER BY slot DESC LIMIT 1').fetchone()
    if not row or not row[1]:
        return None
    outcome = json.loads(review_text(row[1]))
    if outcome.get('reason') != 'llm_call_failed' or outcome.get('failure_detail') not in {'overloaded','rate_limited','http_429','http_503'}:
        return None
    for sequence, body in conn.execute('SELECT sequence,body FROM llm_scenario_review_events WHERE slot=? ORDER BY sequence DESC LIMIT 8', (row[0],)):
        event = read_event(body, conn, row[0], sequence, decode_legacy=review_text)
        event = json.loads(event) if isinstance(event, str) else event
        if event.get('kind') != 'MODEL_ERROR':
            continue
        wait, failed_at = event.get('retry_after_seconds'), event.get('failed_at')
        if wait is None:
            return None
        if (type(wait) is not int or not 0 < wait <= 86400 or type(failed_at) not in (int,float)
                or not math.isfinite(failed_at) or not 0 < failed_at <= now + 120):
            raise ValueError('provider_retry_evidence_invalid')
        return failed_at + wait
    return None


def _run_once(conn, broker, *, execute=False, protect_only=False,
              snapshot=collect_snapshot, proposal=propose, calculated_review=False, entry_contract_enabled=False,
             convergence_entry_enabled=False, opposed_entry_room_ratio=None, pre_target_protection=None, first_close_slots=0,
             holding_comparison_fraction=None, residual_window=None, size_trial=None, observe_loss_streak=False, first_break=None, regime_framing=False,
             extension_fraction=None):
    if type(convergence_entry_enabled) is not bool:
        raise ValueError('convergence_entry_flag_must_be_bool')
    if convergence_entry_enabled:
        broker.convergence_entry_enabled = True
    if type(entry_contract_enabled) is not bool:
        raise ValueError("entry_contract_flag_must_be_bool")
    if entry_contract_enabled and (not execute or protect_only):
        return {"status":"blocked","reason":"entry_contract_requires_execute","model_called":False}
    if type(calculated_review) is not bool:
        raise ValueError("calculated_review_flag_must_be_bool")
    if calculated_review and (not execute or protect_only):
        return {"status":"blocked","reason":"calculated_review_requires_execute","model_called":False}
    if protect_only:
        return run_protection_cycle(conn, broker)
    if getattr(broker,"environment",None)!="demo" or getattr(broker,"lane",None)!="MAIN":
        return {"status":"blocked","reason":"demo_main_required"}
    if not execute:
        return {"status":"execution_disabled","reason":"explicit_activation_required"}
    retry_at, unreadable = None, False
    now = time.time()
    if calculated_review:
        try:
            retry_at = _provider_retry_at(conn, now)
        except Exception:
            unreadable = True
    if unreadable or retry_at is not None and now < retry_at:
        result = dict(run_protection_cycle(conn, broker), model_deferred=True)
        if result['status'] == 'protection_checked':
            result.update(status='blocked' if unreadable else 'model_cooldown',
                          reason='provider_retry_evidence_invalid' if unreadable else 'provider_requested_wait')
            if not unreadable:
                result['retry_at'] = retry_at
        return result
    runtime=ScenarioRuntime(conn,broker,
        lambda snap,ctx:proposal(snap,ctx,response_contract(ctx)),snapshot,
        **runtime_flags(calculated_review=calculated_review, entry_contract_enabled=entry_contract_enabled,
                        convergence_entry_enabled=convergence_entry_enabled),
        calculated_review_enabled=calculated_review,
        prepared_reaction_room_enabled=calculated_review and PREPARED_REACTION_ROOM_ENABLED,
        opposed_entry_room_ratio=opposed_entry_room_ratio,
        pre_target_protection=pre_target_protection, first_close_slots=first_close_slots,
        holding_comparison_fraction=holding_comparison_fraction, residual_window=residual_window, size_trial=size_trial,
        observe_loss_streak=observe_loss_streak, first_break=first_break, regime_framing=regime_framing,
        extension_fraction=extension_fraction,
        calculated_review_propose=operational_calculated_propose if calculated_review else None,
        research_review_mode=CALCULATED_REVIEW_MODE if calculated_review else "legacy")
    return runtime.tick()


def observe_pending_market(result, snapshot, *, clock=time.time):
    """Collect outside trading locks; never authorize a model call or an order."""
    from live.scenario_runtime import snapshot_input_time
    result = dict(result, market_observation_only=True, model_called=False)
    try:
        observed = snapshot()
        if observed.get('valid') is not True or not 0 <= clock()-snapshot_input_time(observed) <= 120:
            raise ValueError('pending_market_snapshot_invalid')
        result['market_observation_status'] = 'observed'
    except Exception:
        result['market_observation_status'] = 'failed'
    return result


def record_health(conn,result,*,snapshot=None,loop=None,clock=time.time):
    """Keep existing BTC liveness monitoring, without forging legacy bar cursors."""
    from live import tracking
    from live.scenario_runtime import snapshot_input_time
    status=result.get("status","unknown")
    # Separate latest outcomes: protection success must not overwrite a failed
    # decision loop, and a legacy heartbeat is never this evidence.
    if loop in {"decision", "protection"}:
        from live.scenario_incident_epoch import historical
        excluded = historical(conn)
        management = {}
        authority = result.get('management_quarantine')
        if (loop == 'decision' and status == 'wait' and result.get('market_observation_only') is not True
                and isinstance(authority, dict) and authority.get('status') == 'AUTHORIZED'
                and authority.get('purpose') == 'ADMIN_AUTHORIZATION_NOT_EXCHANGE_EVIDENCE'
                and authority.get('allowed_actions') == ['WAIT', 'EXIT']
                and isinstance(authority.get('approval_id'), str) and authority['approval_id']
                and isinstance(authority.get('approval_sha256'), str) and len(authority['approval_sha256']) == 64
                and type(authority.get('expires_at')) in (int, float)
                and math.isfinite(authority['expires_at']) and clock() < authority['expires_at']):
            management = dict(management_only=True, management_approval_id=authority['approval_id'],
                management_approval_sha256=authority['approval_sha256'], management_expires_at=authority['expires_at'])
        observation = ({"market_observation_only": True, "model_called": False,
                        "market_observation_status": result.get('market_observation_status')}
                       if result.get('market_observation_only') is True else {})
        tracking.set_meta(conn,"scenario_health_"+loop,json.dumps({
            "at":clock(),"status":status,"reason":result.get("reason"),
            "historical_unsettled":excluded,
            "verified_flat_halt":result.get("verified_flat_halt") is True,
            "verified_flat":result.get("verified_flat") is True, **observation, **management},allow_nan=False),"demo")
    if (snapshot is not None and snapshot.get("valid") is True
            and result.get('market_observation_status') != 'failed'):
        observed_ms = snapshot_input_time(snapshot)*1000
        tracking.set_meta(conn,"scenario_market_observed_ms",observed_ms,"demo")
        if result.get('market_observation_only') is not True:
            tracking.set_meta(conn,"scenario_input_asof_ms",observed_ms,"demo")
    if status=="blocked" and result.get("reason") not in {
            'new_risk_halted', 'quarantine_release_required', 'flat_quarantined_unsettled'}:
        detail="scenario tick blocked: "+str(result.get("reason","unknown"))
        if result.get("failure_stage") in _FAILURE_STAGES:
            detail+="; failure_stage="+result["failure_stage"]
        if result.get("reason") == "llm_input_preparation_failed" and result.get("failure_code") in {
                "snapshot_unavailable", "snapshot_stale", "invalid_contract_context", "invalid_input", "input_size"}:
            detail += "; failure_code=" + result["failure_code"]
        if result.get("error_type") in _ERROR_TYPES:
            detail+="; error_type="+result["error_type"]
        tracking.log_event(conn,"error",detail,level="error",mode="demo")
    if status == "intent_pending" and result.get("reason") == "submission_unknown":
        tracking.log_event(conn, "error", "scenario tick: submission_unknown", level="error", mode="demo")
    tracking.log_event(conn,"heartbeat","scenario tick: "+status,mode="demo")


def _record_health_best_effort(conn, result, *, snapshot=None, loop=None):
    try:
        record_health(conn, result, snapshot=snapshot, loop=loop)
    except Exception:
        result["health_recording"] = "failed"


def notify_runtime_status(conn,result,*,clock=time.time):
    """Deduplicated operator alert for host/model/protection failures, never trade proof."""
    from live.scenario_outbox import enqueue
    with mutation_lock(conn):
        # Model failures are not exchange uncertainty. Keep their recovery
        # independent from the once-per-minute protection heartbeat.
        conn.execute("CREATE TABLE IF NOT EXISTS llm_scenario_model_incident (id INTEGER PRIMARY KEY CHECK(id=1),event_id TEXT,opened REAL,active INTEGER)")
        model_row=conn.execute("SELECT event_id,opened,active FROM llm_scenario_model_incident WHERE id=1").fetchone()
        review_failed = (result.get("status") == "blocked"
            and result.get("reason") == "reconciliation_or_proposal_failed"
            and result.get("failure_code") in {
                "review_contract_failure", "review_tape_failure", "review_deadline_failure"})
        model_failed=result.get("status")=="blocked" and (result.get("reason") in {
            "llm_output_contract_failed", "llm_call_failed", "llm_input_preparation_failed"}
            or review_failed)
        model_validated=result.get('model_deferred') is not True and (result.get("status")=="wait" or (
            result.get("status")=="intent_pending" and result.get("reason")=="awaiting_exact_evidence"))
        if model_failed and (not model_row or not model_row[2]):
            from live.scenario_oauth import safe_failure_reason
            identity="model-error-"+uuid.uuid4().hex
            stamp=clock()
            enqueue(conn,identity,{"kind":"MODEL_ERROR","timestamp":stamp,
                "reason_code":"calculated_review_failed" if review_failed else result["reason"],
                "failure_code": "input_size" if result.get("reason") == "llm_input_preparation_failed"
                    and result.get("failure_code") == "input_size" else None,
                "transport_reason": safe_failure_reason(result.get('failure_detail'))
                    if result.get('reason') == 'llm_call_failed' else None})
            conn.execute("INSERT OR REPLACE INTO llm_scenario_model_incident VALUES(1,?,?,1)",(identity,stamp))
        elif model_validated and model_row and model_row[2]:
            enqueue(conn,model_row[0]+"-resolved",{"kind":"MODEL_RECOVERED","timestamp":clock(),
                "model_validation_confirmed":True})
            conn.execute("UPDATE llm_scenario_model_incident SET active=0 WHERE id=1")
        conn.execute("CREATE TABLE IF NOT EXISTS llm_scenario_runner_incident (id INTEGER PRIMARY KEY CHECK(id=1),event_id TEXT,opened REAL,active INTEGER)")
        row=conn.execute("SELECT event_id,opened,active FROM llm_scenario_runner_incident WHERE id=1").fetchone()
        failed=result.get("status")=="blocked" and result.get("reason")!="new_risk_halted" and not model_failed
        if failed and (not row or not row[2]):
            identity="runner-error-"+uuid.uuid4().hex
            stamp=clock()
            enqueue(conn,identity,{"kind":"PENDING","timestamp":stamp})
            conn.execute("INSERT OR REPLACE INTO llm_scenario_runner_incident VALUES(1,?,?,1)",(identity,stamp))
        elif result.get("status")=="protection_checked" and row and row[2]:
            enqueue(conn,row[0]+"-resolved",{"kind":"RESOLVED","timestamp":clock(),
                "resolution_confirmed":True,"resolution":"PROTECTION_QUERY_RECOVERED"})
            conn.execute("UPDATE llm_scenario_runner_incident SET active=0 WHERE id=1")
        conn.commit()


def deliver_notices(conn,result):
    try:
        notify_runtime_status(conn,result)
        from live.scenario_outbox import flush
        result["notice_delivery"]=flush(conn)
    except Exception:
        result["notice_delivery"]={"status":"unconfirmed"}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument("--execute",action="store_true")
    modes.add_argument("--protect-only",action="store_true")
    modes.add_argument("--activate",action="store_true",help="verify both old accounts flat and activate approved demo handoff; no orders")
    parser.add_argument("--calculated-review", action="store_true",
                        help="opt in to two-pass, host-sized DEMO MAIN decisions; requires --execute")
    parser.add_argument("--entry-contract", action="store_true",
                        help="opt in to immutable entry premises and sampled failure EXIT; requires --execute")
    parser.add_argument('--demo-fee-reference', action='store_true',
                        help='explicit fresh OPEN fee + 5bps/fill slippage assumptions; not verified costs')
    parser.add_argument('--prepared-entry-plans',action='store_true',help='host-coupled entry/SL/TP plans for flat calculated DEMO decisions')
    parser.add_argument("--root-db",type=Path,
                        default=Path(__file__).resolve().parents[2]/"stock_tracking_db.sqlite")
    args=parser.parse_args()
    if args.calculated_review and not args.execute:
        parser.error("--calculated-review requires --execute and cannot be used for activation/protection")
    if args.entry_contract and not args.execute:
        parser.error("--entry-contract requires --execute")
    if args.demo_fee_reference and (not args.calculated_review or not args.execute or args.protect_only or args.activate):
        parser.error('--demo-fee-reference requires --execute --calculated-review')
    if args.prepared_entry_plans and (not args.execute or not args.calculated_review or args.protect_only or args.activate):
        parser.error('--prepared-entry-plans requires --execute --calculated-review decision mode')
    started=time.monotonic()
    loop="protection" if args.protect_only else "decision"
    if not args.execute and not args.protect_only and not args.activate:
        print(json.dumps({"status":"execution_disabled","reason":"explicit_activation_required"}))
        return 0
    # Fail without creating a different DB when a production path is wrong.
    if not args.root_db.is_file():
        print(json.dumps({"status":"blocked","reason":"existing_root_database_required"}))
        return 1
    conn=None
    failure_stage="database_init"
    try:
        conn=sqlite3.connect(f"file:{args.root_db}?mode=rw",uri=True,timeout=10)
        conn.row_factory=sqlite3.Row
        failure_stage="control"
        from live.scenario_control import read_control,existing_account_bindings
        control=read_control(conn)
        main_uid,swing_uid=existing_account_bindings(conn)
        if control is not None and control["main_uid"]!=main_uid:
            raise ValueError("scenario_binding_changed")
        if not args.activate and (control is None or control["state"] not in {"active","paused"}):
            print(json.dumps({"status":"execution_disabled","reason":"verified_handoff_required"}))
            return 1
        failure_stage="broker_init"
        from live.scenario_broker import ScenarioDemoBroker
        broker=ScenarioDemoBroker(conn,expected_main_uid=main_uid,execution_enabled=True,
            protect_only=args.protect_only,
            **broker_flags(calculated_review=args.calculated_review, demo_fee_reference=args.demo_fee_reference,
                           prepared_entry_plans=args.prepared_entry_plans))
        if args.activate:
            failure_stage="activation"
            from live.scenario_control import begin_transition,activate,flat_handoff_probe
            from live.swing import _make_swing_session
            from live.scenario_runtime import REQUIRED_CAPABILITIES
            if not REQUIRED_CAPABILITIES <= set(broker.capabilities):
                raise ValueError("execution_not_implemented")
            swing,error=_make_swing_session()
            if swing is None or error:
                raise ValueError("swing_handoff_unavailable")
            with mutation_lock(conn):
                def proof():
                    return flat_handoff_probe(conn,broker,swing,swing_uid)
                # Do not disable legacy entries when prerequisite observation fails.
                evidence=proof()
                if not all(evidence[k] for k in ("main_flat","swing_flat","all_orders_terminal","legacy_clear","broker_ready")):
                    raise ValueError("handoff_not_flat")
                begin_transition(conn,main_uid)
                activate(conn,proof=proof)
            print(json.dumps({"status":"active","orders_submitted":0,"schedule_changed":False}))
            return 0
        snapshots=[]
        def snapshot():
            value=collect_snapshot()
            snapshots.append(value)
            return value
        failure_stage="run"
        protection_options = {}
        if args.execute and args.calculated_review:
            from live.shared_entry_coordinator import configuration_environment
            from live.scenario_broker import preload_flat_decision
            environment = configuration_environment()
            protection_options = decision_protection_options(environment)
            if control["state"] == "active":
                preload_flat_decision(broker, environment.get("BTC_DEMO_CURSOR_PRELOAD_SECONDS"))
        result=run_once(conn,broker,execute=args.execute,protect_only=args.protect_only,
                        snapshot=snapshot,proposal=operational_propose,
                        calculated_review=args.calculated_review, entry_contract_enabled=args.entry_contract,
                        convergence_entry_enabled=True, **protection_options)
        pending_observation = (result.get('status') in {'intent_pending', 'fenced'} or
            (result.get('status') == 'blocked' and result.get('reason') in {
                'quarantine_release_required', 'flat_quarantined_unsettled'}))
        if args.execute and not args.protect_only and pending_observation and not snapshots:
            # Runtime returned before snapshot collection and released its locks.
            # Keep observation alive without bypassing the unresolved-order fence.
            result = observe_pending_market(result, snapshot)
        _record_health_best_effort(conn,result,snapshot=snapshots[-1] if snapshots else None,
                                   loop="protection" if args.protect_only else "decision")
        # Disabled adapters cannot produce trade notices. Delivery occurs only
        # after the runtime released the trading lock and only for queued proofs.
        if result.get("status")!="lock_busy":
            deliver_notices(conn,result)
        forward_run(result,loop=loop,started=started)
        print(json.dumps(result,ensure_ascii=False))
        return 1 if result["status"] in {"blocked","execution_disabled"} else 0
    except LockBusy:
        # Expected contention is not trade uncertainty or verified recovery.
        # In particular, do not flush old notices or touch incident state here.
        result={"status":"lock_busy","failure_stage":failure_stage,
                "error_type":"LockBusy"}
        if failure_stage in {"control", "broker_init", "activation"}:
            result["model_called"]=False
        _record_health_best_effort(conn,result,loop="protection" if args.protect_only else "decision")
        forward_run(result,loop=loop,started=started)
        print(json.dumps(result))
        return 0
    except Exception as exc:
        error_type=type(exc).__name__
        result={"status":"blocked","reason":"scenario_runtime_unavailable",
                "failure_stage":failure_stage,
                "error_type":error_type if error_type in _ERROR_TYPES else "Exception"}
        _record_health_best_effort(conn,result,loop="protection" if args.protect_only else "decision")
        if conn is not None:
            deliver_notices(conn,result)
        forward_run(result,loop=loop,started=started)
        print(json.dumps(result))
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__=="__main__":
    raise SystemExit(main())
