"""US stop exits add a watch pinned to the 52-week new-high rule next to MA20R (user decision 2026-12-09;
REENTRY_V3_NH52_ADD_MARKETS, default US). The runtime tests replay the US set-up on the KR fixture of
test_reentry_nh52 (MA20R as the stop's own rule plus the pinned NH52 watch)."""
import hashlib
import json
from decimal import Decimal

import pytest
import test_reentry_nh52 as N
import test_reentry_v3_live as TL

from observability import reentry_v3_shadow as V3
from prism_core import micro_split_live
from prism_core import reentry_campaign as C
from prism_core import reentry_v3_live as LIVE


@pytest.fixture(autouse=True)
def code_default(monkeypatch, tmp_path):
    """The root conftest empties the add switch for the other tests; here the code default (US) applies."""
    for name in ("REENTRY_V3_NH52_ADD_MARKETS", "REENTRY_V3_NH52_LIVE_MARKETS", "REENTRY_V3_MA20R_LIVE_MARKETS",
                 "REENTRY_V3_K8B_EARLY_BULL_MARKETS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PRISM_ENTRY_LOCK_DIR", str(tmp_path / "locks"))


@pytest.fixture
def live_on(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_LIVE_ENABLED", "true")
    monkeypatch.delenv("REENTRY_V3_LIVE_MARKETS", raising=False)


@pytest.fixture
def us_setup(monkeypatch):
    """The KR runtime fixture plays the US production set-up: MA20R trades the stop, NH52 is added."""
    monkeypatch.setenv("REENTRY_V3_NH52_LIVE_MARKETS", "")
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "KR")
    monkeypatch.setenv("REENTRY_V3_NH52_ADD_MARKETS", "KR")


def _state(root):
    return json.loads((root / "reentry_v3_state_kr.json").read_text())


# ---------------------------------------------------------------- switch and policy
def test_switch_default_pins_nh52_for_us_stop_exits_only(monkeypatch):
    assert C.nh52_add_markets() == {"US"}
    pinned = C.policy_for("US", source="STOP_EXIT", rule="NH52")
    assert (pinned["primary_rule"], pinned["campaign_rules"], pinned["pin"]) == ("NH52", ("NH52",), "NH52")
    assert C.rule_horizon("NH52", pinned) == 120 and pinned["max_attempts"] == 3
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "US")
    own = C.policy_for("US", source="STOP_EXIT")
    assert own["primary_rule"] == "MA20R" and "NH52" not in own["campaign_rules"]       # the stop's watch is unchanged
    assert C.policy_for("US", source="LOCATION_SKIP", rule="NH52")["primary_rule"] == "MA20R"   # only stop exits pin
    assert (LIVE.primary_rule("US", "STOP_EXIT", "NH52"), LIVE.primary_rule("US", "STOP_EXIT")) == ("NH52", "MA20R")
    monkeypatch.setenv("REENTRY_V3_NH52_ADD_MARKETS", "")                                 # rollback
    assert C.nh52_add_markets() == set()


def test_a_pinned_watch_has_its_own_id_and_the_stop_watch_keeps_its_id():
    row = {"source": "STOP_EXIT", "account_key": "a", "ticker": "AAA", "entry_date": "2026-11-02",
           "exit_date": "2026-11-09"}
    before = hashlib.sha256(json.dumps([C.POLICY_VERSION, "US", "STOP_EXIT", "a", "AAA", "2026-11-02", "2026-11-09"],
                                       separators=(",", ":")).encode()).hexdigest()[:32]
    assert V3._watch_id("US", row) == V3._watch_id("US", row, None) == before
    assert V3._watch_id("US", row, "NH52") != before


def test_the_pinned_ledger_trades_nh52_alone_without_level_records_or_controls():
    bars = N._bars(after=N.STOPPED)
    pinned = C.replay(N._setup(bars), bars, N.ANCHOR, regime_at=N.BULL, market="US",
                      policy=C.policy_for("US", source="STOP_EXIT", rule="NH52"))
    assert set(pinned["campaigns"]) == {"NH52"} and "controls" not in pinned
    assert [a["date"] for a in pinned["campaigns"]["NH52"]["attempts"]] == [bars[i]["date"] for i in (271, 275, 278)]
    own = C.replay(N._setup(bars), bars, N.ANCHOR, regime_at=N.BULL, market="US",
                   policy=C.policy_for("US", source="STOP_EXIT"))
    assert "NH52" not in own["campaigns"] and set(own["controls"]) == {"PIVOT", "MA20R"}


# ---------------------------------------------------------------- decision run
def test_decision_run_enrols_a_pinned_watch_reads_one_quote_and_orders_its_new_high(tmp_path, monkeypatch, live_on,
                                                                                      us_setup):
    bars, root, sent, run, quote, executor = N._runtime(tmp_path, monkeypatch, "strong_bull")
    run(N.SIGNAL - 1)
    own, pinned = sorted(_state(root)["watches"], key=lambda w: bool(w.get("rule")))
    assert own.get("rule") is None and pinned["rule"] == "NH52" and own["watch_id"] != pinned["watch_id"]
    assert own["ledger"]["rule_ids"]["primary_rule"] == "MA20R"
    assert pinned["ledger"]["rule_ids"]["primary_rule"] == "NH52" and set(pinned["ledger"]["campaigns"]) == {"NH52"}
    day, reads = bars[N.SIGNAL]["date"], []
    summary = run(N.SIGNAL - 1, phase="intraday", decision_day=day, quote_fn=lambda t: reads.append(t) or quote(t))
    assert reads == ["000001"] and summary["intraday"]["candidates"] == 2                # one read serves both watches
    assert summary["new_triggers"] == 1 and summary["live_results"] == {"BOUGHT": 1}
    entry = executor.calls[0][1][0]
    assert (entry["signal"], entry["watch_id"], entry["scenario"]["reentry"]["rule"]) == ("NH52", pinned["watch_id"],
                                                                                        "NH52")
    run(N.SIGNAL)                                                                         # close: the buy is attempt 1
    _, pinned = sorted(_state(root)["watches"], key=lambda w: bool(w.get("rule")))
    first = pinned["ledger"]["campaigns"]["NH52"]["attempts"][0]
    assert (first["real"], first["entry"], first["attempt"]) == (True, 131.0, 1)
    run(N.SIGNAL)                                                                         # a rerun enrols nothing new
    assert len(_state(root)["watches"]) == 2


def test_a_non_bull_new_high_on_the_pinned_watch_is_recorded_without_an_order(tmp_path, monkeypatch, live_on,
                                                                               us_setup):
    bars, root, sent, run, quote, executor = N._runtime(tmp_path, monkeypatch, "sideways")
    run(N.SIGNAL - 1)
    summary = run(N.SIGNAL - 1, phase="intraday", decision_day=bars[N.SIGNAL]["date"], quote_fn=quote)
    assert summary["new_triggers"] == 0 and executor.calls == [] and summary["intraday"]["near_misses"] == 1


def test_switch_off_enrols_no_pinned_watch(tmp_path, monkeypatch, live_on, us_setup):
    monkeypatch.setenv("REENTRY_V3_NH52_ADD_MARKETS", "")
    bars, root, sent, run, quote, executor = N._runtime(tmp_path, monkeypatch, "strong_bull")
    run(N.SIGNAL - 1)
    summary = run(N.SIGNAL - 1, phase="intraday", decision_day=bars[N.SIGNAL]["date"], quote_fn=quote)
    assert [w.get("rule") for w in _state(root)["watches"]] == [None]
    assert summary["live_results"] == {} and executor.calls == []


# ---------------------------------------------------------------- orders (US plan)
def _pinned(n, ticker, attempt=1, bull_age=None):
    item = N._nh52_item(n)
    item.update(ticker=ticker, watch_rule="NH52", attempts={"NH52": {"attempt": attempt, "max": 3, "prior": []}},
                k8b={"bull_age": bull_age})
    return item


def _ma20r(n, ticker, attempt=2, bull_age=None):
    item = TL._item(n, trigger="MA20R", live_rule="MA20R", rr=1.2, ticker=ticker)
    item.update(ma20=12000.0, attempts={"MA20R": {"attempt": attempt, "max": 3, "prior": []}}, k8b={"bull_age": bull_age})
    return item


def _plan(items):
    records = [TL._record(int(k[2:])) for k in items]
    return LIVE.plan("US", TL.DAY, records, items, [], TL.US_1350)


def test_us_orders_the_pinned_new_high_after_the_own_rule_of_the_same_ticker(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "US")
    submit, skipped = _plan({"ev1": _pinned(1, "AAA"), "ev2": _ma20r(2, "AAA"), "ev3": _pinned(3, "BBB")})
    assert [(e["ticker"], e["signal"]) for e in submit] == [("AAA", "MA20R"), ("BBB", "NH52")]
    assert [(e["ticker"], e["signal"], e["reason"]) for e in skipped] == [("AAA", "NH52", "ticker_already_today")]


def test_us_pinned_new_high_is_not_held_by_the_early_bull_rest(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "US")
    monkeypatch.setenv("REENTRY_V3_K8B_EARLY_BULL_MARKETS", "US")
    submit, skipped = _plan({"ev1": _pinned(1, "AAA", bull_age=5), "ev2": _ma20r(2, "BBB", bull_age=5)})
    assert [(e["ticker"], e["signal"]) for e in submit] == [("AAA", "NH52")]
    assert [(e["ticker"], e["reason"]) for e in skipped] == [("BBB", "k8b_early_bull")]


def test_us_switch_off_keeps_pinned_signals_as_records(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "US")
    monkeypatch.setenv("REENTRY_V3_NH52_ADD_MARKETS", "")
    submit, skipped = _plan({"ev1": _pinned(1, "AAA"), "ev2": _ma20r(2, "BBB")})
    assert [(e["ticker"], e["signal"]) for e in submit] == [("BBB", "MA20R")] and skipped == []
    unpinned = N._nh52_item(3)                                     # an NH52 signal without the pin never trades in the US
    monkeypatch.setenv("REENTRY_V3_NH52_ADD_MARKETS", "US")
    assert _plan({"ev3": unpinned}) == ([], [])


def test_us_pinned_new_high_buys_half_the_first_size(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_BULL_FULL_SIZE", "KR")
    monkeypatch.setenv("REENTRY_V3_FIRST_SIZE_FACTOR", "0.5")
    scenario = {"_deterministic_market_regime": "strong_bull", "reentry": {"version": "reentry_v3", "signal": "NH52"}}
    size = micro_split_live.reentry_first_size(Decimal("0.6"), scenario, "US")
    assert (size["factor"], Decimal(size["sized"])) == ("0.5", Decimal("0.3"))
    ma20r = micro_split_live.reentry_first_size(Decimal("0.6"), dict(scenario, reentry={"version": "reentry_v3",
                                                                                        "signal": "MA20R"}), "US")
    assert ma20r["factor"] == "1"                                  # MA20R keeps the full B3 initial (H-1116)


def test_an_add_market_reads_the_longer_daily_history(monkeypatch):
    from tools import run_reentry_v3_shadow as R
    days = {}
    monkeypatch.setattr(R.collectors, "HISTORY_DAYS", R.collectors.HISTORY_DAYS)          # restored after the test
    monkeypatch.setattr(R.collectors, "collect_us", lambda t, c: days.update(US=R.collectors.HISTORY_DAYS) or {})
    monkeypatch.setattr(R, "us_k8b", lambda completed: None)
    R.collect("US", [], "2026-12-04")
    assert days["US"] == R.NH52_HISTORY_DAYS == 570
    monkeypatch.setenv("REENTRY_V3_NH52_ADD_MARKETS", "")
    R.collect("US", [], "2026-12-04")
    assert days["US"] == R.HISTORY_DAYS == 480


def test_feature_status_shows_the_add_switch():
    from tools import feature_status as fs
    state = lambda env: {r["id"]: r for r in fs.evaluate_all(env=env, crontab="")}["reentry_nh52_add"]["state"]  # noqa: E731
    assert state({"REENTRY_V3_LIVE_ENABLED": "true"}) == "LIVE"
    assert state({}) == "SHADOW"                                              # signals recorded, no order
    assert state({"REENTRY_V3_LIVE_ENABLED": "true", "REENTRY_V3_NH52_ADD_MARKETS": ""}) == "OFF"
