"""Post-close sell fill confirmation (tools/reconcile_fills.py, exits=True) → exit.fill_reconciled.

Fake broker rows only; no KIS call, no order TR. The tables are the real order-intent and
position schemas. An unproven fill stays MISSING and a refused order has no price.
"""
import asyncio
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from prism_core.order_intents import IntentStore
from prism_core.positions import PositionStore
from prism_core.trace_ids import trade_trace

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "prod:12345678:01"
PROFILE_ACCOUNTS = {ACCOUNT: {"account_key": ACCOUNT, "name": "main"}}


def _tool():
    spec = importlib.util.spec_from_file_location("reconcile_fills_under_test", ROOT / "tools" / "reconcile_fills.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _db(tmp_path, intents=(), positions=()):
    path = tmp_path / "t.sqlite"
    IntentStore(path)
    conn = sqlite3.connect(path)
    PositionStore(conn).ensure_schema()
    for item in intents:
        conn.execute(
            "INSERT INTO order_intents (id, idempotency_key, market, account_id, symbol, side, order_style, quantity,"
            " limit_price, source, source_decision_id, source_position_id, execution_mode, status, raw_request_json,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'live',?,?,?,?)",
            (item["id"], item["id"], item.get("market", "KR"), ACCOUNT, item["symbol"], item.get("side", "SELL"),
             item.get("style", "smart"), item.get("qty"), item.get("limit"), item.get("source", "kr_batch"),
             item.get("decision"), item.get("position"), item.get("status", "SUBMITTED"),
             json.dumps({"decision_price": item["decided"]} if "decided" in item else {}), item["created"],
             item["created"]))
        if item.get("odno") is not None or item.get("sent_qty") is not None or item.get("broker"):
            conn.execute(
                "INSERT INTO broker_orders (id, intent_id, broker, broker_order_id, accepted, status,"
                " submitted_quantity, raw_response_json, submitted_at) VALUES (?,?,?,?,1,?,?,'{}',?)",
                ("b-" + item["id"], item["id"], item.get("broker", "KIS"), item.get("odno"),
                 item.get("status", "SUBMITTED"), item.get("sent_qty"), item["created"]))
    for position in positions:
        market, legacy_id = position["id"].split(":")[1:]
        conn.execute(
            "INSERT INTO positions (id, market, legacy_holding_id, account_id, symbol, status, execution_mode,"
            " entry_intent_id, exit_intent_id, exit_price, exit_kind, created_at, updated_at)"
            " VALUES (?,?,?,?,?,'CLOSED','live',?,?,?,?,'t','t')",
            (position["id"], market, legacy_id, ACCOUNT, position["symbol"], position.get("entry"),
             position.get("exit"), position.get("price"), position.get("kind")))
    conn.commit()
    conn.close()
    return path


def _kr(odno, pdno, ord_qty, filled, amount, *, orig="", tmd="100500", dt="20261021", side="01", unpr="0"):
    return {"ord_dt": dt, "ord_tmd": tmd, "odno": odno, "orgn_odno": orig, "sll_buy_dvsn_cd": side, "pdno": pdno,
            "ord_qty": str(ord_qty), "ord_unpr": unpr, "avg_prvs": str(amount / filled if filled else 0),
            "tot_ccld_qty": str(filled), "tot_ccld_amt": str(amount), "rmn_qty": str(ord_qty - filled),
            "rjct_qty": "0", "cncl_yn": "N"}


def _us(odno, pdno, ord_qty, filled, amount, *, dt="20261021", side="01", unpr="0"):
    return {"ord_dt": dt, "ord_tmd": "040400", "odno": odno, "orgn_odno": "", "sll_buy_dvsn_cd": side, "pdno": pdno,
            "ft_ord_qty": str(ord_qty), "ft_ord_unpr3": unpr, "ft_ccld_qty": str(filled),
            "ft_ccld_unpr3": str(amount / filled if filled else 0), "ft_ccld_amt3": str(amount),
            "nccs_qty": str(ord_qty - filled), "rvse_cncl_dvsn": "00", "tr_crcy_cd": "USD", "ovrs_excg_cd": "NASD"}


class _Service:
    account_key = ACCOUNT

    def __init__(self, rows, ok, calls):
        self.rows, self.ok, self.calls = rows, ok, calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get_daily_executions_checked(self, *query):
        self.calls.append(query)
        return self.ok, self.rows


def _run(tmp_path, monkeypatch, rows, *, market="KR", day="20261021", ok=True, exits=True, calls=None):
    spool = tmp_path / "events.jsonl"
    monkeypatch.setenv("PRISM_OBSERVABILITY_SPOOL", str(spool))
    calls = [] if calls is None else calls
    summary = asyncio.run(_tool().run(market, day, db_path=tmp_path / "t.sqlite", state_path=tmp_path / "state.json",
                                      accounts=PROFILE_ACCOUNTS, exits=exits,
                                      service_factory=lambda m, name: _Service(rows, ok, calls)))
    events = [json.loads(line) for line in spool.read_text().splitlines()] if spool.exists() else []
    return summary, events


# The buy that opened the position (yesterday) gives the trade's trace; the sell is today 10:05 KST.
KR_BUY = {"id": "buy-1", "symbol": "053800", "side": "BUY", "decision": "dec-1", "odno": "0000050", "sent_qty": 4,
          "created": "2026-10-20T01:05:00+00:00"}
KR_SELL = {"id": "sell-1", "symbol": "053800", "position": "legacy:KR:7", "odno": "0000123", "sent_qty": 4,
           "limit": "88800", "created": "2026-10-21T01:05:00+00:00"}
KR_POSITION = {"id": "legacy:KR:7", "symbol": "053800", "entry": "buy-1", "exit": "sell-1", "price": 88800,
               "kind": "stop"}


def test_kr_full_fill_lands_on_the_trade_trace_with_decision_gap(tmp_path, monkeypatch):
    _db(tmp_path, [KR_BUY, KR_SELL], [KR_POSITION])
    calls = []
    # a buy with the same order number must never answer for the sell
    rows = [_kr("0000123", "053800", 4, 4, 354000), _kr("0000123", "053800", 4, 4, 1, side="02")]
    summary, events = _run(tmp_path, monkeypatch, rows, calls=calls)
    assert calls == [("20261016", "20261021", "01")]  # sell side, lookback window
    assert summary["targets"] == 1 and summary["statuses"] == {"CONFIRMED": 1}
    event = events[0]
    attrs = event["attributes"]
    assert event["event_type"] == "exit.fill_reconciled" and event["position_id"] == "legacy:KR:7"
    assert event["trace_id"] == trade_trace("KR", decision_id="dec-1") and event["decision_id"] == "dec-1"
    assert attrs["fill_status"] == "CONFIRMED" and attrs["match_basis"] == "order_no"
    assert attrs["filled_qty"] == 4 and attrs["avg_fill_price"] == pytest.approx(88500)
    assert attrs["exit_kind"] == "stop" and attrs["intent_source"] == "kr_batch" and attrs["order_style"] == "smart"
    assert attrs["decision_sell_price"] == 88800 and attrs["fill_vs_decision_pct"] == pytest.approx(-0.338, abs=1e-3)
    assert attrs["broker_order_price"] == 0 and attrs["source"] == "kr_post_close_fill_reconcile"
    assert attrs["fill_provenance"]["status"] == "CONFIRMED"
    assert "entry_kind" not in attrs
    blob = json.dumps(events) + json.dumps(summary)
    assert "12345678" not in blob and "0000123" not in blob  # account and order numbers never leave


def test_split_fills_average_and_partial_fill(tmp_path, monkeypatch):
    other = dict(KR_SELL, id="sell-2", symbol="028670", position="legacy:KR:8", odno="0000200", sent_qty=64)
    _db(tmp_path, [KR_BUY, KR_SELL, other], [KR_POSITION])
    rows = [_kr("0000123", "053800", 4, 1, 88000), _kr("0000130", "053800", 3, 3, 267000, orig="0000123"),
            _kr("0000200", "028670", 64, 10, 50000)]
    summary, events = _run(tmp_path, monkeypatch, rows)
    by_symbol = {e["ticker"]: e["attributes"] for e in events}
    chained = by_symbol["053800"]
    assert chained["fill_status"] == "CONFIRMED" and chained["match_basis"] == "order_no+amend_chain"
    assert chained["filled_qty"] == 4 and chained["avg_fill_price"] == pytest.approx(88750)
    partial = by_symbol["028670"]
    assert partial["fill_status"] == "PARTIAL" and partial["filled_qty"] == 10 and partial["remaining_qty"] == 54
    assert partial["avg_fill_price"] == pytest.approx(5000)
    # no position row for this order: the booked price and exit kind stay unknown, the trace falls back
    assert partial["decision_sell_price"] is None and partial["fill_vs_decision_pct"] is None
    assert partial["exit_kind"] is None


@pytest.mark.parametrize("market, tail", [("KR", "1"), ("US", "2")])
def test_an_order_without_a_position_row_keeps_its_own_decision_price(tmp_path, monkeypatch, market, tail):
    sell = dict(KR_SELL, market=market, symbol="SYM" + tail, position=f"legacy:{market}:9", limit=None,
                source="hardstop", decided="100.0")
    _db(tmp_path, [sell])
    row = (_kr if market == "KR" else _us)("0000123", "SYM" + tail, 4, 4, 396)
    _summary, events = _run(tmp_path, monkeypatch, [row], market=market)
    attrs = events[0]["attributes"]
    assert attrs["decision_sell_price"] == 100 and attrs["fill_vs_decision_pct"] == pytest.approx(-1.0)
    assert attrs["submitted_limit_price"] is None and attrs["exit_kind"] is None


def test_the_booked_position_price_wins_over_the_order_note(tmp_path, monkeypatch):
    _db(tmp_path, [KR_BUY, dict(KR_SELL, decided="1")], [KR_POSITION])
    _summary, events = _run(tmp_path, monkeypatch, [_kr("0000123", "053800", 4, 4, 354000)])
    assert events[0]["attributes"]["decision_sell_price"] == 88800


def test_unfilled_and_rejected_record_a_status_without_a_price(tmp_path, monkeypatch):
    refused = dict(KR_SELL, id="sell-3", symbol="028670", position="legacy:KR:8", odno=None, sent_qty=None,
                   status="FAILED")
    _db(tmp_path, [KR_BUY, KR_SELL, refused], [KR_POSITION])
    summary, events = _run(tmp_path, monkeypatch, [_kr("0000123", "053800", 4, 0, 0)])
    by_symbol = {e["ticker"]: e["attributes"] for e in events}
    unfilled, rejected = by_symbol["053800"], by_symbol["028670"]
    assert unfilled["fill_status"] == "NOT_FILLED" and unfilled["filled_qty"] == 0
    assert unfilled["fill_provenance"]["status"] == "CANCELLED"
    assert rejected["fill_status"] == "REJECTED" and rejected["reason_code"] == "ORDER_NOT_ACCEPTED"
    assert rejected["filled_qty"] is None and rejected["fill_provenance"]["status"] == "REJECTED"
    for attrs in (unfilled, rejected):
        assert attrs["avg_fill_price"] is None and attrs["fill_vs_decision_pct"] is None
        assert attrs["fill_provenance"]["confirmed_fill_price"] is None
    # both are final: a rerun adds nothing
    summary, events = _run(tmp_path, monkeypatch, [_kr("0000123", "053800", 4, 0, 0)])
    assert len(events) == 2


def test_unmatched_or_unanswered_stays_missing(tmp_path, monkeypatch):
    _db(tmp_path, [KR_BUY, KR_SELL], [KR_POSITION])
    # another order number, same symbol and quantity but hours away from the order: not this sell
    summary, events = _run(tmp_path, monkeypatch, [_kr("0000999", "053800", 4, 4, 354000, tmd="140000")])
    attrs = events[0]["attributes"]
    assert attrs["fill_status"] == "MISSING" and attrs["reason_code"] == "ORDER_NOT_FOUND"
    assert attrs["filled_qty"] is None and attrs["avg_fill_price"] is None
    assert attrs["fill_provenance"]["status"] == "UNKNOWN"
    other = tmp_path / "failed"
    other.mkdir()
    _db(other, [KR_BUY, KR_SELL], [KR_POSITION])
    summary, events = _run(other, monkeypatch, [], ok=False)
    assert events[0]["attributes"]["reason_code"] == "BROKER_QUERY_FAILED"
    assert events[0]["attributes"]["fill_status"] == "MISSING"


def test_rerun_never_repeats_and_missing_is_replaced_once(tmp_path, monkeypatch):
    _db(tmp_path, [KR_BUY, KR_SELL], [KR_POSITION])
    _run(tmp_path, monkeypatch, [], ok=False)
    _run(tmp_path, monkeypatch, [], ok=False)
    rows = [_kr("0000123", "053800", 4, 4, 354000)]
    _run(tmp_path, monkeypatch, rows)
    summary, events = _run(tmp_path, monkeypatch, rows, day="20261022")  # still inside the lookback
    assert [e["attributes"]["fill_status"] for e in events] == ["MISSING", "CONFIRMED"]
    assert summary["orders"][0]["emitted"] is False


def test_kr_reserved_sell_fills_the_next_day_under_a_new_order_number(tmp_path, monkeypatch):
    evening = dict(KR_SELL, odno="R-1", created="2026-10-20T08:00:00+00:00")  # 17:00 KST, reserved window
    _db(tmp_path, [KR_BUY, evening], [KR_POSITION])
    summary, events = _run(tmp_path, monkeypatch, [_kr("0009001", "053800", 4, 4, 352000, tmd="090001")])
    attrs = events[0]["attributes"]
    assert attrs["fill_status"] == "CONFIRMED" and attrs["match_basis"] == "symbol_side_qty_unique"
    assert attrs["order_no_matched"] is False and attrs["avg_fill_price"] == pytest.approx(88000)


def test_buy_pass_ignores_sells_and_keeps_its_event(tmp_path, monkeypatch):
    buy_today = dict(KR_BUY, created="2026-10-21T01:00:00+00:00")
    _db(tmp_path, [buy_today, KR_SELL], [KR_POSITION])
    calls = []
    rows = [_kr("0000050", "053800", 4, 4, 354000, side="02"), _kr("0000123", "053800", 4, 4, 1)]
    summary, events = _run(tmp_path, monkeypatch, rows, exits=False, calls=calls)
    assert calls == [("20261021", "20261021")]
    assert [e["event_type"] for e in events] == ["entry.fill_reconciled"]
    assert events[0]["attributes"]["avg_fill_price"] == pytest.approx(88500)
    assert summary["orders"][0]["entry_kind"] == "entry"


US_BUYS = [{"id": "ub-3", "market": "US", "symbol": "HALO", "side": "BUY", "decision": "dec-a",
            "created": "2026-10-15T15:00:00+00:00"},
           {"id": "ub-4", "market": "US", "symbol": "HALO", "side": "BUY", "decision": "dec-b",
            "created": "2026-10-16T15:00:00+00:00"}]
US_POSITIONS = [{"id": "legacy:US:3", "symbol": "HALO", "entry": "ub-3", "price": 118.0, "kind": "ai"},
                {"id": "legacy:US:4", "symbol": "HALO", "entry": "ub-4", "price": 118.0, "kind": "ai"}]


def test_us_regular_session_sell(tmp_path, monkeypatch):
    sell = {"id": "us-1", "market": "US", "symbol": "HALO", "source": "hardstop", "style": "market",
            "position": "legacy:US:3", "odno": "30001", "sent_qty": 6, "created": "2026-10-21T19:04:00+00:00"}
    _db(tmp_path, US_BUYS + [sell], US_POSITIONS)
    calls = []
    rows = [_us("30001", "HALO", 6, 6, 707.40, dt="20261022", unpr="117.90")]
    summary, events = _run(tmp_path, monkeypatch, rows, market="US", calls=calls)
    assert calls == [("20261016", "20261022")]
    event = events[0]
    attrs = event["attributes"]
    assert event["event_type"] == "exit.fill_reconciled" and event["trace_id"] == trade_trace("US", decision_id="dec-a")
    assert attrs["fill_status"] == "CONFIRMED" and attrs["avg_fill_price"] == pytest.approx(117.9)
    assert attrs["intent_source"] == "hardstop" and attrs["order_style"] == "market"
    assert attrs["submitted_limit_price"] is None and attrs["broker_order_price"] == pytest.approx(117.9)
    assert attrs["fill_vs_decision_pct"] == pytest.approx(-0.085, abs=1e-3)
    assert attrs["fill_provenance"]["evidence_source"] == "kis_overseas_inquire_ccnl"


def test_us_queued_sell_is_followed_to_the_next_session_fill(tmp_path, monkeypatch):
    # After the close the sell is queued locally (two rows of one ticker); nothing has reached the broker.
    queued = {"id": "us-q", "market": "US", "symbol": "HALO", "source": "us_batch", "status": "QUEUED",
              "position": "legacy:US:3,legacy:US:4", "odno": "PENDING-12", "limit": "118.0",
              "created": "2026-10-21T20:35:00+00:00"}
    _db(tmp_path, US_BUYS + [queued], US_POSITIONS)
    summary, events = _run(tmp_path, monkeypatch, [], market="US")
    assert {e["attributes"]["reason_code"] for e in events} == {"LOCAL_QUEUE_NOT_SUBMITTED"}
    assert {e["attributes"]["fill_status"] for e in events} == {"MISSING"}
    # 10:05 KST the pending batch sends it as a market-on-open reserved order; it fills in the next session
    # under an order number the reservation never had.
    _db(tmp_path, [{"id": "us-sent", "market": "US", "symbol": "HALO", "source": "us_pending_order_batch",
                    "style": "reserved", "decision": "us_pending_order:12", "odno": "R-555", "sent_qty": 10,
                    "limit": "0.0", "created": "2026-10-22T01:05:00+00:00"}])
    rows = [_us("40001", "HALO", 10, 10, 1175.0, dt="20261022")]
    summary, events = _run(tmp_path, monkeypatch, rows, market="US", day="20261022")
    assert summary["targets"] == 2  # the pending batch's own intent is not a second sell
    filled = [e for e in events if e["attributes"]["fill_status"] == "CONFIRMED"]
    assert {e["position_id"] for e in filled} == {"legacy:US:3", "legacy:US:4"}
    assert {e["trace_id"] for e in filled} == {trade_trace("US", decision_id="dec-a"),
                                               trade_trace("US", decision_id="dec-b")}
    assert len({e["event_id"] for e in events}) == 4
    attrs = filled[0]["attributes"]
    assert attrs["match_basis"] == "symbol_side_qty_unique" and attrs["order_style"] == "reserved"
    assert attrs["filled_qty"] == 10 and attrs["positions_in_order"] == 2
    assert attrs["avg_fill_price"] == pytest.approx(117.5) and attrs["submitted_limit_price"] is None
    assert attrs["decision_sell_price"] == 118.0 and attrs["fill_vs_decision_pct"] == pytest.approx(-0.424, abs=1e-3)


def test_unresolved_sell_never_takes_another_sells_order(tmp_path, monkeypatch):
    lost = {"id": "us-a", "market": "US", "symbol": "HALO", "position": "legacy:US:3", "status": "UNKNOWN",
            "qty": 6, "created": "2026-10-19T19:04:00+00:00"}
    later = {"id": "us-b", "market": "US", "symbol": "HALO", "position": "legacy:US:4", "odno": "30002",
             "sent_qty": 6, "created": "2026-10-21T19:04:00+00:00"}
    _db(tmp_path, US_BUYS + [lost, later], US_POSITIONS)
    summary, events = _run(tmp_path, monkeypatch, [_us("30002", "HALO", 6, 6, 707.40)], market="US")
    by_position = {e["position_id"]: e["attributes"] for e in events}
    assert by_position["legacy:US:3"]["reason_code"] == "ORDER_NOT_FOUND"
    assert by_position["legacy:US:4"]["fill_status"] == "CONFIRMED"


def test_sell_never_matches_an_order_from_before_its_own_day(tmp_path, monkeypatch):
    sell = {"id": "us-a", "market": "US", "symbol": "HALO", "position": "legacy:US:3", "status": "UNKNOWN",
            "qty": 6, "created": "2026-10-21T19:04:00+00:00"}
    _db(tmp_path, US_BUYS + [sell], US_POSITIONS)
    # the lookback also returns an older sell of the same size that our ledger never sent
    summary, events = _run(tmp_path, monkeypatch, [_us("29000", "HALO", 6, 6, 700.0, dt="20261019")], market="US")
    assert events[0]["attributes"]["reason_code"] == "ORDER_NOT_FOUND"


def test_booked_price_of_another_exit_order_is_not_borrowed(tmp_path, monkeypatch):
    _db(tmp_path, [KR_BUY, KR_SELL], [dict(KR_POSITION, exit="some-other-sell")])
    summary, events = _run(tmp_path, monkeypatch, [_kr("0000123", "053800", 4, 4, 354000)])
    attrs = events[0]["attributes"]
    assert attrs["fill_status"] == "CONFIRMED" and events[0]["decision_id"] == "dec-1"
    assert attrs["decision_sell_price"] is None and attrs["fill_vs_decision_pct"] is None
    assert attrs["exit_kind"] is None


def test_locally_flat_close_has_no_broker_order_to_confirm(tmp_path, monkeypatch):
    flat = dict(KR_SELL, odno=None, sent_qty=None, broker="LOCAL_RECONCILIATION")
    _db(tmp_path, [KR_BUY, flat], [KR_POSITION])
    summary, events = _run(tmp_path, monkeypatch, [_kr("0000777", "053800", 4, 4, 354000)])
    attrs = events[0]["attributes"]
    assert attrs["fill_status"] == "MISSING" and attrs["reason_code"] == "LOCAL_FLAT_NO_BROKER_ORDER"
    assert attrs["avg_fill_price"] is None


def test_cli_runs_sells_after_buys_and_survives_their_failure(tmp_path, monkeypatch, capsys):
    tool = _tool()
    seen = []

    async def fake_run(market, day, *, db_path, dry_run, exits=False):
        seen.append(exits)
        if exits:
            raise RuntimeError("boom")
        return {"statuses": {"CONFIRMED": 1}}

    monkeypatch.setattr(tool, "run", fake_run)
    monkeypatch.setattr(tool, "_bootstrap_path", lambda market: None)
    assert tool.main(["--market", "KR", "--date", "20261021", "--dry-run", "--db", str(tmp_path / "x.sqlite")]) == 0
    assert seen == [False, True]
    assert json.loads(capsys.readouterr().out) == {"statuses": {"CONFIRMED": 1}, "exits": None}


def test_trace_summary_shows_the_exit_fill(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("clickstack_query", ROOT / "tools" / "clickstack_query.py")
    query = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(query)
    _db(tmp_path, [KR_BUY, KR_SELL], [KR_POSITION])
    summary, events = _run(tmp_path, monkeypatch, [_kr("0000123", "053800", 4, 4, 354000)])
    text = query.summarize(events[0])
    for part in ("status=CONFIRMED", "confirmed_fill_price=88500", "filled_qty=4", "decision_sell_price=88800",
                 "fill_vs_decision_pct=-0.338", "exit_kind=stop"):
        assert part in text, text
