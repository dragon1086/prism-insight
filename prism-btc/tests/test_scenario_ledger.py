from copy import deepcopy
import json
import sqlite3

import pytest

from live import scenario_ledger as ledger
from engine.scenario_entry_regime import entry_profile
from engine.scenario_snapshot import TIMEFRAME_MS
from live import scenario_provenance as audit

RAW_ORDER_ID = "9beaf4a1-3aef-4965-9c20-935543830f8a"


@pytest.fixture
def spool(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("PRISM_OBSERVABILITY_SPOOL", str(path))
    return lambda: [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_committed_audit_rows_reach_the_ledger_without_raw_ids(tmp_path, spool):
    conn = sqlite3.connect(tmp_path / "test.sqlite")
    with audit.run_capture(conn):
        audit.record("decision_input", {"context": {"day": "2026-10-08", "daily_net_pnl": -19.9,
                                                    "accounting_status": "confirmed", "current_plan": None},
                                        "snapshot": {"valid": True}, "context_hash": "c1"}, decision_slot=7)
        audit.exchange_call("cancel_order", {"category": "linear", "orderId": RAW_ORDER_ID,
                                             "orderLinkId": "sc_link", "symbol": "BTCUSDT"},
                            100.0, response={"retCode": 0, "result": {"orderId": RAW_ORDER_ID}})
        audit.record("accounting_observation", {"observation": {"equity": 9502.2}})
    events = spool()
    assert [e["event_type"] for e in events] == ["btc.scenario.decision_input", "btc.scenario.exchange_call"]
    decision, call = (e["attributes"] for e in events)
    assert decision["daily_net_pnl"] == -19.9 and decision["has_current_plan"] is False
    assert decision["decision_slot"] == 7
    assert decision['ledger_status'] == 'confirmed'
    assert decision['summary_schema_version'] == 2
    assert 'accounting_status' not in decision
    assert call["method"] == "cancel_order" and call["status"] == "ACK_ONLY" and call["ret_code"] == 0
    assert call["order_id_hash"] and call["symbol"] == "BTCUSDT"
    text = json.dumps(events)
    assert RAW_ORDER_ID not in text and "sc_link" not in text
    rows = conn.execute("select count(*) from llm_scenario_audit_events").fetchone()[0]
    assert rows == 3                     # SQLite audit trail itself is unchanged


def test_intent_and_settlement_summaries_are_bounded():
    intent = ledger.summarize("intent_committed", {
        "payload": {"action": "OPEN", "confidence": 0.55, "leverage": 10, "hard_stop": 83030,
                    "entries": [{"price": 1}], "rationale": "x" * 900},
        "risk": {"budget": 47.5, "within_budget": True, "notes": {"nested": 1}}, "payload_hash": "p"})
    assert intent["action"] == "OPEN" and intent["entry_count"] == 1 and len(intent["rationale"]) == 300
    assert intent["risk"] == {"budget": 47.5, "within_budget": True}
    settled = ledger.summarize("settlement_recorded", {"settlement": {
        "net_pnl": -3.2, "flat_confirmed": True, "execution_ids": ["e1", "e2"], "scenario_id": "s_1"}})
    assert settled == {"net_pnl": -3.2, "flat_confirmed": True, "execution_count": 2}


def test_notice_and_runner_heartbeat(spool):
    ledger.forward_notice("halt-1", {"kind": "HALTED"}, "⛔ BTC 데모 신규 진입 중단")
    ledger.forward_run({"status": "blocked", "reason": "new_risk_halted", "verified_flat_halt": True},
                       loop="decision", started=0.0)
    ledger.forward_run({"status": "blocked", "reason": "scenario_runtime_unavailable",
                        "failure_stage": "run", "error_type": "TimeoutError"}, loop="decision", started=0.0)
    ledger.forward_run({"status": "lock_busy", "error_type": "LockBusy"}, loop="protection", started=0.0)
    notice, halted, failed, busy = spool()
    assert notice["event_type"] == "btc.scenario.notice" and notice["severity"] == "WARNING"
    assert notice["attributes"]["kind"] == "HALTED"
    assert notice['attributes']['stage'] == 'enqueue_attempt'
    assert notice['attributes']['commit_confirmed'] is False
    assert notice['attributes']['delivery_confirmed'] is False
    assert (halted["attributes"]["status"], halted["severity"]) == ("BLOCKED", "INFO")
    assert halted["attributes"]["reason"] == "new_risk_halted"
    assert (failed["attributes"]["status"], failed["severity"]) == ("ERROR", "ERROR")
    assert busy["attributes"]["status"] == "LOCK_BUSY" and busy["attributes"]["mode"] == "protection"


def test_bridge_failures_never_escape(spool):
    ledger.forward_audit(("only", "three", "fields"))
    ledger.forward_notice("x", None, "body")
    ledger.forward_run(None, loop="decision", started=None)
    assert [e["attributes"]["status"] for e in spool()] == ["UNKNOWN"]


def test_safe_status_alias_never_exports_arbitrary_sensitive_value():
    assert ledger.summarize('decision_input',{'context':{'accounting_status':'secret-account-123'}})['ledger_status'] is None


def test_decision_input_joins_the_runs_single_scenario(spool):
    def row(kind, scenario=None, body=None):
        return ("e-" + kind, "run-1", kind, 1791449405.0, scenario, None, 9, None, json.dumps(body or {}))
    ledger.forward_audits([row("decision_input", body={"context": {"day": "2026-10-08"}}),
                           row("intent_committed", "s_1", {"payload": {"action": "OPEN"}})])
    decision, intent = spool()
    assert decision["trace_id"] == intent["trace_id"] == ledger._hex("scenario:s_1")
    assert decision["attributes"]["scenario_inferred"] is True
    assert intent["attributes"]["scenario_inferred"] is False
    ledger.forward_audits([row("decision_input"), row("exchange_call", "s_1"), row("exchange_call", "s_2")])
    ambiguous = spool()[2]
    assert ambiguous["event_type"] == "btc.scenario.decision_input" and ambiguous.get("trace_id") != intent["trace_id"]


@pytest.mark.parametrize("value", [RAW_ORDER_ID, None, ["entry"], {"secret": "value"}])
def test_child_lookup_gap_filters_untrusted_values(value):
    assert ledger.summarize("child_lookup_gap", {
        "child_kind": value, "lookup_issue": value, "orderId": RAW_ORDER_ID,
    }) == {"child_kind": "other", "lookup_issue": "other"}


FLAT = dict(positions=[], pending_entries=[], scenario_id=None)


def regime_snapshot(direction=1, phase="BREAKOUT"):
    at = 1_800_000_000_000
    result = dict(valid=True, as_of_ms=at, timeframes={})
    for name in ("1h", "30m"):
        width = TIMEFRAME_MS[name]
        points = []
        for i, price in enumerate((100, dict(BREAKOUT=103, TREND=101, WEAKENING=98, RANGE=100)[phase])):
            end = at + (i - 1) * width
            close = 100 + direction * (price - 100)
            points.append(dict(open_time_ms=end-width, close_time_ms=end, is_confirmed=True,
                               low=close-1, high=close+1, open=close, close=close,
                               ma10=100+direction if phase == "RANGE" else 100-direction,
                               ma35=100-2*direction))
        result["timeframes"][name] = dict(status="ok", ma_path=dict(
            status="available", version=1, duration_ms=width, as_of_ms=at, confirmed_points=points))
    return result


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("phase", ["BREAKOUT", "TREND", "WEAKENING", "RANGE"])
def test_mirrored_confirmed_regimes(direction, phase):
    s = regime_snapshot(direction, phase)
    original = deepcopy(s)
    expected = dict(entry_phase=phase, entry_direction=(
        "NONE" if phase == "RANGE" else "UP" if direction > 0 else "DOWN"))
    assert entry_profile(s, FLAT) == expected
    assert s == original
    s["timeframes"]["30m"]["ma_path"]["forming_point"] = dict(close=0)
    s["timeframes"]["15m"] = {"status": "invalid"}
    assert entry_profile(s, FLAT) == expected


@pytest.mark.parametrize("change", [{"close_time_ms": 1}, {"open_time_ms": 0}, {"close": float("nan")},
                                    {"is_confirmed": False}, {"observation_kind": "synthetic_boundary"},
                                    {"high": 99}, {"ma10": None}])
def test_gaps_and_invalid_bars_are_not_range(change):
    s = regime_snapshot()
    s["timeframes"]["1h"]["ma_path"]["confirmed_points"][-1].update(change)
    assert entry_profile(s, FLAT)["entry_phase"] == "UNKNOWN"


def test_conflicting_timeframes_and_inconsistent_clock():
    s = regime_snapshot()
    bar = s["timeframes"]["30m"]["ma_path"]["confirmed_points"][-1]
    bar.update(ma10=110, ma35=120)
    assert entry_profile(s, FLAT)["entry_phase"] == "MIXED"
    bar.update(close=102)
    assert entry_profile(s, FLAT)["entry_phase"] == "UNKNOWN"


def test_clickstack_and_replay_agree_without_counting_holdings():
    from analysis.scenario_replay import entry_phase_counts
    from live.scenario_review_storage import snapshot_storage

    s = regime_snapshot()
    live = ledger.summarize("decision_input", dict(context=FLAT, snapshot=s))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE llm_scenario_decisions(snapshot, context, proposal)")
    for context in (FLAT, dict(FLAT, positions=[{}]), dict(FLAT, pending_entries=[{}])):
        db.execute("INSERT INTO llm_scenario_decisions VALUES(?,?,?)",
                   (snapshot_storage(json.dumps(s)), json.dumps(context), '{"action":"WAIT"}'))
    assert entry_phase_counts(db) == [dict(phase=live["entry_phase"], direction=live["entry_direction"],
                                           proposal="WAIT", count=1)]
    db.close()
