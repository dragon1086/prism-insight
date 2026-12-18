"""Recovery study must use as-of execution evidence and stay order-free."""

from copy import deepcopy
from decimal import Decimal
import json
import sqlite3

import pytest

from analysis.scenario_residual_protection import evaluate_wait, review
from live.scenario_review_storage import review_storage

T = 1800000000
SLOT = T // 300


def sample(d, second=False):
    now = T + (1800 if second else 0)
    side = "LONG" if d == 1 else "SHORT"
    ctx = dict(
        scenario_id="s",
        input_id="i",
        revision=2,
        now=now + 2,
        account_captured_at=now + 1,
        account_version="a",
        side=side,
        positions=[dict(quantity=1, price=100)],
        accounting_status="confirmed",
        legacy_fenced=False,
        protection_ok=True,
        pending_entries=[],
        unknown_intents=False,
        entry_contract_status="REGISTERED",
        price_tick=0.1,
        entry_contract_observation=dict(status="INTACT"),
        previous_hard_stop=100 - 10 * d,
        recorded_scenario_net=-2,
        mark_price=100 + 3 * d,
        observed_execution_fee_evidence=dict(
            status="AVAILABLE",
            basis="HISTORICAL_VERIFIED_EXECUTIONS",
            source_sha256="1" * 64,
            rates={
                "TAKER": dict(earliest_at=T - 60, latest_at=T - 10, minimum=0.0005, maximum=0.0005, count=1)
            },
        ),
    )
    p = dict(
        input_id="i",
        scenario_id="s",
        revision=3,
        action="WAIT",
        cancel_entry_ids=[],
        thesis_assessment={"status": "INTACT"},
        expires_at=now + 90,
    )
    recheck = dict(
        active=dict(scenario_id="s", side=side, revision=2, hard_stop=100 - 10 * d),
        breaker=dict(blocked=False),
        input_id="i",
        input_account_version="a",
        input_state_version=5,
        current_state_version=5,
        recovery_observing_requested=False,
        context=dict(deepcopy(ctx), account_captured_at=now + 8),
    )
    frames = {}
    for frame, period in [("1h", 3600), ("30m", 1800)]:
        bars = []
        for offset in [1, 0]:
            end = (now // period - offset) * period
            low, high = (95, 105) if end <= T else sorted((100 + d, 100 + 6 * d))
            bars.append(
                dict(
                    is_confirmed=True,
                    close_time_ms=end * 1000,
                    low=low,
                    high=high,
                    close=100 + d * (4 if end == T else 2),
                )
            )
        frames[frame] = {"ma_path": {"confirmed_points": bars}}
    snap = dict(valid=True, as_of_ms=now * 1000, timeframes=frames)
    fills = [
        ((T - 3000) * 1000, "entry", d, Decimal(2), Decimal(100)),
        ((T - 300) * 1000, "reduce", -d, Decimal(1), Decimal(100 - d)),
    ]
    return snap, ctx, p, recheck, now + 10, fills


@pytest.mark.parametrize("side", [-1, 1])
def test_symmetric_levels_are_outside_range(side):
    first = evaluate_wait(*sample(side), slippage_bps=5)
    second = evaluate_wait(*sample(side, True), slippage_bps=5)
    assert not first["reversal"] and second["reversal"]
    assert float(first["price"]) == 100 - side * 5.1
    assert side * (float(second["price"]) - 100) > 0
    assert side * (float(second["price"]) - float(first["price"])) > 0


@pytest.mark.parametrize(
    "kind",
    [
        "fill",
        "quantity",
        "stale",
        "identity",
        "unconfirmed",
        "future",
        "gap",
        "account",
        "changed",
        "fee",
        "unknown",
        "mismatch",
        "blocked",
        "action",
    ],
)
def test_invalid_evidence(kind):
    s, c, p, r, at, f = sample(1)
    if kind == "fill":
        f.append((T * 1000 + 1, "tp", -1, 1, 101))
    if kind == "quantity":
        f.pop()
    if kind == "stale":
        r["context"]["account_captured_at"] -= 20
    if kind == "identity":
        r["input_id"] = "other"
    if kind == "unconfirmed":
        s["timeframes"]["1h"]["ma_path"]["confirmed_points"][-1]["is_confirmed"] = False
    if kind == "future":
        s["timeframes"]["30m"]["ma_path"]["confirmed_points"][-1]["close_time_ms"] += 1800000
    if kind == "gap":
        s["timeframes"]["1h"]["ma_path"]["confirmed_points"].pop()
    if kind == "account":
        r["context"]["account_version"] = "other"
    if kind == "changed":
        r["context"]["recorded_scenario_net"] = -4
    if kind == "fee":
        c["observed_execution_fee_evidence"] = {}
    if kind == "unknown":
        r["context"]["unknown_intents"] = True
    if kind == "mismatch":
        s["timeframes"]["1h"]["ma_path"]["confirmed_points"][-1]["close"] = 102
    if kind == "blocked":
        r["breaker"]["blocked"] = True
    if kind == "action":
        p["action"] = "EXIT"
    with pytest.raises(ValueError):
        evaluate_wait(s, c, p, r, at, f, slippage_bps=5)


def test_never_widen_or_use_later_fills():
    s, c, p, r, at, f = sample(-1)
    ref = evaluate_wait(s, c, p, r, at, f, slippage_bps=5)
    f.append(((at + 1) * 1000, "exit", 1, 1, 101))
    assert evaluate_wait(s, c, p, r, at, f, slippage_bps=5) == ref
    c["previous_hard_stop"] = r["active"]["hard_stop"] = r["context"]["previous_hard_stop"] = 102
    assert evaluate_wait(s, c, p, r, at, f, slippage_bps=5) is None


def test_database_review_is_read_only_and_bounded(tmp_path):
    path = tmp_path / "test.sqlite"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE llm_scenario_decisions(slot, snapshot, context, proposal, outcome);
        CREATE TABLE llm_scenario_children(scenario_id, kind, order_id, evidence);
        CREATE TABLE llm_scenario_recovery_events(slot, scenario_id, kind, body, observed_at);
    """)
    db.execute(
        "INSERT INTO llm_scenario_decisions(slot,proposal) VALUES(?,?)",
        (SLOT - 10, json.dumps(dict(action="OPEN", scenario_id="s"))),
    )
    for second in [False, True]:
        s, c, p, r, at, f = sample(-1, second)
        slot = s["as_of_ms"] // 300000
        db.execute(
            "INSERT INTO llm_scenario_decisions VALUES(?,?,?,?,?)",
            (slot, *(review_storage(json.dumps(v)) for v in (s, c, p, dict(status="wait")))),
        )
        db.execute(
            "INSERT INTO llm_scenario_recovery_events VALUES(?,?,?,?,?)",
            (slot, "s", "RECHECK", json.dumps(r), at),
        )
    for t, kind, d, q, px in f:
        execution = dict(
            orderId=kind,
            execId=kind,
            execType="Trade",
            execTime=str(t),
            execQty=str(q),
            execPrice=str(px),
            symbol="BTCUSDT",
            side="Buy" if d == 1 else "Sell",
        )
        db.execute(
            "INSERT INTO llm_scenario_children VALUES(?,?,?,?)",
            ("s", kind, kind, json.dumps(dict(executions=[execution]))),
        )
    db.commit()
    db.close()
    original = path.read_bytes()
    early = review(path, SLOT - 10, SLOT, slippage_bps=5)
    later = review(path, SLOT - 10, SLOT + 6, slippage_bps=5)
    assert early["orders_submitted"] == 0 and later["execution_authorized"] is False
    assert not later["missing"] and len(later["steps"]) == 2
    assert early["steps"] == later["steps"][:1]
    assert path.read_bytes() == original
